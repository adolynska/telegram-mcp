"""Readable outputs: a Google Sheet with two tabs, and the same two tables as CSV files.

  Chat log      one row per chat per day: counts, TL;DR, decisions, open questions
  Task tracker  one row per task: owner, deadline (date + words from the chat), status,
                what to clarify; rows with no owner or no deadline are highlighted

How duplicates are prevented
  * Every row carries an ID in the last (hidden) column: "chat:day" for the Chat log,
    "chat:day:message" for a task. The export reads the sheet, matches rows by ID and
    updates them in place; only IDs the sheet does not have yet are appended. Running
    the export twice therefore changes nothing the second time.
  * A row whose ID appears twice (e.g. someone copied it) is reduced to one.
  * Rows without an ID were added by a person and are never touched.

What a person edits stays
  Owner, deadline, status and "what to clarify" can be changed in the sheet. The program
  remembers what it last wrote into those cells; if the sheet now holds something else,
  a person changed it and that value is kept.

Values are written as RAW text, so chat content can never become a spreadsheet formula.
"""
from __future__ import annotations

import asyncio
import csv
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Protocol
from urllib.parse import quote

import httpx

from .storage import Store
from .tasks import NOTE_NO_DEADLINE, NOTE_NO_OWNER, STATUS_DONE, STATUSES

log = logging.getLogger(__name__)

CHAT_LOG = "Chat log"
TASKS = "Task tracker"
CHAT_LOG_HEADER = ["Дата", "Чат", "Корисних повідомлень", "Відсіяно як шум", "TL;DR", "Рішення",
                   "Відкриті питання", "Модель", "Оновлено", "ID"]
TASKS_HEADER = ["Чат", "Задача", "Відповідальний", "Дедлайн", "Дедлайн у чаті", "Дата розмови",
                "Статус", "Що уточнити", "ID"]
# Task columns a person may change in the sheet (index -> name used in sheet_written)
TASK_EDITABLE = {2: "owner", 3: "deadline", 6: "status", 7: "note"}
COL_WIDTHS = {
    CHAT_LOG: [95, 170, 100, 100, 280, 360, 260, 150, 130, 60],
    TASKS: [170, 340, 140, 100, 150, 110, 110, 260, 60],
}


class SheetsError(RuntimeError):
    pass


# ---------------------------------------------------------------- rows from the DB
_HEADING = re.compile(r"^\s*\*\*(.+?)\*\*\s*:?\s*(.*)$")


def summary_sections(text: str) -> dict[str, str]:
    """Split the LLM note into its sections; bullets become "• item" lines."""
    sections: dict[str, list[str]] = {}
    current = "tl;dr"
    for line in (text or "").splitlines():
        m = _HEADING.match(line)
        if m:
            current = m[1].strip().lower()
            line = m[2]
        line = line.strip()
        if not line:
            continue
        if line[:2] in ("- ", "* ", "• "):
            line = "• " + line[2:].strip()
        sections.setdefault(current, []).append(line)
    return {k: "\n".join(v) for k, v in sections.items()}


def _local(ts: str, tz) -> str:
    try:
        return datetime.fromisoformat(ts).astimezone(tz).strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return ts


def chat_log_rows(store: Store) -> list[list]:
    rows = []
    for r in sorted(store.summaries(), key=lambda r: (r["day"], r["title"])):
        sec = summary_sections(r["summary"])
        rows.append([
            r["day"], r["title"], r["signal_count"], r["noise_count"],
            sec.get("tl;dr", ""), sec.get("decisions", ""), sec.get("open questions", ""),
            r["model"], _local(r["updated_at"], store.tz), f"{r['chat_id']}:{r['day']}",
        ])
    return rows


def task_rows(store: Store) -> list[list]:
    return [
        [t["title"], t["task"], t["owner"], t["deadline_date"], t["deadline_text"], t["day"],
         t["status"], t["note"], t["task_id"]]
        for t in store.tasks()
    ]


