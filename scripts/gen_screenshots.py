"""Regenerate the dashboard and console screenshots in docs/assets/.

This is a dev tool, not part of the running bot. It serves web.py's real app
against a stand-in internal API and a generated sample log, so the pages render
their current templates with fixed data: no bot, Discord or Lavalink needed, and
nothing from the real logs or guilds ends up in the images.

Needs Playwright and its Chromium, once per machine:

    py -3.13 -m pip install playwright
    py -3.13 -m playwright install chromium

Then, from anywhere:

    py -3.13 scripts/gen_screenshots.py

An image is only rewritten when it changed.
"""

import asyncio
import datetime as dt
import json
import os
import socket
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
# web.py loads its templates from a relative path.
os.chdir(REPO_ROOT)

import uvicorn
from fastapi import FastAPI
from fastapi.responses import StreamingResponse

import web
from internal_api import LATENCY_HISTORY_SECONDS
from utils.runtime import console_log
from utils.runtime.extensions import discover_cog_paths
from utils.runtime.log import color_log_line

ASSETS_DIR = REPO_ROOT / "docs" / "assets"

BOT_NAME = "Pedro-bot"
LATENCY_MS = 42
GUILD_COUNT = 3
UPTIME = dt.timedelta(days=3, hours=18, minutes=31, seconds=19)

# The browser clock is frozen here, so the uptime card renders the same every run.
NOW = dt.datetime(2026, 11, 27, 14, 0, 0, tzinfo=dt.timezone.utc)
LOG_DAY = NOW.date()

VIEWPORT = {"width": 1200, "height": 760}
SCALE = 2
# Time for the status stream's first events to apply after load.
SETTLE_MS = 1000


