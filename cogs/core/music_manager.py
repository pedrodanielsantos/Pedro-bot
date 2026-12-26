import aiohttp
import asyncio
import discord
from discord.ext import commands
import logging
import os

import wavelink

from config.constants import (
    MUSIC_ANNOUNCE_POLL,
    MUSIC_ANNOUNCE_TIMEOUT,
    MUSIC_FALLBACK_ATTEMPTS,
    MUSIC_IDLE_TIMEOUT,
    MUSIC_RESTART_DROP,
    MUSIC_VOICE_RESUME_DELAY,
)
from db.database import get_guild_embed_color
from utils.channels import channel_label
from utils.embeds import error_embed
from utils.music.playback import (
    PendingTrack,
    announce_channel,
    channel_player,
    fill_queue,
    find_replacement,
    format_track,
    format_track_length,
    idle_notice,
    listeners,
    play_next,
    track_queue,
    voice_label,
)

logger = logging.getLogger("music")

# Voice closes where the channel is still there and playback should carry on.
# CALL_TERMINATED is the one a lobby region change produces. Wavelink only acts
# on 4014 itself and treats every other code as nothing to recover from.
RECOVERABLE_VOICE_CLOSES = frozenset({
    wavelink.DiscordVoiceCloseType.CALL_TERMINATED,
    wavelink.DiscordVoiceCloseType.SESSION_INVALID,
    wavelink.DiscordVoiceCloseType.SESSION_TIMEOUT,
    wavelink.DiscordVoiceCloseType.VOICE_SERVER_CRASHED,
})

# Wavelink dispatches a node's events on the client the node was opened as, so
# the helper needs these handlers too. It has no cogs to carry them.
HELPER_EVENTS = (
    "on_wavelink_node_ready",
    "on_wavelink_websocket_closed",
    "on_wavelink_player_update",
    "on_wavelink_track_start",
    "on_wavelink_track_end",
    "on_wavelink_track_exception",
    "on_wavelink_track_stuck",
    "on_wavelink_inactive_player",
)


def _extras_dict(track: wavelink.Playable) -> dict:
    """A track's extras as a plain dict, empty if it carries none."""
    try:
        return dict(track.extras)
    except (TypeError, ValueError):
        return {}


def _track_ref(track: wavelink.Playable) -> str:
    """A track's identifier for a log line, capped in length. A YouTube id is
    short, but a SoundCloud stand-in identifies itself by its full stream URL,
    which on its own runs longer than the rest of the line. Only there to
    correlate with the node's logs, and the title is alongside it either way."""
    identifier = track.identifier or "?"
    return identifier if len(identifier) <= 48 else f"{identifier[:48]}..."


def _fallback_depth(track: wavelink.Playable) -> int:
    """How many stand-ins deep a track already is, 0 for one queued directly.

    Rides on the track's extras, which Lavalink stores as userData and hands back
    on the events that track produces, so the count follows the chain rather than
    the player.
    """
    try:
        return int(_extras_dict(track).get("fallback_depth", 0))
    except (TypeError, ValueError):
        return 0


def _original(track: wavelink.Playable) -> tuple[str, str]:
    """Title and author of the track a stand-in replaces, or of the track itself.

    Set on the first stand-in and carried down the chain, so a stand-in for a
    stand-in still names what was queued. The author keeps any " - Topic"
    suffix, which can be all that tells the original apart from its stand-in.
    """
    extras = _extras_dict(track)
    if "original_title" in extras:
        return str(extras["original_title"]), str(extras.get("original_author", ""))
    return track.title, track.author or ""


def _cancel_announcement(player: wavelink.Player, track: wavelink.Playable | None = None):
    """Drops a pending "Now playing", only if it is for track when one is given."""
    pending = getattr(player, "announcement", None)
    if pending is None:
        return
    announced, task = pending
    if track is None or announced == track:
        task.cancel()
        player.announcement = None


def _awaiting_audio(player: wavelink.Player, track: wavelink.Playable) -> bool:
    """Whether track's announcement is still waiting for its first audio."""
    pending = getattr(player, "announcement", None)
    # Compared by value: the start and end events each carry their own copy.
    if pending is None or getattr(player, "audio_track", None) == track:
        return False
    announced, task = pending
    return announced == track and not task.done()


