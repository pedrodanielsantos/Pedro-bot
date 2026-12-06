import asyncio
import copy
import logging
import re
import time
from collections.abc import Container
from dataclasses import dataclass, replace
from urllib.parse import parse_qs, urlsplit

import discord
import wavelink

from config.constants import (
    MUSIC_AUTOCOMPLETE_LIMIT,
    MUSIC_FALLBACK_SOURCES,
    MUSIC_FALLBACK_TOLERANCE,
    MUSIC_IDLE_TIMEOUT,
    MUSIC_MATCH_FLOOR,
    MUSIC_MISS_LIMIT,
    MUSIC_PREFETCH,
    MUSIC_SEARCH_CACHE,
    MUSIC_SEARCH_CACHE_TTL,
    MUSIC_SEARCH_SOURCES,
    MUSIC_VERSION_MARKERS,
)
from db.database import get_music_announce_channel, get_music_dj_role
from utils.channels import channel_label
from utils.errors import UserError
from utils.text import plural

logger = logging.getLogger("music")

# Sources that stream without a meaningful length, so a progress bar or a
# remaining-time estimate would be nonsense for them.
LIVE_LABEL = "🔴 Live"


def node_ready() -> bool:
    """Whether a Lavalink node is connected and able to take requests.

    False whenever the node is missing or still starting, which is the normal
    state on a host where Lavalink was never installed.
    """
    try:
        node = wavelink.Pool.get_node()
    except (wavelink.InvalidNodeException, RuntimeError):
        return False
    return node.status is wavelink.NodeStatus.CONNECTED


def require_node():
    """Raises UserError unless a node is connected."""
    if not node_ready():
        raise UserError("Music is temporarily unavailable, the audio node is offline.")


def music_clients(bot: discord.Client) -> list[discord.Client]:
    """The accounts that can hold a voice connection: the bot, then its helper
    once that one is logged in. Discord allows each one connection per guild."""
    helper = getattr(bot, "music_helper", None)
    if helper is None or not helper.is_ready():
        return [bot]
    return [bot, helper]


def client_node(client: discord.Client) -> wavelink.Node | None:
    """The connected node opened as client. Lavalink ties a voice connection to
    the account its session belongs to, so a player must use its own."""
    for node in wavelink.Pool.nodes.values():
        if node.client is client and node.status is wavelink.NodeStatus.CONNECTED:
            return node
    return None


def guild_players(bot: discord.Client, guild: discord.Guild | None) -> list[wavelink.Player]:
    """The guild's connected music players, at most one per account.

    The owner-only ç!join test connection occupies the bot's voice slot without
    being a player. Anything that isn't one reads here as nothing playing, so
    the music commands leave it alone.
    """
    players = []
    for client in music_clients(bot):
        # Each account holds its own copy of the guild, voice client included.
        own = client.get_guild(guild.id) if guild else None
        player = own.voice_client if own else None
        if isinstance(player, wavelink.Player) and player.connected:
            players.append(player)
    return players


def channel_player(bot: discord.Client, channel) -> wavelink.Player | None:
    """The player connected to a voice channel, if there is one."""
    for player in guild_players(bot, channel.guild):
        if player.channel.id == channel.id:
            return player
    return None


def caller_player(interaction: discord.Interaction) -> wavelink.Player | None:
    """The player in the caller's voice channel, if there is one."""
    voice = getattr(interaction.user, "voice", None)
    if not voice or not voice.channel:
        return None
    return channel_player(interaction.client, voice.channel)


def listeners(bot: discord.Client, player: wavelink.Player) -> list[discord.Member]:
    """The humans in the player's channel. Read from the bot's own cache, since
    the helper is given no member list."""
    channel = bot.get_channel(player.channel.id)
    return [m for m in channel.members if not m.bot] if channel else []


def require_voice(interaction: discord.Interaction) -> discord.VoiceChannel:
    """The voice channel the caller is in."""
    voice = getattr(interaction.user, "voice", None)
    if not voice or not voice.channel:
        raise UserError("You must be connected to a voice channel.")
    return voice.channel


def require_player(interaction: discord.Interaction) -> wavelink.Player:
    """The player in the caller's voice channel.

    Being in the same channel is required so someone in another channel can't
    skip or stop what a different group is listening to, and with two players
    it is also what says which one is meant.
    """
    players = guild_players(interaction.client, interaction.guild)
    if not players:
        raise UserError("I'm not playing anything right now.")

    player = caller_player(interaction)
    if player is None:
        channels = " or ".join(player.channel.mention for player in players)
        raise UserError(f"You must be in {channels} to use that.")

    return player