# ---------------------------------------------------------------- reconcile (pure)
@dataclass
class Plan:
    updates: dict[int, list] = field(default_factory=dict)  # sheet row index (0 = header) -> values
    deletes: list[int] = field(default_factory=list)        # sheet row indexes, descending
    appends: list[list] = field(default_factory=list)
    unchanged: int = 0
    manual_rows: int = 0
    written: dict[tuple[str, str], str] = field(default_factory=dict)

    def stats(self) -> dict:
        return {"added": len(self.appends), "updated": len(self.updates), "removed": len(self.deletes),
                "unchanged": self.unchanged, "rows_added_by_hand_left_alone": self.manual_rows}


def _s(v) -> str:
    return "" if v is None else str(v)


def _fix_note(note: str, owner: str, deadline: str) -> str:
    parts = [p for p in note.split("; ") if p]
    if owner:
        parts = [p for p in parts if p != NOTE_NO_OWNER]
    if deadline:
        parts = [p for p in parts if p != NOTE_NO_DEADLINE and not p.startswith("Не вдалося визначити дату")]
    return "; ".join(parts)


def plan_tab(current: list[list[str]], desired: list[list], editable: dict[int, str] | None = None,
             written: dict[tuple[str, str], str] | None = None) -> Plan:
    """Compare the sheet (rows below the header) with what the DB says it should hold.
    The ID is the last column of `desired`."""
    editable = editable or {}
    written = written or {}
    width = len(desired[0]) if desired else (len(current[0]) if current else 0)
    plan = Plan()
    by_id: dict[str, int] = {}
    for i, row in enumerate(current, start=1):
        rid = row[width - 1].strip() if width and len(row) >= width else ""
        if not rid:
            if any(c.strip() for c in row):
                plan.manual_rows += 1
            continue
        if rid in by_id:
            plan.deletes.append(i)  # duplicate ID: keep the first row only
        else:
            by_id[rid] = i
    wanted = set()
    for row in desired:
        rid = _s(row[-1])
        wanted.add(rid)
        new = [_s(v) for v in row]
        if rid in by_id:
            cur = (current[by_id[rid] - 1] + [""] * width)[:width]
            kept: set[int] = set()
            for col, name in editable.items():
                last = written.get((rid, name))
                if cur[col] != "" and last is not None and cur[col] != last:
                    new[col] = cur[col]  # a person changed this cell: keep their value
                    kept.add(col)
            if 7 in editable and 7 not in kept:
                new[7] = _fix_note(new[7], new[2], new[3])  # e.g. owner filled in by hand
            for col, name in editable.items():
                plan.written[(rid, name)] = written[(rid, name)] if col in kept else new[col]
            if new != cur:
                plan.updates[by_id[rid]] = [_typed(v, o) for v, o in zip(new, row)]
            else:
                plan.unchanged += 1
        else:
            for col, name in editable.items():
                plan.written[(rid, name)] = new[col]
            plan.appends.append(list(row))
    plan.deletes += [i for rid, i in by_id.items() if rid not in wanted]
    plan.deletes = sorted(set(plan.deletes), reverse=True)
    return plan


def _typed(value: str, original):
    """Keep numbers as numbers when the value is the program's own."""
    return original if _s(original) == value else value


# ---------------------------------------------------------------- backends
class SheetBackend(Protocol):
    async def tabs(self) -> dict[str, int]: ...
    async def add_tab(self, title: str) -> int: ...
    async def read(self, title: str) -> list[list[str]]: ...
    async def write_header(self, title: str, sheet_id: int, header: list[str], fresh: bool) -> None: ...
    async def apply(self, title: str, sheet_id: int, plan: Plan) -> None: ...


