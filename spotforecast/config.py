"""Settings read from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_ARCHIVE_DATASETS = (245, 246, 247, 248, 165, 166)


class ConfigError(ValueError):
    """Raised when an environment variable has an invalid value."""


def env_int(env: dict[str, str], name: str, default: int, minimum: int = 0) -> int:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from exc
    if value < minimum:
        raise ConfigError(f"{name} must be >= {minimum}, got {value}")
    return value


def _datasets(env: dict[str, str]) -> tuple[int, ...]:
    raw = env.get("ARCHIVE_DATASETS", "").strip()
    if not raw:
        return DEFAULT_ARCHIVE_DATASETS
    try:
        ids = tuple(int(part) for part in raw.split(",") if part.strip())
    except ValueError as exc:
        raise ConfigError(f"ARCHIVE_DATASETS must be comma separated integers, got {raw!r}") from exc
    if not ids:
        raise ConfigError("ARCHIVE_DATASETS is empty")
    return ids


@dataclass(frozen=True)
class ArchiverSettings:
    fingrid_api_key: str = field(repr=False)
    archive_dir: Path
    datasets: tuple[int, ...] = DEFAULT_ARCHIVE_DATASETS
    interval_minutes: int = 15
    lookback_hours: int = 2
    lookahead_hours: int = 96
    retention_days: int = 0
    fingrid_base_url: str = "https://data.fingrid.fi/api"

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> ArchiverSettings:
        # An empty value (e.g. ${VAR:-} in docker-compose.yml) means "not set".
        env = {k: v for k, v in (os.environ if env is None else env).items() if v.strip()}
        key = env.get("FINGRID_API_KEY", "").strip()
        if not key:
            raise ConfigError("FINGRID_API_KEY is not set; copy .env.example to .env and add your key")
        return cls(
            fingrid_api_key=key,
            archive_dir=Path(env.get("ARCHIVE_DIR", "/data/archive")),
            datasets=_datasets(env),
            interval_minutes=env_int(env, "ARCHIVE_INTERVAL_MINUTES", 15, minimum=1),
            lookback_hours=env_int(env, "ARCHIVE_LOOKBACK_HOURS", 2),
            lookahead_hours=env_int(env, "ARCHIVE_LOOKAHEAD_HOURS", 96, minimum=1),
            retention_days=env_int(env, "ARCHIVE_RETENTION_DAYS", 0),
            fingrid_base_url=env.get("FINGRID_BASE_URL", "https://data.fingrid.fi/api").rstrip("/"),
        )
