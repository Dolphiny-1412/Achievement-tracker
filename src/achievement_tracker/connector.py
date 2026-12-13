"""Loopback TCP connector server (Layer 2 transport).

See ``docs/architecture/02-connector-protocol.md`` for the wire format and
threat-model review.

Responsibilities strictly bounded to transport:
* Bind only to ``127.0.0.1`` (non-loopback hosts raise ValueError).
* Generate a 256-bit random per-session token if none is supplied.
* Enforce line length (16 KiB), per-connection socket timeout (5s), and a
  concurrency ceiling (16 simultaneous clients).
* Hand every received line to :func:`verification.verify_connector_message`
  (operation (c)), and every verified event to
  :func:`unlocks.record_connector_event` (operation (d)).
"""

from __future__ import annotations

import json
import secrets
import socketserver
import sqlite3
import threading
from pathlib import Path
from typing import Any

from .db import open_database
from .timeutil import Clock, utc_now
from .unlocks import UnknownGameError, record_connector_event
from .verification import MAX_LINE_BYTES, VerificationError, verify_connector_message

ALLOWED_BIND_HOSTS = frozenset({"127.0.0.1", "localhost"})
SOCKET_TIMEOUT_SECONDS = 5.0
MAX_CONCURRENT_CONNECTIONS = 16


def generate_session_token() -> str:
    """Return a 256-bit cryptographically random hex token."""
    return secrets.token_hex(32)


class ConnectorServer(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = False

    def __init__(
        self,
        port: int,
        db_path: Path,
        *,
        token: str | None = None,
        clock: Clock = utc_now,
        max_connections: int = MAX_CONCURRENT_CONNECTIONS,
    ) -> None:
        self.db_path = Path(db_path)
        self.token = token if token is not None else generate_session_token()
        if not self.token:
            raise ValueError("connector session token must be non-empty")
        self.clock = clock
        self._slots = threading.BoundedSemaphore(max_connections)
        super().__init__(("127.0.0.1", port), _ConnectorHandler)

    def write_handshake_file(self, path: str | Path) -> Path:
        """Write port + token to a runtime JSON file outside the repo."""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "protocol_version": 1,
            "host": "127.0.0.1",
            "port": self.server_address[1],
            "token": self.token,
        }
        target.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        return target


def make_connector_server(
    db_path: str | Path,
    *,
    host: str = "127.0.0.1",
    port: int = 8766,
    token: str | None = None,
    clock: Clock = utc_now,
) -> ConnectorServer:
    if host not in ALLOWED_BIND_HOSTS:
        raise ValueError(f"refusing to bind connector to {host!r}: loopback-only")
    return ConnectorServer(port, Path(db_path), token=token, clock=clock)


class _ConnectorHandler(socketserver.StreamRequestHandler):
    server: ConnectorServer

    def handle(self) -> None:
        if not self.server._slots.acquire(blocking=False):
            self._reply({"ok": False, "status": "busy", "error": "too many concurrent connections"})
            return
        try:
            self.request.settimeout(SOCKET_TIMEOUT_SECONDS)
            while True:
                try:
                    raw = self.rfile.readline(MAX_LINE_BYTES + 1)
                except TimeoutError:
                    return
                if not raw:
                    return
                if len(raw) > MAX_LINE_BYTES:
                    self._reply(
                        {
                            "ok": False,
                            "status": "invalid",
                            "error": f"message exceeds {MAX_LINE_BYTES} bytes",
                        }
                    )
                    return

                line = raw.rstrip(b"\r\n")
                if not line:
                    continue

                response, close_after = self._process_line(line)
                self._reply(response)
                if close_after:
                    return
        finally:
            self.server._slots.release()

    def _process_line(self, line: bytes) -> tuple[dict[str, Any], bool]:
        try:
            verified = verify_connector_message(line, expected_token=self.server.token)
        except VerificationError as exc:
            # Close immediately on auth failure or malformed/HTTP-like input.
            return {"ok": False, "status": exc.code, "error": str(exc)}, True

        if verified.event_type == "ping":
            return {"ok": True, "status": "ok", "connector_id": verified.connector_id}, False

        conn: sqlite3.Connection | None = None
        try:
            conn = open_database(self.server.db_path)
            res = record_connector_event(conn, verified, clock=self.server.clock)
        except UnknownGameError as exc:
            return {"ok": False, "status": "unknown_game", "error": str(exc)}, False
        except sqlite3.Error:
            return {"ok": False, "status": "error", "error": "database error"}, False
        finally:
            if conn is not None:
                conn.close()

        return (
            {
                "ok": True,
                "status": "accepted" if res.created else "duplicate",
                "event_id": res.event_id,
                "created": res.created,
                "unlocked": res.unlocked,
                "achievement_id": res.achievement_id,
            },
            False,
        )

    def _reply(self, payload: dict[str, Any]) -> None:
        encoded = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        try:
            self.wfile.write(encoded)
            self.wfile.flush()
        except OSError:
            return
