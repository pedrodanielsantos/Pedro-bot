import asyncio
import collections
import json
import logging
import math
import os
import time

import uvicorn
from fastapi import FastAPI, Body
from fastapi.responses import StreamingResponse

from utils.chrono import format_uptime
from utils.mentions import remember_command_ids
from utils.runtime.extensions import discover_cog_paths, reload_shared_modules
from utils.runtime.log import quiet_uvicorn_logging

COGS_DIR = os.path.join(os.path.dirname(__file__), "cogs")

# Kept well under the 15s run.py allows a stopping process.
GRACEFUL_SHUTDOWN_TIMEOUT = 5

# Latency history kept for the dashboard's sparkline, by age. bot.latency changes
# once per heartbeat ACK, and Discord sets the heartbeat interval per connection
# (45s in its docs' example), so this is about 40 readings at that rate.
LATENCY_HISTORY_SECONDS = 30 * 60

logger = logging.getLogger("internal_api")


def _latency_ms(bot):
    """bot.latency is inf/nan until the first heartbeat ACK, even once is_ready()
    is True, so round() on it can raise OverflowError/ValueError."""
    latency = bot.latency
    return round(latency * 1000) if math.isfinite(latency) else None


class InternalState:
    """Holds the uvicorn server reference so routes defined in create_internal_app
    can see should_exit, even though the server itself is only created afterward in start()."""

    def __init__(self):
        self.server = None
        # (unix time, ms) per heartbeat ACK, oldest first. Lives as long as the
        # bot process, so a page refresh gets it back.
        self.latency_history = collections.deque()
        # Bumped on every new reading, so each stream knows when to resend.
        self.latency_version = 0


async def _sample_latency(bot, state):
    """discord.py reassigns bot.latency only when a heartbeat ACK arrives and
    dispatches no event for it, so a change in the raw value marks a new ACK.
    It is inf or nan until the first ACK of a connection."""
    last = None
    while True:
        latency = bot.latency
        if math.isfinite(latency) and latency != last:
            last = latency
            now = time.time()
            history = state.latency_history
            history.append((round(now, 1), round(latency * 1000)))
            while history[0][0] < now - LATENCY_HISTORY_SECONDS:
                history.popleft()
            state.latency_version += 1
        await asyncio.sleep(1)