def fake_internal_api(cogs: list[str]) -> FastAPI:
    """Answers what web.py asks bot.py's internal API for, as a ready bot."""
    app = FastAPI()
    launch_time = (NOW - UPTIME).timestamp()
    # A full sparkline window at the 45s heartbeat of Discord's docs, ending on
    # LATENCY_MS. Fixed offsets, so every run draws the same line.
    heartbeat = 45
    offsets = [3, 1, -2, 0, 4, 6, 2, -1, -3, 0, 1, 5, 9, 4, 1, -2, 0, 2, 1, -1]
    readings = [LATENCY_MS + offsets[i % len(offsets)] for i in range(LATENCY_HISTORY_SECONDS // heartbeat - 1)]
    readings.append(LATENCY_MS)
    latency_history = {
        "window": LATENCY_HISTORY_SECONDS,
        "points": [
            [NOW.timestamp() - (len(readings) - 1 - i) * heartbeat, ms]
            for i, ms in enumerate(readings)
        ],
    }

    @app.get("/status")
    async def status():
        return {
            "ready": True,
            "bot_name": BOT_NAME,
            "latency_ms": LATENCY_MS,
            "guild_count": GUILD_COUNT,
            "launch_time": launch_time,
        }

    @app.get("/status/stream")
    async def status_stream():
        async def events():
            yield f'event: ready\ndata: {{"ready": true, "launch_time": {launch_time}}}\n\n'
            yield f"data: {LATENCY_MS}\n\n"
            yield f"event: latency-history\ndata: {json.dumps(latency_history)}\n\n"
            yield f"event: guilds\ndata: {GUILD_COUNT}\n\n"
            # web.py drops a stream silent for longer than its read timeout.
            while True:
                await asyncio.sleep(1)
                yield ": keepalive\n\n"

        return StreamingResponse(events(), media_type="text/event-stream")

    @app.get("/cogs")
    async def list_cogs():
        return {"cogs": [{"extension": cog, "loaded": True} for cog in cogs]}

    return app


def write_sample_log(directory: str, cogs: list[str]) -> None:
    """A startup sequence in the console's own line format."""
    entries = [
        ("INFO", "run", "run.py started"),
        ("INFO", "run", "Starting lavalink..."),
        ("INFO", "lavalink.PluginManager", "Found plugin 'lavasrc-plugin'"),
        ("INFO", "lavalink.PluginManager", "Found plugin 'youtube-plugin'"),
        ("WARNING", "lavalink.SentryConfiguration", "Turning off sentry"),
        ("INFO", "lavalink.UndertowWebServer", "Undertow started on port 2333 (http) with context path '/'"),
        ("INFO", "lavalink.Launcher", "Lavalink is ready to accept connections."),
        ("INFO", "run", "Lavalink is accepting connections"),
        ("INFO", "run", "Starting bot..."),
        ("INFO", "web", "Web server (epoch 1) started."),
        ("WARNING", "discord.client", "PyNaCl is not installed, voice will NOT be supported"),
        *(("INFO", "bot", f"Loaded: {cog}") for cog in cogs),
        ("INFO", "discord.client", "logging in using static token"),
        ("INFO", "uvicorn.error", "Uvicorn running on http://127.0.0.1:8001 (Press CTRL+C to quit)"),
        ("INFO", "discord.gateway", "Shard ID None has connected to Gateway."),
        ("INFO", "lavalink.SocketServer", "Connection successfully established from Wavelink"),
        ("INFO", "bot", "=" * 56),
        ("INFO", "bot", f"{BOT_NAME} online and ready"),
        ("INFO", "bot", "=" * 56),
    ]
    start = dt.datetime.combine(LOG_DAY, dt.time(13, 55, 28))
    lines = []
    for i, (level, logger_name, msg) in enumerate(entries):
        stamp = (start + dt.timedelta(seconds=i // 8)).strftime("%d/%m/%Y %H:%M:%S")
        lines.append(color_log_line(stamp, level, logger_name, msg))
    path = console_log.DailyLog(directory, "console", ".raw").path(LOG_DAY, 0)
    Path(path).write_text("\n".join(lines) + "\n", encoding="utf-8")


async def serve(app) -> tuple[uvicorn.Server, asyncio.Task, int]:
    """Runs app on a free loopback port until server.should_exit is set."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, log_config=None, timeout_graceful_shutdown=2))
    task = asyncio.create_task(server.serve(sockets=[sock]))
    while not server.started:
        if task.done():
            await task
            raise RuntimeError("server failed to start")
        await asyncio.sleep(0.05)
    return server, task, sock.getsockname()[1]


def save(name: str, png: bytes) -> None:
    path = ASSETS_DIR / name
    if path.exists() and path.read_bytes() == png:
        print(f"  unchanged  {path.relative_to(REPO_ROOT)}")
        return
    path.write_bytes(png)
    print(f"  wrote      {path.relative_to(REPO_ROOT)}")


async def capture(base_url: str) -> None:
    from playwright.async_api import async_playwright

    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        context = await browser.new_context(viewport=VIEWPORT, device_scale_factor=SCALE)
        page = await context.new_page()
        await page.clock.set_fixed_time(NOW)

        for path, name in (("/", "dashboard.png"), ("/console", "console.png")):
            await page.goto(base_url + path)
            await page.evaluate("document.fonts.ready")
            await page.wait_for_timeout(SETTLE_MS)
            # The status dot pulses forever, so without this each run could
            # capture a different frame and rewrite an unchanged page.
            save(name, await page.screenshot(animations="disabled"))

        await browser.close()


async def run() -> None:
    cogs = sorted(discover_cog_paths(web.COGS_DIR))

    with tempfile.TemporaryDirectory() as log_dir:
        write_sample_log(log_dir, cogs)
        console_log.CONSOLE_LOG = console_log.DailyLog(log_dir, "console", ".raw")

        api_server, api_task, api_port = await serve(fake_internal_api(cogs))
        web.INTERNAL_API = f"http://127.0.0.1:{api_port}"

        # Only what web.py reads. run.py's own WebState can't be imported: run.py
        # writes to the live console log at import.
        supervisor = SimpleNamespace(status="running")
        web_state = SimpleNamespace(
            web_server=None, web_epoch=0, reload_lock=asyncio.Lock(), cogs_epoch=0,
            cog_badges={}, last_sync=None, started_deadline=None, bot_was_ready=None,
        )
        web_server, web_task, web_port = await serve(web.create_app(supervisor, web_state))
        # The page streams check this to end on shutdown.
        web_state.web_server = web_server

        try:
            await capture(f"http://127.0.0.1:{web_port}")
        finally:
            for server in (web_server, api_server):
                server.should_exit = True
            await asyncio.gather(web_task, api_task)


def main() -> int:
    try:
        import playwright  # noqa: F401
    except ImportError:
        print(
            "[gen_screenshots] Playwright is not installed:\n"
            "    py -3.13 -m pip install playwright\n"
            "    py -3.13 -m playwright install chromium",
            file=sys.stderr,
        )
        return 1

    ASSETS_DIR.mkdir(parents=True, exist_ok=True)
    asyncio.run(run())
    return 0


if __name__ == "__main__":
    sys.exit(main())