async def music_channel(guild: discord.Guild) -> discord.abc.GuildChannel | None:
    """The guild's configured music channel, or None if unset or since deleted."""
    channel_id = await get_music_announce_channel(guild.id)
    return guild.get_channel(channel_id) if channel_id else None


async def voice_label(bot: discord.Client, player: wavelink.Player) -> str | None:
    """A line naming the player's voice channel while the guild has two players,
    to tell their messages apart. None with one, where there is nothing to
    confuse. For an embed's description: a title or footer shows a mention as
    plain text."""
    if len(guild_players(bot, player.guild)) < 2:
        return None
    return f"In {await channel_label(player.channel)}"


async def announce_channel(bot: discord.Client, player: wavelink.Player) -> discord.abc.Messageable | None:
    """Where the player's announcements go: the music channel, else wherever
    /play or /insert last ran. Read per message, so a change applies mid-session.

    Always the bot's copy of the channel, so the bot posts for the helper's
    player too."""
    guild = bot.get_guild(player.guild.id)
    return (await music_channel(guild) if guild else None) or getattr(player, "home", None)


async def require_dj(interaction: discord.Interaction, player: wavelink.Player):
    """Gate on the guild's DJ role for actions that affect everyone listening.

    Open to all when no DJ role is configured. Manage Server always passes, and
    so does being the only listener, since there is nobody else to disrupt.
    """
    role_id = await get_music_dj_role(interaction.guild_id)
    if role_id is None:
        return

    permissions = getattr(interaction.user, "guild_permissions", None)
    if permissions and permissions.manage_guild:
        return

    if listeners(interaction.client, player) == [interaction.user]:
        return

    if any(role.id == role_id for role in getattr(interaction.user, "roles", [])):
        return

    role = interaction.guild.get_role(role_id)
    name = role.name if role else "DJ"
    raise UserError(f"You need the **{name}** role to do that while others are listening.")


def format_track_length(milliseconds: int) -> str:
    """Formats a playback time as m:ss, or h:mm:ss past an hour.

    Separate from utils.chrono.format_duration(), which renders "3m 42s"
    where music conventionally reads "3:42". Lavalink works in milliseconds.
    """
    total_seconds = max(0, milliseconds) // 1000
    hours, remainder = divmod(total_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)

    if hours:
        return f"{hours}:{minutes:02d}:{seconds:02d}"
    return f"{minutes}:{seconds:02d}"


def idle_notice() -> str:
    """When an idle player leaves, as told once its queue runs out."""
    minutes, seconds = divmod(MUSIC_IDLE_TIMEOUT, 60)
    wait = " and ".join(
        f"{amount} {plural(amount, unit)}"
        for amount, unit in ((minutes, "minute"), (seconds, "second"))
        if amount
    )
    return f"Leaving in {wait} unless something is queued."


def track_length(track: wavelink.Playable) -> str:
    """A track's duration, or a live marker for endless streams."""
    return LIVE_LABEL if track.is_stream else format_track_length(track.length)


def format_track(track: wavelink.Playable, *, with_author: bool = True) -> str:
    """A track as a markdown link with its author and duration."""
    # Brackets in a title would otherwise break out of the markdown link.
    title = track.title.replace("[", "(").replace("]", ")")
    line = f"[{title}]({track.uri})" if track.uri else title
    if with_author and track.author:
        line += f" by **{track.author}**"
    if isinstance(track, PendingTrack) and track.lost:
        line = f"~~{line}~~"
    return f"{line} `{track_length(track)}`"


def format_numbered(number: int, track: wavelink.Playable) -> str:
    """A track as a /queue row."""
    return f"`{number}.` {format_track(track)}"


def number_span(first: int, count: int) -> str:
    """The numbers of count consecutive tracks, like 7 or 7-26."""
    return str(first) if count == 1 else f"{first}-{first + count - 1}"


