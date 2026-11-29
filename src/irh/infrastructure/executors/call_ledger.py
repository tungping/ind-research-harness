"""Real execution opt-in switch and unified external call ledger (R0 / I01 / A2 / B2 / B3)."""

from __future__ import annotations

import datetime
import fcntl
import json
import math
import os
import threading
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any


class RealExecutionDisabledError(Exception):
    """Raised when real provider execution is invoked without explicit opt-in."""


class CallBudgetExceededError(Exception):
    """Raised when the real external call budget has been exceeded."""


class CorruptedCallLedgerError(Exception):
    """Raised when the persistent call ledger file is corrupted, invalid JSON, or unreadable."""


def is_real_execution_opted_in() -> bool:
    """Check if real provider execution has been explicitly opted into via environment."""
    val = os.environ.get("IRH_REAL_EXECUTION", "").strip().lower()
    return val in ("1", "true", "yes")


def find_workspace_root(start_dir: Path | None = None) -> Path | None:
    """Traverse up directory tree looking for workspace.toml."""
    current = (start_dir or Path.cwd()).resolve()
    for p in [current, *current.parents]:
        if (p / "workspace.toml").is_file():
            return p
    return None


def resolve_ledger_storage_path(
    storage_path: Path | str | None = None,
    workspace_path: Path | None = None,
) -> Path | None:
    """Resolve stable ledger storage path bound to workspace or environment."""
    if storage_path == ":memory:":
        return None
    if storage_path is not None:
        return Path(storage_path).resolve()
    if workspace_path is not None:
        return (workspace_path / ".irh_call_ledger.json").resolve()
    env_ledger = os.environ.get("IRH_CALL_LEDGER_PATH")
    if env_ledger:
        return Path(env_ledger).resolve()
    env_ws = os.environ.get("IRH_WORKSPACE")
    if env_ws:
        return (Path(env_ws) / ".irh_call_ledger.json").resolve()
    found_ws = find_workspace_root()
    if found_ws is not None:
        return (found_ws / ".irh_call_ledger.json").resolve()
    return (Path.cwd() / ".irh_call_ledger.json").resolve()


@dataclass
class CallLedgerEntry:
    """Record of an external provider call attempt."""

    call_id: str
    timestamp: str
    phase: str
    provider: str
    model: str
    run_id: str | None
    attempt: int
    status: str = "RESERVED"  # RESERVED | COMPLETED | FAILED | CANCELLED
    duration_seconds: float | None = None
    tokens_used: int | None = None
    error_message: str | None = None
    prompt_hash: str | None = None
    prompt_summary: str | None = None
    stdout: str | None = None
    stderr: str | None = None
    exit_code: int | None = None
    parse_status: str | None = None


