"""Application configuration loader supporting HA Add-on options and local dev."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_GEMINI_MODEL = "gemini-flash-lite-latest"
DEFAULT_PORT = 8099
DEFAULT_LOG_LEVEL = "info"
HA_OPTIONS_PATH = Path("/data/options.json")
HA_DATA_DIR = Path("/data")


@dataclass(slots=True)
class AppConfig:
    """Runtime configuration for Sorted."""

    supervisor_token: str = ""
    gemini_api_key: str = ""
    gemini_model: str = DEFAULT_GEMINI_MODEL
    timezone: str = ""
    notify_on_status_change: bool = True
    log_level: str = DEFAULT_LOG_LEVEL
    port: int = DEFAULT_PORT
    data_dir: Path = Path("local_data")

    @property
    def is_ha_mode(self) -> bool:
        return bool(self.supervisor_token)

    @property
    def db_path(self) -> Path:
        return self.data_dir / "sorted.db"


def _parse_bool(value: Any, default: bool = True) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    if value is None:
        return default
    return bool(value)


def _read_local_dotenv() -> dict[str, str]:
    """Read optional KEY=VALUE pairs from ./.env for local dev without extra deps."""
    dotenv_path = Path.cwd() / ".env"
    if not dotenv_path.is_file():
        return {}
    values: dict[str, str] = {}
    try:
        for raw_line in dotenv_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in {'"', "'"}:
                val = val[1:-1]
            if key:
                values[key] = val
    except OSError:
        return {}
    return values


def save_local_dotenv_values(
    updates: dict[str, str],
    dotenv_path: Path | None = None,
) -> Path:
    """Update or remove KEY=VALUE entries in local .env file (UTF-8, LF endings)."""
    target = dotenv_path or (Path.cwd() / ".env")
    existing_lines: list[str] = []
    if target.is_file():
        existing_lines = target.read_text(encoding="utf-8").splitlines()

    remaining = {k: v for k, v in updates.items()}
    new_lines: list[str] = []
    for raw_line in existing_lines:
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            new_lines.append(raw_line)
            continue
        key = stripped.split("=", 1)[0].strip()
        if key in remaining:
            val = remaining.pop(key)
            if val != "":
                new_lines.append(f"{key}={val}")
        else:
            new_lines.append(raw_line)

    for key, val in remaining.items():
        if val != "":
            new_lines.append(f"{key}={val}")

    content = ("\n".join(new_lines) + "\n") if new_lines else ""
    target.write_text(content, encoding="utf-8", newline="\n")
    return target


def load_config() -> AppConfig:
    """Load configuration from /data/options.json (HA OS) or environment variables."""
    supervisor_token = os.getenv("SUPERVISOR_TOKEN", "").strip()
    options: dict[str, Any] = {}
    dotenv: dict[str, str] = {}

    if HA_OPTIONS_PATH.is_file():
        try:
            raw = json.loads(HA_OPTIONS_PATH.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                options = raw
        except (OSError, json.JSONDecodeError):
            options = {}
    elif not supervisor_token:
        dotenv = _read_local_dotenv()

    def env(name: str) -> str:
        return os.getenv(name) if name in os.environ else dotenv.get(name, "")

    env_data_dir = env("SORTED_DATA_DIR").strip()
    if env_data_dir:
        data_dir = Path(env_data_dir)
    elif supervisor_token or HA_OPTIONS_PATH.is_file():
        data_dir = HA_DATA_DIR
    else:
        data_dir = Path("local_data")

    data_dir.mkdir(parents=True, exist_ok=True)

    port_raw = env("PORT") or env("INGRESS_PORT") or str(DEFAULT_PORT)
    try:
        port = int(port_raw)
    except ValueError:
        port = DEFAULT_PORT

    gemini_api_key = str(
        options.get("gemini_api_key") or env("GEMINI_API_KEY") or ""
    ).strip()
    gemini_model = str(
        options.get("gemini_model") or env("GEMINI_MODEL") or DEFAULT_GEMINI_MODEL
    ).strip()
    timezone_name = str(
        options.get("timezone") or env("SORTED_TZ") or ""
    ).strip()
    notify_on_status_change = _parse_bool(
        options.get("notify_on_status_change", env("NOTIFY_ON_STATUS_CHANGE") or None),
        default=True,
    )
    log_level = str(
        options.get("log_level") or env("LOG_LEVEL") or DEFAULT_LOG_LEVEL
    ).strip().lower()
    if log_level not in {"debug", "info", "warning", "error"}:
        log_level = DEFAULT_LOG_LEVEL

    return AppConfig(
        supervisor_token=supervisor_token,
        gemini_api_key=gemini_api_key,
        gemini_model=gemini_model,
        timezone=timezone_name,
        notify_on_status_change=notify_on_status_change,
        log_level=log_level,
        port=port,
        data_dir=data_dir,
    )
