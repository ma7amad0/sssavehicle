"""Hikvision ANPR Alarm Server webhook receiver with Pushover alerts and SQLite audit logging."""

from __future__ import annotations

import errno
import fnmatch
import ipaddress
import logging
import os
import sys
import threading
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.parser import BytesParser
from email.policy import default as email_default_policy
from io import BytesIO
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

import requests
from flask import Flask, Request, Response, jsonify, request
from waitress import serve

from config import Config, normalize_plate

PUSHOVER_API_URL = "https://api.pushover.net/1/messages.json"
JPEG_MAGIC = b"\xff\xd8\xff"

_FULL_SCENE_HINTS = (
    "detectionpicture",
    "vehiclepicture",
    "backgroundpicture",
    "scenepicture",
    "overview",
    "background",
    "vehicle",
    "full",
)
_PLATE_CROP_HINTS = (
    "licenseplatepicture",
    "platepicture",
    "licenseplate",
    "platecrop",
    "plate_crop",
    "crop",
)


@dataclass(frozen=True)
class ImageAttachment:
    """Binary image extracted from an incoming webhook request."""

    field_name: str
    filename: str
    content_type: str
    data: bytes


@dataclass(frozen=True)
class AnprEvent:
    """Normalized ANPR event fields extracted from Hikvision XML."""

    license_plate: str
    event_type: str
    direction: str
    vehicle_type: str
    region: str
    date_time: str
    channel_id: str
    camera_ip: str
    raw_ip_address: str = ""
    picture_types: dict[str, str] = field(default_factory=dict)

    @property
    def is_triggered(self) -> bool:
        """Return True when the XML represents an ANPR alert or carries a recognized plate."""
        if self.event_type.strip().upper() == "ANPR":
            return True
        normalized_plate = self.license_plate.strip().lower()
        return normalized_plate not in {"", "unknown", "none", "null", "-"}


def setup_logging(log_path: Path, log_level: str) -> logging.Logger:
    """Configure rotating file logging and console output."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("hikvision_anpr")
    numeric_level = getattr(logging, log_level.upper(), logging.INFO)
    logger.setLevel(numeric_level)
    logger.propagate = False

    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()

    formatter = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-8s | %(threadName)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    file_handler = RotatingFileHandler(
        filename=log_path,
        maxBytes=5 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    file_handler.setLevel(numeric_level)
    file_handler.setFormatter(formatter)

    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setLevel(numeric_level)
    console_handler.setFormatter(formatter)

    logger.addHandler(file_handler)
    logger.addHandler(console_handler)
    return logger


class EventDatabase:
    """Thread-safe SQLite store for ANPR events and Pushover delivery outcomes."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self):
        import sqlite3

        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("PRAGMA journal_mode=WAL;")
                conn.execute("PRAGMA synchronous=NORMAL;")
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS events (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        created_at TEXT NOT NULL,
                        timestamp TEXT NOT NULL,
                        plate TEXT NOT NULL,
                        direction TEXT NOT NULL,
                        vehicle_type TEXT NOT NULL,
                        region TEXT NOT NULL,
                        camera_ip TEXT NOT NULL,
                        pushover_status TEXT NOT NULL
                    );
                    """
                )
                conn.execute("CREATE INDEX IF NOT EXISTS idx_events_created_at ON events(created_at);")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_events_plate ON events(plate);")
                conn.commit()
            finally:
                conn.close()

    def insert_event(
        self,
        *,
        timestamp: str,
        plate: str,
        direction: str,
        vehicle_type: str,
        region: str,
        camera_ip: str,
        pushover_status: str,
    ) -> int:
        """Insert an event record and return its row ID."""
        created_at = datetime.now(timezone.utc).isoformat()
        with self._lock:
            conn = self._connect()
            try:
                cursor = conn.execute(
                    """
                    INSERT INTO events (
                        created_at, timestamp, plate, direction,
                        vehicle_type, region, camera_ip, pushover_status
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        created_at,
                        timestamp,
                        plate,
                        direction,
                        vehicle_type,
                        region,
                        camera_ip,
                        pushover_status,
                    ),
                )
                conn.commit()
                return int(cursor.lastrowid)
            finally:
                conn.close()

    def update_pushover_status(self, event_id: int, pushover_status: str) -> None:
        """Update the Pushover status for an existing event record."""
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    "UPDATE events SET pushover_status = ? WHERE id = ?",
                    (pushover_status, event_id),
                )
                conn.commit()
            finally:
                conn.close()

    def get_health_stats(self, recent_hours: int = 24) -> dict[str, Any]:
        """Return total and recent event counts plus most recent event timestamp."""
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=recent_hours)).isoformat()
        with self._lock:
            conn = self._connect()
            try:
                total_row = conn.execute("SELECT COUNT(*) AS cnt FROM events").fetchone()
                recent_row = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM events WHERE created_at >= ?",
                    (cutoff,),
                ).fetchone()
                last_row = conn.execute(
                    "SELECT timestamp, plate, pushover_status, created_at FROM events ORDER BY id DESC LIMIT 1"
                ).fetchone()
            finally:
                conn.close()

        return {
            "total_event_count": int(total_row["cnt"]) if total_row else 0,
            "recent_event_count": int(recent_row["cnt"]) if recent_row else 0,
            "recent_window_hours": recent_hours,
            "last_event": (
                {
                    "timestamp": last_row["timestamp"],
                    "plate": last_row["plate"],
                    "pushover_status": last_row["pushover_status"],
                    "recorded_at": last_row["created_at"],
                }
                if last_row
                else None
            ),
        }


