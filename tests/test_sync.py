"""Reliability tests for the sync core: duplicates, gaps, re-runs, crashes, concurrency."""
from __future__ import annotations

import asyncio

from conftest import old

WORK = [
    "Let's move the release to Thursday",
    "Max, can you prepare the onboarding copy?",
    "Budget for December ads is approved",
    "Who owns the analytics dashboard?",
]


def seed(tg, chat=-100, texts=WORK):
    for t in texts:
        tg.post(chat, t)


def count(store):
    return store.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]


async def test_first_run_then_rerun_has_no_duplicates(tg, llm, make_engine):
    seed(tg)
    seed(tg, 42, ["Can we call at 15:00?", "Sure, sending the brief before"])
    eng = make_engine()
    r1 = await eng.run()
    assert r1.status == "ok"
    assert r1.new_messages == 6
    assert count(eng.store) == 6
    calls_after_first = len(llm.calls)
    assert calls_after_first == 2  # one summary per chat-day

    r2 = await eng.run()  # nothing new in Telegram
    assert r2.new_messages == 0
    assert count(eng.store) == 6
    assert len(llm.calls) == calls_after_first  # no LLM re-processing
    assert eng.store.integrity_report()["duplicate_keys"] == 0


async def test_only_new_messages_processed(tg, llm, make_engine):
    seed(tg)
    eng = make_engine()
    await eng.run()
    tg.post(-100, "Release moved again, now Friday")
    r = await eng.run()
    assert r.new_messages == 1
    assert eng.store.cursor(-100) == 5
    # only the Team chat-day is re-summarised, and its transcript contains all 5 messages of the day
    assert len(llm.calls) == 2 and llm.calls[-1][0] == "Team"
    assert len(llm.calls[-1][2].splitlines()) == 5


async def test_crash_mid_sync_loses_nothing_and_duplicates_nothing(tg, llm, make_engine, monkeypatch):
    import tg_brain.sync as sync_mod

    monkeypatch.setattr(sync_mod, "BATCH_SIZE", 3)  # small batches -> partial commits
    seed(tg, texts=[f"task update number {i}" for i in range(10)])
    eng = make_engine()
    tg.fail_after = 7  # network drops after 7 messages: batches of 3+3 committed, 1 lost in memory
    r1 = await eng.run()
    assert r1.status == "partial"
    assert eng.store.cursor(-100) == 6  # cursor only covers committed batches
    assert count(eng.store) == 6

    tg.fail_after = None
    r2 = await eng.run()
    assert r2.new_messages == 4
    ids = sorted(eng.store.stored_ids(-100))
    assert ids == list(range(1, 11))  # no gaps
    assert eng.store.integrity_report()["duplicate_keys"] == 0


async def test_skipped_runs_catch_up(tg, llm, make_engine):
    """If the scheduler was off for a while, the next run picks up everything since the cursor."""
    seed(tg)
    eng = make_engine()
    await eng.run()
    for i in range(250):  # several "missed" intervals worth of messages, > one batch
        tg.post(-100, f"discussion point {i} about the launch")
    r = await eng.run()
    assert r.new_messages == 250
    assert sorted(eng.store.stored_ids(-100)) == list(range(1, 255))


async def test_double_run_concurrently_is_safe(tg, llm, make_engine, tmp_path):
    """Two engines (= two processes) share the lock file; the second is skipped, data stays exact."""
    seed(tg, texts=[f"message {i} on roadmap" for i in range(20)])
    tg.delay = 0.01
    e1 = make_engine()
    e2 = make_engine()  # separate Store connection, same DB + lock file
    r1, r2 = await asyncio.gather(e1.run("a"), e2.run("b"))
    statuses = sorted([r1.status, r2.status])
    assert statuses == ["ok", "skipped"]
    assert count(e1.store) == 20
    r3 = await e2.run("c")
    assert r3.new_messages == 0 and count(e2.store) == 20


async def test_double_run_same_process_is_skipped(tg, llm, make_engine):
    seed(tg, texts=[f"message {i} about hiring" for i in range(10)])
    tg.delay = 0.01
    eng = make_engine()
    r1, r2 = await asyncio.gather(eng.run(), eng.run())
    assert sorted([r1.status, r2.status]) == ["ok", "skipped"]
    assert count(eng.store) == 10


async def test_without_lock_duplicates_are_still_impossible(tg, llm, make_engine):
    """Defence in depth: even if two writers race past the lock, the primary key dedups."""
    seed(tg)
    eng = make_engine()
    batch = list(tg.msgs[-100].values())
    eng.store.store_batch(-100, batch, advance_cursor=True)
    res = eng.store.store_batch(-100, batch, advance_cursor=True)
    assert res.inserted == 0 and res.duplicates == 4
    assert count(eng.store) == 4


async def test_llm_failure_keeps_day_pending_and_retries(tg, llm, make_engine):
    seed(tg)
    eng = make_engine()
    llm.fail = True
    r1 = await eng.run()
    assert r1.status == "partial" and r1.summaries_failed == 1
    assert len(eng.store.dirty_days()) == 1  # not lost
    llm.fail = False
    r2 = await eng.run()
    assert r2.new_messages == 0 and r2.summaries_written == 1
    assert eng.store.dirty_days() == []


