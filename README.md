# Telegram MCP connector for a "second brain"

**Demo video:** [end-to-end run and re-run without duplicates](https://drive.google.com/file/d/1kt4LZWzLxYpvvF462KHGZaLqrDghQLNq/view). The output of the same script is in [`demo.log`](demo.log).

An MCP server that connects to your Telegram account (groups + DMs), lets an AI client browse chats and send messages, and keeps an **incremental, duplicate-free sync** of the chats you choose. For every chat and every day it produces a **short structured LLM summary** (TL;DR, decisions, open questions) and a **task list** (owner, deadline, status, what to clarify), and writes them to a **Google Sheet** that people can read and edit, with the same data in SQLite, CSV and Markdown.

- **MCP tools:** `list_chats`, `read_messages`, `send_message`, `track_chat`, `tracked_chats`, `sync_now`, `sync_status`, `get_summaries`, `get_tasks`
- **Readable storage:** a Google Sheet with two tabs, **Chat log** (one row per chat per day) and **Task tracker** (one row per task; rows with no owner or no deadline are highlighted). Every row has an ID, so repeated runs update rows instead of adding copies
- **Sync:** on command (`sync_now` / `tgbrain sync`) and periodically (built-in scheduler while the server runs, or cron)
- **Guarantees:** no duplicates, no gaps on repeated, skipped, interrupted or double runs, in the database **and in the sheet** (see [How the sync stays correct](#how-the-sync-stays-correct) and [How to see that nothing repeats](#how-to-see-that-nothing-repeats), proven by tests)
- **LLM:** Google Gemini via a free AI Studio key by default; swappable to any OpenAI-compatible endpoint (e.g. a local Ollama model) with one line in `.env`
- **Cost:** zero. Telegram API, SQLite, the Google Sheets API and the Gemini free tier are free.

---

## Contents
1. [Data flow](#data-flow)
2. [Setup on macOS, step by step](#setup-on-macos-step-by-step)
3. [Connect to Claude Desktop (or another MCP client)](#connect-to-claude-desktop-or-another-mcp-client)
4. [Demo: end-to-end run and re-run without duplicates](#demo-end-to-end-run-and-re-run-without-duplicates), including [How to see that nothing repeats](#how-to-see-that-nothing-repeats)
5. [How the sync stays correct](#how-the-sync-stays-correct)
6. [Decisions and trade-offs](#decisions-and-trade-offs)
7. [Secrets and sensitive data](#secrets-and-sensitive-data)
8. [Limitations](#limitations)
9. [Tests](#tests)
10. [Project layout](#project-layout)

---

## Data flow

```mermaid
flowchart LR
    subgraph Client["MCP client (Claude Desktop, Inspector, ...)"]
        U[User / agent]
    end
    subgraph Server["tgbrain MCP server (stdio)"]
        T[MCP tools]
        S[Scheduler<br/>every N min]
        L{{Sync lock<br/>flock}}
        E[Sync engine]
        N[Noise filter]
        R[Redaction<br/>emails, phones, cards, tokens]
        M[Summariser<br/>Gemini / OpenAI-compatible]
    end
    TG[(Telegram<br/>MTProto user API)]
    DB[(SQLite<br/>messages, cursors, dirty days,<br/>summaries, tasks, runs)]
    MD[/Markdown notes<br/>exports/chat/day.md/]
    D[Deadline rule in code<br/>words -> date from message date]
    X{{Export: match rows by ID<br/>update, append only new IDs}}
    GS[(Google Sheet<br/>Chat log + Task tracker)]
    CSV[/CSV: chat_log.csv,<br/>task_tracker.csv/]

    U -- list_chats / read_messages / send_message --> T
    T <--> TG
    U -- sync_now --> T --> L
    S --> L --> E
    E -- "fetch id > cursor, oldest first" --> TG
    E -- "batch + cursor + dirty days<br/>in ONE transaction" --> DB
    DB -- "dirty chat-days" --> N --> R --> M
    M -- "summary + tasks JSON" --> D
    D -- "summary + tasks + export needed<br/>in ONE transaction" --> DB
    DB --> MD
    DB --> X
    X -- "RAW values, read back first" --> GS
    X --> CSV
    GS -. "edits by people:<br/>owner, deadline, status, note" .-> X
    U -- get_summaries / get_tasks / sync_status --> T --> DB
```

One sync run:
1. Take the cross-process lock. If another run holds it, this run is **skipped** (logged), not queued: the next run will catch up anyway.
2. For each tracked chat, fetch messages with `id > cursor`, oldest first. The first time a chat is synced, only the last `BACKFILL_DAYS` days are fetched.
3. Store them in batches of 100. Each batch, the new cursor and the list of affected days are committed in one SQLite transaction.
4. Optionally re-read the last `EDIT_LOOKBACK_HOURS` hours to pick up edited messages.
5. For every chat-day marked dirty: drop noise, mask secrets, ask the LLM for a short structured note and for the day's tasks (as JSON). Skip the LLM if the day's input hash has not changed. Deadlines said in words ("два дні", "до п'ятниці") are turned into dates by code, counted from the date of the message. The summary, the tasks and an "export needed" flag are saved in one transaction, and only then is the dirty mark cleared.
6. Write/refresh the Markdown note for each updated day.
7. If anything changed: export. Read the sheet, match rows by the hidden ID column, update changed rows, append only IDs the sheet does not have, remove copies of the same ID. The same tables are written to `data/exports/*.csv`. The "export needed" flag is cleared only after every output succeeded, so a failed Google call is simply repeated next run.

---

## Setup on macOS, step by step

You need: a Mac, a Telegram account, a Google account. About 15 minutes.

### 1. Install `uv` (it also installs the right Python for you)
Open **Terminal** and run:
```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```
Close Terminal and open it again. Check: `uv --version`.

### 2. Get the code and create your `.env`
```bash
git clone https://github.com/adolynska/telegram-mcp.git
cd telegram-mcp
cp .env.example .env
uv sync                                    # installs dependencies into .venv
open -e .env                               # opens .env in TextEdit
```

### 3. Telegram API credentials (`TG_API_ID`, `TG_API_HASH`)
1. Go to <https://my.telegram.org> and sign in with your phone number (the code arrives in the Telegram app).
2. Open **API development tools**.
3. Fill in any **App title** and **Short name** (e.g. `second-brain-test`), platform **Desktop**, and create the app.
4. Copy **App api_id** into `TG_API_ID=` and **App api_hash** into `TG_API_HASH=` in `.env`. Save.

These two values identify the app, not your account, but keep them private anyway.

### 4. Free Gemini key (`GEMINI_API_KEY`)
1. Go to <https://aistudio.google.com/apikey>, sign in with Google, click **Create API key**. No card is needed for the free tier.
2. Paste it into `GEMINI_API_KEY=` in `.env`. Save.
3. Check it works and which models your key can use:
   ```bash
   uv run tgbrain check
   ```
   The default is `GEMINI_MODEL=gemini-3.5-flash-lite` (free tier, fast, enough for short summaries). `check` makes one real test call, because Google can list a model for a key and still refuse it (older models are closed to new users). If the call fails, it prints a one-line reason and the line to put into `.env`.

> Free-tier requests may be used by Google to improve its products. That is why the demo runs on **test chats**. For real work chats use a paid key or switch to a local model (`LLM_PROVIDER=openai_compat` + Ollama), so nothing leaves the machine.

### 5. Log in to Telegram (once)
```bash
uv run tgbrain login
```
Enter your phone in international format (`+380...`), then the code Telegram sends you, then your 2FA password if you have one. This creates `data/telegram.session`, which is equivalent to a logged-in device: it is created owner-only and is in `.gitignore`. You can revoke it any time in Telegram: **Settings → Devices**.

### 6. Choose which chats to sync
Nothing is synced until you choose:
```bash
uv run tgbrain chats                 # lists chats with their ids
uv run tgbrain chats team            # filter by title
uv run tgbrain track "Launch team" "Ops sync" 123456789
```
A chat can be given by id, `@username`, or (part of) its title.

Optional, for test chats: post a scripted work conversation (with deliberate noise and a fake password) into a test chat you own. It asks for `yes` before sending anything:
```bash
uv run tgbrain seed "Launch team" launch     # scripts: launch | ops | vendors
```
For a livelier demo, ask a friend to reply in the same chat.

### 7. Google Sheet (optional, recommended)
The program writes to the sheet as a **service account**: a robot Google account that has access only to the sheets you share with it. No browser login, works from cron, free. Without these steps everything still works and the same two tables are written to `data/exports/chat_log.csv` and `task_tracker.csv`.

**G1. Create a Google Cloud project.** Open <https://console.cloud.google.com/projectcreate>, name it e.g. `tg-second-brain`, click **Create**, and make sure it is selected at the top of the page. No billing account is needed.

**G2. Turn on the Google Sheets API.** Open <https://console.cloud.google.com/apis/library/sheets.googleapis.com> and click **Enable**.

**G3. Create the service account and its key.**
1. Open <https://console.cloud.google.com/iam-admin/serviceaccounts> → **Create service account**.
2. Name: `tgbrain`. Click **Create and continue**, skip the optional role and access steps, click **Done**.
3. Click the new account → **Keys** tab → **Add key → Create new key → JSON → Create**. A `.json` file downloads.
4. Move it into the project as `data/google-service-account.json`:
   ```bash
   mkdir -p data && mv ~/Downloads/<the-downloaded-file>.json data/google-service-account.json
   chmod 600 data/google-service-account.json
   ```
   This file is a password for the robot account. It lives in `data/`, which is gitignored, and `.gitignore` also blocks any `*service-account*.json`. Never commit or send it.

If your Google account is a work account and step 3 says key creation is disabled, your company blocks it; use a personal Google account for this.

**G4. Create the sheet and share it with the robot.**
1. Create an empty sheet: <https://sheets.new>. Name it e.g. `Telegram second brain`.
2. Copy the robot's email: it is in the JSON file as `client_email` and on the service accounts page (looks like `tgbrain@<project>.iam.gserviceaccount.com`).
3. In the sheet click **Share**, paste that email, choose **Editor**, untick "Notify people", click **Share**.

**G5. Tell the program which sheet to use and check.** Put the sheet's link (or just the id from it) into `.env`:
```
GOOGLE_SHEET_ID=https://docs.google.com/spreadsheets/d/<id>/edit
```
Then run `uv run tgbrain check`. The last line must say `Google Sheet OK: "<name>" ... writing as tgbrain@...`. If not, it says what to fix (key not found, API off, sheet not shared with the robot).

The first export creates the two tabs, freezes and formats the header, adds the status dropdown and the highlighting, and hides the ID column. Use an empty sheet: rows the program did not write (no ID) are left alone, but they will sit among the program's rows.

### 8. Run it
```bash
uv run tgbrain sync          # pull new messages, build summaries and tasks, update the sheet
uv run tgbrain summaries     # read daily summaries (last 7 days)
uv run tgbrain tasks         # tasks of the last 14 days, with what to clarify
uv run tgbrain status        # runs, cursors, duplicates (must be 0)
uv run tgbrain verify        # compare stored ids with Telegram (missing must be 0), then check the sheet
uv run tgbrain sheet-check   # rows in the sheet vs the database, duplicate IDs (must be 0)
uv run tgbrain export        # write the sheet and CSV again from the database (safe to repeat)
```
After upgrading from a version without tasks, run `uv run tgbrain resummarize` once: it rebuilds the last 7 days so their tasks are extracted.

Markdown notes appear in `data/exports/<chat>/<YYYY-MM-DD>.md` and the CSV tables in `data/exports/`.

### Periodic sync when no MCP client is open (optional)
The MCP server syncs every `SYNC_INTERVAL_MINUTES` while it runs. To sync even when Claude Desktop is closed, add a cron job (`crontab -e`):
```
*/15 * * * * cd /Users/<you>/telegram-mcp && /Users/<you>/.local/bin/uv run tgbrain sync >> data/cron.log 2>&1
```
Use cron for the hours when the MCP server is not running. If a cron run and a server run ever overlap, the lock makes the second one skip, but one Telegram session should not be kept connected by two processes for long, so don't run both on a tight schedule.

---

## Connect to Claude Desktop (or another MCP client)

1. Find the full path to `uv`: `which uv` (usually `/Users/<you>/.local/bin/uv`).
2. Claude Desktop → **Settings → Developer → Edit Config**. Put this into `claude_desktop_config.json` (use your paths):
   ```json
   {
     "mcpServers": {
       "telegram": {
         "command": "/Users/<you>/.local/bin/uv",
         "args": ["--directory", "/Users/<you>/telegram-mcp", "run", "tgbrain", "serve"]
       }
     }
   }
   ```
3. Quit and reopen Claude Desktop. The tools appear under the tools icon.
4. Try: *"List my Telegram chats"*, *"Track the Launch team chat and sync it"*, *"What was decided in Launch team today?"*, *"Which tasks have no owner?"*, *"Show sync status"*.

Any MCP client that can start a stdio server works the same way (command `uv`, args `--directory <repo> run tgbrain serve`). For debugging, the MCP Inspector (needs Node.js): `npx @modelcontextprotocol/inspector uv --directory <repo> run tgbrain serve`.

| Tool | What it does |
|---|---|
| `list_chats(limit, query)` | Chats with id, type, unread count, whether tracked |
| `read_messages(chat, limit)` | Latest messages, live from Telegram |
| `send_message(chat, text, reply_to_message_id)` | Sends **as you**. The tool description tells the agent to confirm text and recipient first |
| `track_chat(chat, tracked)` | Adds/removes a chat from sync |
| `tracked_chats()` | Tracked chats with cursor and last sync time |
| `sync_now(chat)` | Runs a sync (all tracked chats or one), returns counts |
| `sync_status(runs)` | Integrity report, pending days, recent runs, active LLM |
| `get_summaries(chat, days)` | Daily summaries, newest first |
| `get_tasks(chat, days, only_unclear)` | Tasks with owner, deadline date and the words used in the chat, status, what to clarify; `only_unclear=true` returns only tasks with no owner or no deadline |

---

## Demo: end-to-end run and re-run without duplicates

```bash
./scripts/demo.sh
```
It runs these steps and saves the output to [`demo.log`](demo.log). A recording of it is [here](https://drive.google.com/file/d/1kt4LZWzLxYpvvF462KHGZaLqrDghQLNq/view).

- **Step 0:** `status` and `sheet-check` before.
- **Step 1:** first `sync`: new messages, summaries and tasks written, rows added to the sheet.
- **Step 2:** an immediate re-run: `+0 new` for every chat, no LLM calls, `google_sheet: nothing changed`.
- **Step 3:** a forced `export`: every row is matched by its ID, so `+0 added, 0 updated, 0 removed`.
- **Step 4:** a double run. Run A holds the lock (`--hold-lock 8`, a demo-only flag), run B starts during it and prints `status=skipped`.
- **Step 5:** `verify`: every Telegram message id up to the cursor is in the DB (`missing=0`, `duplicates=0`), and the sheet has every row once (`duplicate IDs=0`, rows in sheet = rows in database).
- **Step 6:** `status` and `sheet-check` after, to compare with step 0.
- **Steps 7 and 8:** the tasks and the summaries.

Screen recording on a Mac: **Cmd+Shift+5**. Keep the Google Sheet open next to Terminal so the rows can be seen not changing.

### How to see that nothing repeats

This is point 3 of the task ("no duplicates and no lost data on repeated, skipped or double runs"). Each check has a number to look at:

| Check | Command | What proves it |
|---|---|---|
| Repeated run | `uv run tgbrain sync` twice | Second run: `new_messages=0`, every chat `+0 new`, `summaries_written=0`, `google_sheet: nothing changed`. Row count in the sheet is the same before and after |
| Forced rewrite of the sheet | `uv run tgbrain export` | `+0 added, 0 updated, 0 removed, N unchanged` on both tabs |
| Double run | `./scripts/demo.sh` step 4, or two terminals running `sync` at once | One run `status=ok`, the other `status=skipped`; the sheet changes once |
| Skipped runs | post a few messages, wait, then `sync` once | Only that chat shows `+N new`; Task tracker gains exactly the new tasks; the Chat log row for that chat and day is updated, not added again |
| Nothing lost, nothing doubled | `uv run tgbrain verify` | `missing=0`, `duplicates=0`, then `duplicate IDs=0` and rows in sheet = rows in database |
| A copied row in the sheet | copy a task row by hand, run `export` | `1 removed`: rows with the same ID are reduced to one; rows you add yourself (no ID) are left alone |

The last numbers are also in the sheet itself: the number of rows in each tab equals `in database` in `sheet-check`.

---

## How the sync stays correct

| Situation | What happens | Why nothing is duplicated or lost |
|---|---|---|
| **Repeated run** | Fetches `id > cursor`, which is empty | Cursor = last stored message id; message ids are monotonic within a chat |
| **Skipped runs** (laptop asleep, client closed) | Next run fetches everything since the cursor, in batches | No time windows: progress is tracked by id, not by "last 15 minutes" |
| **Run interrupted** (crash, network drop, FloodWait) | Committed batches stay, the rest is fetched next time | Messages + cursor + dirty days are written in **one transaction**, so the cursor never points past unsaved data |
| **Same batch fetched twice** | Second insert is a no-op | `PRIMARY KEY (chat_id, message_id)`; the store counts it as `duplicates_skipped` |
| **Two runs at once** (cron + MCP, double click) | Second run is skipped and logged as `skipped` | Non-blocking `flock` across processes + `asyncio.Lock` within the server. The OS releases `flock` if a process dies, so there are no stale locks |
| **LLM down / quota exceeded** | Messages are stored; the day stays in `dirty_days` | Dirty mark is cleared only after the summary is saved; retried next run |
| **LLM overloaded / hangs** (free Gemini at peak: 503 or no answer at all) | Each call is cut off after 90 s and retried up to 6 times with growing pauses; then the day stays pending | Same dirty mark: the summary is written on a later run, once |
| **Ctrl+C or crash mid-run** | Run logged as `cancelled`; days not summarised stay pending | Messages already stored are not fetched again; the next sync only finishes the summaries |
| **Only noise arrived** ("ok", sticker) | Day not re-summarised | Summary input hash is unchanged, so no LLM call |
| **Message edited** (within `EDIT_LOOKBACK_HOURS`) | Text updated, day re-summarised | Lookback re-read compares text; edited counts are reported |
| **Sheet written again** (re-run, forced export, retry) | Rows are updated in place, nothing appended | Every row has an ID (`chat:day` for the Chat log, `chat:day:m<message id>` for a task) and the export reads the sheet and matches by ID before writing |
| **New message on a day already in the sheet** | That day's Chat log row is updated; only new tasks are appended | Same IDs as before; a task's ID comes from the message it was said in, so it stays the same when the day is re-summarised |
| **Google unavailable / quota** | Run status `partial`, the error is printed; DB is up to date | The "export needed" flag stays on until every output succeeded; the next run writes the sheet, matched by ID, so the retry adds nothing twice |
| **A person edited the sheet** | Their owner, deadline, status and note are kept | The program remembers what it last wrote in those cells; a different value means a person changed it |

This is **at-least-once fetching plus idempotent storage**, which gives effectively exactly-once results. Every run is recorded in `sync_runs` with its counts, and `tgbrain verify` re-checks against Telegram.

---

## Decisions and trade-offs

**User account (MTProto via Telethon), not a bot.** Bots cannot read DMs or the history of groups they were not added to, and the task needs both. The cost: the session file is a full login, so it is protected like a password (see below).

**Cursor by message id, not by date.** Message ids are strictly increasing per chat, while dates can collide and depend on clocks. Combined with the single-transaction commit, this gives "no gaps" without any time-window bookkeeping. Edits are the one thing an id cursor cannot see, hence the lookback window.

**Skip instead of queue for concurrent runs.** A queued second run would do no extra work (the first one already fetches everything up to "now"), so skipping is simpler and cheaper. It is logged, so it is visible.

**Explicit allowlist of chats.** Only chats you `track` are read, stored and sent to an LLM. Privacy by default, and cheaper.

**Summaries per chat per local day, refreshed during the day.** Today's summary is rebuilt when new meaningful messages arrive, so it is always current. The trade-off is a few more LLM calls per day; noise-only updates do not trigger a call thanks to the input hash. Alternative: summarise only closed days (cheaper, but "today" would be empty).

**Rule-based noise filter before the LLM.** Service messages, stickers, GIFs, media without a caption, emoji-only and short acknowledgements in EN/UK/RU ("ok", "дякую", "+") are stored but never sent to the LLM. It is deterministic, free and testable. The LLM prompt additionally tells the model to ignore small talk. Noise counts are kept, so nothing disappears silently.

**Structured, short prompt.** Fixed sections (TL;DR, Decisions, Action items with owner and deadline, Open questions, Links), about 150 words, the chat's own language, `temperature=0.2`, "never invent owners or dates" (an owner only when someone took the task or was named). Tasks come from a second call that must return JSON, which code checks and normalises; if the JSON is broken twice, the day stays pending and is retried. Owners are written in their basic form ("Олено, зроби" gives "Олена"). Models sometimes drop a letter of another script into a word (a Hebrew letter inside a Ukrainian word was seen in testing); such an answer is asked again with the broken word named, and if it comes back broken again the word is put back from the chat text, so the day still completes. The transcript is wrapped in `<transcript>` tags and declared as data, which limits prompt injection from chat content. Very busy days are summarised in chunks and merged (map-reduce).

**SQLite as the source of truth, Markdown as the readable view.** SQLite gives transactions, a primary key and easy queries with no server to run. Markdown files (one per chat per day, with front matter) are human-readable and work in Obsidian; they are regenerated from the DB and written atomically. Notion was considered: it would add a second secret, rate limits and no transactions; it can be added later as another export target next to `export.py`.

**Google Sheet as the readable storage, with two tabs.** People read the results; a per-day table gets chaotic with many chats and days, so the sheet is split into a **Chat log** (what was discussed and decided, one row per chat per day) and a **Task tracker** (one row per task with owner, deadline, status and "what to clarify"; tasks with no owner or no deadline are highlighted so someone can ask). People can sort, filter and edit it, and share it with the team. SQLite stays the source of truth: the sheet can be rebuilt any time with `tgbrain export`.

**Sheet rows matched by ID, not appended.** Appending on every run is how sheets usually get duplicates. Here every row carries a hidden ID, and each export reads the sheet first, updates rows whose content changed, appends only new IDs and removes copies of an ID. So "run it again" is always safe. Rows without an ID were added by a person and are never touched.

**People's edits win.** Owner, deadline, status and the note can be changed in the sheet. The program stores what it last wrote in those cells and keeps any different value, so a status set to "Зроблено" by a person survives the next sync. When a person fills in a missing owner or deadline, the matching "missing" note is removed automatically. Text columns (task wording, summaries) always come from the chat.

**Deadlines counted in code, from the message date.** The LLM finds the task and copies the deadline words ("два дні", "до п'ятниці", "next Thursday"); code turns them into a date counted from the date the message was sent, not from the day of the sync. Code is deterministic and testable, and the same message gives the same date whenever it is processed. The words are kept next to the date. If the words cannot be turned into a date ("asap", "кілька днів"), the deadline stays empty and the note says what to clarify.

**Values written as plain text (RAW).** Chat text can contain `=`, so it is never written as a formula.

**Service account, not a Google login.** A robot account sees only the sheet shared with it, needs no browser and keeps working from cron. The trade-off is the five setup steps above. CSV files are always written too, so the program is useful without Google.

**Gemini free tier by default, provider swappable.** Zero cost for the test task. `LLM_PROVIDER=openai_compat` works with any OpenAI-compatible API, including a local Ollama model for fully private processing. `LLM_PROVIDER=none` keeps syncing and leaves days pending until a provider is configured.

**Bounded first backfill** (`BACKFILL_DAYS`, default 3). Tracking a chat with years of history should not trigger thousands of LLM calls.

**FloodWait handling.** Telethon sleeps automatically for waits up to 120 seconds; longer waits stop that chat for this run with the cursor intact, and other chats continue.

---

## Secrets and sensitive data

- **Secrets only in `.env`**, which is gitignored. `.env.example` documents the keys without values. API keys are never logged or printed (`check` only reports "set / missing").
- **Google service account key** (`data/google-service-account.json`) can write only to sheets shared with it. It is gitignored (also by the pattern `*service-account*.json`). If it leaks, delete the key on the service account's **Keys** tab and create a new one.
- **The Google Sheet** holds summaries and tasks, not raw messages. Masked values (`[EMAIL]`, `[PHONE]`, ...) stay masked there, because the summaries are built from masked text.
- **Telegram session** (`data/telegram.session`) is a full login: created with `0600` permissions inside a `0700` `data/` folder, gitignored. Revoke from Telegram → Settings → Devices if it leaks.
- **Local data** (DB, Markdown notes, logs) lives in `data/` with owner-only permissions and is gitignored.
- **Logs contain no message text**: only chat ids, counts, statuses and errors.
- **Masking before the LLM** (`REDACT_BEFORE_LLM=true`): emails, phone numbers, card numbers (Luhn-checked), IBANs, API keys and tokens, JWTs, and `password: ...` / `пароль: ...` values become `[EMAIL]`, `[PHONE]`, `[CARD]`, `[TOKEN]`, `[SECRET]`. The local DB keeps the original text, since it is your own data on your own disk.
- **Free-tier data use:** Google's free tier may use requests to improve its products, so only test chats should go through it. Use a paid key or a local model for real conversations.
- **`send_message` acts as you.** It is a separate tool with a description that tells the agent to confirm the exact text and recipient; MCP clients such as Claude Desktop also ask before running a tool.

---

## Limitations

- **Deleted messages** are not removed from the DB or summaries (Telegram does not expose deletions through history reads; it would need a live update listener).
- **Edits older than `EDIT_LOOKBACK_HOURS`** are not picked up.
- **Media content is not analysed**: photos, voice and video are represented only by their captions (voice transcription would be a natural next step).
- **Forum topics** in a group are summarised together as one chat.
- **Periodic sync needs a running process**: the MCP server's scheduler while the client is open, or cron otherwise.
- **Single user, single machine**: SQLite and a local session file. A multi-user service would need a server DB and an encrypted session store.
- **Redaction is regex-based**: it catches common formats, not every possible secret.
- **Free-tier quotas**: if the daily Gemini quota runs out, summaries wait and are completed on later runs; messages are never lost.
- **Tasks are per day**: a task mentioned again on another day becomes a second row (with its own date); a task closed in the chat on a later day is not closed automatically on the earlier row. Status in the sheet is set by people.
- **If a task disappears** from a re-summarised day (e.g. the message was edited), its row is removed from the sheet, together with any status a person set on it.
- **Chat log rows are rewritten** from the database; edits there are not kept (edit the Task tracker instead).
- **Deadline words**: common Ukrainian, Russian and English forms are understood (relative days and weeks, weekdays, "end of week/month", dates); anything else is left empty with a note to clarify.
- **Google Sheets limits**: one sheet holds up to 10 million cells, enough for years of daily rows; the free API quota is far above what one sync per 15 minutes needs.
- **LLM quality**: summaries can still be imperfect; low temperature, a fixed structure and "don't invent" rules reduce, but do not remove, that risk.

---

## Tests

```bash
uv sync --extra dev
uv run pytest -q
```
97 tests, no network needed (Telegram, the LLM and Google Sheets are replaced by fakes with fault injection):
- first run and re-run: no duplicates, no repeated LLM calls;
- only new messages are processed; only affected chat-days are re-summarised;
- crash after a partial batch: the cursor covers only committed batches, the re-run fills the gap exactly;
- skipped runs: 250 accumulated messages are picked up in one run;
- double run: two engines on the same DB at the same time, and two calls in one process: one `ok`, one `skipped`, exact counts;
- primary key blocks duplicates even if the lock were bypassed;
- LLM failure keeps the day pending and it is retried; no LLM configured keeps days pending;
- a model that hangs is cut off and retried; Ctrl+C mid-summary logs the run as cancelled and the next sync finishes the day;
- a garbled word in the model's answer (a letter of another script inside a Cyrillic word) makes the program ask again; if it stays garbled, the word is mended from the chat text;
- noise-only updates do not call the LLM; noise never reaches the LLM;
- bounded backfill; edits inside the lookback window update the summary;
- secrets masked before the LLM; untracked chats never synced; Markdown export; run log;
- **sheet:** sync then re-sync leaves the sheet byte-for-byte the same; a forced export gives `+0 added, 0 updated`; a new message adds exactly one task row and updates, not duplicates, the day's Chat log row; a double run writes the sheet once;
- **sheet:** people's edits to owner and status survive a re-summary, and the "no owner" note is removed; rows added by hand are left alone; a copied row is removed; a Google outage keeps the export pending and the retry adds nothing twice;
- **deadlines:** 20 phrasings in uk/ru/en ("два дні" from 15.12 is 17.12, "до п'ятниці", "next Thursday", "до 5 січня" in the next year, ...), unclear ones stay empty;
- the real Google client offline: values sent as RAW, rows deleted bottom-up, a missing share explained in one line;
- noise filter and redaction cases;
- Telethon objects mapped correctly (offline);
- the full MCP protocol in-process: list tools, track, sync, re-sync, status, summaries, tasks, send, read;
- `tgbrain check` makes a real test call and explains a refused or missing model in one line, with the fix.

---

## Project layout

```
src/tg_brain/
  server.py          MCP server: tools + periodic scheduler
  cli.py             tgbrain login | chats | track | sync | status | verify | summaries | tasks | export | sheet-check | check | seed | serve
  sync.py            sync engine: cursors, batches, lookback, dirty-day summaries
  storage.py         SQLite schema and atomic writes
  lock.py            cross-process non-blocking lock
  telegram_source.py Telethon adapter (user account)
  llm.py             Gemini / OpenAI-compatible summarisers, prompt, retries, chunking
  noise.py           noise filter
  redact.py          secret / PII masking
  export.py          Markdown notes
  tasks.py           task JSON from the LLM -> rows with stable IDs and "what to clarify"
  deadlines.py       deadline words -> date, counted from the message date (uk/ru/en)
  sheets.py          Google Sheet + CSV export, matched by row ID
  config.py, app.py, models.py, demo_seed.py
tests/               pytest suite with fake Telegram, fake LLM and fake Google Sheet
scripts/demo.sh      end-to-end demo with log
```