class PlateCooldownTracker:
    """Thread-safe per-plate cooldown deduplicator using monotonic time."""

    def __init__(self, cooldown_seconds: float) -> None:
        self.cooldown_seconds = cooldown_seconds
        self._lock = threading.Lock()
        self._last_seen: dict[str, float] = {}

    def check_and_record(self, plate: str) -> tuple[bool, float]:
        """Return (allowed, remaining_seconds) and record timestamp when allowed."""
        if self.cooldown_seconds <= 0:
            return True, 0.0

        key = plate.strip().upper() or "UNKNOWN"
        now = time.monotonic()

        with self._lock:
            if len(self._last_seen) > 512:
                expired = [
                    k for k, ts in self._last_seen.items() if (now - ts) >= self.cooldown_seconds
                ]
                for k in expired:
                    del self._last_seen[k]

            prev = self._last_seen.get(key)
            if prev is not None:
                elapsed = now - prev
                if elapsed < self.cooldown_seconds:
                    return False, round(self.cooldown_seconds - elapsed, 2)

            self._last_seen[key] = now
            return True, 0.0


def normalize_ip(raw_ip: str | None) -> str:
    """Normalize peer IP addresses, unwrapping IPv4-mapped IPv6 addresses."""
    if not raw_ip:
        return ""
    cleaned = raw_ip.strip()
    try:
        parsed = ipaddress.ip_address(cleaned)
        if isinstance(parsed, ipaddress.IPv6Address) and parsed.ipv4_mapped is not None:
            return str(parsed.ipv4_mapped)
        return str(parsed)
    except ValueError:
        return cleaned


def get_client_ip(req: Request, trust_proxy_headers: bool) -> str:
    """Resolve camera IP, reading proxy headers only when enabled and peer is loopback."""
    peer_ip = normalize_ip(req.remote_addr)
    if trust_proxy_headers and peer_ip in {"127.0.0.1", "::1"}:
        real_ip = req.headers.get("X-Real-IP", "").strip()
        if real_ip:
            return normalize_ip(real_ip)
        forwarded_for = req.headers.get("X-Forwarded-For", "").strip()
        if forwarded_for:
            first_hop = forwarded_for.split(",", 1)[0].strip()
            if first_hop:
                return normalize_ip(first_hop)
    return peer_ip


