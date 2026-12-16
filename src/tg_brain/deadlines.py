"""Turn a deadline as people write it ("до середи", "через два дні", "by Friday", "5 січня")
into a calendar date.

Rule: a relative deadline counts from the date of the message where it was said,
not from the day the sync runs. "Two days" written on Dec 15 means Dec 17 even if the
chat is synced a week later.

This is done in code, not by the LLM, so the same words always give the same date and
the rule can be tested. The LLM's own date is used only when these patterns don't match.
"""
from __future__ import annotations

import calendar
import re
from datetime import date, timedelta

_APOS = "['’ʼ`]"

# (weekday index, regex for its forms in uk / ru / en)
_WEEKDAYS = [
    (0, r"понеділ(?:ок|ка|ку)|понедельник(?:а|у)?|monday|mon"),
    (1, r"вівтор(?:ок|ка|ку)|вторник(?:а|у)?|tuesday|tue"),
    (2, r"серед(?:а|и|у)|сред(?:а|ы|у)|wednesday|wed"),
    (3, r"четвер(?:га|гу)?|четверг(?:а|у)?|thursday|thu"),
    (4, rf"п{_APOS}?ятниц(?:я|і|ю)|пятниц(?:а|ы|у)|friday|fri"),
    (5, r"субот(?:а|и|у)|суббот(?:а|ы|у)|saturday|sat"),
    (6, r"неділ(?:я|і|ю)|воскресень(?:е|я)|sunday|sun"),
]

_MONTHS = [
    (1, r"січ(?:ня|ень)|январ(?:я|ь)|jan(?:uary)?"),
    (2, r"лют(?:ого|ий)|феврал(?:я|ь)|feb(?:ruary)?"),
    (3, r"берез(?:ня|ень)|март(?:а)?|mar(?:ch)?"),
    (4, r"квіт(?:ня|ень)|апрел(?:я|ь)|apr(?:il)?"),
    (5, r"трав(?:ня|ень)|ма(?:я|й)|may"),
    (6, r"черв(?:ня|ень)|июн(?:я|ь)|june?"),
    (7, r"лип(?:ня|ень)|июл(?:я|ь)|july?"),
    (8, r"серп(?:ня|ень)|август(?:а)?|aug(?:ust)?"),
    (9, r"верес(?:ня|ень)|сентябр(?:я|ь)|sep(?:t(?:ember)?)?"),
    (10, r"жовт(?:ня|ень)|октябр(?:я|ь)|oct(?:ober)?"),
    (11, r"листопад(?:а)?|ноябр(?:я|ь)|nov(?:ember)?"),
    (12, r"груд(?:ня|ень)|декабр(?:я|ь)|dec(?:ember)?"),
]

_NUM_WORDS = {
    "один": 1, "одного": 1, "одна": 1, "одну": 1, "one": 1, "a": 1,
    "два": 2, "дві": 2, "две": 2, "двох": 2, "двух": 2, "two": 2, "пару": 2, "couple": 2,
    "три": 3, "трьох": 3, "трех": 3, "трёх": 3, "three": 3,
    "чотири": 4, "чотирьох": 4, "четыре": 4, "четырех": 4, "четырёх": 4, "four": 4,
    "п'ять": 5, "п’ять": 5, "пять": 5, "five": 5,
    "шість": 6, "шесть": 6, "six": 6,
    "сім": 7, "семь": 7, "seven": 7,
    "десять": 10, "ten": 10,
}

_W = r"(?<![\w'’ʼ])"  # word start
_E = r"(?![\w])"      # word end


def _word(pattern: str) -> re.Pattern[str]:
    return re.compile(_W + "(?:" + pattern + ")" + _E, re.I)


