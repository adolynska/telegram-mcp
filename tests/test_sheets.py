"""Tasks, deadlines and the Google Sheet / CSV export: no duplicates on repeated,
skipped or double runs, hand edits kept, failures retried."""
from __future__ import annotations

import asyncio
import csv
import json
from datetime import date, timedelta

import httpx
import pytest

from conftest import FakeSheets
from tg_brain.deadlines import resolve_deadline
from tg_brain.sheets import (CHAT_LOG, TASKS, CsvExporter, GoogleSheets, Plan, SheetExporter, SheetsError,
                             plan_tab, spreadsheet_id_from, summary_sections)
from tg_brain.tasks import NOTE_NO_OWNER, normalize_tasks, parse_json_tasks

TUE = date(2026, 12, 15)  # a Tuesday


@pytest.mark.parametrize("words,expected", [
    ("два дні", "2026-12-17"),           # her rule: counted from the message date
    ("«два дні»", "2026-12-17"),
    ("через 3 дні", "2026-12-18"),
    ("2 робочі дні", "2026-12-17"),
    ("сьогодні ввечері", "2026-12-15"),
    ("завтра", "2026-12-16"),
    ("післязавтра", "2026-12-17"),
    ("до середи", "2026-12-16"),
    ("до четверга", "2026-12-17"),
    ("до п'ятниці", "2026-12-18"),
    ("наступного вівторка", "2026-12-22"),
    ("в понеділок", "2026-12-21"),
    ("за тиждень", "2026-12-22"),
    ("до кінця тижня", "2026-12-18"),
    ("до 5 січня", "2027-01-05"),
    ("до 25 декабря", "2026-12-25"),
    ("by Friday", "2026-12-18"),
    ("next Thursday", "2026-12-24"),
    ("20.12", "2026-12-20"),
    ("2027-01-10", "2027-01-10"),
])
def test_deadline_words_to_date(words, expected):
    assert resolve_deadline(words, TUE).isoformat() == expected


@pytest.mark.parametrize("words", ["asap", "кілька днів", "", None, "коли буде час"])
def test_unclear_deadline_stays_empty(words):
    assert resolve_deadline(words, TUE) is None


def test_relative_deadline_does_not_depend_on_sync_day():
    # the same message synced a week later still gives the same date
    assert resolve_deadline("два дні", date(2026, 12, 15)) == date(2026, 12, 17)


def test_normalize_tasks():
    raw = parse_json_tasks('```json\n{"tasks": ['
                           '{"task": "Find two reviewers", "owner": null, "deadline_text": "два дні",'
                           ' "deadline_date": "2026-12-20", "source_message_id": 7, "status": "open"},'
                           '{"task": "Find two reviewers", "owner": "Marie", "source_message_id": 7},'
                           '{"task": "Ship push texts", "owner": "Anna", "deadline_text": "ASAP-ish",'
                           ' "deadline_date": "2026-12-19", "source_message_id": 999},'
                           '{"task": "Write FAQ", "owner": "Owner not set", "source_message_id": 8, "status": "done"}'
                           ']}\n```')
    tasks = normalize_tasks(raw, -100, "2026-12-15", {7, 8})
    assert len(tasks) == 3  # the repeated task is dropped
    t1, t2, t3 = tasks
    assert t1["deadline_date"] == "2026-12-17"  # code wins over the model's 2026-12-20
    assert t1["task_id"] == "-100:2026-12-15:m7"
    assert NOTE_NO_OWNER in t1["note"] and "15.12" in t1["note"]
    assert t2["deadline_date"] == "2026-12-19"  # words not understood: the model's date is the fallback
    assert t2["task_id"].startswith("-100:2026-12-15:h")  # unknown message id -> stable text hash
    assert normalize_tasks(raw, -100, "2026-12-15", {7, 8})[1]["task_id"] == t2["task_id"]
    assert t3["owner"] == "" and t3["status"] == "Зроблено" and "Немає дедлайну" in t3["note"]


def test_summary_sections():
    sec = summary_sections("**TL;DR**\nRelease next week.\n\n**Decisions**\n- Paywall from ep. 10\n"
                           "- Ten episodes a day\n\n**Open questions**\n* Who pays for dubbing?")
    assert sec["tl;dr"] == "Release next week."
    assert sec["decisions"] == "• Paywall from ep. 10\n• Ten episodes a day"
    assert sec["open questions"] == "• Who pays for dubbing?"


def test_spreadsheet_id_from_url():
    url = "https://docs.google.com/spreadsheets/d/1AbC_d-9/edit#gid=0"
    assert spreadsheet_id_from(url) == "1AbC_d-9" and spreadsheet_id_from(" 1AbC ") == "1AbC"


