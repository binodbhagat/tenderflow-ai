"""Application configuration loaded from environment variables."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _load_dotenv_file(env_path: Path) -> None:
    """Load simple KEY=VALUE lines from .env if not already present in os.environ."""
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and (key not in os.environ or not os.environ[key]):
            os.environ[key] = val


@dataclass(frozen=True)
class Settings:
    root_dir: Path
    data_dir: Path
    files_dir: Path
    golden_dir: Path
    exports_dir: Path
    backups_dir: Path
    db_path: Path
    rules_dir: Path
    schemas_dir: Path
    openai_api_key: str
    openai_base_url: str
    openai_model_fast: str
    openai_model_strong: str
    openai_vision_model: str
    openai_monthly_cap_usd: float
    subprocess_default_ram_mb: int
    subprocess_heavy_ram_mb: int
    subprocess_default_timeout_sec: int
    app_host: str
    app_port: int

    def ensure_dirs(self) -> None:
        for path in (
            self.data_dir,
            self.files_dir,
            self.golden_dir,
            self.exports_dir,
            self.backups_dir,
        ):
            path.mkdir(parents=True, exist_ok=True)


def get_settings(root_dir: Path | None = None) -> Settings:
    root = (root_dir or Path.cwd()).resolve()
    _load_dotenv_file(root / ".env")

    data_rel = os.environ.get("TENDER_DATA_DIR", "data")
    data_dir = Path(data_rel)
    if not data_dir.is_absolute():
        data_dir = (root / data_dir).resolve()

    db_rel = os.environ.get("TENDER_DB_PATH", str(data_dir / "tenders.db"))
    db_path = Path(db_rel)
    if not db_path.is_absolute():
        db_path = (root / db_path).resolve()

    return Settings(
        root_dir=root,
        data_dir=data_dir,
        files_dir=data_dir / "files",
        golden_dir=data_dir / "golden",
        exports_dir=data_dir / "exports",
        backups_dir=root / "backups",
        db_path=db_path,
        rules_dir=root / "rules",
        schemas_dir=root / "schemas",
        openai_api_key=os.environ.get("OPENAI_API_KEY", ""),
        openai_base_url=os.environ.get("OPENAI_BASE_URL", ""),
        openai_model_fast=os.environ.get("OPENAI_MODEL_FAST", "gpt-4o-mini"),
        openai_model_strong=os.environ.get("OPENAI_MODEL_STRONG", "gpt-4o"),
        openai_vision_model=os.environ.get("OPENAI_VISION_MODEL", "gpt-4o-mini"),
        openai_monthly_cap_usd=float(os.environ.get("OPENAI_MONTHLY_CAP_USD", "20.00")),
        subprocess_default_ram_mb=int(os.environ.get("SUBPROCESS_DEFAULT_RAM_MB", "2048")),
        subprocess_heavy_ram_mb=int(os.environ.get("SUBPROCESS_HEAVY_RAM_MB", "4096")),
        subprocess_default_timeout_sec=int(os.environ.get("SUBPROCESS_DEFAULT_TIMEOUT_SEC", "120")),
        app_host=os.environ.get("APP_HOST", "127.0.0.1"),
        app_port=int(os.environ.get("APP_PORT", "8000")),
    )