def matches_plate_filter(plate: str, filter_patterns: frozenset[str]) -> bool:
    """Return True when no plate filter is configured or the normalized plate matches."""
    if not filter_patterns:
        return True
    if plate.strip().upper() == "UNKNOWN":
        return False
    normalized = normalize_plate(plate, keep_wildcards=False)
    if not normalized:
        return False
    for pattern in filter_patterns:
        if "*" in pattern or "?" in pattern:
            if fnmatch.fnmatchcase(normalized, pattern):
                return True
        elif normalized == pattern:
            return True
    return False


def _strip_namespace(tag: str) -> str:
    return tag.rsplit("}", 1)[1] if "}" in tag else tag


def _first_text(root: ET.Element, paths: list[str]) -> str:
    for path in paths:
        elem = root.find(path)
        if elem is not None and elem.text is not None:
            text = elem.text.strip()
            if text:
                return text
    return ""


def _looks_like_xml(payload: bytes) -> bool:
    stripped = payload.lstrip(b"\xef\xbb\xbf \t\r\n")
    return stripped.startswith(b"<?xml") or stripped.startswith(b"<")


def _is_jpeg_bytes(payload: bytes) -> bool:
    return payload.startswith(JPEG_MAGIC)


def _extract_from_multipart_bytes(raw_body: bytes, content_type: str) -> tuple[bytes | None, list[ImageAttachment]]:
    """Fallback multipart parser for multipart/mixed or non-standard Hikvision headers."""
    header_blob = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("latin-1", errors="replace")
    msg = BytesParser(policy=email_default_policy).parsebytes(header_blob + raw_body)

    xml_bytes: bytes | None = None
    images: list[ImageAttachment] = []

    if not msg.is_multipart():
        return xml_bytes, images

    for part in msg.walk():
        if part.is_multipart():
            continue
        payload = part.get_payload(decode=True)
        if not payload:
            continue

        part_ct = (part.get_content_type() or "").lower()
        filename = part.get_filename() or ""
        field_name = part.get_param("name", header="content-disposition") or filename or "part"
        lower_ident = f"{field_name} {filename}".lower()

        is_xml_part = (
            "xml" in part_ct
            or lower_ident.endswith(".xml")
            or "anpr.xml" in lower_ident
            or _looks_like_xml(payload)
        )
        if is_xml_part:
            if xml_bytes is None:
                xml_bytes = payload
            continue

        is_jpeg_part = (
            _is_jpeg_bytes(payload)
            or part_ct in {"image/jpeg", "image/jpg"}
            or filename.lower().endswith((".jpg", ".jpeg"))
        )
        if is_jpeg_part:
            images.append(
                ImageAttachment(
                    field_name=str(field_name),
                    filename=filename or f"{field_name}.jpg",
                    content_type=part_ct or "image/jpeg",
                    data=payload,
                )
            )

    return xml_bytes, images