def parse_position(value: str) -> int:
    """Parses a seek position like "90", "1:30" or "1:02:15" into milliseconds.

    Deliberately not utils.chrono.parse_duration: that reads "1m30s" style
    input, where a seek is conventionally typed as a timestamp.
    """
    parts = value.strip().split(":")
    if len(parts) > 3 or not all(part.strip().isdigit() for part in parts if part.strip() != ""):
        raise UserError("Invalid position. Use a timestamp like `90`, `1:30` or `1:02:15`.")

    try:
        numbers = [int(part) for part in parts]
    except ValueError:
        raise UserError("Invalid position. Use a timestamp like `90`, `1:30` or `1:02:15`.")

    # Right-aligned so "1:30" reads as minutes:seconds, not hours:minutes.
    seconds = 0
    for number in numbers:
        seconds = seconds * 60 + number
    return seconds * 1000


@dataclass(frozen=True)
class PendingTrack:
    """A track known only by its metadata, still to be found on a playable source.

    Spotify and Tidal links produce these, since such a link carries no audio
    and every track has to be searched for elsewhere. Nothing here is specific
    to either, so another metadata-only source can queue them the same way.
    A YouTube playlist read through the API produces them with a link, which
    is loaded instead.

    lost marks a track with no source or stand-in. It keeps its number in the
    queue and playback passes over it.
    """

    title: str
    artists: str
    duration: int  # milliseconds, matching Playable.length
    requester_id: int | None = None  # carried onto the resolved track's extras
    is_stream: bool = False
    lost: bool = False
    batch: int | None = None  # which link queued it, for fill_queue's miss limit
    link: str | None = None  # the track's own URL, loaded in place of a search

    # Named after the Playable attributes format_track reads, so a pending track
    # renders through it unchanged. Without a link it shows as plain text.
    @property
    def uri(self) -> str | None:
        return self.link

    @property
    def author(self) -> str:
        return self.artists

    @property
    def length(self) -> int:
        return self.duration

    @property
    def query(self) -> str:
        return f"{self.artists} {self.title}".strip()


def with_requester(track, user_id: int):
    """A copy of a Playable or PendingTrack naming who queued it, for the "Now
    playing" footer. Copied, since search results are cached and shared."""
    if isinstance(track, PendingTrack):
        return replace(track, requester_id=user_id)
    tagged = copy.copy(track)
    # Rides to Lavalink as userData and back on the track's events.
    tagged.extras = {**dict(track.extras), "requester_id": user_id}
    return tagged


# Results of the /play and /insert query search, keyed by query. Playlists are
# left out: only URLs reach them, URLs never autocomplete, and they're the
# largest thing we'd hold.
_search_cache: dict[str, tuple[float, list]] = {}
# Running searches, so overlapping keystrokes await one request instead of several.
_search_inflight: dict[str, asyncio.Task] = {}


def _cache_key(query: str) -> str:
    return query.strip().casefold()


def cached_search(query: str) -> list | None:
    """A query's cached results, or None if never searched or aged out."""
    key = _cache_key(query)
    entry = _search_cache.get(key)
    if entry is None:
        return None
    expiry, results = entry
    if expiry <= time.monotonic():
        del _search_cache[key]
        return None
    return results


def _best_cached(key: str, match) -> list | None:
    """Results for the longest unexpired query the match accepts, as the most
    typed and so the closest to what is being asked for."""
    now = time.monotonic()
    best: tuple[str, list] | None = None
    for candidate, (expiry, results) in _search_cache.items():
        if expiry <= now or not match(candidate):
            continue
        if best is None or len(candidate) > len(best[0]):
            best = (candidate, results)
    return None if best is None else best[1]


def backspaced_search(query: str) -> list | None:
    """Results already held for a longer query this one is a prefix of.
    Backspacing is text being edited rather than a query someone means, so it's
    answered from what they were just shown instead of asking the node."""
    key = _cache_key(query)
    return _best_cached(key, lambda candidate: candidate.startswith(key))


def nearest_search(query: str) -> list | None:
    """Results for the closest query already searched, for a keystroke with no
    entry of its own. Either side may be the prefix, since this is a last resort
    once the search itself hasn't landed in time."""
    key = _cache_key(query)
    return _best_cached(key, lambda c: c.startswith(key) or key.startswith(c))


def _cached_track(uri: str) -> wavelink.Playable | None:
    """A track held from any unexpired search whose link is uri."""
    uri = uri.strip()
    now = time.monotonic()
    for expiry, results in _search_cache.values():
        if expiry <= now:
            continue
        for track in results:
            if track.uri == uri:
                return track
    return None


