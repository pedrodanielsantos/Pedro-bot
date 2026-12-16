# Development

## Project structure

```
Pedro-bot/
├── bot.py              # Entry point: loads cogs, starts the bot and internal API
├── internal_api.py     # Localhost-only API (127.0.0.1:8001), feeds live bot data to web.py
├── web.py              # FastAPI dashboard: status, guilds, cog manager, command sync, console
├── run.py              # Supervisor: hosts the dashboard (:8000), starts/stops bot.py and Lavalink
├── docs/               # This documentation
├── logs/               # Daily console log, the Console page's source
├── cogs/
│   ├── commands/       # Slash commands, with any background work they start
│   └── core/           # Event listeners and background work no command starts
├── config/
│   ├── constants.py    # Module-level constants and default values
│   └── lavalink/       # Tracked application.yml template for the music node
├── db/                 # SQLite storage (aiosqlite)
├── utils/              # Shared helpers
│   ├── music/          # Playback and streaming link readers
│   └── runtime/        # Logging, module reload, vendor pins
├── templates/          # Jinja2 templates for the dashboard
├── static/             # Served at /static; vendored browser libraries
├── tests/              # Unit tests, no Discord connection needed
└── scripts/            # Dev tooling (README and screenshot generation, Lavalink install/diagnostics)
```

Features are self-contained cogs, auto-discovered from `cogs/`. Adding a file
there is enough to register it; the dashboard's Cog Manager can load, unload and
reload each one without restarting the bot.

## Command conventions

- **Server configuration** lives under one `/config` group, Administrator only:
  `/config <feature> <setting>`, e.g. `/config music volume`. A setting that
  applies across features sits directly under it (`/config color`). Each
  feature's subgroup is named like its section in `/config view`, the only
  command that reads settings back.
- **Settings are named after what they set** (`channel`, `volume`), with no
  verbs or feature prefixes. Leaving the option empty resets or disables it.
- **Everything else is an action.** Everyday member commands stay top-level
  (`/play`, `/region`); a feature with several actions gets its own group
  (`/reminder`, `/moderation`).
- **Permissions match Discord's own** for the action: `/moderation ban` needs
  Ban Members. Discord can only hide a whole top-level command, so a group is
  shown at its least privileged subcommand (`visibility_gate`) and each command
  also checks its own permission when it runs (`require_permission`).
- **Moderation follows staff rank.** A moderator can only act on members whose
  highest staff role is below their own (`require_outranks`), and the server
  owner outranks everyone. A staff role is one granting any of
  `STAFF_PERMISSIONS` in `utils/permissions.py`, so color roles don't count.
  Discord does count them when the bot acts, so the bot's role must sit above
  them (`require_bot_outranks`).
- **`cogs/core/`** holds listeners and loops that no command starts, named
  `<subject>_<role>` (`lobby_manager`) or after the event (`member_join`).
  Background work a command starts stays in that command's cog.
- **Cog classes** are the CamelCase form of their filename.

## Tests

```bash
py -3.13 -m unittest discover tests
```

They run against a temporary database and stand-in Discord objects, so they
never touch the bot's own data.

## Maintaining the docs

The command table in [Commands](commands.md) is generated from the cogs:

```bash
py -3.13 scripts/gen_readme.py
```

It parses every cog for its slash commands, and reads the categories and their
order from `cogs/commands/help.py`, so the docs and the in-Discord `/help` stay
in sync from one source.

A git hook (`scripts/hooks/`) runs this on every commit. When the table changes,
it stages the updated file and appends a note to the commit message, avoiding
separate "docs" commits.

> [!IMPORTANT]
> Git hooks aren't cloned or pushed, so enable them once per clone:
>
> ```bash
> git config core.hooksPath scripts/hooks
> ```
>
> Without this, commits still work, but the command table won't auto-update
> until `py -3.13 scripts/gen_readme.py` is run manually.

The screenshots in [Dashboard](dashboard.md) are generated too. Rerun this
after changing the dashboard's templates or styles:

```bash
py -3.13 scripts/gen_screenshots.py
```

It serves the real dashboard against stand-in bot data and a sample log, so it
needs no running bot and the images carry nothing from real guilds or logs.
An image is only rewritten when it changed. It needs Playwright, once per
machine:

```bash
py -3.13 -m pip install playwright
py -3.13 -m playwright install chromium
```

## Vendored browser libraries

The dashboard serves htmx and ansi_up from `static/vendor/` rather than a CDN,
so it still works with no internet and so an upstream release can't change what
runs without a commit. Versions are pinned in `utils/runtime/vendor.py`.

On startup, `run.py` checks npm in the background and logs a line in the console
when a newer release exists. Nothing updates on its own. To take one:

```bash
py -3.13 scripts/update_vendor.py
```

Bump the version in `utils/runtime/vendor.py` first. The filename carries the
version, so the new file lands alongside the old one, which the script names for
you to delete in the same commit.

Each library's upstream license is fetched next to it and must stay there.
ansi_up is MIT, whose notice has to travel with the code, and its built file
carries none of its own. htmx is 0BSD and requires nothing, but is kept the same
way. Both are permissive and compatible with this project's AGPL-3.0.
