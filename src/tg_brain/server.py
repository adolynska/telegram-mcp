"""MCP server (stdio). Exposes Telegram browsing/sending, sync control and summaries.

While the server runs (e.g. inside Claude Desktop) a background task syncs every
SYNC_INTERVAL_MINUTES. `sync_now` triggers a run on demand. Both go through the
same lock, so they can never overlap.
"""
from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timedelta

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from telethon.errors import RPCError
from mcp.types import ToolAnnotations

from .app import App, setup_logging
from .telegram_source import NotLoggedIn
from .config import load_settings

log = logging.getLogger(__name__)

_app: App | None = None


def app() -> App:
    if _app is None:
        raise RuntimeError("server not initialised")
    return _app


async def _scheduler(a: App) -> None:
    minutes = a.settings.sync_interval_minutes
    if minutes <= 0:
        log.info("periodic sync disabled")
        return
    log.info("periodic sync every %d min", minutes)
    while True:
        try:
            if a.store.tracked_chats():
                await a.engine.run("scheduled")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # keep the scheduler alive; next tick retries
            log.warning("scheduled sync failed: %s: %s", type(exc).__name__, exc)
        await asyncio.sleep(minutes * 60)


@asynccontextmanager
async def lifespan(server: MCPServer):
    global _app
    settings = load_settings()
    setup_logging(settings)
    _app = App(settings)
    task = asyncio.create_task(_scheduler(_app))
    try:
        yield {}
    finally:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
        await _app.close()
        _app = None


mcp = MCPServer(
    name="telegram-second-brain",
    instructions=(
        "Telegram connector for a personal knowledge base. Use list_chats to find chats, "
        "track_chat to choose which chats are synced, sync_now to pull new messages and build "
        "daily summaries and the task list, get_summaries and get_tasks to read them; results are also "
        "written to a Google Sheet (Chat log, Task tracker) when configured. send_message posts as the user: "
        "always show the exact text and recipient to the user and get confirmation first."
    ),
    lifespan=lifespan,
)

def _friendly(fn):
    """Turn anticipated failures into readable tool errors (unexpected ones stay generic)."""
    import functools

    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        try:
            return await fn(*args, **kwargs)
        except (NotLoggedIn, ValueError, KeyError) as exc:
            raise ToolError(str(exc)) from exc
        except (RPCError, ConnectionError) as exc:  # FloodWait, privacy errors, network
            raise ToolError(f"Telegram: {type(exc).__name__}: {exc}") from exc

    return wrapper


READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=True)


def _row(r) -> dict:
    return {k: r[k] for k in r.keys()}


@mcp.tool(annotations=READ_ONLY)
@_friendly
async def list_chats(limit: int = 30, query: str | None = None) -> dict:
    """List Telegram chats (groups, channels, DMs), most recent first. `query` filters by title."""
    a = app()
    dialogs = await a.source.list_dialogs(limit=max(1, min(limit, 200)), query=query)
    tracked = {r["chat_id"] for r in a.store.tracked_chats()}
    for d in dialogs:
        d["tracked"] = d["chat_id"] in tracked
    return {"chats": dialogs}


@mcp.tool(annotations=READ_ONLY)
@_friendly
async def read_messages(chat: str, limit: int = 20) -> dict:
    """Read the latest messages of a chat live from Telegram. `chat` = id, @username or title."""
    a = app()
    info = await a.source.resolve(chat)
    msgs = await a.source.recent(info.chat_id, limit=max(1, min(limit, 100)))
    return {
        "chat": info.__dict__,
        "messages": [
            {"id": m.message_id, "date": m.date.astimezone(a.settings.tz).isoformat(timespec="minutes"),
             "from": m.sender_name, "kind": m.kind, "text": m.text}
            for m in msgs
        ],
    }


@mcp.tool(annotations=ToolAnnotations(destructive_hint=False, idempotent_hint=False, open_world_hint=True))
@_friendly
async def send_message(chat: str, text: str, reply_to_message_id: int | None = None) -> dict:
    """Send a message AS THE USER. Only call after the user has confirmed the exact text and chat."""
    a = app()
    if not text.strip():
        raise ValueError("text is empty")
    info = await a.source.resolve(chat)
    sent = await a.source.send(info.chat_id, text, reply_to=reply_to_message_id)
    return {"sent": True, "chat": info.title, "chat_id": info.chat_id, "message_id": sent.message_id}


