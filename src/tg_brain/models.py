"""Transport-independent data types.

The sync engine only talks to a `MessageSource`. Production uses Telethon
(`telegram_source.py`); tests use an in-memory fake. This keeps the
reliability logic testable without a real Telegram account.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import AsyncIterator, Protocol


@dataclass(frozen=True)
class RawMessage:
    chat_id: int
    message_id: int
    date: datetime  # timezone-aware, UTC
    sender_id: int | None
    sender_name: str | None
    text: str  # message text or media caption ("" if none)
    kind: str  # text | service | sticker | gif | photo | video | voice | document | poll | other
    edit_date: datetime | None = None
    reply_to: int | None = None


@dataclass(frozen=True)
class ChatInfo:
    chat_id: int
    title: str
    type: str  # user | group | channel | bot


class MessageSource(Protocol):
    async def chat_info(self, chat_id: int) -> ChatInfo: ...

    def fetch_after(
        self, chat_id: int, min_id: int, since: datetime | None
    ) -> AsyncIterator[RawMessage]:
        """Messages with id > min_id (and date >= since if given), OLDEST FIRST."""
        ...

    def fetch_window(
        self, chat_id: int, since: datetime, max_id: int
    ) -> AsyncIterator[RawMessage]:
        """Already-synced messages (id <= max_id) newer than `since`, to catch edits."""
        ...


class Summarizer(Protocol):
    name: str

    async def summarize(self, chat_title: str, day: str, transcript: str) -> str: ...
