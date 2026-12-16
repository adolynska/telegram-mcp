"""Telethon (MTProto user account) adapter.

A user account (not a bot) is required: bots cannot read DMs or history of groups
they were not added to. The session file in DATA_DIR is equivalent to a logged-in
device, so it is created with owner-only permissions and gitignored.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from typing import AsyncIterator

from telethon import TelegramClient, utils
from telethon.tl.custom.message import Message

from .config import Settings
from .models import ChatInfo, RawMessage

log = logging.getLogger(__name__)


class NotLoggedIn(RuntimeError):
    pass


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def message_kind(m: Message) -> str:
    if getattr(m, "action", None) is not None:
        return "service"
    if m.sticker:
        return "sticker"
    if m.gif:
        return "gif"
    if m.photo:
        return "photo"
    if m.voice or m.video_note:
        return "voice"
    if m.video:
        return "video"
    if m.poll:
        return "poll"
    if m.document:
        return "document"
    if m.media is not None and not m.message:
        return "other"
    return "text"


def _poll_text(m: Message) -> str:
    try:
        q = m.poll.poll.question
        q = getattr(q, "text", q)
        answers = [getattr(a.text, "text", a.text) for a in m.poll.poll.answers]
        return f"Poll: {q} | options: {', '.join(answers)}"
    except Exception:
        return "Poll"


def to_raw(chat_id: int, m: Message) -> RawMessage:
    kind = message_kind(m)
    text = m.message or ""
    if kind == "poll":
        text = _poll_text(m)
    if kind == "document" and m.file and m.file.name:
        text = f"[file: {m.file.name}] {text}".strip()
    sender = m.sender
    name = utils.get_display_name(sender) if sender is not None else (m.post_author or None)
    reply_to = m.reply_to.reply_to_msg_id if getattr(m, "reply_to", None) else None
    return RawMessage(
        chat_id=chat_id,
        message_id=m.id,
        date=_aware(m.date),
        sender_id=m.sender_id,
        sender_name=name or None,
        text=text,
        kind=kind,
        edit_date=_aware(m.edit_date),
        reply_to=reply_to,
    )


def chat_type(entity) -> str:
    from telethon.tl.types import Channel, Chat, User

    if isinstance(entity, User):
        return "bot" if entity.bot else "user"
    if isinstance(entity, Chat):
        return "group"
    if isinstance(entity, Channel):
        return "group" if entity.megagroup else "channel"
    return "other"


class TelegramSource:
    def __init__(self, settings: Settings):
        settings.ensure_dirs()
        self.client = None
        if settings.tg_api_id and settings.tg_api_hash:
            self.client = TelegramClient(str(settings.session_path), settings.tg_api_id, settings.tg_api_hash)
            # Telethon sleeps automatically on FloodWait up to this many seconds; longer waits
            # raise FloodWaitError, which the engine records per chat (cursor stays put).
            self.client.flood_sleep_threshold = 120
        self._session_file = str(settings.session_path) + ".session"
        self._dialogs_loaded = False

    async def connect(self, require_login: bool = True) -> None:
        if self.client is None:
            raise NotLoggedIn("TG_API_ID / TG_API_HASH are missing in .env (see README, step 2).")
        if not self.client.is_connected():
            await self.client.connect()
        try:
            os.chmod(self._session_file, 0o600)
        except OSError:
            pass
        if require_login and not await self.client.is_user_authorized():
            raise NotLoggedIn("Telegram session is not authorised. Run `uv run tgbrain login` once in Terminal.")

    async def disconnect(self) -> None:
        if self.client is not None and self.client.is_connected():
            await self.client.disconnect()

    async def _entity(self, chat_id: int):
        if not self._dialogs_loaded:
            await self.client.get_dialogs()  # fills the entity cache (access hashes)
            self._dialogs_loaded = True
        return await self.client.get_entity(chat_id)

    async def resolve(self, chat: str | int) -> ChatInfo:
        """Accepts a numeric id, @username or (part of) a chat title."""
        await self.connect()
        target = chat
        if isinstance(chat, str):
            s = chat.strip()
            if s.lstrip("-").isdigit():
                target = int(s)
            elif not s.startswith("@"):
                for d in await self.client.get_dialogs():
                    if d.name and d.name.lower() == s.lower():
                        target = d.id
                        break
                else:
                    matches = [d for d in await self.client.get_dialogs() if d.name and s.lower() in d.name.lower()]
                    if len(matches) == 1:
                        target = matches[0].id
                    elif matches:
                        names = ", ".join(f"{d.name} ({d.id})" for d in matches[:8])
                        raise ValueError(f"'{chat}' matches several chats: {names}. Use the id.")
                    else:
                        raise ValueError(f"No chat matches '{chat}'.")
        entity = await self._entity(target) if isinstance(target, int) else await self.client.get_entity(target)
        return ChatInfo(utils.get_peer_id(entity), utils.get_display_name(entity) or str(target), chat_type(entity))

    async def chat_info(self, chat_id: int) -> ChatInfo:
        entity = await self._entity(chat_id)
        return ChatInfo(chat_id, utils.get_display_name(entity) or str(chat_id), chat_type(entity))

    async def list_dialogs(self, limit: int = 50, query: str | None = None) -> list[dict]:
        await self.connect()
        out = []
        async for d in self.client.iter_dialogs(limit=None if query else limit):
            if query and query.lower() not in (d.name or "").lower():
                continue
            out.append({
                "chat_id": d.id,
                "title": d.name,
                "type": chat_type(d.entity),
                "unread": d.unread_count,
                "last_message_at": _aware(d.date).isoformat() if d.date else None,
            })
            if len(out) >= limit:
                break
        self._dialogs_loaded = True
        return out

    async def recent(self, chat_id: int, limit: int = 20) -> list[RawMessage]:
        await self.connect()
        entity = await self._entity(chat_id)
        msgs = [to_raw(chat_id, m) async for m in self.client.iter_messages(entity, limit=limit)]
        return list(reversed(msgs))

    async def send(self, chat_id: int, text: str, reply_to: int | None = None) -> RawMessage:
        await self.connect()
        entity = await self._entity(chat_id)
        m = await self.client.send_message(entity, text, reply_to=reply_to)
        return to_raw(chat_id, m)

    async def fetch_after(self, chat_id: int, min_id: int, since: datetime | None) -> AsyncIterator[RawMessage]:
        await self.connect()
        entity = await self._entity(chat_id)
        kwargs = {"min_id": min_id, "reverse": True}
        if since is not None:
            kwargs["offset_date"] = since
        async for m in self.client.iter_messages(entity, **kwargs):
            yield to_raw(chat_id, m)

    async def fetch_window(self, chat_id: int, since: datetime, max_id: int) -> AsyncIterator[RawMessage]:
        await self.connect()
        entity = await self._entity(chat_id)
        async for m in self.client.iter_messages(entity, offset_date=since, reverse=True, max_id=max_id + 1):
            yield to_raw(chat_id, m)

    async def ids_since(self, chat_id: int, since: datetime) -> set[int]:
        """All message ids in the chat newer than `since` (used by `verify`)."""
        return {m.message_id async for m in self.fetch_after(chat_id, 0, since)}