def extract_payload_parts(req: Request) -> tuple[bytes | None, list[ImageAttachment]]:
    """Extract XML event payload and JPEG attachments from multipart or raw XML requests."""
    xml_bytes: bytes | None = None
    images: list[ImageAttachment] = []

    for field_name, storage in req.files.items():
        data = storage.read()
        if not data:
            continue
        filename = storage.filename or ""
        part_ct = (storage.mimetype or "").lower()

        is_xml_part = (
            "xml" in part_ct
            or filename.lower().endswith(".xml")
            or field_name.lower().endswith(".xml")
            or _looks_like_xml(data)
        )
        if is_xml_part:
            if xml_bytes is None:
                xml_bytes = data
            continue

        is_jpeg_part = (
            _is_jpeg_bytes(data)
            or part_ct in {"image/jpeg", "image/jpg"}
            or filename.lower().endswith((".jpg", ".jpeg"))
        )
        if is_jpeg_part:
            images.append(
                ImageAttachment(
                    field_name=field_name,
                    filename=filename or f"{field_name}.jpg",
                    content_type=part_ct or "image/jpeg",
                    data=data,
                )
            )

    if xml_bytes is None:
        for field_name, value in req.form.items():
            if not value:
                continue
            raw_val = value.encode("utf-8", errors="replace")
            if (
                "xml" in field_name.lower()
                or "anpr" in field_name.lower()
                or _looks_like_xml(raw_val)
            ):
                xml_bytes = raw_val
                break

    if xml_bytes is None and not images:
        raw_body = req.get_data()
        content_type = req.content_type or ""
        if content_type.lower().startswith("multipart/"):
            xml_bytes, images = _extract_from_multipart_bytes(raw_body, content_type)
        elif raw_body and _looks_like_xml(raw_body):
            xml_bytes = raw_body

    return xml_bytes, images


def parse_anpr_xml(xml_bytes: bytes, camera_ip: str) -> AnprEvent:
    """Parse Hikvision ANPR XML while stripping XML namespaces."""
    text = xml_bytes.decode("utf-8", errors="replace").lstrip("\ufeff \t\r\n")
    root = ET.fromstring(text)

    for elem in root.iter():
        elem.tag = _strip_namespace(elem.tag)

    event_type = _first_text(root, ["eventType", ".//eventType"])
    raw_plate = _first_text(
        root,
        [
            ".//ANPR/licensePlate",
            ".//licensePlate",
            ".//ANPR/originalLicensePlate",
            ".//originalLicensePlate",
            ".//ANPR/plateNumber",
            ".//plateNumber",
        ],
    )
    direction = _first_text(root, [".//ANPR/direction", ".//direction"])
    vehicle_type = _first_text(
        root,
        [
            ".//ANPR/vehicleType",
            ".//ANPR/vehicleInfo/vehicleType",
            ".//vehicleInfo/vehicleType",
            ".//vehicleType",
        ],
    )
    region = _first_text(
        root,
        [
            ".//ANPR/country",
            ".//country",
            ".//ANPR/countryName",
            ".//countryName",
            ".//ANPR/region",
            ".//region",
            ".//ANPR/plateRegion",
            ".//plateRegion",
        ],
    )
    date_time = _first_text(
        root,
        ["dateTime", ".//dateTime", ".//ANPR/dateTime", ".//captureTime"],
    ) or datetime.now().astimezone().isoformat(timespec="seconds")
    channel_id = _first_text(root, ["channelID", ".//channelID", "channelName", ".//channelName"]) or "1"
    raw_ip_address = _first_text(root, ["ipAddress", ".//ipAddress"])

    picture_types: dict[str, str] = {}
    for pic_info in root.findall(".//pictureInfoList/pictureInfo"):
        pic_name = _first_text(pic_info, ["fileName"]).lower()
        pic_type = _first_text(pic_info, ["type"]).lower()
        if pic_name and pic_type:
            picture_types[pic_name] = pic_type

    license_plate = raw_plate or ("UNKNOWN" if event_type.strip().upper() == "ANPR" else "")

    return AnprEvent(
        license_plate=license_plate,
        event_type=event_type,
        direction=direction,
        vehicle_type=vehicle_type,
        region=region,
        date_time=date_time,
        channel_id=channel_id,
        camera_ip=camera_ip,
        raw_ip_address=raw_ip_address,
        picture_types=picture_types,
    )


