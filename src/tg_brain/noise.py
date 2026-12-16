"""Cheap, deterministic noise filter applied BEFORE the LLM.

Noise messages are still stored (so counts stay honest and nothing is "lost"),
but they are flagged `is_noise=1` and never sent to the LLM. This saves tokens
and keeps summaries about substance, not about "ok" and stickers.
"""
from __future__ import annotations

import re
import unicodedata

from .models import RawMessage

# Short acknowledgements in EN / UK / RU that carry no information on their own.
_ACKS = {
    "ok", "okay", "k", "kk", "okey", "yes", "yep", "yeah", "no", "nope", "thanks", "thank you",
    "thx", "ty", "np", "lol", "haha", "hah", "cool", "nice", "great", "sure", "done", "+", "++",
    "+1", "-", "?", "??", "!", "ок", "окей", "оки", "ага", "угу", "да", "нет", "ні", "так",
    "спасибо", "спс", "дякую", "дяк", "пасиб", "супер", "клас", "класс", "круто", "норм",
    "хорошо", "добре", "понял", "поняла", "зрозумів", "зрозуміла", "принято", "прийнято",
    "ясно", "ок спасибо", "ок дякую", "хаха", "ахах", "ахаха", "лол", "го", "давай", "ладно",
}

NOISE_KINDS = {"service", "sticker", "gif"}
_MEDIA_KINDS = {"photo", "video", "voice", "document", "other"}

_PUNCT_RE = re.compile(r"[\s\.,!\?…:;\)\(\-—]+")


def _is_emoji_only(text: str) -> bool:
    stripped = [c for c in text if not c.isspace()]
    if not stripped:
        return False
    return all(
        unicodedata.category(c) in {"So", "Sk", "Mn", "Cf"} or c in "‍️" for c in stripped
    )


def noise_reason(msg: RawMessage) -> str | None:
    """Return why a message is noise, or None if it should reach the LLM."""
    text = (msg.text or "").strip()
    if msg.kind in NOISE_KINDS and not text:
        return msg.kind
    if msg.kind == "service":
        return "service"
    if not text:
        # media without caption: keep a placeholder only for docs/photos? we treat as noise,
        # the transcript still shows nothing useful to summarise.
        return f"{msg.kind}-no-caption" if msg.kind in _MEDIA_KINDS else "empty"
    if _is_emoji_only(text):
        return "emoji-only"
    normalized = _PUNCT_RE.sub(" ", text.lower()).strip()
    if normalized in _ACKS or text.lower() in _ACKS:
        return "ack"
    if len(normalized) <= 2 and not normalized.isdigit():
        return "too-short"
    return None


def is_noise(msg: RawMessage) -> bool:
    return noise_reason(msg) is not None
