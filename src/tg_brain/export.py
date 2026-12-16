"""Human-readable mirror of the summaries: one Markdown file per chat per day.

SQLite is the source of truth; these files are regenerated from it, so they are
always safe to delete. Open the folder in Obsidian / any editor to browse.
"""
from __future__ import annotations

import re
from pathlib import Path


def _slug(title: str, chat_id: int) -> str:
    s = re.sub(r"[^\w\- ]+", "", title, flags=re.UNICODE).strip().replace(" ", "-")[:60]
    return f"{s or 'chat'}_{abs(chat_id)}"


def write_day(export_dir: Path, chat_id: int, title: str, day: str, summary: str,
              signal: int, noise: int, model: str) -> Path:
    folder = export_dir / _slug(title, chat_id)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{day}.md"
    body = (
        f"---\nchat: {title}\nchat_id: {chat_id}\ndate: {day}\n"
        f"messages_summarised: {signal}\nmessages_filtered_as_noise: {noise}\nmodel: {model}\n---\n\n"
        f"# {title} - {day}\n\n{summary.strip()}\n"
    )
    tmp = path.with_suffix(".md.tmp")
    tmp.write_text(body, encoding="utf-8")
    tmp.replace(path)  # atomic: a reader never sees a half-written file
    return path