def _drop_exception(task: asyncio.Task):
    """Consumes a failure nobody stayed to await, which asyncio would warn about.
    Waiting callers still get it raised."""
    if not task.cancelled():
        task.exception()


# A YouTube video id, as youtube-source matches one.
_VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")

# Lists youtube-source reads past, loading the video alone: each needs a
# signed-in account.
_IGNORED_LISTS = ("LL", "WL", "LM")


def _ytm_video_id(query: str) -> str | None:
    """The video id of a single-track YouTube Music link, else None."""
    parts = urlsplit(query.strip())
    if parts.hostname != "music.youtube.com" or parts.path != "/watch":
        return None

    params = parse_qs(parts.query)
    # Any other list makes the link a playlist or radio, which loads as one.
    lists = params.get("list")
    if lists and not lists[0].startswith(_IGNORED_LISTS):
        return None

    ids = params.get("v")
    if not ids or not _VIDEO_ID.fullmatch(ids[0]):
        return None
    return ids[0]


async def _ytm_track(video_id: str) -> wavelink.Playable | None:
    """The YouTube Music search result for a video id, if the search returns it.

    A link loads through the video endpoint, which credits the uploading channel
    ("Artist - Topic") and gives the video thumbnail. A YouTube Music search
    result credits the artist and carries the listing's album art instead.
    """
    try:
        results = await wavelink.Playable.search(video_id, source="ytmsearch")
    except wavelink.LavalinkLoadException as e:
        logger.debug(f"YouTube Music search for {video_id} failed: {e.error}")
        return None

    if isinstance(results, wavelink.Playlist):
        return None
    track = next((track for track in results if track.identifier == video_id), None)
    logger.debug(f"YouTube Music search for {video_id}: {'hit' if track else 'miss'}")
    return track


async def _load(query: str):
    """What the node resolves a query to. A YouTube Music track link is searched
    by its id first, so a hit costs no more than loading the link would."""
    video_id = _ytm_video_id(query)
    if video_id is not None:
        track = await _ytm_track(video_id)
        if track is not None:
            return [track]
    return await wavelink.Playable.search(query)


async def _run_search(key: str, query: str) -> list:
    try:
        results = await _load(query)
    finally:
        # Dropped before caching, so a failure isn't cached and the next attempt
        # retries.
        _search_inflight.pop(key, None)

    if not isinstance(results, wavelink.Playlist):
        # Oldest first, since a dict keeps insertion order. Trimmed to what
        # either caller actually reads.
        while len(_search_cache) >= MUSIC_SEARCH_CACHE:
            del _search_cache[next(iter(_search_cache))]
        expiry = time.monotonic() + MUSIC_SEARCH_CACHE_TTL
        _search_cache[key] = (expiry, list(results[:MUSIC_AUTOCOMPLETE_LIMIT]))
    return results


async def cached_or_search(query: str):
    """Searches the node, sharing one request among callers of the same query.
    Raises whatever the search raises."""
    results = cached_search(query)
    if results is not None:
        return results

    # A picked suggestion sends its result's link, which would load as a plain
    # video. The result itself is still held under the text that was typed.
    track = _cached_track(query)
    if track is not None:
        return [track]

    key = _cache_key(query)
    task = _search_inflight.get(key)
    if task is None:
        task = asyncio.create_task(_run_search(key, query))
        task.add_done_callback(_drop_exception)
        _search_inflight[key] = task
    # Shielded, so a caller that gives up doesn't cancel the search for the
    # others, or for the cache entry a later keystroke wants.
    return await asyncio.shield(task)


def search_author(track: wavelink.Playable) -> str:
    """A track's author as a person would search for it.

    YouTube's auto-generated artist channels are named "Artist - Topic", and that
    suffix appears verbatim in the author of everything they host. Searching it
    back matches only the same auto-generated uploads, which are the ones that
    tend to be unplayable in the first place.
    """
    author = (track.author or "").strip()
    if author.lower().endswith(" - topic"):
        author = author[: -len(" - topic")].strip()
    return author


_BRACKETED = re.compile(r"[(\[{][^)\]}]*[)\]}]")
_PUNCTUATION = re.compile(r"[^\w\s]")

# Weights for _match_score. Title overlap decides; the rest only break ties.
_AUTHOR_WEIGHT = 0.15
_LENGTH_WEIGHT = 0.10