def _pop_failure(player: wavelink.Player, track: wavelink.Playable) -> tuple[str, bool] | None:
    """The failure recorded for track as (detail, stuck), cleared either way."""
    failure = getattr(player, "track_failure", None)
    player.track_failure = None
    if failure is None or failure[0] != track:
        return None
    return failure[1], failure[2]


async def _wait_for_audio(player: wavelink.Player, track: wavelink.Playable) -> bool:
    """Whether the node starts sending track's audio.

    The position Lavalink reports is the timecode of the last frame handed to
    Discord, so it only moves once audio is actually going out. False if the
    track stops being the one playing first, or nothing arrives within
    MUSIC_ANNOUNCE_TIMEOUT, which a pause extends.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + MUSIC_ANNOUNCE_TIMEOUT
    while True:
        await asyncio.sleep(MUSIC_ANNOUNCE_POLL)
        if not player.connected:
            return False

        try:
            info = await player.node.fetch_player_info(player.guild.id)
        except Exception:
            # Nothing has reported the track failing, so announcing it is the
            # better guess than staying silent.
            logger.warning(f"Could not check playback of {_track_ref(track)}", exc_info=True)
            return True

        if info is None or info.track is None or info.track != track:
            return False
        if info.state.position > 0:
            return True

        if info.paused:
            deadline = loop.time() + MUSIC_ANNOUNCE_TIMEOUT
        elif loop.time() >= deadline:
            logger.debug(f"No audio from {_track_ref(track)} after {MUSIC_ANNOUNCE_TIMEOUT}s, not announcing it")
            return False


class MusicManager(commands.Cog):
    """Owns the connection to the Lavalink node and the playback lifecycle.

    The command cog in cogs/commands/music.py only issues player commands; every
    node concern (connecting, reconnecting, announcing tracks, disconnecting when
    idle) lives here so a reload of the commands never drops the node session.
    """

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._helper_task = None
        self._sessions: list[aiohttp.ClientSession] = []
        # Per voice channel, so the music and lobby listeners leave it only once.
        self._leave_locks: dict[int, asyncio.Lock] = {}

    async def cog_load(self):
        # bot.py loads cogs before bot.start(), so on first startup the bot has
        # no user id yet and wavelink can't build its "User-Id" handshake header.
        # Connecting is deferred to on_ready in that case. A reload after startup
        # takes this branch instead, since on_ready won't fire again for it.
        if self.bot.is_ready():
            await self._connect_node(self.bot)

        token = os.getenv("MUSIC_HELPER_TOKEN")
        if token:
            self._start_helper(token)

    @commands.Cog.listener()
    async def on_ready(self):
        await self._connect_node(self.bot)

    def _start_helper(self, token: str):
        """Logs in the helper account, a second voice connection per guild.

        A bare client in this process: it only holds a player. Every command
        arrives through the bot, which also posts for it.
        """
        # Enough to hold a voice connection. Members are read through the bot
        # instead, which keeps the helper off the privileged intents.
        intents = discord.Intents.none()
        intents.guilds = True
        intents.voice_states = True
        helper = discord.Client(intents=intents)

        for name in HELPER_EVENTS:
            setattr(helper, name, getattr(self, name))

        async def on_ready():
            logger.info(f"Music helper {helper.user} ready in {len(helper.guilds)} guilds")
            await self._connect_node(helper)

        helper.on_ready = on_ready

        self.bot.music_helper = helper
        self._helper_task = asyncio.create_task(self._run_helper(helper, token))

    async def _run_helper(self, helper: discord.Client, token: str):
        """Runs the helper until it is closed. Never fatal: without it the bot
        plays in one channel per guild, as it does with no token set."""
        try:
            await helper.start(token)
        except discord.LoginFailure:
            logger.error("MUSIC_HELPER_TOKEN was rejected, the music helper is disabled")
        except Exception:
            logger.exception("The music helper stopped unexpectedly")
        finally:
            if getattr(self.bot, "music_helper", None) is helper:
                self.bot.music_helper = None
            if not helper.is_closed():
                await helper.close()

    async def _connect_node(self, client: discord.Client):
        """Connects a node as client, at most once. on_ready fires again on
        reconnects. Each account gets its own session on the same Lavalink."""
        if any(node.client is client for node in wavelink.Pool.nodes.values()):
            return

        uri = os.getenv("LAVALINK_URI")
        password = os.getenv("LAVALINK_PASSWORD")

        if not uri or not password:
            # Expected on a host where Lavalink was never installed. The music
            # commands report themselves as unavailable rather than erroring.
            if client is self.bot:
                logger.warning("LAVALINK_URI or LAVALINK_PASSWORD is not set, music is disabled")
            return

        session = aiohttp.ClientSession()
        self._sessions.append(session)
        node = wavelink.Node(
            uri=uri,
            password=password,
            client=client,
            session=session,
            # Lavalink keeps the session alive across a bot restart, so a crash
            # and respawn resumes playback instead of dropping the voice call.
            resume_timeout=60,
            inactive_player_timeout=MUSIC_IDLE_TIMEOUT,
        )

        try:
            # Bounded deliberately. Pool.connect() waits for the handshake to
            # succeed and retries internally, so an unreachable or misconfigured
            # node would otherwise hang this coroutine forever. Timing out is
            # harmless: the node stays registered and wavelink keeps retrying in
            # the background, it just stops blocking whoever called us.
            await asyncio.wait_for(
                wavelink.Pool.connect(nodes=[node]), timeout=30
            )
        except asyncio.TimeoutError:
            logger.error(
                f"Timed out connecting to the Lavalink node at {uri}. "
                "Retrying in the background, music is unavailable until it succeeds."
            )
        except Exception as e:
            # Never fatal: the bot must load with music unavailable rather than
            # failing the whole cog and leaving the extension list short.
            logger.error(f"Could not connect to the Lavalink node at {uri}: {e}")

    async def cog_unload(self):
        # Ejected, or a closed node stays in the pool and _connect_node takes it
        # for a live one after a reload. Pool.close() doesn't eject.
        # Closing a node disconnects its players, which the helper's has to
        # still be logged in for.
        for node in wavelink.Pool.nodes.values():
            await node.close(eject=True)
        # Wavelink never closes a node's HTTP session.
        for session in self._sessions:
            await session.close()
        self._sessions.clear()

        helper = getattr(self.bot, "music_helper", None)
        if helper is not None:
            self.bot.music_helper = None
            await helper.close()
        if self._helper_task is not None:
            await self._helper_task

    @commands.Cog.listener()
    async def on_wavelink_node_ready(self, payload: wavelink.NodeReadyEventPayload):
        logger.info(
            f"Lavalink node {payload.node.identifier} ready "
            f"(session {payload.session_id}, resumed={payload.resumed})"
        )

    @commands.Cog.listener()
    async def on_wavelink_websocket_closed(self, payload: wavelink.WebsocketClosedEventPayload):
        """Discord dropped the voice connection, e.g. after /region moved the lobby.

        Usually Discord reissues a voice server and playback carries on, so this
        waits for one player update before deciding anything. A node that came
        back reports a real ping and is left alone, since seeking a healthy
        stream only makes it stutter. One that didn't keeps its position clock
        running while sending nothing, and needs the stream restarted at the
        position it thinks it reached.
        """
        player = payload.player

        # A local close is this bot disconnecting, and the player is destroyed
        # right after, so there is nothing to report or to recover.
        if not payload.by_remote:
            logger.debug(f"Voice websocket closed locally: {payload.code.name}")
            return

        logger.warning(
            f"Voice websocket closed: {payload.code.name} ({payload.code.value}), "
            f"reason {payload.reason or 'none given'}"
        )

        if player is None or payload.code not in RECOVERABLE_VOICE_CLOSES:
            return

        # Long enough for a fresh playerUpdate, which is what refreshes the ping.
        await asyncio.sleep(MUSIC_VOICE_RESUME_DELAY)

        # Only ever false once wavelink has invalidated the player and dropped it
        # from the node, so there is nothing left here to resume.
        if not player.connected:
            logger.warning(f"Player was discarded after {payload.code.name}")
            return

        # Lavalink reports -1 until it is talking to a voice server again.
        if player.ping >= 0:
            logger.info(f"Voice came back on its own after {payload.code.name}, ping {player.ping}ms")
            return

        if player.current:
            # Read here, not before the wait, or the track jumps back by it.
            position = player.position
            await player.seek(position)
            logger.info(f"Restarted {player.current.identifier} at {position}ms after {payload.code.name}")

    @commands.Cog.listener()
    async def on_wavelink_player_update(self, payload: wavelink.PlayerUpdateEventPayload):
        """Seeks back when the node restarts a track from 0 without a track end.

        youtube-source does this when a stream URL expires mid-playback: it moves
        to its next client, which starts from the beginning.
        """
        player = payload.player
        # A player with no track reports 0, which can arrive before its track end.
        if player is None or player.current is None or payload.position <= 0:
            return
        track = player.current
        if track.is_stream or not track.is_seekable:
            return

        last = getattr(player, "last_position", 0)
        if last - payload.position < MUSIC_RESTART_DROP:
            player.last_position = payload.position
            return

        # last_position is kept, so if the seek fails the next update retries it.
        logger.warning(
            f"Track {_track_ref(track)} restarted at {format_track_length(payload.position)}, "
            f"seeking back to {format_track_length(last)}"
        )
        await player.seek(last)

    @commands.Cog.listener()
    async def on_wavelink_track_start(self, payload: wavelink.TrackStartEventPayload):
        player = payload.player
        if not player:
            return

        # Lavalink sends this before the track has loaded, so a track that is
        # about to fail starts too. The announcement waits for its audio, and
        # always runs, since the track end reads it to spot a silent failure.
        _cancel_announcement(player)
        player.audio_track = None
        player.last_position = 0
        task = asyncio.create_task(self._announce(player, payload.track))
        player.announcement = (payload.track, task)

        # Searches the node: one track's worth per track played, which keeps a
        # long Spotify playlist from resolving all at once.
        await fill_queue(player)

    async def _announce(self, player: wavelink.Player, track: wavelink.Playable):
        """Posts "Now playing" for track once its audio is going out."""
        if not await _wait_for_audio(player, track):
            return
        # Marked before the posting below, so a track ending meanwhile still
        # reads as heard.
        player.audio_track = track

        channel = await announce_channel(self.bot, player)
        if channel is None:
            return

        extras = _extras_dict(track)
        description = format_track(track)
        if "original_title" in extras:
            title, author = _original(track)
            original = f"{title} by {author}" if author else title
            description += f"\nOriginal unavailable: {discord.utils.escape_markdown(original)}"

        label = await voice_label(self.bot, player)
        if label is not None:
            description += f"\n{label}"

        embed = discord.Embed(
            title="Now playing",
            description=description,
            color=await get_guild_embed_color(channel.guild.id),
        )
        if track.artwork:
            embed.set_thumbnail(url=track.artwork)

        # Unlike a command reply, nothing else here shows who queued it.
        # No footer once they have left the guild.
        requester_id = extras.get("requester_id")
        requester = channel.guild.get_member(requester_id) if isinstance(requester_id, int) else None
        if requester is not None:
            embed.set_footer(
                text=f"Requested by {requester.display_name}",
                icon_url=requester.display_avatar.url,
            )

        try:
            await channel.send(embed=embed)
        except discord.HTTPException:
            # A deleted or newly forbidden channel must not interrupt playback.
            pass

    @commands.Cog.listener()
    async def on_wavelink_track_end(self, payload: wavelink.TrackEndEventPayload):
        """Moves the queue on. Wavelink's autoplay is left off, since it starts the
        next track before a failed one's stand-in is found, and stops for good
        after three failures in a row."""
        player = payload.player
        track = payload.track
        if player is None:
            logger.info(f"Track {_track_ref(track)} ended ({payload.reason}), player gone")
            return
        player.last_position = 0

        # A failed load can arrive as finished with no exception before it, so a
        # track that finished while still awaiting its first audio never played.
        # Read before the cancel below drops the pending announcement.
        silent = payload.reason == "finished" and _awaiting_audio(player, track)
        _cancel_announcement(player, track)
        failure = _pop_failure(player, track)
        # Every branch below that does nothing is otherwise silent.
        logger.info(
            f"Track {_track_ref(track)} ended ({payload.reason}), "
            f"failure {'recorded' if failure else 'none'}, "
            f"{'no audio, ' if silent else ''}connected {bool(player.connected)}"
        )

        # replaced: something else was played over it. cleanup: the player is gone.
        if payload.reason not in ("finished", "stopped", "loadFailed") or not player.connected:
            return

        if payload.reason == "loadFailed" or (failure is not None and failure[1]) or silent:
            if failure is not None:
                detail = failure[0]
            else:
                detail = "it ended before any audio" if silent else "unknown error"
            await self._recover(player, track, detail)
            return

        if failure is not None:
            # Failed after audio had started, so it was heard and is not replaced.
            logger.warning(f"{track.title!r} ({_track_ref(track)}) stopped partway: {failure[0]}")

        # A /skip ends a track as stopped, which moves on even in track loop mode.
        await play_next(player, repeat=payload.reason == "finished")
        await self._announce_queue_end(player)

    async def _announce_queue_end(self, player: wavelink.Player):
        """Posts that the queue ran out, if play_next found nothing to start."""
        if not player.connected or player.current is not None:
            return
        queue = track_queue(player)
        # Played tracks keep their place, so an empty list means a /clear,
        # whose reply already carries the notice.
        if not queue.tracks or queue.next_index() is not None:
            return

        channel = await announce_channel(self.bot, player)
        if channel is None:
            return

        # Wavelink restarts the idle timer on every track end.
        notice = f"The queue has ended. {idle_notice()}"
        label = await voice_label(self.bot, player)
        if label is not None:
            notice += f"\n{label}"
        try:
            await channel.send(embed=discord.Embed(
                description=notice,
                color=await get_guild_embed_color(channel.guild.id),
            ))
        except discord.HTTPException:
            pass

    @commands.Cog.listener()
    async def on_wavelink_track_exception(self, payload: wavelink.TrackExceptionEventPayload):
        """A track the node could not stream, e.g. every YouTube client refusing it."""
        # Lavalink sends the whole Java cause chain, a stack trace per client it
        # tried. Only the first line names the failure, but the rest is where each
        # client's own reason appears, so it is kept at debug level.
        message = (payload.exception.get("message") or "").strip()
        detail = message.splitlines()[0] if message else "unknown error"

        # For a playback failure the message is often only "Something broke when
        # playing the track."; the reason (an HTTP status, a decoder error) is in
        # cause. Wavelink's own line was the only other place cause appeared, and
        # that one is muted, so it has to be carried here or it is lost.
        #
        # For a load failure the two restate each other, cause being the same text
        # behind its Java exception class, so it is only appended when it adds
        # something. Both can carry the whole chain, hence first line only.
        cause = (payload.exception.get("cause") or "").strip().splitlines()
        cause = cause[0] if cause else ""
        if cause and detail not in cause:
            detail = f"{detail} ({cause})"

        logger.debug(f"Full exception for {payload.track.identifier}:\n{message}")

        player = payload.player
        if player is None or not player.connected:
            # No player left to recover in, but the failure still happened and
            # this is the only place it gets reported: the node's own line for it
            # is filtered out of the console.
            logger.warning(
                f"Could not play {payload.track.title!r} ({_track_ref(payload.track)}): {detail}, player already gone"
            )
            return

        # Left for the track end that follows, which decides what plays next and
        # logs the outcome. Both events are dispatched as tasks in the order the
        # node sent them, and this runs before any await, so it is in place first.
        player.track_failure = (payload.track, detail, False)

    @commands.Cog.listener()
    async def on_wavelink_track_stuck(self, payload: wavelink.TrackStuckEventPayload):
        """A track that stopped producing audio without reporting an error."""
        player = payload.player
        if player is None or not player.connected or player.current != payload.track:
            return
        # No track end follows this event, so the track is stopped here. Marked
        # stuck, so the end recovers it like a failed load rather than moving on.
        player.track_failure = (payload.track, "the stream stopped responding", True)
        await player.skip(force=True)

    async def _recover(self, player: wavelink.Player, track: wavelink.Playable, detail: str):
        """Plays a stand-in in place of a track that failed, or moves on without one."""
        queue = track_queue(player)
        index = queue.cursor
        # Found again after the search, since a /move can shift it meanwhile.
        entry = queue.tracks[index] if index >= 0 else None
        clears = queue.clears

        # Every id that has failed on this player, so a repeated search walks past
        # them to the next candidate. A stand-in is not added until it fails too,
        # since one bad result should not end the track.
        tried = getattr(player, "failed_tracks", None)
        if tried is None:
            tried = player.failed_tracks = set()
        tried.add(track.identifier)

        # How many stand-ins deep this track already is. Carried on the track
        # rather than the player because a stand-in reports a normal track start
        # before it fails, so nothing on the player survives to be counted.
        depth = _fallback_depth(track)

        replacement = None
        if depth < MUSIC_FALLBACK_ATTEMPTS:
            try:
                replacement = await find_replacement(track, exclude=tried)
            except Exception:
                logger.exception(f"Could not search for a replacement for {_track_ref(track)}")

        if replacement is not None:
            outcome = f"replacing it with {_track_ref(replacement)}"
        elif depth >= MUSIC_FALLBACK_ATTEMPTS:
            outcome = f"giving up after {depth} stand-ins"
        else:
            outcome = "no replacement found"

        # A track that recovered is routine. One that didn't is lost outright, so
        # it reads as an error instead of another warning among the warnings that
        # led up to it.
        log = logger.warning if replacement is not None else logger.error
        log(f"Could not play {track.title!r} ({_track_ref(track)}): {detail}, {outcome}")

        if not player.connected:
            return

        # A /clear dropped the track, before or during the search, so its index
        # is gone and nothing stands in for it.
        if index < 0 or queue.clears != clears:
            return
        index = next((i for i, queued in enumerate(queue.tracks) if queued is entry), None)
        if index is None:
            return

        title, author = _original(track)
        # Keeps the number, while passed over so queue loop doesn't retry it.
        lost = PendingTrack(title, author, track.length, is_stream=track.is_stream, lost=True)
        if replacement is not None:
            # Names the original on the stand-in's "Now playing".
            replacement.extras = {
                "original_title": title,
                "original_author": author,
                **_extras_dict(track),
                "fallback_depth": depth + 1,
            }
            if queue.cursor == index and player.current is None:
                queue.tracks[index] = replacement
                await player.play(replacement, add_history=False)
            else:
                # Something was started during the search, e.g. by /play, so the
                # stand-in plays next rather than cutting it off.
                queue.tracks[index] = lost
                queue.add([replacement], front=True)
                await play_next(player)
            return

        queue.tracks[index] = lost
        channel = await announce_channel(self.bot, player)
        if channel is not None:
            name = discord.utils.escape_markdown(title)
            notice = f"Couldn't find a playable version of **{name}**, skipping."
            label = await voice_label(self.bot, player)
            if label is not None:
                notice += f"\n{label}"
            embed = error_embed(notice)
            try:
                await channel.send(embed=embed)
            except discord.HTTPException:
                pass

        await play_next(player)
        await self._announce_queue_end(player)

    @commands.Cog.listener()
    async def on_wavelink_inactive_player(self, player: wavelink.Player):
        """Fired once nothing has played for MUSIC_IDLE_TIMEOUT seconds."""
        channel = await announce_channel(self.bot, player)
        if channel is not None:
            try:
                await channel.send(embed=discord.Embed(
                    description=f"Left {await channel_label(player.channel)} after being idle.",
                    color=await get_guild_embed_color(channel.guild.id),
                ))
            except discord.HTTPException:
                pass

        voice_channel = player.channel
        await player.disconnect()
        logger.info(f"Left voice channel {voice_channel.id} in guild {voice_channel.guild.id} (idle timeout).")

    async def leave_empty(self, channel: discord.abc.GuildChannel):
        """Announces and disconnects the player in channel once no human is left.

        Also called by lobby_manager before it deletes an empty lobby, so the
        announcement goes out while the lobby still exists. A second caller
        waits for the first and then finds no player.
        """
        async with self._leave_locks.setdefault(channel.id, asyncio.Lock()):
            player = channel_player(self.bot, channel)
            if player is None or listeners(self.bot, player):
                return

            target = await announce_channel(self.bot, player)
            if target is not None:
                try:
                    await target.send(embed=discord.Embed(
                        description=f"Left {await channel_label(player.channel)} since everyone left.",
                        color=await get_guild_embed_color(target.guild.id),
                    ))
                except discord.HTTPException:
                    pass

            voice_channel = player.channel
            await player.disconnect()
            logger.info(f"Left voice channel {voice_channel.id} in guild {voice_channel.guild.id} (channel empty).")

    @commands.Cog.listener()
    async def on_voice_state_update(self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState):
        """Leaves once the last human does, rather than playing to an empty channel."""
        # Only react to someone leaving a channel. Seen by the bot for either
        # account's player, as both are in the guild.
        if not before.channel:
            return
        if after.channel and after.channel.id == before.channel.id:
            return

        await self.leave_empty(before.channel)

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel):
        self._leave_locks.pop(channel.id, None)


async def setup(bot: commands.Bot):
    await bot.add_cog(MusicManager(bot))
