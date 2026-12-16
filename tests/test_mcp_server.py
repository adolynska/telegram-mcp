"""End-to-end through the real MCP protocol (in-process client), with a fake Telegram."""
from __future__ import annotations

import json

import pytest
from mcp import Client

import tg_brain.server as server
from tg_brain.config import Settings
from tg_brain.storage import Store
from tg_brain.sync import SyncEngine


@pytest.fixture
def mcp_server(monkeypatch, tmp_path, tg, llm):
    settings = Settings(data_dir=tmp_path, sync_interval_minutes=0)

    class FakeApp:
        def __init__(self, _settings):
            self.settings = settings
            self.store = Store(settings.db_path, settings.tz)
            self.source = tg
            self.summarizer = llm
            self.engine = SyncEngine(self.store, tg, llm, settings.lock_path, settings.export_dir)

        async def close(self):
            self.store.close()

    monkeypatch.setattr(server, "load_settings", lambda: settings)
    monkeypatch.setattr(server, "setup_logging", lambda s: None)
    monkeypatch.setattr(server, "App", FakeApp)
    return server.mcp


def payload(result):
    if getattr(result, "structured_content", None):
        return result.structured_content
    return json.loads(result.content[0].text)


async def test_tools_end_to_end(mcp_server, tg):
    tg.post(-100, "Launch checklist is ready, Max reviews by Wednesday")
    tg.post(-100, "ok")
    async with Client(mcp_server) as client:
        names = {t.name for t in (await client.list_tools()).tools}
        assert {"list_chats", "read_messages", "send_message", "track_chat", "sync_now",
                "sync_status", "get_summaries", "tracked_chats"} <= names

        chats = payload(await client.call_tool("list_chats", {}))
        assert any(c["title"] == "Team" for c in chats["chats"])

        await client.call_tool("track_chat", {"chat": "Team"})
        first = payload(await client.call_tool("sync_now", {}))
        assert first["new_messages"] == 2 and first["summaries_written"] == 1

        second = payload(await client.call_tool("sync_now", {}))
        assert second["new_messages"] == 0 and second["summaries_written"] == 0

        status = payload(await client.call_tool("sync_status", {}))
        assert status["integrity"]["duplicate_keys"] == 0
        assert status["integrity"]["total_messages"] == 2

        sums = payload(await client.call_tool("get_summaries", {"chat": "Team"}))
        assert len(sums["summaries"]) == 1 and sums["summaries"][0]["noise_filtered"] == 1

        sent = payload(await client.call_tool("send_message", {"chat": "-100", "text": "Thanks, on it"}))
        assert sent["sent"] is True
        msgs = payload(await client.call_tool("read_messages", {"chat": "Team", "limit": 5}))
        assert msgs["messages"][-1]["text"] == "Thanks, on it"


async def test_get_tasks_tool(mcp_server, tg):
    tg.post(-100, "@task Prepare 15 ad creatives; ; до четверга")
    tg.post(-100, "@task Send push texts; Anna; завтра")
    async with Client(mcp_server) as client:
        await client.call_tool("track_chat", {"chat": "Team"})
        await client.call_tool("sync_now", {})
        all_tasks = payload(await client.call_tool("get_tasks", {"chat": "Team"}))["tasks"]
        assert {t["task"] for t in all_tasks} == {"Prepare 15 ad creatives", "Send push texts"}
        unclear = payload(await client.call_tool("get_tasks", {"only_unclear": True}))["tasks"]
        assert [t["task"] for t in unclear] == ["Prepare 15 ad creatives"]
        await client.call_tool("sync_now", {})
        again = payload(await client.call_tool("get_tasks", {}))["tasks"]
        assert len(again) == 2  # a repeated sync adds no task twice
