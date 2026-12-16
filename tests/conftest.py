from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from tg_brain.models import ChatInfo, RawMessage
from tg_brain.storage import Store
from tg_brain.sync import SyncEngine


class FakeTelegram:
    """In-memory stand-in for Telegram with fault injection."""

    def __init__(self):
        self.chats: dict[int, ChatInfo] = {}
        self.msgs: dict[int, dict[int, RawMessage]] = {}
        self.next_id: dict[int, int] = {}
        self.fail_after: int | None = None  # raise after yielding N messages (simulates crash/network)
        self.delay: float = 0.0
        self.fetch_calls = 0

    def add_chat(self, chat_id: int, title: str, type_: str = "group"):
        self.chats[chat_id] = ChatInfo(chat_id, title, type_)
        self.msgs[chat_id] = {}
        self.next_id[chat_id] = 1

    def post(self, chat_id: int, text: str, sender: str = "Anna", kind: str = "text",
             when: datetime | None = None) -> RawMessage:
        mid = self.next_id[chat_id]
        self.next_id[chat_id] += 1
        m = RawMessage(chat_id, mid, when or datetime.now(timezone.utc), hash(sender) % 1000, sender, text, kind)
        self.msgs[chat_id][mid] = m
        return m

    def edit(self, chat_id: int, mid: int, text: str):
        m = self.msgs[chat_id][mid]
        self.msgs[chat_id][mid] = replace(m, text=text, edit_date=datetime.now(timezone.utc))

    async def chat_info(self, chat_id):
        return self.chats[chat_id]

    # --- browsing / sending, used by the MCP tools ---
    async def resolve(self, chat):
        s = str(chat).strip()
        if s.lstrip("-").isdigit():
            return self.chats[int(s)]
        for c in self.chats.values():
            if s.lower() in c.title.lower():
                return c
        raise ValueError(f"No chat matches '{chat}'.")

    async def list_dialogs(self, limit=50, query=None):
        return [{"chat_id": c.chat_id, "title": c.title, "type": c.type}
                for c in self.chats.values() if not query or query.lower() in c.title.lower()][:limit]

    async def recent(self, chat_id, limit=20):
        return [self.msgs[chat_id][i] for i in sorted(self.msgs[chat_id])][-limit:]

    async def send(self, chat_id, text, reply_to=None):
        return self.post(chat_id, text, sender="Me")

    async def disconnect(self):
        pass

    async def fetch_after(self, chat_id, min_id, since):
        self.fetch_calls += 1
        yielded = 0
        for mid in sorted(self.msgs[chat_id]):
            m = self.msgs[chat_id][mid]
            if mid <= min_id or (since and m.date < since):
                continue
            if self.fail_after is not None and yielded >= self.fail_after:
                raise ConnectionError("simulated network drop")
            if self.delay:
                await asyncio.sleep(self.delay)
            yielded += 1
            yield m

    async def fetch_window(self, chat_id, since, max_id):
        for mid in sorted(self.msgs[chat_id]):
            m = self.msgs[chat_id][mid]
            if mid <= max_id and m.date >= since:
                yield m


class FakeLLM:
    name = "fake-llm"

    def __init__(self):
        self.calls: list[tuple[str, str, str]] = []
        self.fail = False

    async def summarize(self, chat_title, day, transcript):
        if self.fail:
            raise RuntimeError("429 quota")
        self.calls.append((chat_title, day, transcript))
        n = len(transcript.splitlines())
        return f"**TL;DR** {chat_title} {day}: {n} messages"

    async def extract_tasks(self, chat_title, day, transcript):
        """Lines like "@task Prepare copy; Max; до середи" become tasks (owner/deadline optional)."""
        if self.fail:
            raise RuntimeError("429 quota")
        self.task_calls = getattr(self, "task_calls", 0) + 1
        out = []
        for line in transcript.splitlines():
            if "@task " not in line:
                continue
            mid = int(line.split()[0].lstrip("#"))
            parts = [p.strip() for p in line.split("@task ", 1)[1].split(";")] + ["", ""]
            out.append({"task": parts[0], "owner": parts[1] or None, "deadline_text": parts[2] or None,
                        "deadline_date": None, "source_message_id": mid, "status": "open"})
        return out


class FakeSheets:
    """In-memory Google Sheet with the same behaviour the exporter relies on
    (trailing empty cells are trimmed on read, like the real API)."""

    def __init__(self):
        self.data: dict[str, list[list]] = {}
        self.ids: dict[str, int] = {}
        self.fail = False
        self.applies = 0

    async def tabs(self):
        if self.fail:
            raise ConnectionError("simulated Google outage")
        return dict(self.ids)

    async def add_tab(self, title):
        self.ids[title] = len(self.ids) + 10
        self.data[title] = []
        return self.ids[title]

    async def read(self, title):
        out = []
        for r in self.data[title]:
            r = [("" if v is None else str(v)) for v in r]
            while r and r[-1] == "":
                r.pop()
            out.append(r)
        return out

    async def write_header(self, title, sheet_id, header, fresh):
        if self.data[title]:
            self.data[title][0] = list(header)
        else:
            self.data[title].append(list(header))

    async def apply(self, title, sheet_id, plan):
        self.applies += 1
        rows = self.data[title]
        for i, row in plan.updates.items():
            rows[i] = list(row)
        for i in plan.deletes:  # descending
            rows.pop(i)
        rows.extend(list(r) for r in plan.appends)

    def body(self, title):
        return self.data.get(title, [])[1:]


@pytest.fixture
def tg():
    t = FakeTelegram()
    t.add_chat(-100, "Team")
    t.add_chat(42, "Max (DM)", "user")
    return t


@pytest.fixture
def llm():
    return FakeLLM()


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "db.sqlite3", ZoneInfo("Europe/Kyiv"))
    yield s
    s.close()


@pytest.fixture
def make_engine(tmp_path, tg, llm):
    stores = []

    def _make(store=None, summarizer="default", **kw):
        st = store or Store(tmp_path / "db.sqlite3", ZoneInfo("Europe/Kyiv"))
        stores.append(st)
        for info in tg.chats.values():
            st.upsert_chat(info, tracked=True)
        return SyncEngine(
            st, tg, llm if summarizer == "default" else summarizer,
            lock_path=tmp_path / "sync.lock", export_dir=tmp_path / "exports",
            backfill_days=kw.pop("backfill_days", 3), edit_lookback_hours=kw.pop("edit_lookback_hours", 0),
            **kw,
        )

    yield _make
    for s in stores:
        s.close()


def old(days: float) -> datetime:
    return datetime.now(timezone.utc) - timedelta(days=days)