class GoogleSheets:
    """Google Sheets REST API with a service account (no browser login, works in cron)."""

    SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]

    def __init__(self, spreadsheet_id: str, key_file: Path):
        self.spreadsheet_id = spreadsheet_id
        self.key_file = Path(key_file)
        self._creds = None
        self.service_account_email = ""
        self.title = ""

    @property
    def base(self) -> str:
        return f"https://sheets.googleapis.com/v4/spreadsheets/{self.spreadsheet_id}"

    async def _token(self) -> str:
        if self._creds is None:
            if not self.key_file.exists():
                raise SheetsError(f"Service account key not found at {self.key_file} (see README, Google Sheets setup).")
            from google.oauth2 import service_account

            try:
                self._creds = service_account.Credentials.from_service_account_file(str(self.key_file), scopes=self.SCOPES)
            except Exception as exc:  # wrong file, broken JSON, bad PEM
                raise SheetsError(f"{self.key_file.name} is not a valid service account key: download a new JSON key "
                                  f"(README step G3). Details: {str(exc)[:120]}") from None
            self.service_account_email = self._creds.service_account_email
        if not self._creds.valid:
            from google.auth.transport.requests import Request

            try:
                await asyncio.to_thread(self._creds.refresh, Request())
            except Exception as exc:
                raise SheetsError(f"Google rejected the service account key: {type(exc).__name__}: {str(exc)[:200]}") from None
        return self._creds.token

    async def _call(self, method: str, url: str, **kw) -> dict:
        headers = {"Authorization": f"Bearer {await self._token()}"}
        for attempt in range(4):
            async with httpx.AsyncClient(timeout=60) as http:
                r = await http.request(method, url, headers=headers, **kw)
            if r.status_code in (429, 500, 502, 503) and attempt < 3:
                await asyncio.sleep(2 * 2**attempt)
                continue
            break
        if r.status_code == 403:
            raise SheetsError(f"No access to the sheet: share it with {self.service_account_email} as Editor.")
        if r.status_code == 404:
            raise SheetsError("Sheet not found: check GOOGLE_SHEET_ID in .env.")
        if r.status_code >= 400:
            try:
                msg = r.json().get("error", {}).get("message", "")
            except ValueError:
                msg = r.text
            if "has not been used" in msg or "is disabled" in msg:
                raise SheetsError("Google Sheets API is off for this Google Cloud project: enable it (README step G2).")
            raise SheetsError(f"Google Sheets API {r.status_code}: {msg[:200]}")
        return r.json() if r.content else {}

    def _range(self, title: str, a1: str) -> str:
        return quote(f"'{title}'!{a1}", safe="")

    async def tabs(self) -> dict[str, int]:
        data = await self._call("GET", self.base, params={"fields": "properties.title,sheets.properties(sheetId,title)"})
        self.title = data.get("properties", {}).get("title", "")
        return {s["properties"]["title"]: s["properties"]["sheetId"] for s in data.get("sheets", [])}

    async def add_tab(self, title: str) -> int:
        data = await self._call("POST", self.base + ":batchUpdate",
                                json={"requests": [{"addSheet": {"properties": {"title": title}}}]})
        return data["replies"][0]["addSheet"]["properties"]["sheetId"]

    async def read(self, title: str) -> list[list[str]]:
        data = await self._call("GET", f"{self.base}/values/{self._range(title, 'A1:Z')}",
                                params={"valueRenderOption": "FORMATTED_VALUE"})
        return data.get("values", [])

    async def write_header(self, title: str, sheet_id: int, header: list[str], fresh: bool) -> None:
        await self._call("PUT", f"{self.base}/values/{self._range(title, 'A1')}",
                         params={"valueInputOption": "RAW"}, json={"values": [header]})
        if fresh:
            await self._call("POST", self.base + ":batchUpdate", json={"requests": _format_requests(title, sheet_id, header)})

    async def apply(self, title: str, sheet_id: int, plan: Plan) -> None:
        if plan.updates:
            data = [{"range": f"'{title}'!A{i + 1}", "values": [row]} for i, row in sorted(plan.updates.items())]
            await self._call("POST", f"{self.base}/values:batchUpdate",
                             json={"valueInputOption": "RAW", "data": data})
        if plan.deletes:  # bottom-up, so earlier indexes stay valid
            reqs = [{"deleteDimension": {"range": {"sheetId": sheet_id, "dimension": "ROWS",
                                                   "startIndex": i, "endIndex": i + 1}}} for i in plan.deletes]
            await self._call("POST", self.base + ":batchUpdate", json={"requests": reqs})
        if plan.appends:
            await self._call("POST", f"{self.base}/values/{self._range(title, 'A1')}:append",
                             params={"valueInputOption": "RAW", "insertDataOption": "INSERT_ROWS"},
                             json={"values": plan.appends})