# ---------------------------------------------------------------- end to end with a fake sheet
CHAT = [
    "Release of the new series is on Monday",
    "@task Find two US reviewers for the English dub; Marie; два дні",
    "@task Prepare 15 ad creatives; ; до четверга",
    "ok",
]


@pytest.fixture
def sheet():
    return FakeSheets()


@pytest.fixture
def engine(make_engine, sheet, tmp_path):
    return make_engine(exporters=[CsvExporter(tmp_path / "exports"), SheetExporter(sheet, "sheet-1")])


def rows(sheet, tab):
    return [r for r in sheet.body(tab)]


async def test_sheet_filled_and_rerun_adds_nothing(tg, engine, sheet):
    for t in CHAT:
        tg.post(-100, t)
    r1 = await engine.run()
    assert r1.status == "ok" and r1.tasks_found == 2
    assert len(rows(sheet, CHAT_LOG)) == 1 and len(rows(sheet, TASKS)) == 2
    task = {r[1]: r for r in rows(sheet, TASKS)}
    reviewers = task["Find two US reviewers for the English dub"]
    assert reviewers[2] == "Marie" and reviewers[4] == "два дні"
    msg_day = date.fromisoformat(reviewers[5])
    assert reviewers[3] == (msg_day + timedelta(days=2)).isoformat()  # counted from the message date
    assert task["Prepare 15 ad creatives"][7].startswith("Немає відповідального")

    snapshot = json.dumps(sheet.data, default=str)
    r2 = await engine.run()  # repeated run, nothing new
    assert r2.new_messages == 0
    assert r2.exports["google_sheet"] == "nothing changed"
    assert json.dumps(sheet.data, default=str) == snapshot

    r3 = await engine.export_now()  # even a forced full export changes nothing
    st = r3.exports["google_sheet"]
    assert st["chat_log"]["added"] == st["task_tracker"]["added"] == 0
    assert st["task_tracker"]["updated"] == 0 and st["task_tracker"]["unchanged"] == 2
    assert json.dumps(sheet.data, default=str) == snapshot
    report = await SheetExporter(sheet, "sheet-1").check(engine.store)
    assert report[TASKS] == {"rows_with_id": 2, "in_database": 2, "duplicate_ids": 0, "rows_added_by_hand": 0}


async def test_new_message_updates_its_day_without_duplicates(tg, engine, sheet):
    for t in CHAT:
        tg.post(-100, t)
    await engine.run()
    tg.post(-100, "@task Send the push texts for review; Anna; завтра")
    r = await engine.run()
    assert r.new_messages == 1
    st = r.exports["google_sheet"]
    assert st["task_tracker"]["added"] == 1 and st["task_tracker"]["removed"] == 0
    assert st["chat_log"]["added"] == 0 and st["chat_log"]["updated"] == 1  # same chat-day row, updated
    assert len(rows(sheet, TASKS)) == 3 and len(rows(sheet, CHAT_LOG)) == 1


async def test_double_run_writes_once(tg, make_engine, sheet, tmp_path):
    for t in CHAT:
        tg.post(-100, t)
    tg.delay = 0.02
    exporters = [SheetExporter(sheet, "sheet-1")]
    a = make_engine(exporters=exporters)
    b = make_engine(exporters=exporters)
    ra, rb = await asyncio.gather(a.run("A"), b.run("B"))
    assert sorted([ra.status, rb.status]) == ["ok", "skipped"]
    assert len(rows(sheet, TASKS)) == 2 and sheet.applies == 2  # one write per tab, once


async def test_hand_edits_in_the_sheet_are_kept(tg, engine, sheet):
    for t in CHAT:
        tg.post(-100, t)
    await engine.run()
    body = sheet.data[TASKS]
    i = next(n for n, r in enumerate(body) if r[1] == "Prepare 15 ad creatives")
    body[i][2] = "Olena"          # a person filled in the owner
    body[i][6] = "Зроблено"       # and closed the task
    j = next(n for n, r in enumerate(body) if r[1].startswith("Find two"))
    body[j][7] = "Asked Marie in DM"
    engine.store.mark_recent_days_dirty("2000-01-01")
    engine.store.conn.execute("UPDATE summaries SET source_hash='old'")  # force a re-summary
    await engine.run()
    after = {r[1]: r for r in sheet.body(TASKS)}
    creatives = after["Prepare 15 ad creatives"]
    assert creatives[2] == "Olena" and creatives[6] == "Зроблено"
    assert NOTE_NO_OWNER not in creatives[7]  # the owner is known now, so the note drops it
    assert after["Find two US reviewers for the English dub"][7] == "Asked Marie in DM"
    assert len(after) == 2


