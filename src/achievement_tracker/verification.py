"""Verification and validation for untrusted connector input (operation (c)).

This module is pure: it performs no socket I/O and no database writes. Keeping
verification separate from transport (:mod:`connector`) and recording
(:mod:`unlocks` / :mod:`events`) ensures every incoming message is validated
against the same rules regardless of whether it arrived over loopback TCP,
a future Windows named pipe, or a unit test.

Security notes:
* The session token is compared in constant time with :func:`hmac.compare_digest`
  and is **dropped** after verification so it can never be logged or stored in
  SQLite.
* Unknown fields, control characters in identifiers, oversized lines, and
  deeply nested payloads are all rejected loudly.
"""

from __future__ import annotations

import hmac
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping

from .timeutil import from_iso

PROTOCOL_VERSION = 1
MAX_LINE_BYTES = 16 * 1024
MAX_CONNECTOR_ID_LENGTH = 60
MAX_ID_LENGTH = 120
MAX_KEY_LENGTH = 120
MAX_TITLE_LENGTH = 200
MAX_DESC_LENGTH = 500
MAX_PAYLOAD_DEPTH = 4
MAX_PAYLOAD_KEYS = 50

VALID_EVENT_TYPES = frozenset({"ping", "custom_event", "achievement_unlock"})
_BASE_FIELDS = frozenset({"protocol_version", "token", "connector_id", "event_type"})
_EVENT_FIELDS = _BASE_FIELDS | frozenset({"idempotency_key", "game", "occurred_at", "payload"})
_UNLOCK_FIELDS = _EVENT_FIELDS | frozenset({"achievement_key", "title", "description"})


class VerificationError(ValueError):
    """Untrusted connector message failed authentication or schema validation."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code  # "unauthorized" | "invalid"


@dataclass(frozen=True)
class VerifiedConnectorEvent:
    """A validated, authenticated connector message (token intentionally omitted)."""

    connector_id: str
    event_type: str  # "ping" | "custom_event" | "achievement_unlock"
    idempotency_key: str | None = None
    game: str | None = None
    achievement_key: str | None = None
    title: str | None = None
    description: str | None = None
    occurred_at: datetime | None = None
    payload: dict[str, Any] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.payload is None:
            object.__setattr__(self, "payload", {})


def _has_control_chars(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in text)


def _require_clean_str(
    obj: Mapping[str, Any], field: str, *, max_len: int, allow_newlines: bool = False
) -> str:
    val = obj.get(field)
    if not isinstance(val, str) or not val.strip():
        raise VerificationError("invalid", f"{field} must be a non-empty string")
    clean = val.strip()
    if len(clean) > max_len:
        raise VerificationError("invalid", f"{field} exceeds {max_len} characters")
    if not allow_newlines and _has_control_chars(clean):
        raise VerificationError("invalid", f"{field} must not contain control characters")
    return clean


def _validate_payload(val: Any, depth: int = 0) -> None:
    if depth > MAX_PAYLOAD_DEPTH:
        raise VerificationError("invalid", f"payload nested deeper than {MAX_PAYLOAD_DEPTH} levels")
    if isinstance(val, dict):
        if len(val) > MAX_PAYLOAD_KEYS:
            raise VerificationError("invalid", f"payload object exceeds {MAX_PAYLOAD_KEYS} keys")
        for k, v in val.items():
            if not isinstance(k, str):
                raise VerificationError("invalid", "payload keys must be strings")
            _validate_payload(v, depth + 1)
    elif isinstance(val, list):
        if len(val) > MAX_PAYLOAD_KEYS:
            raise VerificationError("invalid", f"payload list exceeds {MAX_PAYLOAD_KEYS} items")
        for item in val:
            _validate_payload(item, depth + 1)
    elif not isinstance(val, (str, int, float, bool, type(None))):
        raise VerificationError("invalid", "payload contains unsupported type")


def verify_connector_message(
    raw: bytes | str, *, expected_token: str
) -> VerifiedConnectorEvent:
    """Decode, authenticate, and validate one NDJSON connector line."""
    if not expected_token:
        raise ValueError("expected_token must be non-empty")

    raw_bytes = raw.encode("utf-8") if isinstance(raw, str) else raw
    if len(raw_bytes) > MAX_LINE_BYTES:
        raise VerificationError("invalid", f"message exceeds {MAX_LINE_BYTES} bytes")
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise VerificationError("invalid", "message is not valid UTF-8") from exc

    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise VerificationError("invalid", f"invalid JSON: {exc.msg}") from exc

    if not isinstance(data, Mapping):
        raise VerificationError("invalid", "message must be a JSON object")

    version = data.get("protocol_version")
    if isinstance(version, bool) or version != PROTOCOL_VERSION:
        raise VerificationError(
            "invalid", f"unsupported protocol_version {version!r} (expected {PROTOCOL_VERSION})"
        )

    supplied_token = data.get("token")
    if not isinstance(supplied_token, str) or not hmac.compare_digest(
        supplied_token.encode("utf-8"), expected_token.encode("utf-8")
    ):
        raise VerificationError("unauthorized", "invalid or missing session token")

    event_type = data.get("event_type")
    if not isinstance(event_type, str) or event_type not in VALID_EVENT_TYPES:
        raise VerificationError("invalid", f"unsupported event_type {event_type!r}")

    allowed = (
        _BASE_FIELDS
        if event_type == "ping"
        else (_UNLOCK_FIELDS if event_type == "achievement_unlock" else _EVENT_FIELDS)
    )
    extra = set(data.keys()) - allowed
    if extra:
        raise VerificationError("invalid", f"unknown field(s): {sorted(extra)}")

    connector_id = _require_clean_str(data, "connector_id", max_len=MAX_CONNECTOR_ID_LENGTH)
    if event_type == "ping":
        return VerifiedConnectorEvent(connector_id=connector_id, event_type="ping")

    idempotency_key = _require_clean_str(data, "idempotency_key", max_len=MAX_KEY_LENGTH)
    game = _require_clean_str(data, "game", max_len=MAX_TITLE_LENGTH)

    occurred_at: datetime | None = None
    if "occurred_at" in data and data["occurred_at"] is not None:
        raw_ts = _require_clean_str(data, "occurred_at", max_len=40)
        try:
            occurred_at = from_iso(raw_ts)
        except ValueError as exc:
            raise VerificationError("invalid", f"bad occurred_at: {exc}") from exc

    payload: dict[str, Any] = {}
    if "payload" in data and data["payload"] is not None:
        if not isinstance(data["payload"], dict):
            raise VerificationError("invalid", "payload must be a JSON object")
        _validate_payload(data["payload"])
        payload = dict(data["payload"])

    if event_type == "custom_event":
        return VerifiedConnectorEvent(
            connector_id=connector_id,
            event_type=event_type,
            idempotency_key=idempotency_key,
            game=game,
            occurred_at=occurred_at,
            payload=payload,
        )

    achievement_key = _require_clean_str(data, "achievement_key", max_len=MAX_ID_LENGTH)
    title = _require_clean_str(data, "title", max_len=MAX_TITLE_LENGTH)
    description: str | None = None
    if "description" in data and data["description"] is not None:
        description = _require_clean_str(
            data, "description", max_len=MAX_DESC_LENGTH, allow_newlines=True
        )

    return VerifiedConnectorEvent(
        connector_id=connector_id,
        event_type=event_type,
        idempotency_key=idempotency_key,
        game=game,
        achievement_key=achievement_key,
        title=title,
        description=description,
        occurred_at=occurred_at,
        payload=payload,
    )
