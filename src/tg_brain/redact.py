"""Mask obvious secrets / PII before text leaves the machine for an LLM.

Regex-based on purpose: predictable, fast, no extra service. It is a safety net,
not a DLP system (see README "Limitations").
"""
from __future__ import annotations

import re

_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    # API keys / tokens: long runs of key-like chars, common prefixes
    ("[TOKEN]", re.compile(r"\b(?:sk|pk|rk|ghp|gho|github_pat|xox[abprs]|AIza|ya29)[-_A-Za-z0-9]{16,}\b")),
    ("[TOKEN]", re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b")),  # Telegram bot token
    ("[JWT]", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")),
    # "password: xyz", "пароль - xyz"
    ("\\1 [SECRET]", re.compile(r"(?i)\b(password|passwd|pwd|pass|пароль|token|токен|secret|api[_ ]?key)\s*[:=\-–]\s*\S+")),
    ("[EMAIL]", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
    ("[IBAN]", re.compile(r"\b[A-Z]{2}\d{2}(?:\s?[A-Z0-9]{4}){3,7}(?:\s?[A-Z0-9]{1,4})?\b")),
    ("[CARD]", re.compile(r"\b(?:\d[ -]?){13,19}\b")),
    ("[PHONE]", re.compile(r"(?<!\w)\+?\d[\d\s().-]{8,}\d\b")),
]


def _luhn_ok(digits: str) -> bool:
    total, alt = 0, False
    for ch in reversed(digits):
        d = int(ch)
        if alt:
            d = d * 2 - 9 if d * 2 > 9 else d * 2
        total += d
        alt = not alt
    return total % 10 == 0


def redact(text: str) -> str:
    if not text:
        return text
    out = text
    for label, pattern in _PATTERNS:
        if label == "[CARD]":
            def _card(m: re.Match[str]) -> str:
                digits = re.sub(r"\D", "", m.group(0))
                return "[CARD]" if 13 <= len(digits) <= 19 and _luhn_ok(digits) else m.group(0)
            out = pattern.sub(_card, out)
        else:
            out = pattern.sub(label, out)
    return out