def select_best_snapshot(
    attachments: list[ImageAttachment],
    picture_types: dict[str, str],
) -> ImageAttachment | None:
    """Prefer full-scene/detection snapshots over cropped license plate images."""
    if not attachments:
        return None

    def score_image(img: ImageAttachment) -> tuple[int, int]:
        xml_type = picture_types.get(img.filename.lower()) or picture_types.get(img.field_name.lower()) or ""
        ident = f"{xml_type} {img.field_name} {img.filename}".lower()

        if any(hint in ident for hint in _PLATE_CROP_HINTS):
            tier = 1
        elif any(hint in ident for hint in _FULL_SCENE_HINTS):
            tier = 3
        elif "plate" in ident and "detection" not in ident and "vehicle" not in ident:
            tier = 1
        else:
            tier = 2

        return (tier, len(img.data))

    return max(attachments, key=score_image)


def prepare_jpeg_for_pushover(
    image_bytes: bytes,
    max_bytes: int,
    logger: logging.Logger,
) -> tuple[bytes | None, str | None]:
    """Compress oversized JPEG with Pillow if available, or reject attachment cleanly."""
    if len(image_bytes) <= max_bytes:
        return image_bytes, None

    try:
        from PIL import Image
    except ImportError:
        logger.warning(
            "Snapshot size (%d bytes) exceeds Pushover limit (%d bytes) and Pillow is not installed; "
            "sending notification without attachment.",
            len(image_bytes),
            max_bytes,
        )
        return None, "attachment_too_large"

    try:
        with Image.open(BytesIO(image_bytes)) as src:
            img = src.convert("RGB")
            orig_w, orig_h = img.size
            for scale in (1.0, 0.75, 0.5, 0.35):
                candidate = img if scale == 1.0 else img.resize(
                    (max(1, int(orig_w * scale)), max(1, int(orig_h * scale))),
                    Image.Resampling.LANCZOS,
                )
                for quality in (85, 70, 55, 40):
                    buf = BytesIO()
                    candidate.save(buf, format="JPEG", quality=quality, optimize=True)
                    compressed = buf.getvalue()
                    if len(compressed) <= max_bytes:
                        logger.info(
                            "Compressed snapshot from %d to %d bytes (scale=%.2f, quality=%d).",
                            len(image_bytes),
                            len(compressed),
                            scale,
                            quality,
                        )
                        return compressed, None
    except Exception as exc:
        logger.warning("Failed to compress oversized snapshot (%d bytes): %s", len(image_bytes), exc)
        return None, "attachment_compress_failed"

    logger.warning(
        "Snapshot (%d bytes) still exceeds %d bytes after compression; sending without attachment.",
        len(image_bytes),
        max_bytes,
    )
    return None, "attachment_too_large"