def _title_words(text: str, *, drop_bracketed: bool = False) -> set[str]:
    """A title reduced to comparable words.

    drop_bracketed is for the title being looked for, where "(Remastered 2011)"
    and the like are qualifiers an upload rarely repeats, so counting them would
    only ever lower the match. A candidate keeps them: words it carries beyond
    the ones wanted cost it nothing, and dropping them would hide the version of
    a remix that was asked for by name.
    """
    lowered = text.casefold()
    if drop_bracketed:
        lowered = _BRACKETED.sub(" ", lowered)
    return set(_PUNCTUATION.sub(" ", lowered).split())


def _version_markers(text: str) -> set[str]:
    """Version words the text carries, read before brackets are stripped.

    Matched on word boundaries, or "live" would be found inside "delivery".
    """
    lowered = text.casefold()
    return {
        marker for marker in MUSIC_VERSION_MARKERS
        if re.search(rf"\b{re.escape(marker)}\b", lowered)
    }


def _match_score(
    candidate: wavelink.Playable,
    wanted: set[str],
    author_words: set[str],
    markers: set[str],
    length: int,
) -> float | None:
    """How well a candidate matches what was asked for, or None if it can't be it."""
    # A version that wasn't asked for is a different recording, so skipping the
    # track beats playing it. Markers the wanted title carries are fine, so a
    # remix stays findable by name.
    if _version_markers(candidate.title) - markers:
        return None

    candidate_words = _title_words(candidate.title)
    carried = len(wanted & candidate_words) / len(wanted)
    if carried < MUSIC_MATCH_FLOOR:
        return None

    score = carried
    if author_words:
        # The author travels in either field: a title is often "Artist - Song",
        # while an upload's own author may name the channel instead.
        found = author_words & (candidate_words | _title_words(candidate.author or ""))
        score += _AUTHOR_WEIGHT * len(found) / len(author_words)

    # Closer in length is likelier to be the same recording, inside the window
    # the caller already accepted.
    off_by = abs(candidate.length - length) / (MUSIC_FALLBACK_TOLERANCE * 1000)
    return score + _LENGTH_WEIGHT * (1 - off_by)


async def search_matching(
    query: str,
    length: int,
    sources: tuple[str, ...],
    *,
    title: str | None = None,
    author: str = "",
    exclude: Container[str] = (),
) -> wavelink.Playable | None:
    """The best match for a recording across sources, or None if nothing fits.

    Length gates a candidate and the title decides between what is left, since a
    cover or a live take sits at the original's length and length alone would
    take whichever the source ranked first. A source is only left behind once
    nothing in it clears MUSIC_MATCH_FLOOR.

    title and author are what is being looked for, where query is how to ask for
    it. Without them the query is scored against itself, which still ranks but
    reads the artist as part of the title.

    Scoring runs on titles alone, so a source that names tracks differently to
    the one a track came from will match less well, not wrongly.

    exclude drops identifiers already known to be unplayable, so a repeated
    search walks past them instead of returning the same dead result.
    """
    if not query:
        return None

    looking_for = title if title is not None else query
    author_words = _title_words(author)
    wanted = _title_words(looking_for, drop_bracketed=True)
    # A failed upload's title usually leads with the artist, which the author is
    # scored on separately. Left in, it would be counted twice, and a stand-in
    # titled with the song alone would fall under the floor. Kept when the title
    # is nothing but the artist, which leaves nothing else to match on.
    wanted = (wanted - author_words) or wanted
    if not wanted:
        return None
    markers = _version_markers(looking_for)

    for source in sources:
        try:
            results = await wavelink.Playable.search(query, source=source)
        except wavelink.LavalinkLoadException as e:
            # The node reported the failure and logs the cause itself, so the
            # traceback only shows the call that asked.
            logger.warning(f"Search on {source} failed for {query!r}: {e.error}")
            logger.debug(f"Traceback for the {source} search:", exc_info=True)
            continue
        except Exception:
            logger.warning(f"Search on {source} failed for {query!r}", exc_info=True)
            continue

        if isinstance(results, wavelink.Playlist):
            continue

        best = None
        best_score = 0.0
        for candidate in results:
            if candidate.is_stream or candidate.identifier in exclude:
                continue
            if abs(candidate.length - length) > MUSIC_FALLBACK_TOLERANCE * 1000:
                continue

            score = _match_score(candidate, wanted, author_words, markers, length)
            if score is not None and (best is None or score > best_score):
                best, best_score = candidate, score

        if best is not None:
            return best

    return None