@mcp.tool()
@_friendly
async def track_chat(chat: str, tracked: bool = True) -> dict:
    """Add (tracked=true) or remove (tracked=false) a chat from sync. Only tracked chats are stored
    and summarised: nothing else leaves Telegram."""
    a = app()
    info = await a.source.resolve(chat)
    a.store.upsert_chat(info, tracked=tracked)
    return {"chat": info.__dict__, "tracked": tracked,
            "note": "Run sync_now to pull its messages." if tracked else "Existing data is kept; no new syncs."}


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
@_friendly
async def tracked_chats() -> dict:
    """Chats selected for sync, with their cursor (last stored message id) and last sync time."""
    return {"chats": [_row(r) for r in app().store.all_chats()]}


@mcp.tool(annotations=ToolAnnotations(idempotent_hint=True, open_world_hint=True))
@_friendly
async def sync_now(chat: str | None = None) -> dict:
    """Pull new messages for tracked chats (or one chat) and update daily summaries.
    Safe to call repeatedly: already-stored messages are never processed twice."""
    a = app()
    ids = None
    if chat:
        ids = [(await a.source.resolve(chat)).chat_id]
    result = await a.engine.run("mcp", ids)
    return result.as_dict()


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
@_friendly
async def sync_status(runs: int = 5) -> dict:
    """Recent sync runs, integrity check (duplicates must be 0) and days waiting for a summary."""
    a = app()
    return {
        "integrity": a.store.integrity_report(),
        "pending_days": [_row(r) for r in a.store.dirty_days()],
        "recent_runs": [
            {k: r[k] for k in ("run_id", "trigger", "started_at", "finished_at", "status",
                               "new_messages", "edited", "summaries")}
            for r in a.store.runs(max(1, min(runs, 50)))
        ],
        "periodic_sync_minutes": a.settings.sync_interval_minutes,
        "llm": a.summarizer.name if a.summarizer else "none (summaries pending)",
        "outputs": [ex.name for ex in a.engine.exporters],
        "export_pending": a.store.meta("export_pending") == "1",
    }


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
@_friendly
async def get_summaries(chat: str | None = None, days: int = 7) -> dict:
    """Daily summaries from the knowledge base, newest first. Optional `chat` filter (id or title)."""
    a = app()
    chat_id = None
    if chat:
        s = chat.strip()
        chat_id = int(s) if s.lstrip("-").isdigit() else (await a.source.resolve(s)).chat_id
    since = (datetime.now(a.settings.tz).date() - timedelta(days=max(0, days - 1))).isoformat()
    return {
        "summaries": [
            {"chat": r["title"], "chat_id": r["chat_id"], "day": r["day"], "summary": r["summary"],
             "messages_summarised": r["signal_count"], "noise_filtered": r["noise_count"], "model": r["model"]}
            for r in a.store.summaries(chat_id, since)
        ]
    }


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
@_friendly
async def get_tasks(chat: str | None = None, days: int = 14, only_unclear: bool = False) -> dict:
    """Action items found in tracked chats: owner, deadline (date counted from the message date
    plus the words used in the chat), status and what to clarify. `only_unclear=true` returns
    only tasks with no owner or no deadline."""
    a = app()
    chat_id = None
    if chat:
        s = chat.strip()
        chat_id = int(s) if s.lstrip("-").isdigit() else (await a.source.resolve(s)).chat_id
    since = (datetime.now(a.settings.tz).date() - timedelta(days=max(0, days - 1))).isoformat()
    return {
        "tasks": [
            {"chat": t["title"], "task": t["task"], "owner": t["owner"] or None,
             "deadline": t["deadline_date"] or None, "deadline_in_chat": t["deadline_text"] or None,
             "conversation_day": t["day"], "status": t["status"], "to_clarify": t["note"] or None,
             "id": t["task_id"]}
            for t in a.store.tasks(chat_id, since, only_unclear)
        ]
    }


def run() -> None:
    mcp.run("stdio")