async def test_no_llm_configured_leaves_days_pending(tg, make_engine):
    seed(tg)
    eng = make_engine(summarizer=None)
    r = await eng.run()
    assert r.new_messages == 4 and r.summaries_written == 0
    assert "pending" in r.message
    assert len(eng.store.dirty_days()) == 1


async def test_noise_only_update_does_not_call_llm(tg, llm, make_engine):
    seed(tg)
    eng = make_engine()
    await eng.run()
    tg.post(-100, "ok")
    tg.post(-100, "", kind="sticker")
    tg.post(-100, "👍")
    r = await eng.run()
    assert r.new_messages == 3
    assert r.summaries_unchanged == 1 and r.summaries_written == 0
    assert len(llm.calls) == 1


async def test_noise_never_reaches_llm(tg, llm, make_engine):
    tg.post(-100, "", kind="service")
    tg.post(-100, "Deadline for the pitch deck is Monday")
    tg.post(-100, "+")
    tg.post(-100, "дякую")
    tg.post(-100, "", kind="photo")
    eng = make_engine()
    await eng.run()
    transcript = llm.calls[0][2]
    assert transcript.count("\n") == 0 and "pitch deck" in transcript
    s = eng.store.summary(-100, eng.store.local_day(tg.msgs[-100][2].date))
    assert s["signal_count"] == 1 and s["noise_count"] == 4


async def test_backfill_limited_on_first_sync(tg, llm, make_engine):
    tg.post(-100, "very old message", when=old(10))
    tg.post(-100, "recent message about Q1 plan", when=old(1))
    eng = make_engine(backfill_days=3)
    r = await eng.run()
    assert r.new_messages == 1
    assert eng.store.cursor(-100) == 2


async def test_edits_in_lookback_window_update_summary(tg, llm, make_engine):
    seed(tg)
    eng = make_engine(edit_lookback_hours=6)
    await eng.run()
    tg.edit(-100, 3, "Budget for December ads is REJECTED")
    r = await eng.run()
    assert r.new_messages == 0 and sum(c.edited for c in r.chats) == 1
    assert r.summaries_written == 1
    assert "REJECTED" in llm.calls[-1][2]
    assert count(eng.store) == 4


async def test_secrets_are_masked_before_llm(tg, llm, make_engine):
    tg.post(-100, "Login for staging: anna@corp.com password: Hunter2!, card 4111 1111 1111 1111")
    eng = make_engine()
    await eng.run()
    t = llm.calls[0][2]
    assert "anna@corp.com" not in t and "Hunter2" not in t and "4111" not in t
    assert "[EMAIL]" in t and "[SECRET]" in t and "[CARD]" in t
    # the local DB keeps the original (it is the user's own data, stored owner-only)
    assert "anna@corp.com" in eng.store.recent_messages(-100, 1)[0]["text"]


async def test_markdown_export_written(tg, llm, make_engine, tmp_path):
    seed(tg)
    eng = make_engine()
    await eng.run()
    files = list((tmp_path / "exports").rglob("*.md"))
    assert len(files) == 1
    body = files[0].read_text()
    assert "Team" in body and "TL;DR" in body


async def test_untracked_chat_is_not_synced(tg, llm, make_engine):
    seed(tg)
    seed(tg, 42, ["private stuff"])
    eng = make_engine()
    eng.store.upsert_chat(tg.chats[42], tracked=False)
    await eng.run()
    assert eng.store.stored_ids(42) == set()


async def test_run_log_records_every_run(tg, llm, make_engine):
    seed(tg)
    eng = make_engine()
    await eng.run("cli")
    await eng.run("scheduled")
    runs = eng.store.runs()
    assert [r["status"] for r in runs] == ["ok", "ok"]
    assert [r["new_messages"] for r in runs] == [0, 4]


async def test_run_started_during_held_lock_is_skipped(tg, llm, make_engine):
    """Same scenario as step 3 of scripts/demo.sh."""
    seed(tg)
    a, b = make_engine(), make_engine()
    task_a = asyncio.create_task(a.run("a", hold_lock_seconds=0.3))
    await asyncio.sleep(0.1)
    rb = await b.run("b")
    ra = await task_a
    assert ra.status == "ok" and rb.status == "skipped"
    assert count(a.store) == 4


async def test_ctrl_c_during_summary_is_logged_and_resumed(tg, llm, make_engine):
    """Ctrl+C while the model is thinking: the run is logged as cancelled, the day
    stays pending, and the next sync writes the summary once."""
    seed(tg)
    eng = make_engine()
    real = llm.summarize

    async def hang(*a):
        await asyncio.sleep(3600)

    llm.summarize = hang
    task = asyncio.create_task(eng.run())
    await asyncio.sleep(0.2)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    assert eng.store.runs(1)[0]["status"] == "cancelled"
    assert len(eng.store.dirty_days()) == 1

    llm.summarize = real
    r = await eng.run()
    assert r.status == "ok" and r.summaries_written == 1 and r.new_messages == 0
    assert eng.store.dirty_days() == []
