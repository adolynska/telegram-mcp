import pytest

from tg_brain.llm import SYSTEM_PROMPT, build_prompt, detect_language


def test_language_detection_ignores_names():
    uk = "#1 20:01 Anna Dolynska: Звернень у підтримку стало 140 за тиждень\n#2 20:02 Marie: Основна причина: повернення"
    ru = "#1 20:01 Anna Dolynska: Обращений в поддержку стало больше, объём вырос\n#2 20:02 Marie: Это из-за цены"
    en = "#1 20:01 Олена Ковальчук: Support backlog grew to 140 tickets this week"
    assert detect_language(uk) == "Ukrainian"
    assert detect_language(ru) == "Russian"
    assert detect_language(en) == "English"


def test_prompt_names_language_and_owner_rule():
    p = build_prompt("Ops", "2026-12-15", "#1 20:01 Anna: Рішення щодо зміни переносимо")
    assert "Write the note in: Ukrainian" in p
    assert "Owner not set" in SYSTEM_PROMPT
    assert "unresolved at the END of the day" in SYSTEM_PROMPT
    assert "never listed there" in SYSTEM_PROMPT


async def test_resummarize_rebuilds_only_stale_days(tg, llm, make_engine):
    engine = make_engine()
    await engine.run("t")
    first = len(llm.calls)
    from tg_brain.sync import PROMPT_VERSION  # noqa: F401
    # nothing changed: re-queue, no new LLM calls
    engine.store.mark_recent_days_dirty("2000-01-01")
    await engine.run("t")
    assert len(llm.calls) == first
    # prompt version bump: every queued day is rebuilt
    import tg_brain.sync as s
    s.PROMPT_VERSION = "test-bump"
    try:
        engine.store.mark_recent_days_dirty("2000-01-01")
        r = await engine.run("t")
        assert len(llm.calls) == first * 2 and r.summaries_written == first
    finally:
        s.PROMPT_VERSION = "3"
