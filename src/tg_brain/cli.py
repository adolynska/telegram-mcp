"""Command line: one-time login, setup helpers, and the same sync the MCP server runs
(handy for cron/launchd and for recording the demo).

    tgbrain login            # once: phone + code from Telegram (+ 2FA password if set)
    tgbrain chats [query]    # list chats with ids
    tgbrain track <chat>...  # choose chats to sync (id, @username or title)
    tgbrain sync             # run a sync now
    tgbrain status           # runs, cursors, integrity (duplicates must be 0)
    tgbrain verify           # compare stored ids with Telegram: missing must be 0
    tgbrain summaries [days] # print daily summaries
    tgbrain resummarize [days] # rebuild recent summaries after a prompt change
    tgbrain tasks [days]     # print tasks found in the chats (owner, deadline, what to clarify)
    tgbrain export           # write Chat log + Task tracker to CSV and the Google Sheet now
    tgbrain sheet-check      # rows in the Google Sheet vs the database, duplicate IDs must be 0
    tgbrain check            # check the LLM key, list usable models, check Google Sheet access
    tgbrain seed <chat> <launch|ops|vendors>  # optional: post a scripted demo conversation
    tgbrain serve            # MCP server over stdio (what Claude Desktop runs)
"""
from __future__ import annotations

import argparse
import asyncio
import json
from datetime import date, datetime, timedelta

from .config import load_settings


def _print(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2, default=str))


async def _login() -> None:
    from .telegram_source import TelegramSource

    s = load_settings()
    src = TelegramSource(s)
    await src.connect(require_login=False)
    await src.client.start()  # prompts for phone, login code and 2FA password in this terminal
    me = await src.client.get_me()
    print(f"Logged in as {me.first_name} (id {me.id}). Session saved in {s.data_dir}")
    await src.disconnect()


async def _with_app(fn):
    from .app import App, setup_logging

    s = load_settings()
    setup_logging(s)
    a = App(s)
    try:
        return await fn(a)
    finally:
        await a.close()


async def _chats(a, query):
    for d in await a.source.list_dialogs(limit=100, query=query):
        print(f"{d['chat_id']:>16}  {d['type']:<8} {d['title']}")


async def _track(a, chats, tracked):
    for c in chats:
        info = await a.source.resolve(c)
        a.store.upsert_chat(info, tracked=tracked)
        print(f"{'tracking' if tracked else 'not tracking'}: {info.title} ({info.chat_id})")


async def _sync(a, hold=0.0):
    r = await a.engine.run("cli", hold_lock_seconds=hold)
    d = r.as_dict()
    print(f"status={d['status']} new_messages={d['new_messages']} edited={d['edited_messages']} "
          f"duplicates_skipped={d['duplicates_skipped']} summaries_written={d['summaries_written']} "
          f"summaries_unchanged={d['summaries_unchanged_skipped_llm']} failed={d['summaries_failed_will_retry']} "
          f"tasks_found={d['tasks_found']}")
    for c in d["chats"]:
        err = f"  ERROR: {c['error']}" if c["error"] else ""
        print(f"  {c['title']}: +{c['new']} new, cursor {c['cursor_before']} -> {c['cursor_after']}{err}")
    _print_exports(d["exports"])
    if d["message"]:
        print(d["message"])


def _print_exports(exports: dict) -> None:
    for name, v in exports.items():
        if isinstance(v, str):
            print(f"  {name}: {v}")
        elif "error" in v:
            print(f"  {name}: ERROR {v['error']} (will retry on the next run)")
        elif name == "csv":
            print(f"  {name}: " + ", ".join(f"{k} {n} rows" for k, n in v.items()))
        else:
            parts = [f"{tab}: +{st['added']} added, {st['updated']} updated, {st['removed']} removed, "
                     f"{st['unchanged']} unchanged" for tab, st in v.items()]
            print(f"  {name}: " + "; ".join(parts))


async def _export(a):
    r = await a.engine.export_now()
    print(f"export: {r.status} {r.message}".rstrip())
    _print_exports(r.exports)


async def _tasks(a, days):
    since = (datetime.now(a.settings.tz).date() - timedelta(days=max(0, days - 1))).isoformat()
    rows = a.store.tasks(None, since)
    for t in rows:
        owner = t["owner"] or "—"
        dl = t["deadline_date"] or "—"
        said = f" (\"{t['deadline_text']}\")" if t["deadline_text"] else ""
        note = f"  ! {t['note']}" if t["note"] else ""
        print(f"[{t['status']}] {t['title']} | {t['task']} | {owner} | {dl}{said}{note}")
    print(f"{len(rows)} task(s) since {since}")


def _sheet_exporter(a):
    from .sheets import SheetExporter

    return next((e for e in a.engine.exporters if isinstance(e, SheetExporter)), None)


