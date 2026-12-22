"""Settings, read once from the environment."""
from __future__ import annotations

import os
import secrets
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    secret_key: str
    admin_email: str
    admin_password: str
    anthropic_api_key: str
    model: str
    daily_ask_limit: int
    secure_cookies: bool
    allow_fetch: bool
    auto_starter: bool = False  # fetch the starter set on the first start, when the library is empty

    @property
    def db_path(self) -> Path:
        return self.data_dir / "reguradar.db"

    @property
    def raw_dir(self) -> Path:
        return self.data_dir / "raw"

    @property
    def model_ready(self) -> bool:
        return bool(self.anthropic_api_key)


def _secret(data_dir: Path) -> str:
    """SECRET_KEY from the environment, else one kept on the data disk so sessions survive restarts."""
    value = os.environ.get("SECRET_KEY", "").strip()
    if len(value) >= 32:
        return value
    path = data_dir / "secret.key"
    if path.exists():
        return path.read_text().strip()
    value = secrets.token_urlsafe(48)
    path.write_text(value)
    path.chmod(0o600)
    return value


def load() -> Settings:
    data_dir = Path(os.environ.get("DATA_DIR", "./data")).resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "raw").mkdir(exist_ok=True)
    return Settings(
        data_dir=data_dir,
        secret_key=_secret(data_dir),
        admin_email=os.environ.get("ADMIN_EMAIL", "").strip().lower(),
        admin_password=os.environ.get("ADMIN_PASSWORD", ""),
        anthropic_api_key=os.environ.get("ANTHROPIC_API_KEY", "").strip(),
        model=os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-5-5").strip(),
        daily_ask_limit=int(os.environ.get("DAILY_ASK_LIMIT", "25")),
        secure_cookies=os.environ.get("SECURE_COOKIES", "true").lower() != "false",
        allow_fetch=os.environ.get("ALLOW_FETCH", "true").lower() != "false",
        auto_starter=os.environ.get("AUTO_STARTER", "true").lower() != "false",
    )
