"""The sync core: incremental, idempotent, crash-safe.

One run =
  1. take the cross-process lock (a second concurrent run is skipped, not queued);
  2. for every tracked chat: fetch messages with id > cursor, oldest first, and store
     them in batches; each batch commits messages + cursor + dirty days atomically;
  3. optionally re-read the last N hours to pick up edits;
  4. summarise only chat-days marked dirty; skip the LLM if the day's input hash did not change;
  5. write Markdown exports for updated days.
A failure in one chat (FloodWait, network) does not stop the others and never moves
its cursor past unsaved data; the next run simply continues from the cursor.
"""
from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .export import write_day
from .lock import SyncAlreadyRunning, SyncLock
from .models import MessageSource, RawMessage, Summarizer
from .redact import redact
from .llm import PROMPT_VERSION
from .storage import Store, source_hash
from .tasks import normalize_tasks

log = logging.getLogger(__name__)

BATCH_SIZE = 100
NO_DISCUSSION = "_No meaningful discussion._"


@dataclass
class ChatResult:
    chat_id: int
    title: str
    new: int = 0
    edited: int = 0
    duplicates_skipped: int = 0
    cursor_before: int = 0
    cursor_after: int = 0
    error: str | None = None


@dataclass
class RunResult:
    status: str
    trigger: str
    chats: list[ChatResult] = field(default_factory=list)
    summaries_written: int = 0
    summaries_unchanged: int = 0
    summaries_failed: int = 0
    tasks_found: int = 0
    exports: dict = field(default_factory=dict)
    message: str = ""

    @property
    def new_messages(self) -> int:
        return sum(c.new for c in self.chats)

    def as_dict(self) -> dict:
        return {
            "status": self.status,
            "trigger": self.trigger,
            "new_messages": self.new_messages,
            "edited_messages": sum(c.edited for c in self.chats),
            "duplicates_skipped": sum(c.duplicates_skipped for c in self.chats),
            "summaries_written": self.summaries_written,
            "summaries_unchanged_skipped_llm": self.summaries_unchanged,
            "summaries_failed_will_retry": self.summaries_failed,
            "tasks_found": self.tasks_found,
            "exports": self.exports,
            "message": self.message,
            "chats": [c.__dict__ for c in self.chats],
        }


def format_transcript(rows, redact_text: bool, tz=timezone.utc) -> str:
    lines = []
    for r in rows:
        if r["noise"] is not None:
            continue
        hhmm = datetime.fromisoformat(r["date_utc"]).astimezone(tz).strftime("%H:%M")
        text = " ".join((r["text"] or "").split())
        if redact_text:
            text = redact(text)
        who = r["sender_name"] or "unknown"
        tag = f" [{r['kind']}]" if r["kind"] not in ("text",) else ""
        reply = f" (reply to #{r['reply_to']})" if r["reply_to"] else ""
        lines.append(f"#{r['message_id']} {hhmm} {who}{tag}{reply}: {text}")
    return "\n".join(lines)