class PushoverNotifier:
    """Background Pushover client with bounded concurrency and persistent HTTP sessions."""

    def __init__(self, config: Config, db: EventDatabase, logger: logging.Logger) -> None:
        self.config = config
        self.db = db
        self.logger = logger
        self._thread_local = threading.local()
        # Pushover recommends at most 2 concurrent TCP connections from a single client IP.
        self._executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="pushover")

    def _get_session(self) -> requests.Session:
        session = getattr(self._thread_local, "session", None)
        if session is None:
            session = requests.Session()
            self._thread_local.session = session
        return session

    def enqueue(self, event_id: int, event: AnprEvent, snapshot: ImageAttachment | None) -> None:
        """Queue a Pushover delivery without blocking the camera webhook response."""
        self._executor.submit(self._deliver_safe, event_id, event, snapshot)

    def wait_for_idle(self) -> None:
        """Drain queued notifications during graceful shutdown or tests."""
        self._executor.shutdown(wait=True)

    def _deliver_safe(self, event_id: int, event: AnprEvent, snapshot: ImageAttachment | None) -> None:
        try:
            status = self._deliver(event, snapshot)
        except Exception as exc:
            self.logger.exception("Unexpected error in Pushover worker for event_id=%d: %s", event_id, exc)
            status = "worker_error"
        self.db.update_pushover_status(event_id, status)

    def _deliver(self, event: AnprEvent, snapshot: ImageAttachment | None) -> str:
        if not self.config.is_pushover_configured:
            self.logger.warning(
                "Pushover skipped for plate=%s: PUSHOVER_TOKEN or PUSHOVER_USER is not configured.",
                event.license_plate,
            )
            return "skipped_unconfigured"

        attachment_bytes: bytes | None = None
        attachment_note: str | None = None
        if snapshot is not None:
            attachment_bytes, attachment_note = prepare_jpeg_for_pushover(
                snapshot.data,
                self.config.max_image_bytes,
                self.logger,
            )

        message_lines = [
            f"Plate: {event.license_plate}",
            f"Vehicle Type: {event.vehicle_type or 'Unknown'}",
            f"Region: {event.region or 'Unknown'}",
            f"Direction: {event.direction or 'Unknown'}",
            f"Timestamp: {event.date_time}",
            f"Channel: {event.channel_id}",
        ]
        if attachment_note == "attachment_too_large":
            message_lines.append("Snapshot: omitted (exceeded 2.5 MB limit)")

        payload: dict[str, str] = {
            "token": self.config.pushover_token,
            "user": self.config.pushover_user,
            "title": f"Vehicle Entered: {event.license_plate}",
            "message": "\n".join(message_lines),
            "priority": str(self.config.pushover_priority),
        }
        if self.config.pushover_priority == 2:
            payload["retry"] = "60"
            payload["expire"] = "3600"
        if self.config.pushover_sound:
            payload["sound"] = self.config.pushover_sound

        session = self._get_session()
        max_attempts = 2
        for attempt in range(1, max_attempts + 1):
            files = (
                {"attachment": ("snapshot.jpg", attachment_bytes, "image/jpeg")}
                if attachment_bytes is not None
                else None
            )
            try:
                response = session.post(
                    PUSHOVER_API_URL,
                    data=payload,
                    files=files,
                    timeout=self.config.pushover_timeout_seconds,
                )
            except requests.Timeout:
                self.logger.error(
                    "Pushover request timed out (attempt=%d/%d, timeout=%.1fs, plate=%s).",
                    attempt,
                    max_attempts,
                    self.config.pushover_timeout_seconds,
                    event.license_plate,
                )
                if attempt < max_attempts:
                    time.sleep(2.0)
                    continue
                return "timeout"
            except requests.RequestException as exc:
                self.logger.error(
                    "Pushover network error (attempt=%d/%d, plate=%s): %s",
                    attempt,
                    max_attempts,
                    event.license_plate,
                    exc,
                )
                if attempt < max_attempts:
                    time.sleep(2.0)
                    continue
                return "network_error"

            if response.status_code == 200:
                request_id = ""
                try:
                    request_id = str(response.json().get("request", ""))
                except ValueError:
                    pass
                result_status = "sent" if attachment_bytes is not None else "sent_no_image"
                self.logger.info(
                    "Pushover delivered: plate=%s status=%s sound=%s image_bytes=%d request_id=%s",
                    event.license_plate,
                    result_status,
                    self.config.pushover_sound or "default",
                    len(attachment_bytes) if attachment_bytes else 0,
                    request_id or "-",
                )
                return result_status

            if response.status_code == 429:
                retry_after = response.headers.get("Retry-After", "").strip()
                self.logger.error(
                    "Pushover HTTP 429 rate limit/quota exceeded (attempt=%d/%d, plate=%s, retry_after=%s, body=%s).",
                    attempt,
                    max_attempts,
                    event.license_plate,
                    retry_after or "-",
                    response.text[:300],
                )
                if attempt < max_attempts and retry_after.isdigit():
                    delay = int(retry_after)
                    if 0 < delay <= 10:
                        time.sleep(delay)
                        continue
                return "rate_limited_429"

            self.logger.error(
                "Pushover API error HTTP %d for plate=%s: %s",
                response.status_code,
                event.license_plate,
                response.text[:300],
            )
            return f"http_error_{response.status_code}"

        return "network_error"


