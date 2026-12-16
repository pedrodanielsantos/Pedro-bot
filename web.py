import asyncio
import datetime as dt
import importlib
import json
import logging
import os
import sys
import time

import aiohttp
import uvicorn
from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from utils.runtime import console_log
from utils.runtime.extensions import discover_cog_paths, reload_shared_modules
from utils.runtime.log import quiet_uvicorn_logging
from utils.runtime.vendor import static_urls

COGS_DIR = os.path.join(os.path.dirname(__file__), "cogs")
STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")
INTERNAL_API = "http://127.0.0.1:8001"

BADGE_SECONDS = 2.0
ERROR_BADGE_SECONDS = 10.0  # long enough to read the message

# A command sync waits on Discord, which can take well over a few seconds.
ACTION_TIMEOUT = 60
OFFLINE = "Bot is offline"
STILL_RUNNING = "Still running, check the console"

# The internal API writes to its status stream at least once a second, an event
# or a keepalive, so a longer gap means nothing more is coming.
STATUS_STREAM_READ_TIMEOUT = 5.0
# Backstop for a response that still won't end. Kept under the 10s a /web/reload
# waits for the old server to release port 8000.
GRACEFUL_SHUTDOWN_TIMEOUT = 5

templates = Jinja2Templates(directory="templates")
# Versioned filenames, so the templates never hardcode one and a bump can't be
# served stale from a browser cache.
templates.env.globals["vendor"] = static_urls()

logger = logging.getLogger("web")


def _log_task_exception(task):
    if task.cancelled():
        return
    exc = task.exception()
    if exc:
        logger.error("Web server task failed", exc_info=exc)


async def _internal_get(path: str):
    try:
        # sock_connect is the important limit here. If nothing is listening, the connect
        # should fail almost instantly. On Windows it can hang instead, and the plain
        # total timeout let every offline page load wait out the full multi-second timeout.
        timeout = aiohttp.ClientTimeout(total=2, sock_connect=0.5)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(f"{INTERNAL_API}{path}") as resp:
                if resp.status != 200:
                    return None
                return await resp.json()
    except (aiohttp.ClientError, asyncio.TimeoutError):
        return None


async def _internal_post(path: str, json=None):
    """The response, an error naming a timeout, or None if the bot is unreachable."""
    try:
        timeout = aiohttp.ClientTimeout(total=ACTION_TIMEOUT, sock_connect=0.5)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(f"{INTERNAL_API}{path}", json=json) as resp:
                if resp.status != 200:
                    return None
                return await resp.json()
    except aiohttp.ClientError:
        # Includes a connect timeout, which is also an asyncio.TimeoutError.
        return None
    except asyncio.TimeoutError:
        return {"error": STILL_RUNNING}


def _action_error(result: dict | None) -> str | None:
    return result.get("error") if result else OFFLINE


def _bulk_rows(result: dict | None, cogs: list[str]) -> list[dict]:
    if result and "rows" in result:
        return result["rows"]
    return [{"extension": extension, "loaded": False, "error": _action_error(result)} for extension in cogs]


def _day_label(day: dt.date, today: dt.date) -> str:
    if day == today:
        return "Today"
    if day == today - dt.timedelta(days=1):
        return "Yesterday"
    return f"{day:%a} {day.day} {day:%b %Y}"


def _format_size(size: int) -> str:
    for unit in ("B", "KB", "MB"):
        if size < 1024:
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"


def _remaining(deadline):
    """Seconds left on a badge, or None once it has expired."""
    if deadline is None:
        return None
    left = deadline - time.monotonic()
    return round(left, 1) if left > 0 else None