def _rgb(r: float, g: float, b: float) -> dict:
    return {"rgbColor": {"red": r, "green": g, "blue": b}}


def _format_requests(title: str, sheet_id: int, header: list[str]) -> list[dict]:
    n = len(header)
    whole = {"sheetId": sheet_id, "startRowIndex": 1, "endRowIndex": 2000, "startColumnIndex": 0, "endColumnIndex": n - 1}
    reqs: list[dict] = [
        {"updateSheetProperties": {"properties": {"sheetId": sheet_id, "gridProperties": {
            "frozenRowCount": 1, "frozenColumnCount": 2 if title == CHAT_LOG else 0}},
            "fields": "gridProperties.frozenRowCount,gridProperties.frozenColumnCount"}},
        {"repeatCell": {"range": {"sheetId": sheet_id, "startRowIndex": 0, "endRowIndex": 1},
                        "cell": {"userEnteredFormat": {"textFormat": {"bold": True},
                                                       "backgroundColorStyle": _rgb(0.93, 0.93, 0.93),
                                                       "wrapStrategy": "WRAP", "verticalAlignment": "MIDDLE"}},
                        "fields": "userEnteredFormat(textFormat,backgroundColorStyle,wrapStrategy,verticalAlignment)"}},
        {"repeatCell": {"range": whole,
                        "cell": {"userEnteredFormat": {"wrapStrategy": "WRAP", "verticalAlignment": "TOP"}},
                        "fields": "userEnteredFormat(wrapStrategy,verticalAlignment)"}},
        {"updateDimensionProperties": {"range": {"sheetId": sheet_id, "dimension": "COLUMNS",
                                                 "startIndex": n - 1, "endIndex": n},
                                       "properties": {"hiddenByUser": True}, "fields": "hiddenByUser"}},
    ]
    for i, px in enumerate(COL_WIDTHS.get(title, [])[: n - 1]):
        reqs.append({"updateDimensionProperties": {"range": {"sheetId": sheet_id, "dimension": "COLUMNS",
                                                             "startIndex": i, "endIndex": i + 1},
                                                   "properties": {"pixelSize": px}, "fields": "pixelSize"}})
    if title == TASKS:
        reqs += [
            {"setDataValidation": {"range": {"sheetId": sheet_id, "startRowIndex": 1, "endRowIndex": 2000,
                                             "startColumnIndex": 6, "endColumnIndex": 7},
                                   "rule": {"condition": {"type": "ONE_OF_LIST",
                                                          "values": [{"userEnteredValue": s} for s in STATUSES]},
                                            "showCustomUi": True, "strict": False}}},
            {"addConditionalFormatRule": {"index": 0, "rule": {"ranges": [whole], "booleanRule": {
                "condition": {"type": "CUSTOM_FORMULA", "values": [{"userEnteredValue": f'=$G2="{STATUS_DONE}"'}]},
                "format": {"textFormat": {"strikethrough": True, "foregroundColorStyle": _rgb(0.6, 0.6, 0.6)}}}}}},
            {"addConditionalFormatRule": {"index": 1, "rule": {"ranges": [whole], "booleanRule": {
                "condition": {"type": "CUSTOM_FORMULA", "values": [{"userEnteredValue": '=AND($B2<>"",OR($C2="",$D2=""))'}]},
                "format": {"backgroundColorStyle": _rgb(1, 0.93, 0.75)}}}}},
        ]
    return reqs