async def _sheet_check(a) -> bool:
    ex = _sheet_exporter(a)
    if ex is None:
        print("Google Sheet: not configured (GOOGLE_SHEET_ID is empty), CSV files only: "
              f"{a.settings.export_dir}")
        return True
    try:
        rep = await ex.check(a.store)
    except Exception as exc:
        print(f"Google Sheet FAILED: {_short_error(exc)}")
        return False
    ok = True
    for tab, r in rep.items():
        good = r["duplicate_ids"] == 0 and r["rows_with_id"] == r["in_database"]
        ok &= good
        print(f"  {tab}: rows in sheet={r['rows_with_id']} in database={r['in_database']} "
              f"duplicate IDs={r['duplicate_ids']} rows added by hand={r['rows_added_by_hand']}"
              f"{'' if good else '  <- run `uv run tgbrain export`'}")
    print(f"Google Sheet -> {'OK: every row once, nothing missing' if ok else 'PROBLEM'}")
    return ok


async def _status(a):
    rep = a.store.integrity_report()
    print(f"messages stored: {rep['total_messages']} | duplicate keys: {rep['duplicate_keys']} | "
          f"summaries: {rep['summaries']} | days pending summary: {rep['pending_summaries']}")
    for c in rep["chats"]:
        print(f"  {c['title']}: stored={c['stored']} signal={c['signal'] or 0} cursor={c['cursor']}")
    print("recent runs:")
    for r in a.store.runs(10):
        print(f"  #{r['run_id']} {r['started_at']} {r['trigger']:<9} {r['status']:<8} "
              f"new={r['new_messages']} edited={r['edited']} summaries={r['summaries']}")


async def _verify(a):
    """For each tracked chat: every Telegram message since the first stored one must be in the DB."""
    ok = True
    for chat in a.store.tracked_chats():
        stored = a.store.stored_ids(chat["chat_id"])
        if not stored:
            print(f"  {chat['title']}: nothing stored yet")
            continue
        first = a.store.conn.execute(
            "SELECT MIN(date_utc) FROM messages WHERE chat_id=?", (chat["chat_id"],)
        ).fetchone()[0]
        # Telegram's offset_date is exclusive, so step back one second to include the first stored message.
        since = datetime.fromisoformat(first) - timedelta(seconds=1)
        remote = await a.source.ids_since(chat["chat_id"], since)
        remote = {i for i in remote if i <= chat["last_message_id"]}  # up to the cursor
        missing = remote - stored
        ok &= not missing
        print(f"  {chat['title']}: telegram={len(remote)} stored={len(stored)} missing={len(missing)}")
    rep = a.store.integrity_report()
    print(f"duplicates={rep['duplicate_keys']}  ->  {'OK: no gaps, no duplicates' if ok and not rep['duplicate_keys'] else 'PROBLEM'}")
    if _sheet_exporter(a) is not None:
        await _sheet_check(a)


async def _resummarize(a, days):
    """Rebuild recent summaries, e.g. after the prompt changed. Days whose summary is
    already current (same messages, same prompt version) are skipped without an LLM call."""
    since = (datetime.now(a.settings.tz).date() - timedelta(days=max(0, days - 1))).isoformat()
    queued = a.store.mark_recent_days_dirty(since)
    print(f"queued {queued} chat-day(s) since {since} for re-summarising")
    await _sync(a)


async def _summaries(a, days):
    since = (datetime.now(a.settings.tz).date() - timedelta(days=max(0, days - 1))).isoformat()
    for r in a.store.summaries(None, since):
        print(f"\n=== {r['title']} | {r['day']} | {r['signal_count']} msgs, {r['noise_count']} noise | {r['model']}")
        print(r["summary"])


async def _check() -> None:
    """Checks the key, lists models, and makes one real test call: a model can be listed
    for a key and still be refused (e.g. retired for new users), so listing is not enough."""
    from .llm import make_summarizer

    s = load_settings()
    await _check_llm(s)
    print(f"Telegram credentials: {'set' if s.tg_api_id and s.tg_api_hash else 'MISSING'}; "
          f"session file: {'present' if (s.session_path.with_suffix('.session')).exists() else 'not yet (run login)'}")
    await _check_sheet(s)


