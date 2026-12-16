"""Wiring shared by the MCP server and the CLI."""
from __future__ import annotations

import logging
import sys

from .config import Settings, load_settings
from .llm import make_summarizer
from .sheets import make_exporters
from .storage import Store
from .sync import SyncEngine
from .telegram_source import TelegramSource


def setup_logging(settings: Settings) -> None:
    """Logs go to stderr (stdout is reserved for the MCP protocol) and to a file.
    Message text is never logged: only ids, counts and errors."""
    settings.ensure_dirs()
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    if not getattr(root, "_tgbrain_configured", False):
        err = logging.StreamHandler(sys.stderr)
        err.setFormatter(fmt)
        root.addHandler(err)
        fh = logging.FileHandler(settings.log_path, encoding="utf-8")
        fh.setFormatter(fmt)
        root.addHandler(fh)
        root._tgbrain_configured = True  # type: ignore[attr-defined]
    for noisy in ("telethon", "httpx", "google_genai", "mcp"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


class App:
    def __init__(self, settings: Settings | None = None):
        self.settings = settings or load_settings()
        self.settings.ensure_dirs()
        self.store = Store(self.settings.db_path, self.settings.tz)
        self.source = TelegramSource(self.settings)
        self.summarizer = make_summarizer(self.settings)
        self.engine = SyncEngine(
            store=self.store,
            source=self.source,
            summarizer=self.summarizer,
            lock_path=self.settings.lock_path,
            export_dir=self.settings.export_dir,
            backfill_days=self.settings.backfill_days,
            edit_lookback_hours=self.settings.edit_lookback_hours,
            redact_before_llm=self.settings.redact_before_llm,
            exporters=make_exporters(self.settings),
        )

    async def close(self) -> None:
        try:
            await self.source.disconnect()
        finally:
            self.store.close()