def create_internal_app(bot, state):
    app = FastAPI(docs_url=None, redoc_url=None)
    guild_change = asyncio.Event()

    @bot.event
    async def on_guild_join(guild):
        logger.info(f"Joined guild: {guild.name} ({guild.id})")
        guild_change.set()

    @bot.event
    async def on_guild_remove(guild):
        logger.info(f"Left guild: {guild.name} ({guild.id})")
        guild_change.set()

    @app.get("/status")
    async def status():
        ready = bot.is_ready()
        return {
            "ready": ready,
            "bot_name": bot.user.name if bot.user else None,
            "latency_ms": _latency_ms(bot) if ready else None,
            "guild_count": len(bot.guilds) if ready else None,
            "uptime": format_uptime(bot.launch_time),
            "launch_time": bot.launch_time.timestamp() if ready else None,
        }

    @app.get("/status/stream")
    async def status_stream():
        async def event_stream():
            last_latency = "unset"
            last_guild_count = "unset"
            last_ready = "unset"
            last_latency_version = None
            while True:
                changed = False

                ready = bot.is_ready()
                if ready != last_ready:
                    last_ready = ready
                    changed = True
                    launch_time = bot.launch_time.timestamp() if ready else None
                    yield f"event: ready\ndata: {json.dumps({'ready': ready, 'launch_time': launch_time})}\n\n"

                latency_ms = _latency_ms(bot) if ready else None
                if latency_ms != last_latency:
                    last_latency = latency_ms
                    changed = True
                    yield f"data: {latency_ms if latency_ms is not None else ''}\n\n"

                # The whole history, on connect and after each reading: about 1KB
                # per heartbeat, and nothing for the page to merge or reorder.
                if state.latency_version != last_latency_version:
                    last_latency_version = state.latency_version
                    changed = True
                    history = {"window": LATENCY_HISTORY_SECONDS, "points": list(state.latency_history)}
                    yield f"event: latency-history\ndata: {json.dumps(history)}\n\n"

                guild_count = len(bot.guilds) if ready else None
                if guild_count != last_guild_count:
                    last_guild_count = guild_count
                    changed = True
                    yield f"event: guilds\ndata: {guild_count if guild_count is not None else ''}\n\n"

                if not changed:
                    yield ": keepalive\n\n"

                # Also checked here, not just via client disconnect: this loop would
                # otherwise run forever, and web.py keeps a proxied connection to it
                # open indefinitely. Without this, stopping the bot could never finish
                # this stream, which would keep this uvicorn server's serve() from
                # returning, which would keep bot.py's own shutdown from ever running.
                if state.server and state.server.should_exit:
                    break

                # Woken instantly by on_guild_join/on_guild_remove, but still polls
                # once a second so latency (no discord.py event for that) stays live.
                try:
                    await asyncio.wait_for(guild_change.wait(), timeout=1)
                    guild_change.clear()
                except asyncio.TimeoutError:
                    pass

        return StreamingResponse(event_stream(), media_type="text/event-stream", headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        })

    @app.get("/cogs")
    async def cogs():
        all_paths = sorted(set(discover_cog_paths(COGS_DIR)) | set(bot.extensions.keys()))
        return {"cogs": [{"extension": path, "loaded": path in bot.extensions} for path in all_paths]}

    @app.get("/guilds")
    async def guilds():
        return {
            "guilds": sorted(
                [{"name": g.name, "id": g.id, "members": g.member_count} for g in bot.guilds],
                key=lambda g: g["name"].lower(),
            )
        }

    @app.post("/cogs/reload/{extension:path}")
    async def reload_cog(extension: str):
        error = None
        try:
            reload_shared_modules()
            await bot.reload_extension(extension)
            logger.info(f"Reloaded: {extension}")
        except Exception as e:
            error = str(e)
            logger.error(f"Failed to reload extension {extension}: {e}")
        return {"extension": extension, "loaded": extension in bot.extensions, "error": error}

    @app.post("/cogs/unload/{extension:path}")
    async def unload_cog(extension: str):
        error = None
        try:
            await bot.unload_extension(extension)
            logger.info(f"Unloaded: {extension}")
        except Exception as e:
            error = str(e)
            logger.error(f"Failed to unload extension {extension}: {e}")
        return {"extension": extension, "loaded": extension in bot.extensions, "error": error}

    @app.post("/cogs/load/{extension:path}")
    async def load_cog(extension: str):
        error = None
        try:
            reload_shared_modules()
            await bot.load_extension(extension)
            logger.info(f"Loaded: {extension}")
        except Exception as e:
            error = str(e)
            logger.error(f"Failed to load extension {extension}: {e}")
        return {"extension": extension, "loaded": extension in bot.extensions, "error": error}

    @app.post("/cogs/bulk/reload")
    async def bulk_reload_cogs(cogs: list[str] = Body(embed=True)):
        rows = []
        reload_shared_modules()
        for extension in cogs:
            error = None
            try:
                await bot.reload_extension(extension)
                logger.info(f"Reloaded: {extension}")
            except Exception as e:
                error = str(e)
                logger.error(f"Failed to reload extension {extension}: {e}")
            rows.append({"extension": extension, "loaded": extension in bot.extensions, "error": error})
        return {"rows": rows}

    @app.post("/cogs/bulk/unload")
    async def bulk_unload_cogs(cogs: list[str] = Body(embed=True)):
        rows = []
        for extension in cogs:
            if extension not in bot.extensions:
                continue
            error = None
            try:
                await bot.unload_extension(extension)
                logger.info(f"Unloaded: {extension}")
            except Exception as e:
                error = str(e)
                logger.error(f"Failed to unload extension {extension}: {e}")
            rows.append({"extension": extension, "loaded": extension in bot.extensions, "error": error})
        return {"rows": rows}

    @app.post("/cogs/bulk/load")
    async def bulk_load_cogs(cogs: list[str] = Body(embed=True)):
        rows = []
        reload_shared_modules()
        for extension in cogs:
            if extension in bot.extensions:
                continue
            error = None
            try:
                await bot.load_extension(extension)
                logger.info(f"Loaded: {extension}")
            except Exception as e:
                error = str(e)
                logger.error(f"Failed to load extension {extension}: {e}")
            rows.append({"extension": extension, "loaded": extension in bot.extensions, "error": error})
        return {"rows": rows}

    @app.post("/commands/sync")
    async def sync_commands():
        error = None
        count = None
        try:
            synced = await bot.tree.sync()
            remember_command_ids(bot, synced)
            count = len(synced)
            logger.info(f"Synced {count} slash commands.")
        except Exception as e:
            error = str(e)
            logger.error(f"Failed to sync commands: {e}")
        return {"count": count, "error": error}

    return app


async def start(bot):
    state = InternalState()
    app = create_internal_app(bot, state)
    config = uvicorn.Config(
        app, host="127.0.0.1", port=8001, log_config=None,
        # A sync waiting on Discord would otherwise hold up shutdown until run.py
        # kills the process, skipping its cleanup.
        timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_TIMEOUT,
    )
    quiet_uvicorn_logging()
    server = uvicorn.Server(config)
    state.server = server
    # Runs whether or not a dashboard is open, so the history is there when one is.
    sampler = asyncio.create_task(_sample_latency(bot, state))
    try:
        await server.serve()
    finally:
        sampler.cancel()