def create_app(supervisor, web_state):
    app = FastAPI(docs_url=None, redoc_url=None)
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    def _set_cog_badge(extension, error):
        seconds = ERROR_BADGE_SECONDS if error else BADGE_SECONDS
        web_state.cog_badges[extension] = (time.monotonic() + seconds, error)

    def _mark_cog(extension, error):
        """Load/unload only badge failures, so a success clears any older badge."""
        if error:
            _set_cog_badge(extension, error)
        else:
            web_state.cog_badges.pop(extension, None)

    def _cog_badge(extension):
        """(remaining, error) for a live badge, else (None, None)."""
        entry = web_state.cog_badges.get(extension)
        if not entry:
            return None, None
        left = _remaining(entry[0])
        if left is None:
            web_state.cog_badges.pop(extension, None)
            return None, None
        return left, entry[1]

    def _cog_row_context(extension, loaded, oob=False):
        left, error = _cog_badge(extension)
        return {
            "extension": extension,
            "loaded": loaded,
            "badge_remaining": left,
            "badge_error": error,
            "oob": oob,
        }

    def _bot_control_context(is_ready):
        """Shared by every render of bot_control.html so the badges look the same
        whichever endpoint produced the HTML."""
        sync = web_state.last_sync
        sync_remaining = _remaining(sync[0]) if sync else None
        return {
            "is_ready": is_ready,
            "status": supervisor.status,
            "started_remaining": _remaining(web_state.started_deadline),
            "sync_remaining": sync_remaining,
            "sync_count": sync[1] if sync_remaining else None,
            "sync_error": sync[2] if sync_remaining else None,
        }

    async def _status():
        data = await _internal_get("/status") or {}
        ready = bool(data.get("ready"))
        # Only a false -> true flip is a start finishing. Starting from None means
        # the bot was already up when we first looked, which gets no badge.
        if ready and web_state.bot_was_ready is False and supervisor.status == "running":
            web_state.started_deadline = time.monotonic() + BADGE_SECONDS
        web_state.bot_was_ready = ready
        return data

    async def _cogs():
        # Based on whether the internal API answers, not bot.is_ready(). bot.py loads
        # cogs before connecting to Discord, so extensions can be loaded already while
        # is_ready() is still false. /cogs reads bot.extensions directly and works
        # either way, so we get accurate state instead of showing "unloaded" too early.
        cogs_data = await _internal_get("/cogs")
        if cogs_data:
            return cogs_data["cogs"]
        # No response means bot.py isn't running. Walk the cogs directory and check
        # each file for a setup() entrypoint instead. Real disk I/O, keep off the event loop.
        paths = await asyncio.to_thread(discover_cog_paths, COGS_DIR)
        return [{"extension": path, "loaded": False} for path in sorted(paths)]

    @app.get("/", response_class=HTMLResponse)
    async def dashboard(request: Request):
        status = await _status()
        ready = bool(status.get("ready"))
        cogs = await _cogs()

        return templates.TemplateResponse(request=request, name="dashboard.html", context={
            "bot_name": status.get("bot_name") or "Bot",
            "is_ready": ready,
            "latency": status.get("latency_ms"),
            "guild_count": status.get("guild_count"),
            "uptime": status.get("uptime") or "—",
            "launch_time": status.get("launch_time"),
            "rows": [_cog_row_context(cog["extension"], cog["loaded"]) for cog in cogs],
            **_bot_control_context(ready),
        })

    @app.get("/guilds", response_class=HTMLResponse)
    async def guild_list(request: Request):
        data = await _internal_get("/guilds")
        return templates.TemplateResponse(request=request, name="partials/guild_list.html", context={
            "guilds": data["guilds"] if data else [],
        })

    @app.get("/guilds/clear", response_class=HTMLResponse)
    async def guild_list_clear():
        return HTMLResponse(
            '<button id="guild-toggle" class="btn btn-fixed-width" hx-swap-oob="true" '
            'hx-get="/guilds" hx-target="#guild-list" hx-swap="innerHTML">'
            "View</button>"
        )

    @app.get("/cogs/refresh", response_class=HTMLResponse)
    async def cogs_refresh(request: Request):
        # Called on a ready flip, a control flip, or another tab's cog change.
        # Replaces the whole table instead of patching rows one by one.
        cogs = await _cogs()
        return templates.TemplateResponse(request=request, name="partials/cog_rows.html", context={
            "rows": [_cog_row_context(cog["extension"], cog["loaded"]) for cog in cogs],
        })

    @app.post("/cogs/reload/{extension:path}", response_class=HTMLResponse)
    async def reload_cog(request: Request, extension: str):
        result = await _internal_post(f"/cogs/reload/{extension}")
        web_state.cogs_epoch += 1
        error = _action_error(result)
        _set_cog_badge(extension, error)
        return templates.TemplateResponse(
            request=request, name="partials/cog_row.html",
            context=_cog_row_context(extension, bool(result and result.get("loaded"))),
        )

    @app.get("/cogs/badge/clear", response_class=HTMLResponse)
    async def cog_badge_clear():
        return HTMLResponse("")

    @app.post("/cogs/unload/{extension:path}", response_class=HTMLResponse)
    async def unload_cog(request: Request, extension: str):
        result = await _internal_post(f"/cogs/unload/{extension}")
        web_state.cogs_epoch += 1
        loaded = bool(result and result.get("loaded"))
        error = _action_error(result)
        _mark_cog(extension, error)
        return templates.TemplateResponse(
            request=request, name="partials/cog_row.html",
            context=_cog_row_context(extension, loaded),
        )

    @app.post("/cogs/load/{extension:path}", response_class=HTMLResponse)
    async def load_cog_row(request: Request, extension: str):
        result = await _internal_post(f"/cogs/load/{extension}")
        web_state.cogs_epoch += 1
        loaded = bool(result and result.get("loaded"))
        error = _action_error(result)
        _mark_cog(extension, error)
        return templates.TemplateResponse(
            request=request, name="partials/cog_row.html",
            context=_cog_row_context(extension, loaded),
        )

    @app.post("/cogs/bulk/reload", response_class=HTMLResponse)
    async def bulk_reload_cogs(request: Request, cogs: list[str] = Form(...)):
        result = await _internal_post("/cogs/bulk/reload", json={"cogs": cogs})
        web_state.cogs_epoch += 1
        rows = _bulk_rows(result, cogs)
        for row in rows:
            _set_cog_badge(row["extension"], row.get("error"))
        return templates.TemplateResponse(request=request, name="partials/cog_rows.html", context={
            "rows": [_cog_row_context(row["extension"], row["loaded"], oob=True) for row in rows],
        })

    @app.post("/cogs/bulk/unload", response_class=HTMLResponse)
    async def bulk_unload_cogs(request: Request, cogs: list[str] = Form(...)):
        result = await _internal_post("/cogs/bulk/unload", json={"cogs": cogs})
        web_state.cogs_epoch += 1
        rows = _bulk_rows(result, cogs)
        for row in rows:
            _mark_cog(row["extension"], row.get("error"))
        return templates.TemplateResponse(request=request, name="partials/cog_rows.html", context={
            "rows": [_cog_row_context(row["extension"], row["loaded"], oob=True) for row in rows],
        })

    @app.post("/cogs/bulk/load", response_class=HTMLResponse)
    async def bulk_load_cogs(request: Request, cogs: list[str] = Form(...)):
        result = await _internal_post("/cogs/bulk/load", json={"cogs": cogs})
        web_state.cogs_epoch += 1
        rows = _bulk_rows(result, cogs)
        for row in rows:
            _mark_cog(row["extension"], row.get("error"))
        return templates.TemplateResponse(request=request, name="partials/cog_rows.html", context={
            "rows": [_cog_row_context(row["extension"], row["loaded"], oob=True) for row in rows],
        })

    @app.post("/commands/sync", response_class=HTMLResponse)
    async def sync_commands(request: Request):
        result = await _internal_post("/commands/sync")
        count = result.get("count") if result else None
        error = _action_error(result)
        seconds = ERROR_BADGE_SECONDS if error else BADGE_SECONDS
        web_state.last_sync = (time.monotonic() + seconds, count, error)
        return templates.TemplateResponse(
            request=request, name="partials/sync_result.html",
            context=_bot_control_context(bool(web_state.bot_was_ready)),
        )

    @app.get("/commands/sync/clear", response_class=HTMLResponse)
    async def sync_clear():
        web_state.last_sync = None
        return HTMLResponse('<span id="sync-status"></span>')

    @app.post("/bot/start", response_class=HTMLResponse)
    async def bot_start(request: Request):
        await supervisor.start()
        web_state.bot_was_ready = False
        return templates.TemplateResponse(
            request=request, name="partials/bot_control.html",
            context={**_bot_control_context(False), "oob": True},
        )

    @app.post("/bot/stop", response_class=HTMLResponse)
    async def bot_stop(request: Request):
        await supervisor.stop()
        web_state.bot_was_ready = False
        web_state.started_deadline = None
        return templates.TemplateResponse(
            request=request, name="partials/bot_control.html",
            context={**_bot_control_context(False), "oob": True},
        )

    @app.post("/bot/restart", response_class=HTMLResponse)
    async def bot_restart(request: Request):
        await supervisor.restart()
        web_state.bot_was_ready = False
        web_state.started_deadline = None
        return templates.TemplateResponse(
            request=request, name="partials/bot_control.html",
            context={**_bot_control_context(False), "oob": True},
        )

    @app.get("/bot/status", response_class=HTMLResponse)
    async def bot_status_partial(request: Request):
        status = await _status()
        return templates.TemplateResponse(
            request=request, name="partials/bot_control.html",
            context={**_bot_control_context(bool(status.get("ready"))), "oob": True},
        )

    @app.get("/bot/status/clear", response_class=HTMLResponse)
    async def bot_status_clear():
        web_state.started_deadline = None
        return HTMLResponse("")

    @app.get("/status/stream")
    async def status_stream(request: Request):
        server = web_state.web_server

        async def event_stream():
            # supervisor.status lives here, not on the bot, so the internal API's stream
            # can't carry it. Check it at each relayed event boundary instead of polling
            # separately, so an idle tab still learns when another tab starts or stops the bot.
            last_status = None
            last_cogs_epoch = web_state.cogs_epoch

            def status_event():
                nonlocal last_status
                if supervisor.status == last_status:
                    return ""
                last_status = supervisor.status
                return f"event: control\ndata: {last_status}\n\n"

            def cogs_event():
                nonlocal last_cogs_epoch
                if web_state.cogs_epoch == last_cogs_epoch:
                    return ""
                last_cogs_epoch = web_state.cogs_epoch
                return f"event: cogs\ndata: {last_cogs_epoch}\n\n"

            try:
                # The loop below only re-checks should_exit between lines, so an
                # upstream that goes silent without closing holds this response
                # open, and shutdown with it. sock_read raises into the handler
                # below instead, which ends the stream.
                timeout = aiohttp.ClientTimeout(
                    total=None, sock_connect=0.5, sock_read=STATUS_STREAM_READ_TIMEOUT
                )
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    async with session.get(f"{INTERNAL_API}/status/stream") as resp:
                        # A blank line ends an SSE event, so the next line starts a new one.
                        # Only inject our own events there, never mid-event, or both get corrupted.
                        at_boundary = True
                        async for line in resp.content:
                            # Also stop when this server wants to shut down, e.g. for /web/reload,
                            # not just on client disconnect. Otherwise this stream never ends,
                            # graceful shutdown blocks forever, and we're forced into a risky port rebind.
                            if await request.is_disconnected() or (server and server.should_exit):
                                return
                            if at_boundary:
                                yield status_event()
                                yield cogs_event()
                            yield line.decode("utf-8")
                            at_boundary = line in (b"\n", b"\r\n")
                # If we get here, the internal stream ended on its own, e.g. the bot process
                # died, instead of us returning above. Tell the browser now instead of
                # waiting for a reconnect that would arrive after the fact.
            except (aiohttp.ClientError, asyncio.TimeoutError):
                pass

            # Only reached if the internal API stream ended or never connected,
            # meaning the bot isn't reachable right now.
            yield status_event()
            yield 'event: ready\ndata: {"ready": false, "launch_time": null}\n\n'
            yield "data: \n\n"

        return StreamingResponse(event_stream(), media_type="text/event-stream", headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        })

    @app.get("/console", response_class=HTMLResponse)
    async def console(request: Request):
        status = await _status()
        # "end" is the cursor just past the last line rendered, so the live stream
        # starts exactly where the render stops.
        logs = await asyncio.to_thread(console_log.read_tail, console_log.CONSOLE_LOG)
        return templates.TemplateResponse(request=request, name="console.html", context={
            "bot_name": status.get("bot_name") or "Bot",
            "is_ready": bool(status.get("ready")),
            "logs": logs,
            "supervisor_status": supervisor.status,
        })

    @app.get("/console/logs/before")
    async def console_logs_before(cursor: str):
        """Older history for the Console page, as it scrolls up."""
        return JSONResponse(await asyncio.to_thread(console_log.read_before, console_log.CONSOLE_LOG, cursor))

    @app.get("/console/logs/stream")
    async def console_logs_stream(request: Request):
        server = web_state.web_server
        # EventSource resends the last "id:" it saw as this header on every
        # reconnect, so the tail resumes instead of skipping the gap. The first
        # connection has none yet, so console.html passes the render's end cursor.
        cursor = request.headers.get("last-event-id") or request.query_params.get("cursor")

        async def event_stream():
            async for start, end, line in console_log.follow(console_log.CONSOLE_LOG, cursor):
                if await request.is_disconnected() or (server and server.should_exit):
                    break
                if line is None:
                    yield ": keepalive\n\n"
                else:
                    # JSON, since an event with an empty data field isn't
                    # dispatched, which would drop blank lines.
                    yield f"id: {end}\ndata: {json.dumps([start, line])}\n\n"

        return StreamingResponse(event_stream(), media_type="text/event-stream", headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        })

    @app.get("/console/logs/files", response_class=HTMLResponse)
    async def console_log_files(request: Request):
        days = await asyncio.to_thread(console_log.list_days, console_log.CONSOLE_LOG)
        today = dt.date.today()
        return templates.TemplateResponse(request=request, name="partials/console_downloads.html", context={
            "days": [
                {"day": day.isoformat(), "label": _day_label(day, today), "size": _format_size(size)}
                for day, size in days
            ],
        })

    @app.get("/console/logs/download/{day}")
    async def console_log_download(day: str):
        parsed = console_log.parse_day(day)
        if parsed is None or not any(d == parsed for d, _ in console_log.list_days(console_log.CONSOLE_LOG)):
            return PlainTextResponse("No log for that day.", status_code=404)
        return StreamingResponse(console_log.iter_day_plain(console_log.CONSOLE_LOG, parsed), media_type="text/plain; charset=utf-8", headers={
            "Content-Disposition": f'attachment; filename="console.{parsed.isoformat()}.log"',
        })

    @app.post("/web/reload", response_class=HTMLResponse)
    async def reload_web(request: Request):
        since = web_state.web_epoch

        async def _reload():
            # A second reload fired while this one is still tearing down the old server
            # would touch web_state.web_server at the same time. Queue behind any
            # in-flight reload instead of racing it.
            async with web_state.reload_lock:
                server = web_state.web_server
                if server:
                    server.should_exit = True
                    for i in range(100):
                        if web_state.web_server is None:
                            logger.info(f"Old web server shut down cleanly after {i * 0.1:.1f}s.")
                            break
                        await asyncio.sleep(0.1)
                    else:
                        # Starting a new server now would race the still-bound old one for
                        # port 8000, and losing that race would orphan the old server for good:
                        # web_state.web_server is our only handle on it, and overwriting it here
                        # means nothing could ever call should_exit on it again. Bail out and
                        # leave the reference in place so the next reload attempt waits on it instead.
                        logger.error("Old web server did not shut down in time; aborting reload.")
                        return

                reload_shared_modules()
                web_module = sys.modules[__name__]
                importlib.reload(web_module)
                new_task = asyncio.create_task(web_module.start(supervisor, web_state))
                new_task.add_done_callback(_log_task_exception)
                logger.info("Reloaded web dashboard.")

        asyncio.create_task(_reload())
        return templates.TemplateResponse(request=request, name="partials/web_reload_result.html", context={
            "since": since,
        })

    @app.get("/web/reload/status", response_class=HTMLResponse)
    async def reload_web_status(request: Request, since: int = 0):
        if web_state.web_epoch > since:
            return templates.TemplateResponse(request=request, name="partials/web_reload_done.html", context={})
        return templates.TemplateResponse(request=request, name="partials/web_reload_result.html", context={
            "since": since,
        })

    @app.get("/web/reload/clear", response_class=HTMLResponse)
    async def reload_web_clear():
        return HTMLResponse('<span id="web-reload-status"></span>')

    return app