async def find_replacement(
    track: wavelink.Playable, *, exclude: Container[str] = ()
) -> wavelink.Playable | None:
    """A stand-in for a track the node refused to stream, or None if there isn't one.

    YouTube Music playlists carry entries no client can play: removed, region
    locked, or login walled. The same recording is usually up elsewhere, so the
    author and title are re-searched against MUSIC_FALLBACK_SOURCES.

    exclude carries every identifier already tried for this track, so a stand-in
    that itself fails leads to the next candidate rather than back to a known
    dead one. It must contain the track's own id.
    """
    # A failed live stream has no fixed recording to substitute, and its length
    # is meaningless, so there is nothing to match a candidate against.
    if track.is_stream:
        return None

    author = search_author(track)
    query = " ".join(part for part in (author, track.title) if part).strip()
    return await search_matching(
        query,
        track.length,
        MUSIC_FALLBACK_SOURCES,
        title=track.title,
        author=author,
        exclude=exclude,
    )


async def _load_link(link: str) -> wavelink.Playable | None:
    """The track behind a link, or None if the node can't load it."""
    try:
        results = await _load(link)
    except wavelink.LavalinkLoadException as e:
        logger.warning(f"Could not load {link}: {e.error}")
        return None
    if isinstance(results, wavelink.Playlist) or not results:
        return None
    return results[0]


async def resolve_pending(track: PendingTrack) -> wavelink.Playable | None:
    """A playable source for a metadata-only track, or None if no source has it."""
    if track.link is not None:
        playable = await _load_link(track.link)
        # Without a length there is nothing to hold a search result to.
        if playable is not None or not track.duration:
            return playable

    return await search_matching(
        track.query,
        track.duration,
        MUSIC_SEARCH_SOURCES,
        title=track.title,
        author=track.artists,
    )


class TrackQueue:
    """Every track of a session in play order, played ones included.

    A track's number is its index + 1, so playback never changes it. Holds
    Playable and PendingTrack, resolved in place by fill_queue. cursor is the
    index of the current or last played track, -1 before the first.

    Wavelink's own Queue goes unused, as it splits this across a queue and a
    history that can't hold a PendingTrack.
    """

    def __init__(self):
        self.tracks: list = []
        self.cursor = -1
        self.mode = wavelink.QueueMode.normal
        self.batches = 0
        self.clears = 0

    @property
    def upcoming(self) -> list:
        return self.tracks[self.cursor + 1:]

    def set_upcoming(self, tracks: list):
        self.tracks[self.cursor + 1:] = tracks

    def add(self, tracks: list, *, front: bool = False) -> int:
        """Adds tracks after everything queued, or before it with front. Returns
        the number of the first."""
        index = self.cursor + 1 if front else len(self.tracks)
        self.tracks[index:index] = tracks
        return index + 1

    def add_batch(self, tracks: list[PendingTrack], *, front: bool = False) -> int:
        """Adds one link's pending tracks, which fill_queue gives up on together."""
        self.batches += 1
        return self.add([replace(track, batch=self.batches) for track in tracks], front=front)

    def replace(self, old, new):
        """Swaps an entry in place, wherever it now sits. By identity, since the
        same track can be queued twice. Does nothing if old has since been dropped."""
        for index, track in enumerate(self.tracks):
            if track is old:
                self.tracks[index] = new
                return

    def next_index(self) -> int | None:
        """The index playback moves to, past lost tracks, wrapping in queue loop mode."""
        indices = list(range(self.cursor + 1, len(self.tracks)))
        if self.mode is wavelink.QueueMode.loop_all:
            indices += range(self.cursor + 1)
        for index in indices:
            track = self.tracks[index]
            if not (isinstance(track, PendingTrack) and track.lost):
                return index
        return None

    def clear(self):
        """Empties the queue and restarts its numbering. The loop mode stays."""
        self.tracks.clear()
        self.cursor = -1
        # Lets a search that began before the clear see its index is stale.
        self.clears += 1


def track_queue(player: wavelink.Player) -> TrackQueue:
    """The player's queue, created on first use and gone with the player."""
    queue = getattr(player, "track_queue", None)
    if queue is None:
        queue = player.track_queue = TrackQueue()
    return queue