def create_app(config: Config | None = None, notifier: PushoverNotifier | None = None) -> Flask:
    """Create and configure the Flask webhook application."""
    cfg = config or Config.from_env()
    logger = setup_logging(cfg.log_path, cfg.log_level)
    db = EventDatabase(cfg.db_path)
    cooldown = PlateCooldownTracker(cfg.cooldown_seconds)
    pushover = notifier or PushoverNotifier(cfg, db, logger)
    allowed_ips = frozenset(normalize_ip(ip) for ip in cfg.allowed_camera_ips if ip)

    app = Flask(__name__)
    app.extensions["config"] = cfg
    app.extensions["db"] = db
    app.extensions["cooldown"] = cooldown
    app.extensions["notifier"] = pushover
    app.extensions["logger"] = logger

    if not cfg.is_pushover_configured:
        logger.warning(
            "PUSHOVER_TOKEN or PUSHOVER_USER is missing/placeholder; alerts will be logged and marked 'skipped_unconfigured'."
        )

    @app.route(cfg.endpoint_path, methods=["POST"], strict_slashes=False)
    def hikvision_event() -> tuple[Response | str, int]:
        client_ip = get_client_ip(request, cfg.trust_proxy_headers)

        if allowed_ips and client_ip not in allowed_ips:
            logger.warning(
                "Ignored request from disallowed IP=%s (allowed=%s)",
                client_ip or "unknown",
                ",".join(sorted(allowed_ips)),
            )
            return "OK", 200

        xml_bytes, attachments = extract_payload_parts(request)
        if not xml_bytes:
            logger.warning(
                "Ignored request from IP=%s: no XML payload found (content_type=%s).",
                client_ip,
                request.content_type or "none",
            )
            return "OK", 200

        try:
            event = parse_anpr_xml(xml_bytes, camera_ip=client_ip)
        except ET.ParseError as exc:
            logger.warning("Ignored malformed XML from IP=%s: %s", client_ip, exc)
            return "OK", 200

        if not event.is_triggered:
            logger.debug(
                "Ignored non-ANPR event from IP=%s: eventType=%s plate=%s",
                client_ip,
                event.event_type or "-",
                event.license_plate or "-",
            )
            return "OK", 200

        if cfg.filter_plates and not matches_plate_filter(event.license_plate, cfg.filter_plates):
            logger.info(
                "Ignored event by plate filter: plate=%s allowed_plates=%s direction=%s camera_ip=%s",
                event.license_plate,
                ",".join(sorted(cfg.filter_plates)),
                event.direction or "-",
                client_ip,
            )
            db.insert_event(
                timestamp=event.date_time,
                plate=event.license_plate,
                direction=event.direction,
                vehicle_type=event.vehicle_type,
                region=event.region,
                camera_ip=client_ip,
                pushover_status="skipped_plate_filter",
            )
            return "OK", 200

        if cfg.filter_directions and event.direction.strip().lower() not in cfg.filter_directions:
            logger.info(
                "Ignored event by direction filter: plate=%s direction=%s allowed=%s camera_ip=%s",
                event.license_plate,
                event.direction or "-",
                ",".join(sorted(cfg.filter_directions)),
                client_ip,
            )
            db.insert_event(
                timestamp=event.date_time,
                plate=event.license_plate,
                direction=event.direction,
                vehicle_type=event.vehicle_type,
                region=event.region,
                camera_ip=client_ip,
                pushover_status="skipped_direction",
            )
            return "OK", 200

        allowed, remaining = cooldown.check_and_record(event.license_plate)
        if not allowed:
            logger.info(
                "Suppressed duplicate plate=%s (cooldown %.2fs remaining, camera_ip=%s)",
                event.license_plate,
                remaining,
                client_ip,
            )
            db.insert_event(
                timestamp=event.date_time,
                plate=event.license_plate,
                direction=event.direction,
                vehicle_type=event.vehicle_type,
                region=event.region,
                camera_ip=client_ip,
                pushover_status="skipped_cooldown",
            )
            return "OK", 200

        best_snapshot = select_best_snapshot(attachments, event.picture_types)
        event_id = db.insert_event(
            timestamp=event.date_time,
            plate=event.license_plate,
            direction=event.direction,
            vehicle_type=event.vehicle_type,
            region=event.region,
            camera_ip=client_ip,
            pushover_status="pending",
        )

        logger.info(
            "Accepted ANPR event_id=%d plate=%s direction=%s vehicle_type=%s region=%s channel=%s camera_ip=%s images=%d selected=%s",
            event_id,
            event.license_plate,
            event.direction or "-",
            event.vehicle_type or "-",
            event.region or "-",
            event.channel_id,
            client_ip,
            len(attachments),
            best_snapshot.filename if best_snapshot else "none",
        )

        pushover.enqueue(event_id, event, best_snapshot)
        return "OK", 200

    @app.get("/health")
    def health() -> tuple[Response, int]:
        try:
            stats = db.get_health_stats(recent_hours=24)
            return (
                jsonify(
                    {
                        "status": "ok",
                        "service": "hikvision-anpr-pushover",
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                        "pushover_configured": cfg.is_pushover_configured,
                        **stats,
                    }
                ),
                200,
            )
        except Exception as exc:
            logger.error("Health check database failure: %s", exc)
            return jsonify({"status": "error", "error": str(exc)}), 503

    return app