class SyncEngine:
    def __init__(
        self,
        store: Store,
        source: MessageSource,
        summarizer: Summarizer | None,
        lock_path: Path | str,
        export_dir: Path | None = None,
        backfill_days: int = 3,
        edit_lookback_hours: int = 0,
        redact_before_llm: bool = True,
        exporters: list | None = None,
    ):
        self.store = store
        self.source = source
        self.summarizer = summarizer
        self.lock_path = lock_path
        self.export_dir = export_dir
        self.backfill_days = backfill_days
        self.edit_lookback_hours = edit_lookback_hours
        self.redact_before_llm = redact_before_llm
        self.exporters = exporters or []
        self._inproc = asyncio.Lock()

    async def run(self, trigger: str = "manual", chat_ids: list[int] | None = None,
                  hold_lock_seconds: float = 0) -> RunResult:
        """`hold_lock_seconds` is only for the demo: keep the lock a bit longer so a
        parallel run can be shown being skipped."""
        if self._inproc.locked():
            self.store.log_skipped_run(trigger, "already running in this process")
            return RunResult("skipped", trigger, message="A sync is already running; this one was skipped.")
        async with self._inproc:
            try:
                with SyncLock(self.lock_path):
                    result = await self._run_locked(trigger, chat_ids)
                    if hold_lock_seconds > 0:
                        await asyncio.sleep(hold_lock_seconds)
                    return result
            except SyncAlreadyRunning:
                self.store.log_skipped_run(trigger, "already running in another process")
                return RunResult("skipped", trigger, message="A sync is already running; this one was skipped.")

    async def _run_locked(self, trigger: str, chat_ids: list[int] | None) -> RunResult:
        run_id = self.store.start_run(trigger)
        result = RunResult("ok", trigger)
        try:
            chats = self.store.tracked_chats()
            if chat_ids:
                wanted = set(chat_ids)
                chats = [c for c in chats if c["chat_id"] in wanted]
            if not chats:
                result.message = "No tracked chats. Use the track_chat tool (or `tgbrain track`) first."
            for chat in chats:
                result.chats.append(await self._sync_chat(chat["chat_id"], chat["title"]))
            await self._summarize_dirty(result)
            await self._export(result)
            export_failed = any("error" in v for v in result.exports.values() if isinstance(v, dict))
            failed = any(c.error for c in result.chats) or result.summaries_failed or export_failed
            result.status = "partial" if failed else "ok"
        except Exception as exc:  # unexpected: record and re-raise
            result.status = "failed"
            result.message = f"{type(exc).__name__}: {exc}"
            raise
        except BaseException:  # Ctrl+C / cancelled: days not summarised stay pending for the next run
            result.status = "cancelled"
            result.message = "Stopped before the end; the next sync picks up where this one stopped."
            raise
        finally:
            self.store.finish_run(
                run_id, result.status, result.new_messages, sum(c.edited for c in result.chats),
                result.summaries_written, json.dumps(result.as_dict(), ensure_ascii=False)[:4000],
            )
            log.info(
                "sync run %s (%s): status=%s new=%d summaries=%d",
                run_id, trigger, result.status, result.new_messages, result.summaries_written,
            )
        return result

    async def _sync_chat(self, chat_id: int, title: str) -> ChatResult:
        cr = ChatResult(chat_id, title)
        cr.cursor_before = cr.cursor_after = self.store.cursor(chat_id)
        since = None
        if cr.cursor_before == 0:  # first sync of this chat: bounded backfill
            since = datetime.now(timezone.utc) - timedelta(days=self.backfill_days)
        batch: list[RawMessage] = []
        try:
            async for msg in self.source.fetch_after(chat_id, cr.cursor_before, since):
                batch.append(msg)
                if len(batch) >= BATCH_SIZE:
                    self._commit(cr, batch)
                    batch = []
            self._commit(cr, batch)
            if self.edit_lookback_hours > 0 and cr.cursor_after > 0:
                window_since = datetime.now(timezone.utc) - timedelta(hours=self.edit_lookback_hours)
                wbatch: list[RawMessage] = []
                async for msg in self.source.fetch_window(chat_id, window_since, cr.cursor_after):
                    wbatch.append(msg)
                res = self.store.store_batch(chat_id, wbatch, advance_cursor=False)
                cr.edited += res.edited
            self.store.touch_chat(chat_id)
        except Exception as exc:
            # Everything committed so far is consistent; the rest is fetched next run.
            cr.error = f"{type(exc).__name__}: {str(exc)[:200]}"
            log.warning("chat %s: sync stopped early (%s); cursor kept at %s", chat_id, cr.error, cr.cursor_after)
        return cr

    def _commit(self, cr: ChatResult, batch: list[RawMessage]) -> None:
        if not batch:
            return
        res = self.store.store_batch(cr.chat_id, batch, advance_cursor=True)
        cr.new += res.inserted
        cr.edited += res.edited
        cr.duplicates_skipped += res.duplicates
        cr.cursor_after = self.store.cursor(cr.chat_id)

    async def _summarize_dirty(self, result: RunResult) -> None:
        if self.summarizer is None:
            pending = len(self.store.dirty_days())
            if pending:
                result.message = (result.message + " " if result.message else "") + (
                    f"No LLM configured: {pending} day(s) left pending; they will be summarised once one is set."
                )
            return
        for d in self.store.dirty_days():
            chat_id, day, title = d["chat_id"], d["day"], d["title"]
            rows = self.store.messages_for_day(chat_id, day)
            signal = [r for r in rows if r["noise"] is None]
            noise_count = len(rows) - len(signal)
            h = f"{source_hash(rows)}:p{PROMPT_VERSION}"  # new prompt -> summary is rebuilt
            existing = self.store.summary(chat_id, day)
            if existing is not None and existing["source_hash"] == h:
                # e.g. only noise arrived: nothing new to say, don't pay for an LLM call
                self.store.clear_dirty(chat_id, day)
                result.summaries_unchanged += 1
                continue
            tasks: list[dict] = []
            try:
                if not signal:
                    text, model = NO_DISCUSSION, "rule:noise-only"
                else:
                    transcript = format_transcript(rows, self.redact_before_llm, self.store.tz)
                    text = await self.summarizer.summarize(title, day, transcript)
                    model = self.summarizer.name
                    if hasattr(self.summarizer, "extract_tasks"):
                        raw = await self.summarizer.extract_tasks(title, day, transcript)
                        tasks = normalize_tasks(raw, chat_id, day, {r["message_id"] for r in signal})
            except Exception as exc:
                result.summaries_failed += 1
                log.warning("summary %s/%s failed, will retry next run: %s", chat_id, day, exc)
                continue  # day stays dirty -> retried next run, nothing lost
            # summary + tasks + "export needed" are stored together, or not at all
            self.store.save_summary(chat_id, day, text, len(signal), noise_count, h, model, tasks=tasks)
            result.summaries_written += 1
            result.tasks_found += len(tasks)
            if self.export_dir is not None:
                write_day(self.export_dir, chat_id, title, day, text, len(signal), noise_count, model)

    async def _export(self, result: RunResult, force: bool = False) -> None:
        """Write the Chat log and Task tracker to every output (CSV, Google Sheet).
        Runs only when something changed (or an output has never been filled). The
        "export needed" flag is cleared only after every output succeeded, so a failed
        Google call is simply repeated on the next run; the rows are matched by ID, so a
        repeat never creates duplicates."""
        pending = force or self.store.meta("export_pending") == "1"
        ok = True
        for ex in self.exporters:
            if not (pending or ex.needs_full_export(self.store)):
                result.exports[ex.name] = "nothing changed"
                continue
            try:
                result.exports[ex.name] = await ex.export(self.store)
            except Exception as exc:
                ok = False
                result.exports[ex.name] = {"error": f"{type(exc).__name__}: {str(exc)[:300]}"}
                log.warning("export to %s failed, will retry next run: %s", ex.name, exc)
        if ok and pending:
            self.store.set_meta("export_pending", "0")

    async def export_now(self) -> RunResult:
        """Force a full export (CLI `tgbrain export`), under the same lock as a sync."""
        result = RunResult("ok", "export")
        try:
            with SyncLock(self.lock_path):
                await self._export(result, force=True)
        except SyncAlreadyRunning:
            return RunResult("skipped", "export", message="A sync is running; try again in a moment.")
        if any("error" in v for v in result.exports.values() if isinstance(v, dict)):
            result.status = "partial"
        return result
