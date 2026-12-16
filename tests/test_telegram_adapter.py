"""Telethon -> RawMessage normalisation, checked on real Telethon TL objects (offline)."""
from datetime import datetime, timezone

from telethon.tl.types import (
    Message, MessageActionChatAddUser, MessageReplyHeader, MessageService, PeerUser,
)

from tg_brain.telegram_source import to_raw

D = datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc)


def test_text_message():
    m = Message(id=5, peer_id=PeerUser(7), date=D, message="hello team", from_id=PeerUser(9),
                reply_to=MessageReplyHeader(reply_to_msg_id=3))
    r = to_raw(7, m)
    assert (r.message_id, r.kind, r.text, r.sender_id, r.reply_to) == (5, "text", "hello team", 9, 3)
    assert r.date.tzinfo is not None


def test_service_message():
    m = MessageService(id=6, peer_id=PeerUser(7), date=D, action=MessageActionChatAddUser(users=[1]))
    assert to_raw(7, m).kind == "service"
