"""Load and validate settings from `.env` and `configurations.json`."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from dotenv import dotenv_values
from pydantic import ValidationError

from hotel_agent.config.settings import Secrets, Settings

PROJECT_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_ENV_PATH = PROJECT_ROOT / ".env"
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "configurations.json"

_SECRET_KEYS = tuple(
    field.alias for field in Secrets.model_fields.values() if field.alias is not None
)


class ConfigError(Exception):
    """Raised when configuration is missing or invalid."""


def load_settings(
    env_path: Path = DEFAULT_ENV_PATH,
    config_path: Path = DEFAULT_CONFIG_PATH,
) -> Settings:
    """Merge `.env` (secrets) with `configurations.json` (tunables) and validate.

    Real environment variables take precedence over `.env`. Blank values count as missing.

    Raises:
        ConfigError: if a file is unreadable, or any required value is missing or invalid.
    """
    raw = _read_json(config_path)
    raw["secrets"] = _read_secrets(env_path)
    try:
        settings = Settings.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(_format_errors(exc)) from exc
    # Resolve the DB path against the project root so it does not depend on the cwd.
    return settings.model_copy(
        update={
            "db_path": PROJECT_ROOT / settings.db_path,
            "log_dir": PROJECT_ROOT / settings.log_dir,
        }
    )


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ConfigError(f"Configuration file not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise ConfigError(f"Invalid JSON in {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{path} must contain a JSON object")
    return data


def _read_secrets(env_path: Path) -> dict[str, str]:
    """Collect the secret keys from `.env` overlaid with the process environment."""
    merged = {**dotenv_values(env_path), **os.environ}
    return {key: merged[key] for key in _SECRET_KEYS if merged.get(key)}


def _format_errors(exc: ValidationError) -> str:
    lines = ["Invalid configuration:"]
    for error in exc.errors():
        location = ".".join(str(part) for part in error["loc"])
        message = "is required but missing or empty" if error["type"] == "missing" else error["msg"]
        lines.append(f"  - {location}: {message}")
    return "\n".join(lines)
