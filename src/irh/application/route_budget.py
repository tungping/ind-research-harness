"""Persistent fail-closed accounting for bounded HTTP route legs."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import cast


class RouteBudgetError(ValueError):
    """Base error for a malformed or unavailable route-budget ledger."""


class RouteBudgetExceeded(RouteBudgetError):
    """Raised before opening a transport when the persisted cap is exhausted."""


class RouteBudgetEnded(RouteBudgetError):
    """Raised before opening a transport after the immutable end instant."""


@dataclass(frozen=True)
class RouteBudgetReservation:
    """One durable reservation made before an HTTP transport is opened."""

    leg_id: int
    run_id: str
    phase: str
    max_legs: int
    used_before: int
    used_after: int


def _now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def _canonical_utc(value: datetime | str) -> str:
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if value.tzinfo is None or value.utcoffset() is None:
        raise RouteBudgetError("route budget end must include an explicit timezone")
    return value.astimezone(UTC).replace(microsecond=0).isoformat(timespec="seconds")


class PersistentRouteBudgetLedger:
    """Reserve and finish route legs in a cross-process SQLite ledger.

    Reservation is performed in ``BEGIN IMMEDIATE`` before the delegate HTTP
    port is opened.  A database error is raised instead of permitting an
    unaccounted request.  The ledger is deliberately separate from the
    automation state database so preparation and measured-run caps cannot be
    accidentally combined or reset by an automation restore.
    """

    _PHASES = frozenset({"preparation", "measurement"})

    def __init__(
        self,
        path: Path | str,
        *,
        run_id: str,
        phase: str,
        max_legs: int,
        end_utc: datetime | str | None = None,
        now_fn: Callable[[], str] | None = None,
    ) -> None:
        self.path = Path(path)
        self.run_id = run_id.strip()
        self.phase = phase.strip()
        self.max_legs = max_legs
        self.end_utc = _canonical_utc(end_utc) if end_utc is not None else None
        self._now_fn = now_fn or _now
        if not self.run_id:
            raise RouteBudgetError("route budget run_id must not be empty")
        if self.phase not in self._PHASES:
            raise RouteBudgetError("route budget phase must be preparation or measurement")
        if max_legs < 1:
            raise RouteBudgetError("route budget max_legs must be positive")
        if not self.path.parent.is_dir():
            raise RouteBudgetError(
                f"route budget parent directory does not exist: {self.path.parent}"
            )
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=5.0)
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
        return connection

    def _initialize(self) -> None:
        try:
            with self._connect() as connection:
                connection.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS route_budget_runs (
                        run_id TEXT PRIMARY KEY,
                        phase TEXT NOT NULL CHECK (phase IN ('preparation', 'measurement')),
                        max_legs INTEGER NOT NULL CHECK (max_legs > 0),
                        created_at TEXT NOT NULL,
                        closed_at TEXT,
                        end_utc TEXT
                    );
                    CREATE TABLE IF NOT EXISTS route_budget_legs (
                        leg_id INTEGER PRIMARY KEY AUTOINCREMENT,
                        run_id TEXT NOT NULL REFERENCES route_budget_runs(run_id),
                        phase TEXT NOT NULL CHECK (phase IN ('preparation', 'measurement')),
                        reserved_at TEXT NOT NULL,
                        source_id TEXT NOT NULL,
                        target_host TEXT NOT NULL,
                        target_url_sha256 TEXT NOT NULL,
                        status TEXT NOT NULL CHECK (status IN ('reserved', 'succeeded', 'failed')),
                        http_status INTEGER,
                        error_code TEXT,
                        completed_at TEXT
                    );
                    CREATE INDEX IF NOT EXISTS ix_route_budget_legs_run
                        ON route_budget_legs(run_id, leg_id);
                    """
                )
                columns = {
                    row[1]
                    for row in connection.execute("PRAGMA table_info(route_budget_runs)").fetchall()
                }
                if "end_utc" not in columns:
                    connection.execute("ALTER TABLE route_budget_runs ADD COLUMN end_utc TEXT")
                row = connection.execute(
                    "SELECT phase, max_legs, closed_at, end_utc "
                    "FROM route_budget_runs WHERE run_id = ?",
                    (self.run_id,),
                ).fetchone()
                if row is None:
                    connection.execute(
                        "INSERT INTO route_budget_runs(run_id, phase, max_legs, created_at, end_utc) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (self.run_id, self.phase, self.max_legs, self._now_fn(), self.end_utc),
                    )
                elif row[:2] != (self.phase, self.max_legs):
                    raise RouteBudgetError(
                        "existing route budget run has different phase or max_legs"
                    )
                elif row[3] != self.end_utc:
                    raise RouteBudgetError("existing route budget run has a different end instant")
        except sqlite3.Error as exc:
            raise RouteBudgetError(f"route budget ledger unavailable: {exc}") from exc

    def reserve(
        self,
        *,
        source_id: str,
        target_host: str,
        target_url_sha256: str,
    ) -> RouteBudgetReservation:
        """Atomically reserve one leg, or reject before any network I/O."""
        if not source_id or not target_host or len(target_url_sha256) != 64:
            raise RouteBudgetError("route budget reservation metadata is invalid")
        try:
            with self._connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute(
                    "SELECT phase, max_legs, closed_at, end_utc "
                    "FROM route_budget_runs WHERE run_id = ?",
                    (self.run_id,),
                ).fetchone()
                if row is None or row[:2] != (self.phase, self.max_legs):
                    raise RouteBudgetError("route budget run binding changed")
                if row[3] != self.end_utc:
                    raise RouteBudgetError("route budget run end binding changed")
                if row[2] is not None:
                    raise RouteBudgetError("route budget run is closed")
                if self.end_utc is not None and _canonical_utc(self._now_fn()) >= self.end_utc:
                    raise RouteBudgetEnded(
                        f"route budget run ended at {self.end_utc}; no new leg may start"
                    )
                used = int(
                    connection.execute(
                        "SELECT COUNT(*) FROM route_budget_legs WHERE run_id = ?",
                        (self.run_id,),
                    ).fetchone()[0]
                )
                if used >= self.max_legs:
                    raise RouteBudgetExceeded(
                        f"route budget exhausted: {self.phase} used {used}/{self.max_legs}"
                    )
                cursor = connection.execute(
                    "INSERT INTO route_budget_legs("
                    "run_id, phase, reserved_at, source_id, target_host, target_url_sha256, status"
                    ") VALUES (?, ?, ?, ?, ?, ?, 'reserved')",
                    (
                        self.run_id,
                        self.phase,
                        self._now_fn(),
                        source_id,
                        target_host,
                        target_url_sha256,
                    ),
                )
                return RouteBudgetReservation(
                    leg_id=cast(int, cursor.lastrowid),
                    run_id=self.run_id,
                    phase=self.phase,
                    max_legs=self.max_legs,
                    used_before=used,
                    used_after=used + 1,
                )
        except RouteBudgetError:
            raise
        except sqlite3.Error as exc:
            raise RouteBudgetError(f"route budget reservation failed closed: {exc}") from exc

    def finish(
        self,
        reservation: RouteBudgetReservation,
        *,
        succeeded: bool,
        http_status: int | None = None,
        error_code: str | None = None,
    ) -> None:
        """Finish an existing reservation without changing its counted leg."""
        status = "succeeded" if succeeded else "failed"
        try:
            with self._connect() as connection:
                updated = connection.execute(
                    "UPDATE route_budget_legs SET status = ?, http_status = ?, error_code = ?, "
                    "completed_at = ? WHERE leg_id = ? AND run_id = ? AND status = 'reserved'",
                    (
                        status,
                        http_status,
                        error_code,
                        self._now_fn(),
                        reservation.leg_id,
                        reservation.run_id,
                    ),
                ).rowcount
                if updated != 1:
                    raise RouteBudgetError(
                        "route budget reservation is missing or already finished"
                    )
        except RouteBudgetError:
            raise
        except sqlite3.Error as exc:
            raise RouteBudgetError(f"route budget completion failed closed: {exc}") from exc

    def close(self) -> None:
        """Atomically seal this phase so later requests are rejected."""
        try:
            with self._connect() as connection:
                connection.execute(
                    "UPDATE route_budget_runs SET closed_at = COALESCE(closed_at, ?) "
                    "WHERE run_id = ? AND phase = ? AND max_legs = ?",
                    (self._now_fn(), self.run_id, self.phase, self.max_legs),
                )
                if (
                    connection.execute(
                        "SELECT closed_at FROM route_budget_runs WHERE run_id = ?",
                        (self.run_id,),
                    ).fetchone()
                    is None
                ):
                    raise RouteBudgetError("route budget run is missing")
        except RouteBudgetError:
            raise
        except sqlite3.Error as exc:
            raise RouteBudgetError(f"route budget close failed closed: {exc}") from exc

    def summary(self) -> dict[str, object]:
        """Return a bounded, recomputable summary for evidence sealing."""
        try:
            with self._connect() as connection:
                run = connection.execute(
                    "SELECT phase, max_legs, created_at, closed_at, end_utc FROM route_budget_runs "
                    "WHERE run_id = ?",
                    (self.run_id,),
                ).fetchone()
                if run is None:
                    raise RouteBudgetError("route budget run is missing")
                (used,) = connection.execute(
                    "SELECT COUNT(*) FROM route_budget_legs WHERE run_id = ?",
                    (self.run_id,),
                ).fetchone()
                statuses = dict(
                    connection.execute(
                        "SELECT status, COUNT(*) FROM route_budget_legs WHERE run_id = ? "
                        "GROUP BY status",
                        (self.run_id,),
                    ).fetchall()
                )
                return {
                    "path": str(self.path.resolve()),
                    "run_id": self.run_id,
                    "phase": run[0],
                    "max_legs": int(run[1]),
                    "used_legs": int(used),
                    "remaining_legs": int(run[1]) - int(used),
                    "created_at": run[2],
                    "closed_at": run[3],
                    "end_utc": run[4],
                    "is_closed": run[3] is not None,
                    "status_counts": statuses,
                    "within_limit": int(used) <= int(run[1]),
                }
        except RouteBudgetError:
            raise
        except sqlite3.Error as exc:
            raise RouteBudgetError(f"route budget summary failed closed: {exc}") from exc
