"""Configuration loaded from environment / .env.

Secrets live only in .env (gitignored) and are never logged.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv


def _bool(value: str | None, default: bool) -> bool:
    if value is None or value == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _int(value: str | None, default: int) -> int:
    try:
        return int(value) if value not in (None, "") else default
    except ValueError:
        return default


@dataclass
class Settings:
    data_dir: Path
    tg_api_id: int | None = None
    tg_api_hash: str | None = field(default=None, repr=False)
    llm_provider: str = "gemini"
    gemini_api_key: str | None = field(default=None, repr=False)
    gemini_model: str = "gemini-3.5-flash-lite"
    openai_compat_base_url: str = "http://localhost:11434/v1"
    openai_compat_model: str = "llama3.1"
    openai_compat_api_key: str | None = field(default=None, repr=False)
    backfill_days: int = 3
    sync_interval_minutes: int = 15
    edit_lookback_hours: int = 6
    timezone: str = "Europe/Kyiv"
    redact_before_llm: bool = True
    google_sheet_id: str = ""               # id or full URL of the Google Sheet; empty = CSV only
    google_service_account_file: Path | None = None

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    @property
    def db_path(self) -> Path:
        return self.data_dir / "brain.sqlite3"

    @property
    def session_path(self) -> Path:
        # Telethon appends ".session"; this file is equivalent to a logged-in account.
        return self.data_dir / "telegram"

    @property
    def lock_path(self) -> Path:
        return self.data_dir / "sync.lock"

    @property
    def export_dir(self) -> Path:
        return self.data_dir / "exports"

    @property
    def log_path(self) -> Path:
        return self.data_dir / "tgbrain.log"

    @property
    def service_account_path(self) -> Path:
        return self.google_service_account_file or (self.data_dir / "google-service-account.json")

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.data_dir, 0o700)  # personal data: owner only
        except OSError:
            pass
        self.export_dir.mkdir(parents=True, exist_ok=True)


def load_settings(env_file: str | os.PathLike | None = None) -> Settings:
    project_root = Path(__file__).resolve().parents[2]
    load_dotenv(env_file or project_root / ".env", override=False)
    data_dir = Path(os.getenv("DATA_DIR", "./data"))
    if not data_dir.is_absolute():
        data_dir = (project_root / data_dir).resolve()
    api_id = os.getenv("TG_API_ID")
    sa = os.getenv("GOOGLE_SERVICE_ACCOUNT_FILE") or ""
    sa_path = None
    if sa:
        sa_path = Path(sa).expanduser()
        if not sa_path.is_absolute():
            sa_path = (project_root / sa_path).resolve()
    return Settings(
        data_dir=data_dir,
        tg_api_id=int(api_id) if api_id and api_id.strip().isdigit() else None,
        tg_api_hash=os.getenv("TG_API_HASH") or None,
        llm_provider=(os.getenv("LLM_PROVIDER") or "gemini").strip().lower(),
        gemini_api_key=os.getenv("GEMINI_API_KEY") or None,
        gemini_model=os.getenv("GEMINI_MODEL") or "gemini-3.5-flash-lite",
        openai_compat_base_url=os.getenv("OPENAI_COMPAT_BASE_URL") or "http://localhost:11434/v1",
        openai_compat_model=os.getenv("OPENAI_COMPAT_MODEL") or "llama3.1",
        openai_compat_api_key=os.getenv("OPENAI_COMPAT_API_KEY") or None,
        backfill_days=_int(os.getenv("BACKFILL_DAYS"), 3),
        sync_interval_minutes=_int(os.getenv("SYNC_INTERVAL_MINUTES"), 15),
        edit_lookback_hours=_int(os.getenv("EDIT_LOOKBACK_HOURS"), 6),
        timezone=os.getenv("TIMEZONE") or "Europe/Kyiv",
        redact_before_llm=_bool(os.getenv("REDACT_BEFORE_LLM"), True),
        google_sheet_id=(os.getenv("GOOGLE_SHEET_ID") or "").strip(),
        google_service_account_file=sa_path,
    )
