"""Configuration loader for the Hikvision ANPR Pushover webhook service."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent

_PLACEHOLDER_VALUES = frozenset({
    "",
    "your_pushover_token",
    "your_pushover_app_token",
    "your_pushover_user",
    "your_pushover_user_key",
    "changeme",
    "replace_me",
})

_BUILTIN_PUSHOVER_SOUNDS = frozenset({
    "pushover",
    "bike",
    "bugle",
    "cashregister",
    "classical",
    "cosmic",
    "falling",
    "gamelan",
    "incoming",
    "intermission",
    "magic",
    "mechanical",
    "pianobar",
    "siren",
    "spacealarm",
    "tugboat",
    "alien",
    "climb",
    "persistent",
    "echo",
    "updown",
    "vibrate",
    "none",
})


def _normalize_pushover_sound(raw: str) -> str:
    cleaned = raw.strip()
    if not cleaned:
        return ""
    lowered = cleaned.lower()
    return lowered if lowered in _BUILTIN_PUSHOVER_SOUNDS else cleaned


def _parse_int(name: str, default: int, min_val: int | None = None, max_val: int | None = None) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"Environment variable {name} must be an integer, got {raw!r}") from exc
    if min_val is not None and value < min_val:
        raise ValueError(f"Environment variable {name} must be >= {min_val}, got {value}")
    if max_val is not None and value > max_val:
        raise ValueError(f"Environment variable {name} must be <= {max_val}, got {value}")
    return value


def _parse_float(name: str, default: float, min_val: float | None = None) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"Environment variable {name} must be a number, got {raw!r}") from exc
    if min_val is not None and value < min_val:
        raise ValueError(f"Environment variable {name} must be >= {min_val}, got {value}")
    return value


def _parse_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"Environment variable {name} must be a boolean, got {raw!r}")


def _parse_csv_set(raw: str, lowercase: bool = False) -> frozenset[str]:
    items = []
    for part in raw.split(","):
        cleaned = part.strip()
        if cleaned:
            items.append(cleaned.lower() if lowercase else cleaned)
    return frozenset(items)


def normalize_plate(raw: str, keep_wildcards: bool = False) -> str:
    """Normalize a license plate to uppercase alphanumeric characters (optionally keeping * and ?)."""
    allowed_wildcards = {"*", "?"} if keep_wildcards else set()
    return "".join(
        ch for ch in raw.strip().upper() if ch.isalnum() or ch in allowed_wildcards
    )


def _parse_plate_filters(raw: str) -> frozenset[str]:
    patterns = []
    for part in raw.split(","):
        normalized = normalize_plate(part, keep_wildcards=True)
        if normalized:
            patterns.append(normalized)
    return frozenset(patterns)


def _normalize_endpoint_path(raw: str) -> str:
    cleaned = raw.strip() or "/hikvision/event"
    if not cleaned.startswith("/"):
        cleaned = f"/{cleaned}"
    if len(cleaned) > 1:
        cleaned = cleaned.rstrip("/")
    return cleaned


def _resolve_path(raw: str, default_relative: str) -> Path:
    candidate = Path(raw.strip() or default_relative)
    if candidate.is_absolute():
        return candidate
    return (BASE_DIR / candidate).resolve()


@dataclass(frozen=True)
class Config:
    """Application settings loaded from environment variables and `.env`."""

    pushover_token: str
    pushover_user: str
    listen_host: str
    listen_port: int
    endpoint_path: str
    filter_directions: frozenset[str]
    cooldown_seconds: float
    pushover_priority: int
    allowed_camera_ips: frozenset[str]
    db_path: Path
    log_path: Path
    log_level: str
    pushover_timeout_seconds: float
    max_image_bytes: int
    use_waitress: bool
    flask_debug: bool
    trust_proxy_headers: bool = False
    filter_plates: frozenset[str] = frozenset()
    pushover_sound: str = ""

    @property
    def is_pushover_configured(self) -> bool:
        """Return True when both Pushover credentials look populated."""
        return (
            self.pushover_token.strip().lower() not in _PLACEHOLDER_VALUES
            and self.pushover_user.strip().lower() not in _PLACEHOLDER_VALUES
        )

    @classmethod
    def from_env(cls, env_path: Path | None = None) -> Config:
        """Load configuration from `.env` (if present) and process environment."""
        dotenv_target = env_path if env_path is not None else BASE_DIR / ".env"
        load_dotenv(dotenv_path=dotenv_target, override=False)

        return cls(
            pushover_token=os.getenv("PUSHOVER_TOKEN", "").strip(),
            pushover_user=os.getenv("PUSHOVER_USER", "").strip(),
            listen_host=os.getenv("LISTEN_HOST", "0.0.0.0").strip() or "0.0.0.0",
            listen_port=_parse_int("LISTEN_PORT", 8080, min_val=1, max_val=65535),
            endpoint_path=_normalize_endpoint_path(os.getenv("ENDPOINT_PATH", "/hikvision/event")),
            filter_directions=_parse_csv_set(os.getenv("FILTER_DIRECTION", ""), lowercase=True),
            cooldown_seconds=_parse_float("COOLDOWN_SECONDS", 5.0, min_val=0.0),
            pushover_priority=_parse_int("PUSHOVER_PRIORITY", 0, min_val=-2, max_val=2),
            allowed_camera_ips=_parse_csv_set(os.getenv("ALLOWED_CAMERA_IPS", ""), lowercase=False),
            db_path=_resolve_path(os.getenv("DB_PATH", ""), "data/events.db"),
            log_path=_resolve_path(os.getenv("LOG_FILE", ""), "logs/app.log"),
            log_level=(os.getenv("LOG_LEVEL", "INFO").strip() or "INFO").upper(),
            pushover_timeout_seconds=_parse_float("PUSHOVER_TIMEOUT_SECONDS", 15.0, min_val=1.0),
            max_image_bytes=_parse_int("MAX_IMAGE_BYTES", 2_621_440, min_val=1024),
            use_waitress=_parse_bool("USE_WAITRESS", True),
            flask_debug=_parse_bool("FLASK_DEBUG", False),
            trust_proxy_headers=_parse_bool("TRUST_PROXY_HEADERS", False),
            filter_plates=_parse_plate_filters(os.getenv("FILTER_PLATES", "")),
            pushover_sound=_normalize_pushover_sound(os.getenv("PUSHOVER_SOUND", "")),
        )
