<div align="center">

<img src="docs/assets/banner.png" alt="Pedro-bot banner" width="100%">

# Pedro-bot

A Discord bot built on discord.py, with a FastAPI + htmx web dashboard.
Temporary voice lobbies, music streaming, GIF generation, autoroles,
welcome messages, command logging, and more.

![Python](https://img.shields.io/badge/Python-3.13-3776AB?logo=python&logoColor=white)
![discord.py](https://img.shields.io/badge/discord.py-5865F2?logo=discord&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white)
![htmx](https://img.shields.io/badge/htmx-3D72D7?logo=htmx&logoColor=white)
![SQLite](https://img.shields.io/badge/SQLite-003B57?logo=sqlite&logoColor=white)
![Lavalink](https://img.shields.io/badge/Lavalink-FF624B?logo=soundcloud&logoColor=white)

</div>

---

## Overview

Slash-command bot built on [discord.py](https://discordpy.readthedocs.io/). Features
are split into self-contained **cogs**, auto-discovered from `cogs/`. Ships with a
**web dashboard** (FastAPI + htmx) for monitoring the bot and hot-reloading cogs
without a restart.

## Features

- **Voice lobbies**: joining a trigger channel creates a voice channel you can
  rename and resize, deleted once empty.
- **Music**: queued playback from YouTube, SoundCloud and Bandcamp via Lavalink,
  with Spotify and Tidal links matched to a playable source.
- **GIFs**: 25 effects (petpet, explode, glitch, etc.) on an avatar, URL or
  attachment, via the Jeyy API.
- **Welcome**: autoroles for new members and a welcome message in a set channel.
- **Moderation**: ban, kick, timeout and warn, each logged as a numbered case.
- **Configuration**: every server setting under one Administrator-only `/config` group.
- **Command logging**: every slash command, with its user and options, posted to a
  log channel.
- **Fun & utility**: cat and dog pictures, 8-ball, reminders, user and server info.
- **Dashboard**: bot status, cog manager and live console, still up if the bot crashes.

![The web dashboard, with the bot online](docs/assets/dashboard.png)

## Quick start

```bash
git clone https://github.com/pedrodanielsantos/Pedro-bot.git
cd Pedro-bot
pip install -r requirements.txt
py -3.13 scripts/setup_lavalink.py    # optional, music only
py -3.13 run.py
```

Needs Python 3.13, a [Discord bot token](https://discord.com/developers/applications)
in `.env`, and a JDK 17+ for music. Full walkthrough in [Setup](docs/setup.md).

## Documentation

| Page | Contents |
| --- | --- |
| [Setup](docs/setup.md) | Prerequisites, installation, `.env` reference, permissions and intents, running |
| [Commands](docs/commands.md) | Every slash command, plus the owner-only developer commands |
| [Music](docs/music.md) | Lavalink architecture, node setup, YouTube extraction, Spotify and Tidal links |
| [Dashboard](docs/dashboard.md) | Dashboard pages, live console, log files, internal API |
| [Development](docs/development.md) | Project structure, command conventions, doc generation, git hooks, vendored libraries |

## License

Licensed under the [GNU AGPLv3](LICENSE). If you run a modified version of
this bot for others to use over a network, you must make your modified
source available to them.
