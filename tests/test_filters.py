from datetime import datetime, timezone

import pytest

from tg_brain.models import RawMessage
from tg_brain.noise import noise_reason
from tg_brain.redact import redact


def msg(text, kind="text"):
    return RawMessage(1, 1, datetime.now(timezone.utc), 1, "A", text, kind)


@pytest.mark.parametrize("text,kind", [
    ("ok", "text"), ("Ок!", "text"), ("спасибо", "text"), ("Дякую", "text"), ("+", "text"),
    ("👍", "text"), ("😂😂", "text"), ("", "sticker"), ("", "service"), ("", "gif"),
    ("", "photo"), ("ага", "text"), ("k", "text"),
])
def test_noise(text, kind):
    assert noise_reason(msg(text, kind)) is not None


@pytest.mark.parametrize("text,kind", [
    ("Release moved to Friday", "text"),
    ("ок, тоді дедлайн у п'ятницю", "text"),
    ("Mockups for review", "photo"),  # caption makes media meaningful
    ("42", "text"),
])
def test_signal(text, kind):
    assert noise_reason(msg(text, kind)) is None


def test_redact_examples():
    s = redact("mail me at a.b@x.io or +380 67 123 45 67, key AIzaSyA1234567890abcdefghijk, "
               "IBAN UA21 3223 1300 0002 6007 2335 6600 1, пароль: qwerty123")
    assert "a.b@x.io" not in s and "123 45 67" not in s and "AIzaSy" not in s
    assert "qwerty123" not in s and "UA21" not in s


def test_redact_leaves_normal_numbers():
    s = redact("We had 1500 signups in 2026, ticket #4521, meeting at 15:30")
    assert s == "We had 1500 signups in 2026, ticket #4521, meeting at 15:30"