def main() -> None:
    """Load configuration and run the webhook server via Waitress in production mode."""
    cfg = Config.from_env()
    app = create_app(cfg)
    logger = app.extensions["logger"]

    logger.info(
        "Starting Hikvision ANPR listener on http://%s:%d%s (waitress=%s, debug=%s, allowed_ips=%s, filter_plates=%s, filter_direction=%s, cooldown=%.1fs, sound=%s)",
        cfg.listen_host,
        cfg.listen_port,
        cfg.endpoint_path,
        cfg.use_waitress,
        cfg.flask_debug,
        ",".join(sorted(cfg.allowed_camera_ips)) if cfg.allowed_camera_ips else "*",
        ",".join(sorted(cfg.filter_plates)) if cfg.filter_plates else "*",
        ",".join(sorted(cfg.filter_directions)) if cfg.filter_directions else "*",
        cfg.cooldown_seconds,
        cfg.pushover_sound or "default",
    )

    try:
        if cfg.use_waitress and not cfg.flask_debug:
            serve(
                app,
                host=cfg.listen_host,
                port=cfg.listen_port,
                threads=8,
                ident="hikvision-anpr-listener",
            )
        else:
            app.run(host=cfg.listen_host, port=cfg.listen_port, debug=cfg.flask_debug)
    except OSError as exc:
        winerror = getattr(exc, "winerror", None)
        err_no = getattr(exc, "errno", None)
        if (
            winerror in {10013, 10048}
            or err_no in {errno.EADDRINUSE, errno.EACCES}
            or isinstance(exc, PermissionError)
        ):
            suggested_port = 8081 if cfg.listen_port != 8081 else 8088
            check_hint = (
                f"Get-NetTCPConnection -LocalPort {cfg.listen_port}; netsh interface ipv4 show excludedportrange protocol=tcp"
                if os.name == "nt"
                else f"ss -tulpn | grep :{cfg.listen_port}"
            )
            logger.error(
                "Cannot bind %s:%d (%s). Port %d is likely reserved or already in use "
                "(check with: %s). Update LISTEN_PORT in .env (for example %d) and restart.",
                cfg.listen_host,
                cfg.listen_port,
                exc,
                cfg.listen_port,
                check_hint,
                suggested_port,
            )
            raise SystemExit(1) from exc
        raise


if __name__ == "__main__":
    main()