class RealCallLedger:
    """Unified ledger managing, persisting, and bounding all real external provider calls.

    Tracks research, blind review, compare review, subset re-review, baseline, and grading
    under a single strict budget quota. Persists across processes and restarts.
    """

    def __init__(
        self,
        max_calls: int = 4,
        storage_path: Path | str | None = None,
        workspace_path: Path | None = None,
    ) -> None:
        self.storage_path = resolve_ledger_storage_path(storage_path, workspace_path)
        self.lock_path: Path | None = (
            self.storage_path.parent / f"{self.storage_path.name}.lock"
            if self.storage_path is not None
            else None
        )
        self.max_calls = max_calls
        self.entries: list[CallLedgerEntry] = []
        self._lock = threading.RLock()
        self._in_transaction = False
        if self.storage_path is not None:
            self.sync_from_storage(raise_on_corruption=True)

    @contextmanager
    def _transaction(self) -> Any:
        """Cross-process mutual exclusion transaction wrapping read-modify-write on ledger."""
        with self._lock:
            if self.storage_path is None or self.lock_path is None:
                yield
                return

            self.lock_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.lock_path, "a+", encoding="utf-8") as lock_f:
                fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX)
                self._in_transaction = True
                try:
                    self.sync_from_storage(raise_on_corruption=True)
                    yield
                    self._save_to_storage_unlocked()
                finally:
                    self._in_transaction = False
                    try:
                        fcntl.flock(lock_f.fileno(), fcntl.LOCK_UN)
                    except Exception:
                        pass

    def sync_from_storage(self, raise_on_corruption: bool = True) -> None:
        """Load entries from persistent storage."""
        if self.storage_path is None or self.lock_path is None:
            return
        if not self.storage_path.is_file():
            return

        def _parse_disk_file() -> None:
            assert self.storage_path is not None
            try:
                raw_text = self.storage_path.read_text(encoding="utf-8")
            except Exception as exc:
                if raise_on_corruption:
                    raise CorruptedCallLedgerError(
                        f"Call ledger file at '{self.storage_path}' cannot be read: {exc}"
                    ) from exc
                return

            try:
                data = json.loads(raw_text)
            except Exception as exc:
                if raise_on_corruption:
                    raise CorruptedCallLedgerError(
                        f"Call ledger file at '{self.storage_path}' contains invalid JSON: {exc}"
                    ) from exc
                return

            if not isinstance(data, dict):
                if raise_on_corruption:
                    raise CorruptedCallLedgerError(
                        f"Call ledger file at '{self.storage_path}' is not a JSON object."
                    )
                return

            try:
                if set(data) != {"version", "max_calls", "total_calls_made", "entries"}:
                    raise ValueError("Missing or unexpected ledger fields")
                for key in ("version", "max_calls", "total_calls_made"):
                    if type(data[key]) is not int or data[key] < 0:
                        raise ValueError(f"Invalid integer field: {key}")
                if data["version"] != 1:
                    raise ValueError("Unsupported ledger version")
                raw_entries = data["entries"]
                if not isinstance(raw_entries, list) or data["total_calls_made"] != len(
                    raw_entries
                ):
                    raise ValueError("Invalid entries or inconsistent total")
                entries: list[CallLedgerEntry] = []
                ids = set()
                optional_fields = {
                    "prompt_hash",
                    "prompt_summary",
                    "stdout",
                    "stderr",
                    "exit_code",
                    "parse_status",
                }
                entry_fields = set(CallLedgerEntry.__dataclass_fields__)
                for e in raw_entries:
                    if not isinstance(e, dict):
                        raise ValueError("Invalid entry fields")
                    entry_data = dict(e)
                    missing_optional = entry_fields - set(entry_data)
                    if not missing_optional.issubset(optional_fields):
                        raise ValueError("Invalid entry fields")
                    for field_name in missing_optional:
                        entry_data[field_name] = None
                    if set(entry_data) != entry_fields:
                        raise ValueError("Invalid entry fields")
                    for key in ("call_id", "timestamp", "phase", "provider", "model"):
                        if not isinstance(entry_data[key], str) or not entry_data[key].strip():
                            raise ValueError(f"Invalid entry {key}")
                    datetime.datetime.fromisoformat(entry_data["timestamp"])
                    if entry_data["call_id"] in ids:
                        raise ValueError("Duplicate call ID")
                    ids.add(entry_data["call_id"])
                    if (
                        type(entry_data["attempt"]) is not int
                        or entry_data["attempt"] != len(entries) + 1
                    ):
                        raise ValueError("Invalid attempt sequence")
                    if entry_data["status"] not in {
                        "RESERVED",
                        "COMPLETED",
                        "FAILED",
                        "CANCELLED",
                    }:
                        raise ValueError("Invalid status")
                    for key in ("run_id", "error_message"):
                        if entry_data[key] is not None and not isinstance(entry_data[key], str):
                            raise ValueError(f"Invalid {key}")
                    for key in (
                        "prompt_hash",
                        "prompt_summary",
                        "stdout",
                        "stderr",
                        "parse_status",
                    ):
                        if entry_data[key] is not None and not isinstance(entry_data[key], str):
                            raise ValueError(f"Invalid {key}")
                    if (
                        entry_data["exit_code"] is not None
                        and type(entry_data["exit_code"]) is not int
                    ):
                        raise ValueError("Invalid exit_code")
                    for key in ("duration_seconds", "tokens_used"):
                        value = entry_data[key]
                        if value is not None and (
                            type(value) not in (int, float)
                            or value < 0
                            or not math.isfinite(value)
                            or (key == "tokens_used" and type(value) is not int)
                        ):
                            raise ValueError(f"Invalid {key}")
                    entries.append(CallLedgerEntry(**entry_data))
                self.entries = entries
                self.max_calls = data["max_calls"]
            except Exception as exc:
                if raise_on_corruption:
                    raise CorruptedCallLedgerError(
                        f"Call ledger file at '{self.storage_path}' has corrupted entry schema: {exc}"
                    ) from exc

        if self._in_transaction:
            _parse_disk_file()
        else:
            with self._lock:
                self.lock_path.parent.mkdir(parents=True, exist_ok=True)
                with open(self.lock_path, "a+", encoding="utf-8") as lock_f:
                    fcntl.flock(lock_f.fileno(), fcntl.LOCK_SH)
                    try:
                        _parse_disk_file()
                    finally:
                        try:
                            fcntl.flock(lock_f.fileno(), fcntl.LOCK_UN)
                        except Exception:
                            pass

    def _save_to_storage_unlocked(self) -> None:
        """Persist entries to storage with atomic rename. Caller must hold file lock."""
        if self.storage_path is None:
            return
        self.storage_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "max_calls": self.max_calls,
            "total_calls_made": len(self.entries),
            "entries": [asdict(e) for e in self.entries],
        }
        json_str = json.dumps(payload, indent=2)
        tmp_path = self.storage_path.parent / f"{self.storage_path.name}.tmp.{uuid.uuid4().hex[:8]}"
        tmp_path.write_text(json_str, encoding="utf-8")
        tmp_path.replace(self.storage_path)

    def acquire_call_slot(
        self,
        phase: str,
        provider: str,
        model: str,
        run_id: str | None = None,
        bypass_opt_in_check: bool = False,
    ) -> CallLedgerEntry:
        """Reserve a call slot under the budget.

        Raises:
            RealExecutionDisabledError: If real execution is not explicitly opted in.
            CorruptedCallLedgerError: If the ledger storage file is corrupted.
            CallBudgetExceededError: If the maximum call budget is reached or set to 0.
        """
        if not bypass_opt_in_check and not is_real_execution_opted_in():
            raise RealExecutionDisabledError(
                "Real provider CLI execution is disabled by default. "
                "Explicit opt-in required: set environment variable IRH_REAL_EXECUTION=1."
            )

        with self._transaction():
            if self.max_calls <= 0 or len(self.entries) >= self.max_calls:
                raise CallBudgetExceededError(
                    f"External call budget exceeded: limit is {self.max_calls}, "
                    f"already made {len(self.entries)} calls across all phases."
                )

            entry = CallLedgerEntry(
                call_id=f"call-{uuid.uuid4().hex[:12]}",
                timestamp=datetime.datetime.now(datetime.UTC).isoformat(),
                phase=phase.upper(),
                provider=provider.lower(),
                model=model,
                run_id=run_id,
                attempt=len(self.entries) + 1,
                status="RESERVED",
            )
            self.entries.append(entry)
            return entry

    def record_completion(
        self,
        call_id: str,
        duration_seconds: float,
        tokens_used: int | None = None,
        *,
        prompt_hash: str | None = None,
        prompt_summary: str | None = None,
        stdout: str | None = None,
        stderr: str | None = None,
        exit_code: int | None = 0,
        parse_status: str | None = None,
    ) -> None:
        """Mark a reserved call slot as completed with metrics."""
        with self._transaction():
            for entry in self.entries:
                if entry.call_id == call_id:
                    entry.status = "COMPLETED"
                    entry.duration_seconds = duration_seconds
                    entry.tokens_used = tokens_used
                    entry.prompt_hash = prompt_hash
                    entry.prompt_summary = prompt_summary
                    entry.stdout = stdout
                    entry.stderr = stderr
                    entry.exit_code = exit_code
                    entry.parse_status = parse_status
                    return

    def record_failure(
        self,
        call_id: str,
        error_message: str,
        duration_seconds: float | None = None,
        *,
        prompt_hash: str | None = None,
        prompt_summary: str | None = None,
        stdout: str | None = None,
        stderr: str | None = None,
        exit_code: int | None = None,
        parse_status: str | None = None,
    ) -> None:
        """Mark a reserved call slot as failed."""
        with self._transaction():
            for entry in self.entries:
                if entry.call_id == call_id:
                    entry.status = "FAILED"
                    entry.error_message = error_message
                    entry.duration_seconds = duration_seconds
                    entry.prompt_hash = prompt_hash
                    entry.prompt_summary = prompt_summary
                    entry.stdout = stdout
                    entry.stderr = stderr
                    entry.exit_code = exit_code
                    entry.parse_status = parse_status
                    return

    def record_cancellation(
        self,
        call_id: str,
        reason: str = "Cancelled by client/process termination",
        duration_seconds: float | None = None,
        *,
        prompt_hash: str | None = None,
        prompt_summary: str | None = None,
        stdout: str | None = None,
        stderr: str | None = None,
        exit_code: int | None = None,
    ) -> None:
        """Mark a reserved call slot as cancelled (e.g. process termination or client abort)."""
        with self._transaction():
            for entry in self.entries:
                if entry.call_id == call_id:
                    entry.status = "CANCELLED"
                    entry.error_message = reason
                    entry.duration_seconds = duration_seconds
                    entry.prompt_hash = prompt_hash
                    entry.prompt_summary = prompt_summary
                    entry.stdout = stdout
                    entry.stderr = stderr
                    entry.exit_code = exit_code
                    entry.parse_status = "CANCELLED"
                    return

    def record_parse_result(
        self,
        call_id: str,
        parse_status: str,
        error_message: str | None = None,
    ) -> None:
        """Attach the parser outcome to a completed or failed provider call."""
        with self._transaction():
            for entry in self.entries:
                if entry.call_id == call_id:
                    entry.parse_status = parse_status
                    if error_message:
                        entry.error_message = error_message
                    return

    def constrain_max_calls(self, max_calls: int, *, require_empty: bool = False) -> int:
        """Persist a lower global call ceiling without deleting prior attempts."""
        if type(max_calls) is not int or max_calls < 0:
            raise ValueError("Call budget ceiling must be a non-negative integer.")
        with self._transaction():
            if require_empty and self.entries:
                raise CallBudgetExceededError(
                    "Cannot constrain the call budget because provider attempts already exist."
                )
            if len(self.entries) > max_calls:
                raise CallBudgetExceededError(
                    f"Cannot lower call budget to {max_calls}; {len(self.entries)} attempts already exist."
                )
            self.max_calls = min(self.max_calls, max_calls)
            return self.max_calls

    @property
    def calls_count(self) -> int:
        with self._lock:
            self.sync_from_storage(raise_on_corruption=True)
            return len(self.entries)

    @property
    def remaining_calls(self) -> int:
        with self._lock:
            self.sync_from_storage(raise_on_corruption=True)
            return max(0, self.max_calls - len(self.entries))

    def reset(self, max_calls: int | None = None, clear_storage: bool = True) -> None:
        with self._transaction():
            self.entries.clear()
            if max_calls is not None:
                self.max_calls = max_calls
            if clear_storage and self.storage_path is not None:
                if self.storage_path.is_file():
                    try:
                        self.storage_path.unlink()
                    except Exception:
                        pass

    def to_dict(self) -> dict[str, Any]:
        with self._lock:
            self.sync_from_storage(raise_on_corruption=True)
            return {
                "max_calls": self.max_calls,
                "total_calls_made": len(self.entries),
                "remaining_calls": max(0, self.max_calls - len(self.entries)),
                "storage_path": str(self.storage_path) if self.storage_path else None,
                "entries": [asdict(e) for e in self.entries],
            }


