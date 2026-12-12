"""Session tracking: turning process snapshots into play sessions.

Rules this module follows, and why:

* **Start only on an unambiguous match.** A process that matches exactly one
  game starts (or continues) that game's session. A process matching
  several games is parked in :attr:`SessionTracker.pending` and starts
  nothing, because guessing wrong would silently credit the wrong game.
* **Identify processes by (pid, create_time).** Windows recycles pids, so a
  pid alone could make an unrelated new process look like the old game.
* **End late, timestamp early.** A session ends only after the game has been
  missing for ``end_grace_seconds`` (launchers and updaters often restart the
  game process), and the end time is the *last time the game was seen*, not
  the time we noticed it was gone.
* **Never change anything on a failed snapshot.** If the provider fails, the
  poll is a no-op; an empty or partial process list must not end sessions.
* **Recover once at startup.** Sessions left open by a crash are adopted if
  the exact same process is still running, otherwise closed as
  ``interrupted`` at their last heartbeat.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import datetime

from .db import transaction
from .processes import ProcessInfo, ProcessProvider, ProviderError
from .registry import Matcher, load_matcher
from .timeutil import Clock, from_iso, to_iso, truncate_ms, utc_now

Identity = tuple[int, float]


@dataclass
class _Active:
    session_id: int
    identity: Identity
    last_seen: datetime


@dataclass
class RecoveryResult:
    adopted: list[int] = field(default_factory=list)
    interrupted: list[int] = field(default_factory=list)
    error: str | None = None


@dataclass
class PollResult:
    started: list[tuple[int, int]] = field(default_factory=list)  # (game_id, session_id)
    ended: list[tuple[int, int]] = field(default_factory=list)
    error: str | None = None


class SessionTracker:
    def __init__(
        self,
        conn: sqlite3.Connection,
        provider: ProcessProvider,
        *,
        clock: Clock = utc_now,
        end_grace_seconds: float = 10.0,
        matcher: Matcher | None = None,
    ) -> None:
        """Create a tracker.

        If ``matcher`` is None the rules are re-read from the database on
        every poll, so games registered while the monitor runs are picked up
        without a restart.
        """
        if end_grace_seconds < 0:
            raise ValueError("end_grace_seconds must be >= 0")
        self._conn = conn
        self._provider = provider
        self._clock = clock
        self._grace = float(end_grace_seconds)
        self._fixed_matcher = matcher
        self._active: dict[int, _Active] = {}
        self._recovered = False
        #: Processes that matched more than one game on the last poll,
        #: keyed by identity, with the candidate game ids. Nothing is started
        #: for these until the user disambiguates the rules.
        self.pending: dict[Identity, frozenset[int]] = {}

    # -- public API ---------------------------------------------------------

    @property
    def active_sessions(self) -> dict[int, int]:
        """``{game_id: session_id}`` for sessions currently open."""
        return {g: a.session_id for g, a in self._active.items()}

    def recover(self) -> RecoveryResult:
        try:
            running = {p.identity for p in self._provider.list_processes()}
        except ProviderError as exc:
            return RecoveryResult(error=str(exc))

        rows = self._conn.execute(
            """
            SELECT id, game_id, started_at, last_seen_at, pid, process_create_time
            FROM sessions WHERE ended_at IS NULL
            """
        ).fetchall()
        result = RecoveryResult()
        adopted: dict[int, _Active] = {}
        with transaction(self._conn):
            for row in rows:
                identity = (row["pid"], row["process_create_time"])
                last_seen_text = row["last_seen_at"] or row["started_at"]
                if row["pid"] is not None and identity in running:
                    adopted[int(row["game_id"])] = _Active(
                        int(row["id"]), identity, from_iso(last_seen_text)
                    )
                    result.adopted.append(int(row["id"]))
                else:
                    ended_at = max(last_seen_text, row["started_at"])
                    self._conn.execute(
                        "UPDATE sessions SET ended_at = ?, end_reason = 'interrupted' WHERE id = ?",
                        (ended_at, row["id"]),
                    )
                    result.interrupted.append(int(row["id"]))
        self._active = adopted
        self._recovered = True
        return result

    def poll(self) -> PollResult:
        if not self._recovered:
            recovery = self.recover()
            if recovery.error:
                return PollResult(error=recovery.error)

        now = truncate_ms(self._clock())
        try:
            processes = self._provider.list_processes()
        except ProviderError as exc:
            return PollResult(error=str(exc))

        matcher = self._fixed_matcher or load_matcher(self._conn)
        by_game, pending = self._group(processes, matcher)

        result = PollResult()
        new_active = dict(self._active)
        with transaction(self._conn):
            for game_id, procs in by_game.items():
                identities = {p.identity for p in procs}
                current = new_active.get(game_id)
                if current is not None:
                    primary = (
                        current.identity
                        if current.identity in identities
                        else _oldest(procs).identity
                    )
                    self._conn.execute(
                        """
                        UPDATE sessions SET last_seen_at = ?, pid = ?, process_create_time = ?
                        WHERE id = ?
                        """,
                        (to_iso(now), primary[0], primary[1], current.session_id),
                    )
                    new_active[game_id] = _Active(current.session_id, primary, now)
                else:
                    primary = _oldest(procs).identity
                    cur = self._conn.execute(
                        """
                        INSERT INTO sessions
                            (game_id, started_at, last_seen_at, pid, process_create_time)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (game_id, to_iso(now), to_iso(now), primary[0], primary[1]),
                    )
                    session_id = int(cur.lastrowid)
                    new_active[game_id] = _Active(session_id, primary, now)
                    result.started.append((game_id, session_id))

            for game_id, current in list(new_active.items()):
                if game_id in by_game:
                    continue
                missing_for = (now - current.last_seen).total_seconds()
                if missing_for >= self._grace:
                    self._conn.execute(
                        """
                        UPDATE sessions SET ended_at = ?, end_reason = 'process_exit'
                        WHERE id = ? AND ended_at IS NULL
                        """,
                        (to_iso(current.last_seen), current.session_id),
                    )
                    del new_active[game_id]
                    result.ended.append((game_id, current.session_id))

        # Only update in-memory state after the transaction committed, so a
        # database error cannot leave memory and disk disagreeing.
        self._active = new_active
        self.pending = pending
        return result

    # -- helpers ------------------------------------------------------------

    @staticmethod
    def _group(
        processes: list[ProcessInfo], matcher: Matcher
    ) -> tuple[dict[int, list[ProcessInfo]], dict[Identity, frozenset[int]]]:
        by_game: dict[int, list[ProcessInfo]] = {}
        pending: dict[Identity, frozenset[int]] = {}
        for proc in processes:
            games = matcher.match(proc)
            if len(games) == 1:
                by_game.setdefault(next(iter(games)), []).append(proc)
            elif len(games) > 1:
                pending[proc.identity] = games
        return by_game, pending


def _oldest(procs: list[ProcessInfo]) -> ProcessInfo:
    return min(procs, key=lambda p: (p.create_time, p.pid))


def playtime_seconds(conn: sqlite3.Connection, game_id: int | None = None) -> float:
    """Total recorded playtime.

    Open sessions count up to their last heartbeat, not "now": the tracker
    only claims time it actually observed.
    """
    sql = "SELECT started_at, coalesce(ended_at, last_seen_at, started_at) AS stop FROM sessions"
    params: tuple = ()
    if game_id is not None:
        sql += " WHERE game_id = ?"
        params = (game_id,)
    total = 0.0
    for row in conn.execute(sql, params):
        total += max(0.0, (from_iso(row["stop"]) - from_iso(row["started_at"])).total_seconds())
    return total