@dataclass(frozen=True)
class TimeLeft:
    milliseconds: int
    streams: int  # live streams, which have no end to count to
    unknown: int  # tracks whose metadata carried no length


def queue_time_left(player: wavelink.Player) -> TimeLeft:
    """The playback left before the queue runs out, as one pass through it.

    An estimate: a pending track's length comes from its link's metadata, and
    the source found for it can run a little longer or shorter. Streams and
    tracks of unknown length are counted apart rather than summed. Lost tracks
    are passed over by playback, so they're left out.
    """
    milliseconds = streams = unknown = 0

    def count(track, length: int):
        nonlocal milliseconds, streams, unknown
        if track.is_stream:
            streams += 1
        elif not track.length:
            unknown += 1
        else:
            milliseconds += length

    if player.current is not None:
        # Clamped, since position is extrapolated between node updates.
        count(player.current, max(0, player.current.length - player.position))
    for track in track_queue(player).upcoming:
        if not (isinstance(track, PendingTrack) and track.lost):
            count(track, track.length)

    return TimeLeft(milliseconds, streams, unknown)


def _next_to_resolve(queue: TrackQueue) -> PendingTrack | None:
    """The first pending track short of MUSIC_PREFETCH playable ones past the cursor."""
    ready = 0
    for track in queue.upcoming:
        if not isinstance(track, PendingTrack):
            ready += 1
            if ready >= MUSIC_PREFETCH:
                return None
        elif not track.lost:
            return track
    return None


async def fill_queue(player: wavelink.Player):
    """Resolves pending tracks until MUSIC_PREFETCH playable ones are next up.

    Called once when a link is queued and again as each track starts, so a long
    playlist costs a search per track played rather than hundreds up front.
    """
    queue = track_queue(player)
    if _next_to_resolve(queue) is None:
        return

    # Two track starts, or a start racing a /play, would otherwise resolve the
    # same entries twice.
    lock = getattr(player, "pending_lock", None)
    if lock is None:
        lock = player.pending_lock = asyncio.Lock()

    misses = 0
    batch = None
    async with lock:
        while player.connected:
            track = _next_to_resolve(queue)
            if track is None:
                break

            # Stays in the list while searching, so its number holds and a /skip
            # or /move can still reach it.
            resolved = await resolve_pending(track)

            if resolved is None:
                logger.warning(f"No source had {track.query!r}, skipping it")
                queue.replace(track, replace(track, lost=True))
                misses = misses + 1 if track.batch == batch else 1
                batch = track.batch
                # A run this long means every search is failing, not that the
                # tracks are obscure, so the rest of the link isn't searched.
                # Counted per link, so one can't cost the tracks of another.
                if misses >= MUSIC_MISS_LIMIT:
                    upcoming = queue.upcoming
                    abandoned = sum(
                        isinstance(t, PendingTrack) and t.batch == batch and not t.lost
                        for t in upcoming
                    )
                    logger.warning(f"Giving up on {abandoned} unresolved tracks after {misses} misses")
                    queue.set_upcoming([
                        replace(t, lost=True) if isinstance(t, PendingTrack) and t.batch == batch else t
                        for t in upcoming
                    ])
                continue

            misses = 0
            if track.requester_id is not None:
                resolved = with_requester(resolved, track.requester_id)
            queue.replace(track, resolved)


async def play_next(player: wavelink.Player, *, repeat: bool = False):
    """Starts the next track, unless something is already playing.

    repeat is for a track that played through, which track loop mode plays again.
    """
    if not player.connected or player.current is not None:
        return

    queue = track_queue(player)
    # No cursor after a /clear, so there is no track to repeat.
    if repeat and queue.mode is wavelink.QueueMode.loop and queue.cursor >= 0:
        await player.play(queue.tracks[queue.cursor], add_history=False)
        return

    # The next track may still be pending, or being searched for by the track
    # start's fill_queue, in which case this waits on that search through its lock.
    await fill_queue(player)
    if not player.connected or player.current is not None:
        return

    index = queue.next_index()
    if index is None:
        return
    queue.cursor = index
    await player.play(queue.tracks[index], add_history=False)


def progress_bar(position: int, length: int, width: int = 20) -> str:
    """A text scrubber for the currently playing track."""
    if length <= 0:
        return ""
    filled = min(width - 1, int(position / length * width))
    return "─" * filled + "🔘" + "─" * (width - filled - 1)