_TODAY = _word(r"сьогодні|сегодня|today|tonight|ввечері|вечером|this evening")
_AFTER_TOMORROW = _word(r"післязавтра|послезавтра|day after tomorrow")
_TOMORROW = _word(r"завтра|tomorrow")
_NEXT = _word(r"наступн\w*|следующ\w*|next")
_END_OF_WEEK = re.compile(r"(?:кінц\w*|конц\w*|end of (?:the )?)\s*(?:цього\s+|этой\s+|this\s+)?(?:тижня|недели|week)", re.I)
_END_OF_MONTH = re.compile(r"(?:кінц\w*|конц\w*|end of (?:the )?)\s*(?:цього\s+|этого\s+|this\s+)?(?:місяця|месяца|month)", re.I)
_NUM = r"(\d{1,3}|[\w'’]+)"
_IN_DAYS = re.compile(_W + _NUM + r"\s*(?:робоч\w+\s+|рабоч\w+\s+|working\s+|business\s+)?(дн\w*|день|дня|days?)" + _E, re.I)
_IN_WEEKS = re.compile(_W + r"(?:" + _NUM + r"\s*)?(тижн\w*|тиждень|недел\w*|weeks?)" + _E, re.I)
_ONE_WEEK = _word(r"тиждень|неделю|неделя|week")
_ISO = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
_DMY = re.compile(r"(?<!\d)(\d{1,2})[./](\d{1,2})(?:[./](\d{2,4}))?(?!\d)")
_WEEKDAY_RES = [(i, _word(p)) for i, p in _WEEKDAYS]
_MONTH_RES = [(i, p) for i, p in _MONTHS]


def _num(token: str) -> int | None:
    if token.isdigit():
        return int(token)
    return _NUM_WORDS.get(token.lower().replace("’", "'"))


def _safe_date(y: int, m: int, d: int) -> date | None:
    try:
        return date(y, m, d)
    except ValueError:
        return None


def _not_before(d: date | None, base: date) -> date | None:
    """A day/month without a year means the next such date on or after the message."""
    if d is None:
        return None
    if d < base:
        return _safe_date(d.year + 1, d.month, d.day)
    return d


def resolve_deadline(text: str | None, base: date) -> date | None:
    """Return the date the words point to, counted from `base` (the message's date),
    or None when the words are not a recognisable deadline."""
    if not text:
        return None
    t = " ".join(text.split())

    m = _ISO.search(t)
    if m:
        return _safe_date(int(m[1]), int(m[2]), int(m[3]))

    for month, pat in _MONTH_RES:  # "5 січня", "January 5", "5th of May"
        mm = re.search(r"(?<!\d)(\d{1,2})(?:st|nd|rd|th)?\s*(?:of\s+)?(?:" + pat + r")" + _E, t, re.I) or \
            re.search(_W + r"(?:" + pat + r")\s+(\d{1,2})(?:st|nd|rd|th)?(?!\d)", t, re.I)
        if mm:
            return _not_before(_safe_date(base.year, month, int(mm[1])), base)

    m = _DMY.search(t)
    if m:
        day, month = int(m[1]), int(m[2])
        if m[3]:
            year = int(m[3]) + (2000 if len(m[3]) == 2 else 0)
            return _safe_date(year, month, day)
        return _not_before(_safe_date(base.year, month, day), base)

    if _AFTER_TOMORROW.search(t):
        return base + timedelta(days=2)
    if _TOMORROW.search(t):
        return base + timedelta(days=1)
    if _TODAY.search(t):
        return base

    if _END_OF_MONTH.search(t):
        return date(base.year, base.month, calendar.monthrange(base.year, base.month)[1])
    if _END_OF_WEEK.search(t):
        return base + timedelta(days=(4 - base.weekday()) % 7)  # Friday of this week

    for m in _IN_DAYS.finditer(t):
        n = _num(m[1])
        if n:
            if re.search(r"робоч|рабоч|working|business", m[0], re.I):
                return _add_working_days(base, n)
            return base + timedelta(days=n)
    for m in _IN_WEEKS.finditer(t):
        n = _num(m[1]) if m[1] else 1
        if n:
            return base + timedelta(weeks=n)
    if _ONE_WEEK.search(t):
        return base + timedelta(weeks=1)

    for wd, rx in _WEEKDAY_RES:
        if rx.search(t):
            ahead = (wd - base.weekday()) % 7 or 7  # same weekday means next week's
            target = base + timedelta(days=ahead)
            if _NEXT.search(t) and target.isocalendar()[:2] == base.isocalendar()[:2]:
                target += timedelta(days=7)  # "next Thursday" said on Tuesday -> the week after
            return target
    return None


def _add_working_days(base: date, n: int) -> date:
    d = base
    while n > 0:
        d += timedelta(days=1)
        if d.weekday() < 5:
            n -= 1
    return d