_GLOBAL_CALL_LEDGER: RealCallLedger | None = None
_LEDGER_REGISTRY_LOCK = threading.RLock()
_LEDGER_REGISTRY: dict[Path | None, RealCallLedger] = {}
_DEFAULT_REAL_CALL_BUDGET = 4


def get_real_call_ledger(
    storage_path: Path | str | None = None,
    workspace_path: Path | None = None,
    max_calls: int | None = None,
) -> RealCallLedger:
    """Get a workspace-isolated real call ledger, initializing or updating if params provided."""
    global _GLOBAL_CALL_LEDGER
    with _LEDGER_REGISTRY_LOCK:
        if storage_path is not None or workspace_path is not None:
            resolved_path = resolve_ledger_storage_path(storage_path, workspace_path)
            ledger = _LEDGER_REGISTRY.get(resolved_path)
            if ledger is None:
                ledger = RealCallLedger(
                    max_calls=(max_calls if max_calls is not None else _DEFAULT_REAL_CALL_BUDGET),
                    storage_path=resolved_path if resolved_path is not None else ":memory:",
                )
                _LEDGER_REGISTRY[resolved_path] = ledger
            else:
                if resolved_path is not None:
                    ledger.sync_from_storage(raise_on_corruption=True)
                if max_calls is not None and ledger.max_calls != max_calls:
                    with ledger._transaction():
                        ledger.max_calls = max_calls
            _GLOBAL_CALL_LEDGER = ledger
            return ledger

        if _GLOBAL_CALL_LEDGER is not None:
            if _GLOBAL_CALL_LEDGER.storage_path is not None:
                _GLOBAL_CALL_LEDGER.sync_from_storage(raise_on_corruption=True)
            if max_calls is not None and _GLOBAL_CALL_LEDGER.max_calls != max_calls:
                with _GLOBAL_CALL_LEDGER._transaction():
                    _GLOBAL_CALL_LEDGER.max_calls = max_calls
            return _GLOBAL_CALL_LEDGER

        ledger = RealCallLedger(
            max_calls=(max_calls if max_calls is not None else _DEFAULT_REAL_CALL_BUDGET),
            storage_path=":memory:",
        )
        _LEDGER_REGISTRY[None] = ledger
        _GLOBAL_CALL_LEDGER = ledger
        return ledger


def set_real_call_ledger(ledger: RealCallLedger) -> None:
    """Set global real call ledger instance."""
    global _GLOBAL_CALL_LEDGER
    with _LEDGER_REGISTRY_LOCK:
        _GLOBAL_CALL_LEDGER = ledger
        _LEDGER_REGISTRY[ledger.storage_path] = ledger
