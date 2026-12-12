"""Read-only local dashboard server.

Security posture (the dashboard runs on a machine that also runs browsers):

* Binds to 127.0.0.1 only; any other bind address is refused.
* GET only. Every other method gets 405, so no request can change data.
* Host-header allowlist: a malicious web page can point its own domain at
  127.0.0.1 (DNS rebinding) and then read responses as "same origin". The
  browser still sends that domain in ``Host``, so anything other than
  ``127.0.0.1:<port>`` / ``localhost:<port>`` is rejected.
* Strict Content-Security-Policy: same-origin scripts and styles only, no
  inline code, no external fonts or network calls, no framing.
* Each request opens its own ``query_only`` SQLite connection.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import timedelta
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from .timeutil import Clock, from_iso, to_iso, utc_now

UI_DIR = Path(__file__).parent / "ui"
ALLOWED_BIND_HOSTS = {"127.0.0.1", "localhost"}
#: An open session whose heartbeat is older than this is shown as stale
#: (monitor not running) rather than "playing now".
STALE_AFTER_SECONDS = 30

CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
    "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)
SECURITY_HEADERS = {
    "Content-Security-Policy": CSP,
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "Cross-Origin-Resource-Policy": "same-origin",
}
STATIC_ROUTES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
}


class DashboardServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False  # do not silently share a port with another process

    def __init__(self, port: int, db_path: Path, clock: Clock = utc_now) -> None:
        super().__init__(("127.0.0.1", port), DashboardHandler)
        self.db_path = Path(db_path)
        self.clock = clock

    @property
    def allowed_hosts(self) -> set[str]:
        port = self.server_address[1]
        return {f"127.0.0.1:{port}", f"localhost:{port}"}


def make_server(
    db_path: str | Path, *, host: str = "127.0.0.1", port: int = 8765, clock: Clock = utc_now
) -> DashboardServer:
    if host not in ALLOWED_BIND_HOSTS:
        raise ValueError(f"refusing to bind to {host!r}: the dashboard is loopback-only")
    return DashboardServer(port, Path(db_path), clock)


def _read_connection(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA query_only = ON")
    return conn


def _duration(start: str, stop: str | None) -> float:
    if not stop:
        return 0.0
    return max(0.0, (from_iso(stop) - from_iso(start)).total_seconds())


def build_summary(conn: sqlite3.Connection, clock: Clock = utc_now) -> dict[str, Any]:
    now = clock()
    stale_cutoff = to_iso(now - timedelta(seconds=STALE_AFTER_SECONDS))
    games = []
    playing = []
    total = 0.0
    for g in conn.execute("SELECT id, name FROM games ORDER BY name COLLATE NOCASE"):
        rows = conn.execute(
            """
            SELECT started_at, ended_at, last_seen_at FROM sessions
            WHERE game_id = ? ORDER BY started_at
            """,
            (g["id"],),
        ).fetchall()
        playtime = sum(
            _duration(r["started_at"], r["ended_at"] or r["last_seen_at"]) for r in rows
        )
        total += playtime
        open_row = next((r for r in rows if r["ended_at"] is None), None)
        last_played = max(
            (r["ended_at"] or r["last_seen_at"] or r["started_at"] for r in rows), default=None
        )
        stale = bool(open_row) and (open_row["last_seen_at"] or open_row["started_at"]) < stale_cutoff
        entry = {
            "id": g["id"],
            "name": g["name"],
            "playtime_seconds": round(playtime, 3),
            "session_count": len(rows),
            "last_played": last_played,
            "playing_now": bool(open_row) and not stale,
            "open_session_stale": stale,
        }
        games.append(entry)
        if open_row is not None and not stale:
            playing.append(
                {
                    "game_id": g["id"],
                    "name": g["name"],
                    "started_at": open_row["started_at"],
                    "last_seen_at": open_row["last_seen_at"],
                }
            )
    return {
        "generated_at": to_iso(now),
        "total_playtime_seconds": round(total, 3),
        "games": games,
        "playing_now": playing,
    }


def build_sessions(
    conn: sqlite3.Connection, *, days: int, limit: int, clock: Clock = utc_now
) -> dict[str, Any]:
    since = to_iso(clock() - timedelta(days=days))
    rows = conn.execute(
        """
        SELECT s.id, s.game_id, g.name, s.started_at, s.ended_at, s.last_seen_at, s.end_reason
        FROM sessions s JOIN games g ON g.id = s.game_id
        WHERE coalesce(s.ended_at, s.last_seen_at, s.started_at) >= ?
        ORDER BY s.started_at DESC, s.id DESC
        LIMIT ?
        """,
        (since, limit),
    ).fetchall()
    return {
        "since": since,
        "sessions": [
            {
                "id": r["id"],
                "game_id": r["game_id"],
                "name": r["name"],
                "started_at": r["started_at"],
                "ended_at": r["ended_at"],
                "last_seen_at": r["last_seen_at"],
                "end_reason": r["end_reason"],
                "duration_seconds": round(
                    _duration(r["started_at"], r["ended_at"] or r["last_seen_at"]), 3
                ),
            }
            for r in rows
        ],
    }


def _int_param(query: dict[str, list[str]], name: str, default: int, lo: int, hi: int) -> int:
    values = query.get(name)
    if not values:
        return default
    raw = values[-1]
    if not raw.isdigit():
        raise ValueError(f"{name} must be a whole number")
    value = int(raw)
    if not lo <= value <= hi:
        raise ValueError(f"{name} must be between {lo} and {hi}")
    return value


class DashboardHandler(BaseHTTPRequestHandler):
    server: DashboardServer
    server_version = "AchievementTracker"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    # -- method dispatch ----------------------------------------------------

    def do_GET(self) -> None:  # noqa: N802 (http.server naming)
        if not self._host_allowed():
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "host not allowed"})
            return
        parts = urlsplit(self.path)
        route = parts.path
        if route in STATIC_ROUTES:
            filename, content_type = STATIC_ROUTES[route]
            self._send(HTTPStatus.OK, (UI_DIR / filename).read_bytes(), content_type)
            return
        if route == "/api/summary":
            self._api(lambda conn, q: build_summary(conn, self.server.clock), parts.query)
            return
        if route == "/api/sessions":
            self._api(
                lambda conn, q: build_sessions(
                    conn,
                    days=_int_param(q, "days", 14, 1, 3650),
                    limit=_int_param(q, "limit", 500, 1, 5000),
                    clock=self.server.clock,
                ),
                parts.query,
            )
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def _method_not_allowed(self) -> None:
        self._send_json(HTTPStatus.METHOD_NOT_ALLOWED, {"error": "read-only"}, extra={"Allow": "GET"})

    do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = do_HEAD = _method_not_allowed

    # -- helpers ------------------------------------------------------------

    def _host_allowed(self) -> bool:
        host = (self.headers.get("Host") or "").strip().lower()
        return host in self.server.allowed_hosts

    def _api(self, build, query_string: str) -> None:
        query = parse_qs(query_string, keep_blank_values=True)
        try:
            conn = _read_connection(self.server.db_path)
        except sqlite3.Error:
            self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "database unavailable"})
            return
        try:
            payload = build(conn, query)
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return
        except sqlite3.Error:
            self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "database error"})
            return
        finally:
            conn.close()
        self._send_json(HTTPStatus.OK, payload)

    def _send_json(self, status: HTTPStatus, payload: Any, extra: dict[str, str] | None = None) -> None:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8", extra)

    def _send(
        self, status: HTTPStatus, body: bytes, content_type: str, extra: dict[str, str] | None = None
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for key, value in {**SECURITY_HEADERS, **(extra or {})}.items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # Quiet by default; request logs would only clutter the console.
        return
