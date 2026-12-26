# Music

Audio is streamed by [Lavalink](https://lavalink.dev/), a standalone Java node
that the bot controls over a loopback WebSocket via
[Wavelink](https://github.com/PythonistaGuild/Wavelink). The bot resolves and
queues tracks. Lavalink opens the voice connection, decodes, and sends Opus.

That split is why the `PyNaCl is not installed` and `davey is not installed`
startup warnings are harmless. They gate discord.py's own `VoiceClient`, which
sends audio in-process. `wavelink.Player` only relays the voice session, and
Lavalink handles encryption, DAVE included.

## Architecture

| Piece | Role |
| --- | --- |
| `Lavalink.jar` | Standalone node on `127.0.0.1:2333`, started by `run.py` |
| [`youtube-source`](https://github.com/lavalink-devs/youtube-source) | YouTube and YouTube Music extraction, pinned to a snapshot |
| [`LavaSrc`](https://github.com/topi314/LavaSrc) | Installed but all sources off, see [Spotify links](#spotify-links) and [Tidal links](#tidal-links) |
| [`cogs/core/music_manager.py`](../cogs/core/music_manager.py) | Owns the node connection and playback lifecycle |
| [`cogs/commands/music.py`](../cogs/commands/music.py) | The slash commands |
| [`utils/music/playback.py`](../utils/music/playback.py) | Player lookup, DJ gating, announce channel, the queue, track formatting, track search and its cache |
| [`utils/music/spotify.py`](../utils/music/spotify.py) | Spotify link parsing and metadata |
| [`utils/music/tidal.py`](../utils/music/tidal.py) | Tidal link parsing and metadata, via the API or the page |
| [`utils/music/youtube.py`](../utils/music/youtube.py) | YouTube playlist listing via the API, see [YouTube playlists](#youtube-playlists) |

The node is **optional**. If `LAVALINK_DIR` is unset, or `Lavalink.jar`,
`application.yml` or `java` is missing, `run.py` logs which and skips the node.
The bot starts normally and the music commands report themselves as unavailable.

Constants named below live in [`config/constants.py`](../config/constants.py)
unless stated otherwise.

## Node setup

Needs **Java 17+** on the host, 21 LTS recommended. A JRE is enough. Install
[Temurin](https://adoptium.net/) on Windows, or:

```bash
sudo apt install openjdk-21-jre-headless    # Debian/Ubuntu
```

Open a new shell so `java` is on `PATH`, then:

```bash
py -3.13 scripts/setup_lavalink.py
```

This downloads `Lavalink.jar` and the LavaSrc plugin, renders `application.yml`
from [`config/lavalink/application.yml.example`](../config/lavalink/application.yml.example)
with a generated password, and prints the `.env` lines to add. Re-running keeps
existing files unless `--force` is passed. The install dir defaults to
`\lavalink` on the system drive or `/opt/lavalink`, and `--dir` overrides it.

> [!IMPORTANT]
> Pick a directory the bot's user can write to. Lavalink writes its logs and
> plugin jars next to its own jar, so a read-only location fails at startup.

Only the template is tracked. The rendered `application.yml` holds the real
password and stays on the host.

## YouTube extraction

This is the part that breaks, not the infrastructure. Three settings in
`application.yml` matter:

- **`youtube-plugin` is a snapshot dependency**, not a shipped jar, because
  tagged releases lag behind YouTube's changes. Snapshot versions are commit
  hashes, listed
  [here](https://maven.lavalink.dev/snapshots/dev/lavalink/youtube/youtube-plugin/).
  Only one copy may be installed: delete any `plugins/youtube-plugin-*.jar`
  before starting.
- **Every client but `ANDROID` and `TV` is listed**, ordered by how likely each
  is to return a plain HTTPS URL. Which ones work varies by IP and region, and a
  failing client costs one request, so a short list risks losing playback
  entirely. `ANDROID` is left out because the plugin reports it broken, with no
  known fix, on every start. `TV` only plays when signed in, which needs the
  plugin's OAuth flow and an account. `MUSIC` only serves `ytmsearch`: it loads
  no links, `music.youtube.com` ones included, and doesn't stream, so it can
  never be the only client.
- **Search is turned off on `ANDROID_MUSIC`, `TVHTML5_SIMPLY`, `IOS` and
  `MWEB`** under `clientOptions`, the clients that take a `ytsearch` ahead of
  `WEB`. A `ytsearch` stops at the first client that answers, even with no
  tracks, instead of trying the next
  ([youtube-source#250](https://github.com/lavalink-devs/youtube-source/issues/250)),
  and with search on for every client each `ytsearch` came back empty. A client
  with search off is skipped, and with these four off results come back.
  Lavalink logs nothing for an empty result, so the only sign is a
  `Got request to load for identifier "ytsearch:..."` line with no
  `Loaded playlist Search results for` line after it.

SoundCloud and Bandcamp are native Lavalink sources that never touch this path,
so a direct link to a track on either makes a good control test. Use a link
rather than a search, since neither search is dependable:

- `scsearch` throws `Did not detect any supported formats` whenever one of its
  results is a track SoundCloud has moved to AAC (see [Retrying](#retrying)). A
  link to such a track fails too, so try a second one before blaming the node.
- `bcsearch` comes back empty, since Bandcamp serves its search page behind a
  bot check.

### Diagnosing failures

A failed load lists every client with its own reason, which shows whether any
client still gets a direct URL. Each reason is a full Java stack trace, printed
by the node, Wavelink and the bot. Only the bot's one-line summary reaches the
console: the other two are filtered by `_QUIET_NODE_LOGGERS` in
[`run.py`](../run.py) and `quiet_duplicate_loggers()` in
[`utils/runtime/log.py`](../utils/runtime/log.py). Set `LOG_LEVEL=DEBUG` in
`.env` to get the per-client reasons back. The node's own `logs/` keep the full
trace either way.

Any other warning or error from the node keeps its line and loses only its
stack frames, which leaves the exception and each `Caused by:` under it. For a
failed search that is the node's error, then one line from the bot carrying the
node's message. `LOG_LEVEL=DEBUG` restores the frames and adds the bot's own
traceback.

At `INFO`, each failed track gets one line:

| Level | Meaning |
| --- | --- |
| `WARNING` | A stand-in took its place, or it failed after its audio had started |
| `ERROR` | It was lost outright |

The exception's `severity` isn't worth branching on: a login-walled video
reports `suspicious`, a dead stand-in reports `fault`, and `common` does not
appear at all.

### Signature ciphers

YouTube hands some clients a stream URL with a scrambled signature. The function
that unscrambles it sits in the player's `base.js`, which the plugin downloads
and searches by pattern, since the script is minified and its names aren't
stable. When the pattern no longer matches, this is logged at `ERROR`:

```
lavalink.LocalSignatureCipherManager: Problematic YouTube player script
/s/player/<hash>/player_embed.vflset/<locale>/base.js detected
(issue detected with script: must find sig function). Dumped to <temp file>
```

- **No one client causes it.** `CipherManager.getPlayerScript()` always fetches
  `https://www.youtube.com/embed/` and takes the `jsUrl` that page advertises,
  whatever client asked, and the result is cached and shared. Removing clients
  doesn't change which script is parsed, and `player_embed` in the path names
  YouTube's page, not the `WEBEMBEDDED` client.
- **Nor does the locale.** It is YouTube localizing that page for the node. Two
  locale builds of one player differ only in translated text and where the
  minifier wrapped the lines.
- **Playback usually survives it.** `ANDROID_MUSIC`, `ANDROID_VR` and `IOS` set
  `requirePlayerScript()` to false, the first two by extending `Android`, and a
  format can carry no signature at all, so a client that needs no deciphering
  plays normally. The line returns whenever the cached script is refreshed and
  still doesn't match.

The template avoids it with a remote cipher server. Setting
`plugins.youtube.remoteCipher` (`url`, `password`, `userAgent`) swaps
`LocalSignatureCipherManager` for `RemoteCipherManager`, which posts each stream
URL and the player script's address to a service that resolves it, instead of
pattern matching the script itself. No account is involved.

The template points at the public instance of
[yt-cipher](https://github.com/kikkia/yt-cipher), a wrapper around yt-dlp's
JavaScript solver. That instance takes no password, is limited to 10 requests a
second and does not guarantee uptime. To self-host it, run it with Docker or
Deno, set `url` to it, and add its `password` if one is set. yt-cipher documents
that only the `IAS` script variants consistently work and has a setting to force
one, where the script the plugin fetches is the embed variant.

## The queue

`TrackQueue` in [`utils/music/playback.py`](../utils/music/playback.py) holds
every track of a session in play order, played ones included, with a cursor on
the current or last played track. A track's number is its index + 1, so
playback never changes it, and only the commands below do. The queue lives on
the player, so numbers only reset on `/clear` or when the bot leaves.

Wavelink's own `Queue` goes unused. `player.queue` stays empty and every track is
played with `add_history=False`. Its queue and history can't hold a
`PendingTrack`, which would split one order across several containers.

| Event | Numbers |
| --- | --- |
| A track ends or is skipped | Unchanged, it stays listed as played |
| Queue loop wraps | Unchanged, the cursor returns to the start |
| `/skip` with a number | Later tracks close up |
| `/insert` | Later tracks move back |
| `/move` | Tracks between the two positions shift |
| `/shuffle` | Reassigned, for tracks after the current one |
| `/clear` | Reset, the next track queued is 1 |

`/clear` stops the current track and empties the queue, played rows included,
but stays in the channel with the volume and loop mode as they were, and lifts a
pause. `/stop` also leaves, which discards the player. A cleared player still
leaves by itself after `MUSIC_IDLE_TIMEOUT` seconds with nothing playing.

`/skip` takes any number. Skipping the current track leaves it listed as played,
and any other track it names leaves the queue, so a played one stops coming back
in queue loop mode.

`/move` takes any track but the current one, and a played track it moves is
queued again. `to` is numbered as `/queue` shows the queue before the move, and
the tracks take that track's place in order: before it when they come from
later, so `/move 5-8 2` makes them 2 to 5, and after it when they come from
earlier, so `/move 2-4 9` makes them 7 to 9. A `to` past the end means the end.
They can't land before the current track, or the last played one when nothing
is playing.

A track with no source or stand-in stays as a struck-through row, a `PendingTrack`
with `lost` set, so the numbers after it hold. Playback passes over it, including
in queue loop mode.

`/queue` opens on what's playing and what's next. Earlier pages list the played
tracks and count back from the current track, so only the very first page can
run short. Now playing repeats at the top of every page, carrying its number, so
the numbers read in sequence across the split.

Every page ends with the estimated time left and the loop mode, when one is on.
The time is one pass from the current position to the end, leaving out lost
tracks. It is an estimate because a pending track's length comes from its link's
metadata, and the source found for it can differ slightly. Live streams and
tracks whose metadata carried no length can't be summed, so they're counted
separately after the time.

## Second player

Discord gives a bot account one voice connection per server, so one bot plays in
one channel per server. Setting `MUSIC_HELPER_TOKEN` in `.env` logs in a second
account, the helper, that takes a second channel. Different servers never needed
it: each already has its own player and queue.

The helper is a bare `discord.Client` started by `music_manager` inside the bot's
process. It registers no commands and loads no cogs. Every command still goes to
the bot, which picks the player by the caller's voice channel:

1. A player already in that channel is used, whichever account holds it.
2. Otherwise the first free account joins, the bot before the helper.
3. With both busy, `/play` is refused and names the channels in use.

Every other command acts on the player in the caller's channel, `/queue` and
`/nowplaying` included, so nobody outside a channel reads or changes its queue.

### Setting it up

1. Create a second application in the
   [Developer Portal](https://discord.com/developers/applications) and copy its
   bot token into `MUSIC_HELPER_TOKEN`. It needs no privileged intents.
2. Invite it to each server that should have a second player, replacing
   `CLIENT_ID` with the helper's:

   ```
   https://discord.com/oauth2/authorize?client_id=CLIENT_ID&scope=bot&permissions=3146752
   ```

   That grants View Channels, Connect and Speak.
3. Restart the bot.

A server the helper was not invited to keeps a single player. A rejected token
is logged and leaves the bot running without the helper.

### How the two share a node

Lavalink ties a voice connection to the account whose session opened it, so each
account opens its own `wavelink.Node` against the same Lavalink, and a player is
created pinned to its account's node. Left to choose, Wavelink takes the node
with the fewest players, which may belong to the other account.

Wavelink dispatches a node's events on the client the node was opened as. The
helper has no cogs, so `music_manager` attaches its own handlers to it
(`HELPER_EVENTS`), and one set of handlers serves both accounts.

Each account holds its own copy of a server. The lookups in
[`utils/music/playback.py`](../utils/music/playback.py) take the bot and ask
each account for its voice client, and anything about members (who is
listening, who queued a track) is read from the bot's copy, since the helper is
given no member list.

### Who posts

The bot posts everything, for the helper's player too. Discord answers a command
as the application it was sent to, so replies can only come from the bot, and
announcements follow them rather than switch author partway.

While a server has two players, `voice_label()` adds a line naming the voice
channel to what would otherwise not say which one it is about: "Now playing",
a skipped track's notice, the queue's end, and a reply's copy in the music
channel. It goes in the embed's description, since a title or footer shows a
mention as plain text. With one player nothing is labelled. The channel is
written as described in [Channel names](#channel-names).

## Failed tracks

Not every failure is an extraction problem. A playlist can hold entries whose
upload is deleted or region locked, where every client reports "This video is
not available". `music_manager` plays a stand-in in their place.

### Finding a stand-in

The author, minus any `- Topic` suffix naming an auto-generated channel, and the
title are searched on `MUSIC_FALLBACK_SOURCES` (YouTube Music, then plain
YouTube, then SoundCloud). YouTube Music goes first because a song can have more
than one upload there under different ids, and YouTube can refuse one while
another plays. The failed id is excluded, so the search can land on another
upload with its album art before a plain YouTube one such as a visualizer. A
candidate must be within `MUSIC_FALLBACK_TOLERANCE` seconds of the original's
length, but length alone picks the wrong song: a cover, a live take or a sped up
edit runs about as long and can outrank the original. So candidates in that
window are then:

1. **Ruled out** if they carry any of `MUSIC_VERSION_MARKERS` that the wanted
   title doesn't. A remix or a cover is a different recording, and skipping the
   track beats playing one. A remix asked for by name carries its own marker, so
   other remixes stay eligible for it.
2. **Scored** on the share of the wanted title's words they carry, which must
   reach `MUSIC_MATCH_FLOOR`. The artist's words are left out of it, since the
   author is scored separately and an "Artist - Song" upload would count them
   twice.
3. **Ranked** by that share, with the author and closeness of length as
   tiebreakers.

A source is only left behind once nothing in it clears the floor, which keeps
the common case at one search.

### Retrying

A stand-in can fail too, so the search repeats with every identifier already
tried excluded, up to `MUSIC_FALLBACK_ATTEMPTS` deep. The exclusion set only
grows, so a chain terminates. The depth rides on the track's `extras`, which
Lavalink stores as `userData` and returns on its events. A counter on the player
would not work: a stand-in reports a normal track start before failing, which
would reset it.

This matters most for SoundCloud, which is
[dropping MP3 and Opus transcodings](https://developers.soundcloud.com/blog/api-streaming-urls/)
for AAC HLS. Lavaplayer only selects `hls` and `progressive`, so a migrated
track fails with `Invalid status code for soundcloud stream: 404`, and no
Lavalink release or setting changes that. Migration is per track, so a duplicate
upload usually still plays, which is what the retry finds.

That 404 arrives as the exception's `cause`, while its `message` is only the
generic "Something broke when playing the track.", so `music_manager` appends
the cause in parentheses.

### Advancing the queue

Wavelink's autoplay is off (`AutoPlayMode.disabled`), and `music_manager` starts
the next track from `on_wavelink_track_end` instead. Autoplay moves on as soon
as a track ends, so a stand-in could only play after whatever had already
started. It also stops for good after three failed loads in a row, since its
error count is checked before it is reset.

A failed load arrives as a `TrackExceptionEvent` followed by a `TrackEndEvent`
with reason `loadFailed`. The exception handler only records the error on the
player. The end handler reads it and plays a stand-in straight away, or the next
queued track when there is none. A `TrackStuckEvent` takes the same path: the
track is marked stuck and skipped, and its end is treated as a failed load.

The same refusal can also arrive as `finished` with no `TrackExceptionEvent`
before it, which reads like a track that played through. So a track that ends
as `finished` while its [Now playing](#now-playing) check is still waiting for
audio is treated as a failed load too. A track whose audio is first seen past
`MUSIC_ANNOUNCE_TIMEOUT` has no pending check left by its end, so it is never
mistaken for one.

A stand-in takes the failed track's place in the queue, so it keeps the number
and a later queue loop plays it. If a command started another track during the
search, the failed track stays as a lost row and the stand-in plays next instead.

Track loop mode replays the cursor's track when it ends as `finished`. A `/skip`
ends it as `stopped`, which moves on. Queue loop mode wraps the cursor once
nothing playable is left after it. Turned on after the queue has already ended,
it starts the queue again at once rather than waiting for a track end that won't
come.

### Expired stream URLs

YouTube stream URLs expire after about 6 hours. When one expires mid-playback,
`youtube-source` moves to its next client, which starts the track from 0, and no
event reports it. `music_manager` remembers each `playerUpdate` position, and
when it falls by `MUSIC_RESTART_DROP` or more it seeks back. A `/seek`, track
start or track end clears the remembered position, so none of them count.

## Announcements

Five messages are posted without a command asking for them, all from
`music_manager`:

| Message | When |
| --- | --- |
| Now playing | Once a track's audio starts, see [Now playing](#now-playing) |
| Couldn't find a playable version of X, skipping. | A failed track has no stand-in |
| The queue has ended. Leaving in 5 minutes unless something is queued. | A track ended and nothing is left to play |
| Left #channel after being idle. | Nothing has played for `MUSIC_IDLE_TIMEOUT` seconds |
| Left #channel since everyone left. | The last human left the player's voice channel |

`lobby_manager` calls `leave_empty()` before deleting an empty lobby, so the
player announces and leaves while the lobby still exists.

### Channel names

Messages that stay in chat history write a voice channel with `channel_label()`
in [`utils/channels.py`](../utils/channels.py): a mention for a permanent
channel, the bold name for a lobby. A lobby is deleted once empty, and its
mention then shows as `#unknown`. Used by both leave announcements, `/stop`'s
reply, `voice_label()` and the join errors of `/play` and `/insert`, which are
public when their defer is. Errors sent before any response, like
`require_player()`'s, are private, so they still mention the channel.

### Where they go

`announce_channel()` in [`utils/music/playback.py`](../utils/music/playback.py)
picks the channel each time one is sent:

1. The guild's music channel, set with `/config music channel`.
2. Otherwise `player.home`, the channel `/play` or `/insert` last ran in. Both
   set it before searching, so a `/play` that finds nothing still moves it, but
   an `/insert` refused by the DJ role doesn't. No other command touches it, and
   it is dropped with the player on disconnect.

Being read per message, a music channel set, changed or reset mid-session
applies from the next announcement. One deleted since it was set falls back to
`player.home`, and `/config view` shows it as deleted.

### Now playing

Lavaplayer dispatches `TrackStartEvent` before the track is loaded, so a track
about to fail starts like any other. The announcement waits for audio instead,
polling the node's player state every `MUSIC_ANNOUNCE_POLL` seconds until the
reported position moves past 0. That position is the timecode of the last frame
handed to Discord, so it only moves once the track is audible. A track that ends
first, or has no audio after `MUSIC_ANNOUNCE_TIMEOUT` seconds (extended while
paused), is not announced. The check runs for every track, with or without
anywhere to post, since the track end reads it to spot a silent failure.

The announcement's footer names who queued the track, from a `requester_id` in
its `extras`. `with_requester()` in
[`utils/music/playback.py`](../utils/music/playback.py) sets it on a copy, since
search results are cached and shared. Spotify and Tidal tracks left pending
carry it on their `PendingTrack` until `fill_queue` resolves them. A requester
who has since left the guild gets no footer.

A stand-in's announcement adds a line naming the track it replaces. The
original's title and author ride on the stand-in's `extras` next to its fallback
depth and requester, so a stand-in for a stand-in still names what was queued.
The author is shown as the node reported it, `- Topic` included, since a
YouTube Music stand-in can differ from the original only in that suffix.

### Command replies

Commands work in any channel. With a music channel set, the ones that change
playback (`/play`, `/insert`, `/skip`, `/move`, `/pause`, `/resume`, `/clear`,
`/stop`, `/shuffle`, `/loop`, `/seek`, and `/volume` with a value) reply
privately when run elsewhere, and post a public copy in the music channel. Run
inside it, or with none set, they reply publicly in place. `/queue`,
`/nowplaying` and `/volume` without a value only report, so they always reply in
place. All of them need the caller in the player's voice channel.

The copy names the caller in a "Requested by" footer, since a message the bot
sends itself has none of the "used /command" header Discord puts on a reply.

Music replies and announcements use the server's embed color, through
`guild_embed()` in [`utils/embeds.py`](../utils/embeds.py) for plain replies.
None use `success_embed`'s green, so in a channel full of them only errors
stand out, in red. `/config music djrole`, `volume` and `channel` are server
configuration, so they keep success green like the rest of `/config`.

Whether a reply is ephemeral is fixed by the first response, so `/play` and
`/insert` read the setting before deferring. Errors after that defer follow it.

`/play` and `/insert` name the number a track was queued at, or the span for a
playlist or album.

## Track suggestions

`/play` and `/insert` can suggest tracks while a query is typed, which is off
unless `MUSIC_AUTOCOMPLETE=true` is set in `.env`. The flag is read at import and
decides whether the callbacks are registered, so it reaches Discord with the
synced command. Changing it needs a restart and a sync.

Discord decides when to ask. Its docs only promise suggestions "as they type"
and name no interval, so a query typed slowly might be searched several times,
where sending it costs one search. The cache softens that: it holds
`MUSIC_SEARCH_CACHE` queries for `MUSIC_SEARCH_CACHE_TTL` seconds, shared with
`/play`, so a query sent as typed isn't searched again. Backspacing is served
from it, since a shorter query is a prefix of one already searched. Typing
forward isn't, so it searches. A search that outruns Discord's three seconds
keeps going to fill the cache, and the closest cached query is suggested
meanwhile. Queries shorter than `AUTOCOMPLETE_MIN_LENGTH` (in
[`cogs/commands/music.py`](../cogs/commands/music.py)) and pasted links never
search at all.

Picking a suggestion sends the track's URI rather than its label. While the
search that suggested it is cached, `/play` takes the track from there without
asking the node. Otherwise the URI is loaded directly, and a YouTube Music
result's URI is a plain `youtube.com` link, which loads with the video's channel
and thumbnail (see [YouTube Music links](#youtube-music-links)). A track with no
URI, or one over Discord's 100 character limit for a choice value, sends its
label instead, which is searched like any other query.

## YouTube Music links

youtube-source loads every YouTube link, whatever its host, through the video
endpoint. That credits the uploading channel, such as an auto-generated
`Artist - Topic` one, and gives the video's 16:9 thumbnail. Only a YouTube Music
search result credits the artist and carries the album art, and the `MUSIC`
client only searches.

So a single-track `music.youtube.com/watch` link is first searched on YouTube
Music by its video id. The result is used only if it has that same id, so it is
the same upload either way. A hit takes the link load's place. A miss falls back
to it, which costs a second request. Each hit or miss is logged at `DEBUG`, and
the result is cached under the link like any other query.

A link carrying a list loads as a playlist or radio and is left to do that,
except `LL`, `WL` and `LM`. Those need a signed-in account, so youtube-source
ignores them and loads the video alone.

## YouTube playlists

The node reads a playlist a page at a time, one request each, and stops after
`youtubePlaylistLoadLimit` pages. A page held 20 tracks here, so the limit of 15
in [`application.yml.example`](../config/lavalink/application.yml.example) loads
300 tracks and `/shuffle` only ever reorders those. The node reports no total,
so nothing says the playlist was cut short.

With `YOUTUBE_API_KEY` set,
[`utils/music/youtube.py`](../utils/music/youtube.py) lists the playlist through
the YouTube Data API instead, 50 tracks a request, up to `MUSIC_YOUTUBE_LIMIT`.
A second pass reads the lengths, which the listing does not carry. Deleted and
private videos are left out.

The tracks are queued pending, like a [Spotify](#spotify-links) playlist, and
each is loaded from the node by its own link as its turn comes, so nothing is
searched for and the upload played is the one listed. A link the node can't
load is searched for by title, like a Spotify track. A `music.youtube.com`
playlist links its tracks there, so each loads with the artist and album art
as described above.

Radios and mixes (`RD` lists) stay with the node, as does any playlist the API
can't read, such as a private one, and every playlist when no key is set.

The key comes from a Google Cloud project with "YouTube Data API v3" enabled,
which needs no billing account. A listing costs one quota unit per request.

## Spotify links

Spotify serves no audio, so `/play` reads a link's metadata from its embed page
and searches for the same recording on `MUSIC_SEARCH_SOURCES` (YouTube Music,
YouTube, then SoundCloud), scored the same way a stand-in is. The Spotify API
needs the app owner to hold Premium, so it is not used and LavaSrc's sources
stay off.

A server error, timeout or dropped connection is retried twice, a second apart,
before the command says Spotify isn't responding. A 4xx fails straight away.

Only `MUSIC_PREFETCH` tracks are resolved ahead of playback, topped up as each
one starts and after `/skip`, `/move` or `/shuffle` change what is next, so a
long playlist costs a search per track played rather than hundreds at once.
After `MUSIC_MISS_LIMIT` misses in a row the rest of that link's tracks are marked
lost without a search. The count is per link, so tracks from other links are
still searched and playable tracks still play. A single track link is resolved
straight away instead, like a Tidal one, so the reply names the track found.

Pending tracks sit in the queue like any other and resolve in place, so what is
queued after a playlist plays after it, and an entry being searched for keeps its
number and can still be moved or skipped.

A track can end while the track start's `fill_queue` is still searching, e.g.
on a quick `/skip`, and find the next track still pending. `play_next()` in
[`utils/music/playback.py`](../utils/music/playback.py) then waits on that
search through `fill_queue`'s lock before starting it.

The metadata arrives in one request, so `/queue` lists the whole playlist right
away, with tracks not yet looked up carrying no link.

The embed page returns at most `MUSIC_SPOTIFY_LIMIT` tracks for a playlist and
carries no ISRC, so a match rests on artist, title and length.

`/insert` takes an album or playlist too, ahead of everything queued. It resolves
the same way, so inserting one costs no more searches than `/play` does.

## Tidal links

Handled the same way and for the same reason: Tidal serves no audio here, so
`/play` reads the metadata and finds the recording elsewhere. LavaSrc's Tidal
source needs an undocumented token and throws at startup without one, so it
stays off and [`utils/music/tidal.py`](../utils/music/tidal.py) reads Tidal
directly.

`listen.tidal.com`, `www.tidal.com` and `tidal.com` all match, with `/browse/`
optional. An artist link is deliberately not matched: there is no one recording
behind it, so it falls through to the ordinary search.

Which reader runs depends on whether `TIDAL_CLIENT_ID` and `TIDAL_CLIENT_SECRET`
are set:

| Link | With credentials | Without |
| --- | --- | --- |
| Track | API | Track page |
| Album, playlist | API | Refused, with a message saying why |
| Mix | Refused, no endpoint exists for one | Refused |

### The API

An app registered at [developer.tidal.com](https://developer.tidal.com) is free
and needs no paid account. Its client credentials mint a four hour token, cached
and shared between commands, and dropped early if it stops being accepted, so a
rotated secret costs one request rather than every request until it expires. The
catalogue needs no scopes: album, playlist and track reads all sit at the
`THIRD_PARTY` tier that self-serve registration grants. No country is sent,
since only title, artists and length are read.

One request returns the collection, its cover art, its first 20 tracks with
their artists, and a cursor for the next 20. `include=items,items.artists` pulls
the artists along, where otherwise each track would cost a request. Only `items`
is documented, so if the nested form stops working the tracks arrive without
artists and are searched on title alone, which is logged.

Past a burst of about eight, requests are refused with a `429` carrying
`Retry-After`, and no headers advertise the budget. One wait and one retry is
the whole strategy: a second refusal means something else is using the budget,
and the command gives up rather than holding the interaction open.

### Why collections stop at 100

`MUSIC_PLAYLIST_LIMIT` caps what one link contributes. Pages hold 20 and the
cursor has to be followed one at a time, so 100 tracks is five requests and
about a second, while a 10,000 track playlist would be 500 requests and run
straight into the rate limit.

Everything is read up front rather than a page at a time, because `/queue`,
`/skip`, `/move` and `/shuffle` all work from the whole
[queue](../utils/music/playback.py). Paging lazily would leave them acting on
whatever happened to be loaded, so a shuffle would reorder the first 20 and
leave the rest in order. Within the cap,
a Tidal collection behaves exactly like a Spotify one, except that its count is
exact: where Spotify can only hint that it was cut short, a Tidal collection
says which 100 of how many were taken.

A playlist may also hold videos. They carry no recording to search for, so they
are skipped, and the total comes from `numberOfTrackItems` rather than
`numberOfItems` so the two agree.

### Without credentials

A track page embeds the recording as schema.org JSON-LD, which answers anonymous
callers and carries the title, artists and duration. The page holds more than
one such block in no promised order, so the one typed `MusicRecording` is
picked. Its cover art is read past: the embed shows the resolved track's own,
as for a Spotify track.

This is the fallback rather than the default because the API is the sanctioned
route, is versioned, and doesn't depend on a page keeping its markup. It stays
because it needs nothing configured, so track links work on a fresh clone. An
album or playlist page carries no track list, so it cannot stand in there.

### The ISRC is ignored

Both readers carry an ISRC, which names the exact recording and so looks like a
better key than the title. No source here indexes it: YouTube Music answers a
code with unrelated results and plain YouTube with none, so searching it costs a
request and finds nothing. Scoring such a result on title would defeat the
point of the code, and not scoring it leaves only the length check between a
wrong track and the queue. So it is read past, and a pending track costs one
search whichever link it came from.