async def _check_llm(s) -> None:
    from .llm import make_summarizer

    print(f"LLM_PROVIDER={s.llm_provider}")
    suggestion = None
    if s.llm_provider == "gemini":
        if not s.gemini_api_key:
            print("GEMINI_API_KEY is empty in .env")
            return
        from google import genai

        client = genai.Client(api_key=s.gemini_api_key)
        try:
            names = [m.name.removeprefix("models/") async for m in await client.aio.models.list()
                     if "generateContent" in (m.supported_actions or [])]
        except Exception as exc:
            print(f"Could not list models: {_short_error(exc)}")
            print("Check GEMINI_API_KEY in .env (create one at https://aistudio.google.com/apikey).")
            return
        flash = sorted(n for n in names if "flash" in n and "image" not in n)
        print("Text models listed for your key (flash):", ", ".join(flash) or "(none)")
        suggestion = next(
            (n for n in ("gemini-3.5-flash-lite", "gemini-3.5-flash") if n in names and n != s.gemini_model),
            None,
        )
        listed = s.gemini_model in names
        print(f"GEMINI_MODEL={s.gemini_model} -> {'listed' if listed else 'NOT listed for this key'}")
    summ = make_summarizer(s)
    if summ:
        try:
            out = await summ.summarize("Test", date.today().isoformat(),
                                       "#1 10:00 Anna: Let's ship the landing on Friday, Max owns copy.")
            print("Test summary OK:\n" + out)
        except Exception as exc:
            print(f"Test call with {summ.name} FAILED: {_short_error(exc)}")
            if suggestion:
                print(f"Fix: open .env and set GEMINI_MODEL={suggestion}, then run `uv run tgbrain check` again.")


async def _check_sheet(s) -> None:
    from .sheets import GoogleSheets, spreadsheet_id_from

    sid = spreadsheet_id_from(s.google_sheet_id)
    if not sid:
        print("Google Sheet: not configured (GOOGLE_SHEET_ID empty) -> results go to CSV files only")
        return
    key = s.service_account_path
    if not key.exists():
        print(f"Google Sheet: service account key NOT FOUND at {key}")
        return
    g = GoogleSheets(sid, key)
    try:
        tabs = await g.tabs()
        print(f"Google Sheet OK: \"{g.title}\" (tabs: {', '.join(tabs) or 'none'}), writing as {g.service_account_email}")
    except Exception as exc:
        print(f"Google Sheet FAILED: {_short_error(exc)}")


def _short_error(exc: BaseException) -> str:
    """One readable line instead of a traceback (no secrets: API errors don't echo the key)."""
    root = exc.__cause__ or exc
    msg = getattr(root, "message", None) or str(root)
    code = getattr(root, "code", None)
    return (f"{code} " if code else "") + " ".join(str(msg).split())[:300]


def main() -> None:
    p = argparse.ArgumentParser(prog="tgbrain", description="Telegram MCP second-brain connector")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("login")
    c = sub.add_parser("chats"); c.add_argument("query", nargs="?")
    t = sub.add_parser("track"); t.add_argument("chat", nargs="+")
    u = sub.add_parser("untrack"); u.add_argument("chat", nargs="+")
    sy = sub.add_parser("sync")
    sy.add_argument("--hold-lock", type=float, default=0.0, help="demo only: keep the lock N seconds after the run")
    sub.add_parser("status")
    sub.add_parser("verify")
    sm = sub.add_parser("summaries"); sm.add_argument("days", nargs="?", type=int, default=7)
    rs = sub.add_parser("resummarize"); rs.add_argument("days", nargs="?", type=int, default=7)
    tk = sub.add_parser("tasks"); tk.add_argument("days", nargs="?", type=int, default=14)
    sub.add_parser("export")
    sub.add_parser("sheet-check")
    sub.add_parser("check")
    sub.add_parser("serve")
    sd = sub.add_parser("seed"); sd.add_argument("chat"); sd.add_argument("script", choices=["launch", "ops", "vendors"])
    args = p.parse_args()

    if args.cmd == "serve":
        from .server import run
        run()
    elif args.cmd == "login":
        asyncio.run(_login())
    elif args.cmd == "check":
        asyncio.run(_check())
    elif args.cmd == "chats":
        asyncio.run(_with_app(lambda a: _chats(a, args.query)))
    elif args.cmd in ("track", "untrack"):
        asyncio.run(_with_app(lambda a: _track(a, args.chat, args.cmd == "track")))
    elif args.cmd == "sync":
        asyncio.run(_with_app(lambda a: _sync(a, args.hold_lock)))
    elif args.cmd == "status":
        asyncio.run(_with_app(_status))
    elif args.cmd == "verify":
        asyncio.run(_with_app(_verify))
    elif args.cmd == "seed":
        from .demo_seed import seed
        asyncio.run(_with_app(lambda a: seed(a.source, args.chat, args.script)))
    elif args.cmd == "summaries":
        asyncio.run(_with_app(lambda a: _summaries(a, args.days)))
    elif args.cmd == "tasks":
        asyncio.run(_with_app(lambda a: _tasks(a, args.days)))
    elif args.cmd == "export":
        asyncio.run(_with_app(_export))
    elif args.cmd == "sheet-check":
        asyncio.run(_with_app(_sheet_check))
    elif args.cmd == "resummarize":
        asyncio.run(_with_app(lambda a: _resummarize(a, args.days)))


if __name__ == "__main__":
    main()