# ---------------------------------------------------------------- exporters
class SheetExporter:
    name = "google_sheet"

    def __init__(self, backend: SheetBackend, spreadsheet_id: str):
        self.backend = backend
        self.spreadsheet_id = spreadsheet_id

    def needs_full_export(self, store: Store) -> bool:
        return store.meta("sheet_exported_to") != self.spreadsheet_id

    async def _tab(self, title: str, header: list[str]) -> tuple[int, list[list[str]]]:
        tabs = await self.backend.tabs()
        fresh = title not in tabs
        sheet_id = await self.backend.add_tab(title) if fresh else tabs[title]
        rows = [] if fresh else await self.backend.read(title)
        if not rows or rows[0] != header:
            # empty tab, a new one, or an older header: (re)write the header; format only once
            await self.backend.write_header(title, sheet_id, header, fresh or not rows)
            if rows:
                rows = [header] + rows[1:]
            else:
                rows = [header]
        return sheet_id, [(r + [""] * len(header))[: len(header)] for r in rows[1:]]

    async def export(self, store: Store) -> dict:
        out = {}
        written = store.sheet_written()
        sid, current = await self._tab(CHAT_LOG, CHAT_LOG_HEADER)
        plan = plan_tab(current, chat_log_rows(store))
        await self.backend.apply(CHAT_LOG, sid, plan)
        out["chat_log"] = plan.stats()
        sid, current = await self._tab(TASKS, TASKS_HEADER)
        plan = plan_tab(current, task_rows(store), TASK_EDITABLE, written)
        await self.backend.apply(TASKS, sid, plan)
        store.save_sheet_written(plan.written)
        out["task_tracker"] = plan.stats()
        store.set_meta("sheet_exported_to", self.spreadsheet_id)
        return out

    async def check(self, store: Store) -> dict:
        """Row counts and duplicate IDs as they are in the sheet now, against the DB."""
        tabs = await self.backend.tabs()
        report = {}
        for title, header, expected in ((CHAT_LOG, CHAT_LOG_HEADER, len(chat_log_rows(store))),
                                        (TASKS, TASKS_HEADER, len(store.tasks()))):
            rows = await self.backend.read(title) if title in tabs else []
            ids = [(r + [""] * len(header))[len(header) - 1] for r in rows[1:]]
            with_id = [i for i in ids if i]
            report[title] = {"rows_with_id": len(with_id), "in_database": expected,
                             "duplicate_ids": len(with_id) - len(set(with_id)),
                             "rows_added_by_hand": len(ids) - len(with_id)}
        return report


class CsvExporter:
    """Always on: the same two tables as CSV, regenerated from the DB (opens in Excel/Numbers)."""

    name = "csv"

    def __init__(self, export_dir: Path):
        self.export_dir = Path(export_dir)

    def needs_full_export(self, store: Store) -> bool:
        return not (self.export_dir / "task_tracker.csv").exists()

    async def export(self, store: Store) -> dict:
        self.export_dir.mkdir(parents=True, exist_ok=True)
        counts = {}
        for name, header, rows in (("chat_log.csv", CHAT_LOG_HEADER, chat_log_rows(store)),
                                   ("task_tracker.csv", TASKS_HEADER, task_rows(store))):
            path = self.export_dir / name
            tmp = path.with_suffix(".tmp")
            with open(tmp, "w", newline="", encoding="utf-8-sig") as f:
                w = csv.writer(f)
                w.writerow(header)
                w.writerows([[_s(v) for v in r] for r in rows])
            os.replace(tmp, path)
            counts[name] = len(rows)
        return counts


def spreadsheet_id_from(value: str | None) -> str:
    """Accept either the bare id or the whole sheet URL."""
    if not value:
        return ""
    m = re.search(r"/spreadsheets/d/([A-Za-z0-9_-]+)", value)
    return m[1] if m else value.strip()


def make_exporters(settings) -> list:
    exporters: list = [CsvExporter(settings.export_dir)]
    sid = spreadsheet_id_from(settings.google_sheet_id)
    if sid:
        exporters.append(SheetExporter(GoogleSheets(sid, settings.service_account_path), sid))
    return exporters

