"""Typed, validated application settings."""

from __future__ import annotations

from datetime import time
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator


class _Frozen(BaseModel):
    """Base for immutable models that reject unknown keys (catches config typos)."""

    model_config = ConfigDict(frozen=True, extra="forbid")


class Secrets(BaseModel):
    """Secrets and endpoints read from the environment / `.env` file."""

    model_config = ConfigDict(frozen=True, extra="ignore", populate_by_name=False)

    hotel_api_base_url: str = Field(alias="HOTEL_API_BASE_URL", min_length=1)
    hotel_api_key: SecretStr = Field(alias="HOTEL_API_KEY", min_length=1)
    ollama_base_url: str = Field(alias="OLLAMA_BASE_URL", min_length=1)
    ollama_api_key: SecretStr = Field(alias="OLLAMA_API_KEY", min_length=1)

    @field_validator("hotel_api_base_url", "ollama_base_url")
    @classmethod
    def _validate_url(cls, value: str) -> str:
        """Require an http(s) URL and drop any trailing slash."""
        if not value.startswith(("http://", "https://")):
            raise ValueError("must start with http:// or https://")
        return value.rstrip("/")


class LlmSettings(_Frozen):
    """Ollama model tunables."""

    model: str = Field(min_length=1)
    timeout_seconds: float = Field(gt=0)
    max_tokens: int = Field(gt=0)


class SlaSettings(_Frozen):
    """Service-level values from the hotel brief, in minutes (cleaner_count is a count)."""

    clean_deadline_minutes: int = Field(gt=0)
    message_reply_minutes: int = Field(gt=0)
    safety_reply_minutes: int = Field(gt=0)
    repair_deadline_minutes: int = Field(gt=0)
    cleaner_count: int = Field(gt=0)
    clean_duration_minutes: int = Field(gt=0)
    repair_duration_minutes: int = Field(gt=0)
    arrival_wait_minutes: int = Field(gt=0)


class HotelDay(_Frozen):
    """Opening and closing time of the simulated hotel day."""

    start: time
    end: time

    @model_validator(mode="after")
    def _check_order(self) -> HotelDay:
        if self.start >= self.end:
            raise ValueError("start must be earlier than end")
        return self


class EventLoopSettings(_Frozen):
    """Cadences of the Sub-Task 9 event loop (the poll interval itself is top-level)."""

    status_check_every_polls: int = Field(gt=0)  # GET /status once per this many polls
    housekeeping_interval_seconds: float = Field(gt=0)  # idle-time scheduler/retry pass
    reconcile_hotel_minutes: int = Field(gt=0)  # re-fetch /rooms + /bookings this often (hotel time)
    reconcile_fallback_seconds: float = Field(gt=0)  # real-time interval while the ratio is unknown


class ServerSettings(_Frozen):
    """Bind address of the FastAPI/uvicorn server."""

    host: str = Field(min_length=1)
    port: int = Field(ge=1, le=65535)


class Settings(_Frozen):
    """Complete application settings: `configurations.json` merged with secrets."""

    server: ServerSettings
    poll_interval_seconds: float = Field(gt=0)
    event_loop: EventLoopSettings
    rate_limit_per_second: int = Field(ge=1, le=5)
    llm: LlmSettings
    db_path: Path
    log_dir: Path
    log_level: str
    sla: SlaSettings
    hotel_day: HotelDay
    secrets: Secrets

    @field_validator("log_level")
    @classmethod
    def _validate_log_level(cls, value: str) -> str:
        level = value.upper()
        if level not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
            raise ValueError("must be one of DEBUG, INFO, WARNING, ERROR, CRITICAL")
        return level
