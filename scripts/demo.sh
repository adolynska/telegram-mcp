#!/usr/bin/env bash
# End-to-end demo: first sync, re-run (nothing new, sheet unchanged), forced export
# (rows matched by ID, nothing added), a double run at the same time, integrity check
# against Telegram and the Google Sheet, then the tasks and summaries.
# Output is printed and saved to demo.log (sync lines carry counts only; the last two
# sections print tasks and summaries).
set -euo pipefail
cd "$(dirname "$0")/.."
LOG=demo.log
: > "$LOG"
step() { printf '\n===== %s =====\n' "$1" | tee -a "$LOG"; }
run() { uv run tgbrain "$@" 2>&1 | grep -v "UV_NATIVE_TLS" | tee -a "$LOG"; }

step "0. Before: database and sheet row counts"
run status
run sheet-check
step "1. Sync: fetches only messages newer than the cursor (+0 here if nothing was written since the last run)"
run sync
step "2. Re-run immediately: expect +0 new everywhere, no LLM calls, google_sheet: nothing changed"
run sync
step "3. Force a full rewrite of the sheet: rows are matched by ID, expect +0 added, 0 updated, 0 removed"
run export
step "4. Double run: B starts while A still holds the lock, so B is skipped"
# --hold-lock keeps A's lock for 8 s so the overlap is guaranteed on camera
( uv run tgbrain sync --hold-lock 8 2>&1 | grep -v "UV_NATIVE_TLS" | sed 's/^/[A] /' ) | tee -a "$LOG" &
sleep 3
( uv run tgbrain sync 2>&1 | grep -v "UV_NATIVE_TLS" | sed 's/^/[B] /' ) | tee -a "$LOG"
wait
step "5. Integrity: Telegram ids vs database, then sheet rows vs database (duplicate IDs must be 0)"
run verify
step "6. After: row counts, compare with step 0"
run status
run sheet-check
step "7. Tasks (what the Task tracker holds)"
run tasks 3
step "8. Daily summaries"
run summaries 3
echo; echo "Saved to $LOG"