async def start(supervisor, web_state):
    app = create_app(supervisor, web_state)
    # The dashboard has no authentication, and its endpoints stop the bot, reload
    # cogs and stream the console. Loopback by default, so reaching it means
    # reaching the host; set WEB_HOST=0.0.0.0 in .env to serve it on the network.
    # Read here rather than at import: run.py imports this module before it calls
    # load_dotenv(), so a module-level read would miss .env on the first import.
    host = os.getenv("WEB_HOST", "127.0.0.1")
    config = uvicorn.Config(
        app, host=host, port=8000, log_config=None,
        # Bounds the wait on responses still open at shutdown. A /web/reload
        # depends on that finishing: it aborts if port 8000 isn't free in 10s.
        timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_TIMEOUT,
    )
    quiet_uvicorn_logging()
    server = uvicorn.Server(config)
    web_state.web_server = server

    # Run serve() as a task and poll server.started (set by uvicorn right after a
    # successful bind) instead of awaiting it directly, so web_epoch only advances once
    # the new server is actually live. Otherwise the reload banner could report success
    # the instant a bind is attempted, even if it fails a moment later.
    serve_task = asyncio.create_task(server.serve())
    try:
        while not server.started and not serve_task.done():
            await asyncio.sleep(0.05)

        if not server.started:
            await serve_task  # re-raises the bind failure as SystemExit
            return

        web_state.web_epoch += 1
        epoch = web_state.web_epoch
        logger.info(f"Web server (epoch {epoch}) started.")
        await serve_task
        logger.info(f"Web server (epoch {epoch}) stopped.")
    except SystemExit:
        # uvicorn reacts to a failed bind (e.g. the old server hasn't released the port
        # yet) with sys.exit(3). SystemExit is a BaseException, so asyncio won't swallow
        # it like a normal task error. Left unguarded, it would escape this background
        # task and take the whole run.py process down with it.
        logger.error("Web server failed to start: port 8000 still in use.")
    finally:
        web_state.web_server = None