async def test_rows_added_by_hand_are_left_alone_and_copied_ids_cleaned(tg, engine, sheet):
    for t in CHAT:
        tg.post(-100, t)
    await engine.run()
    body = sheet.data[TASKS]
    body.append(["Team", "My own note", "", "", "", "", "Відкрита", "", ""])  # no ID: added by hand
    body.append(list(body[1]))                                              # a copied row: same ID
    r = await engine.export_now()
    assert r.exports["google_sheet"]["task_tracker"]["removed"] == 1
    titles = [row[1] for row in sheet.body(TASKS)]
    assert "My own note" in titles and len(titles) == 3


async def test_sheet_failure_is_retried_next_run_without_duplicates(tg, engine, sheet):
    for t in CHAT:
        tg.post(-100, t)
    sheet.fail = True
    r1 = await engine.run()
    assert r1.status == "partial" and "error" in r1.exports["google_sheet"]
    assert engine.store.meta("export_pending") == "1"  # not forgotten
    sheet.fail = False
    r2 = await engine.run()
    assert r2.status == "ok" and r2.new_messages == 0
    assert len(rows(sheet, TASKS)) == 2 and engine.store.meta("export_pending") == "0"


async def test_llm_failure_keeps_day_pending_and_writes_nothing(tg, llm, engine, sheet):
    for t in CHAT:
        tg.post(-100, t)
    llm.fail = True
    r = await engine.run()
    assert r.summaries_failed == 1 and engine.store.tasks() == []
    llm.fail = False
    await engine.run()
    assert len(engine.store.tasks()) == 2 and len(rows(sheet, TASKS)) == 2


async def test_csv_export(tg, engine, tmp_path):
    for t in CHAT:
        tg.post(-100, t)
    await engine.run()
    with open(tmp_path / "exports" / "task_tracker.csv", encoding="utf-8-sig") as f:
        data = list(csv.reader(f))
    assert data[0][:3] == ["Чат", "Задача", "Відповідальний"] and len(data) == 3


def test_plan_is_empty_when_sheet_matches():
    desired = [["Team", "Do X", "Anna", "2026-12-17", "два дні", "2026-12-15", "Відкрита", "", "id1"]]
    current = [[str(v) for v in desired[0]]]
    written = {("id1", "owner"): "Anna", ("id1", "deadline"): "2026-12-17",
               ("id1", "status"): "Відкрита", ("id1", "note"): ""}
    p = plan_tab(current, desired, {2: "owner", 3: "deadline", 6: "status", 7: "note"}, written)
    assert (p.updates, p.deletes, p.appends, p.unchanged) == ({}, [], [], 1)


# ---------------------------------------------------------------- the real REST client, offline
async def test_google_client_writes_raw_values(monkeypatch, tmp_path):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={})

    real = httpx.AsyncClient
    monkeypatch.setattr("tg_brain.sheets.httpx.AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    g = GoogleSheets("sheet-1", tmp_path / "key.json")

    async def token():
        return "t"

    monkeypatch.setattr(g, "_token", token)
    plan = Plan(updates={2: ["=IMPORTXML(\"http://x\")", "a"]}, deletes=[5, 3], appends=[["b", "c"]])
    await g.apply("Task tracker", 7, plan)
    upd, dele, app = seen
    assert json.loads(upd.content)["valueInputOption"] == "RAW"  # chat text never becomes a formula
    assert [r["deleteDimension"]["range"]["startIndex"] for r in json.loads(dele.content)["requests"]] == [5, 3]
    assert app.url.params["valueInputOption"] == "RAW" and app.url.params["insertDataOption"] == "INSERT_ROWS"


async def test_google_client_explains_missing_share(monkeypatch, tmp_path):
    real = httpx.AsyncClient
    monkeypatch.setattr("tg_brain.sheets.httpx.AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(lambda r: httpx.Response(403, json={})), **kw))
    g = GoogleSheets("sheet-1", tmp_path / "key.json")
    g.service_account_email = "bot@proj.iam.gserviceaccount.com"

    async def token():
        return "t"

    monkeypatch.setattr(g, "_token", token)
    with pytest.raises(SheetsError, match="share it with bot@proj.iam.gserviceaccount.com"):
        await g.tabs()


async def test_missing_key_file_is_a_clear_error(tmp_path):
    with pytest.raises(SheetsError, match="Service account key not found"):
        await GoogleSheets("sheet-1", tmp_path / "nope.json").tabs()


