"""Minimal zero-dependency Python client for connector protocol v1.

Demonstrates how any game, mod, or helper talks to the tracker over loopback
TCP with a per-session random token. Uses only Python's standard library so it
can be copied or translated directly into another language (for example C# in a
BepInEx mod for Lethal Company).
"""

from __future__ import annotations

import json
import socket
from typing import Any


class ConnectorClient:
    """Persistent NDJSON client for ``127.0.0.1:<port>``."""

    def __init__(
        self,
        *,
        port: int,
        token: str,
        connector_id: str,
        host: str = "127.0.0.1",
        timeout: float = 5.0,
    ) -> None:
        if host not in {"127.0.0.1", "localhost"}:
            raise ValueError("connector client only connects to loopback addresses")
        self._host = host
        self._port = port
        self._token = token
        self._connector_id = connector_id
        self._timeout = timeout
        self._sock: socket.socket | None = None
        self._reader = None

    def __enter__(self) -> ConnectorClient:
        self._sock = socket.create_connection((self._host, self._port), timeout=self._timeout)
        self._sock.settimeout(self._timeout)
        self._reader = self._sock.makefile("rb")
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()

    def close(self) -> None:
        if self._reader is not None:
            try:
                self._reader.close()
            finally:
                self._reader = None
        if self._sock is not None:
            try:
                self._sock.close()
            finally:
                self._sock = None

    def send_raw(self, message: dict[str, Any]) -> dict[str, Any]:
        if self._sock is None or self._reader is None:
            raise RuntimeError("ConnectorClient must be used inside a 'with' block")
        line = (json.dumps(message, separators=(",", ":")) + "\n").encode("utf-8")
        self._sock.sendall(line)
        reply = self._reader.readline()
        if not reply:
            raise ConnectionError("connector server closed the connection")
        return json.loads(reply.decode("utf-8"))

    def ping(self) -> dict[str, Any]:
        return self.send_raw(
            {
                "protocol_version": 1,
                "token": self._token,
                "connector_id": self._connector_id,
                "event_type": "ping",
            }
        )

    def send_custom_event(
        self,
        *,
        game: str,
        idempotency_key: str,
        payload: dict[str, Any] | None = None,
        occurred_at: str | None = None,
    ) -> dict[str, Any]:
        msg: dict[str, Any] = {
            "protocol_version": 1,
            "token": self._token,
            "connector_id": self._connector_id,
            "event_type": "custom_event",
            "game": game,
            "idempotency_key": idempotency_key,
            "payload": payload or {},
        }
        if occurred_at is not None:
            msg["occurred_at"] = occurred_at
        return self.send_raw(msg)

    def unlock_achievement(
        self,
        *,
        game: str,
        idempotency_key: str,
        achievement_key: str,
        title: str,
        description: str | None = None,
        payload: dict[str, Any] | None = None,
        occurred_at: str | None = None,
    ) -> dict[str, Any]:
        msg: dict[str, Any] = {
            "protocol_version": 1,
            "token": self._token,
            "connector_id": self._connector_id,
            "event_type": "achievement_unlock",
            "game": game,
            "idempotency_key": idempotency_key,
            "achievement_key": achievement_key,
            "title": title,
            "payload": payload or {},
        }
        if description is not None:
            msg["description"] = description
        if occurred_at is not None:
            msg["occurred_at"] = occurred_at
        return self.send_raw(msg)
