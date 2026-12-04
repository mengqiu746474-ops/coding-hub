from __future__ import annotations

import json
import math
import os
import re
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any


SCHEMA_VERSION = 1
DEFAULT_LEASE_SECONDS = 12
_MAX_LEASE_SECONDS = 60
MAX_PROJECTS = 300
MAX_THREADS = 500
MAX_OMITTED_AGENTS = 1_000_000

MAX_ID_LENGTH = 256
MAX_NAME_LENGTH = 512
MAX_TITLE_LENGTH = 1024
MAX_PATH_LENGTH = 4096
MAX_MODEL_LENGTH = 256
MAX_MODEL_SOURCE_LENGTH = 64
MAX_AGENT_NAME_LENGTH = 256
MAX_ROLE_LENGTH = 256
MAX_REASON_LENGTH = 256

THREAD_STATUSES = frozenset(
    {
        "active",
        "working",
        "running",
        "idle",
        "waiting",
        "notLoaded",
        "completed",
        "failed",
        "unknown",
    }
)
TELEMETRY_STR_FIELDS = {
    "phase": 64,
    "phaseDetail": 128,
    "backend": 64,
    "target": 256,
}
TELEMETRY_INT_BOUNDS = {
    "step": (1, 10_000),
    "maxSteps": (1, 10_000),
    "elapsedSeconds": (0, 604_800),
    "silentSeconds": (0, 604_800),
    "toolCount": (0, 100_000),
    "retryCount": (0, 1_000),
}
ACTIVITY_STATUSES = frozenset({"running", "completed", "failed", "waiting", "unknown"})
SNAPSHOT_SCOPES = frozenset({"recent", "selected", "all-loaded"})
HOST_AVAILABILITIES = frozenset(
    {"ready", "not-running", "not-installed", "unsupported", "error"}
)

_SLUG_PATTERN = re.compile(r"^[a-z0-9-]{1,64}$")
_SNAPSHOT_NAME_PATTERN = re.compile(r"^(?P<harness>[a-z0-9-]{1,64})\.json$")
_MISSING = object()


def _expect_dict(value: Any, field: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{field} must be an object")
    return value


def _expect_list(value: Any, field: str, maximum: int) -> list[Any]:
    if not isinstance(value, list):
        raise ValueError(f"{field} must be a list")
    if len(value) > maximum:
        raise ValueError(f"{field} exceeds the maximum of {maximum} entries")
    return value


def _string_field(
    value: dict[str, Any],
    key: str,
    maximum: int,
    *,
    optional: bool = False,
) -> str | None:
    raw = value.get(key, _MISSING)
    if raw is _MISSING:
        if optional:
            return None
        raise ValueError(f"{key} is required")
    if raw is None and optional:
        return None
    if not isinstance(raw, str):
        raise ValueError(f"{key} must be a string")
    if len(raw) > maximum:
        raise ValueError(f"{key} exceeds the maximum length of {maximum}")
    return raw


def _sanitize_harness(payload: dict[str, Any]) -> str:
    harness = _string_field(payload, "harness", 64)
    assert harness is not None
    if not _SLUG_PATTERN.fullmatch(harness):
        raise ValueError("harness must match ^[a-z0-9-]{1,64}$")
    return harness


def _sanitize_projects(raw_projects: Any) -> list[dict[str, str]]:
    projects = _expect_list(raw_projects, "projects", MAX_PROJECTS)
    sanitized: list[dict[str, str]] = []
    for index, raw_project in enumerate(projects):
        project = _expect_dict(raw_project, f"projects[{index}]")
        project_id = _string_field(project, "id", MAX_ID_LENGTH)
        name = _string_field(project, "name", MAX_NAME_LENGTH)
        path = _string_field(project, "path", MAX_PATH_LENGTH)
        assert project_id is not None and name is not None and path is not None
        sanitized.append({"id": project_id, "name": name, "path": path})
    _reject_duplicate_nonempty_ids(sanitized, "projects")
    return sanitized


def _reject_duplicate_nonempty_ids(
    records: list[dict[str, Any]], field: str
) -> None:
    seen: set[str] = set()
    for record in records:
        record_id = record["id"]
        if not record_id:
            continue
        if record_id in seen:
            raise ValueError(f"{field} contains a duplicate non-empty id")
        seen.add(record_id)


def sanitize_thread_telemetry(
    thread: dict[str, Any],
    *,
    field_prefix: str = "thread",
) -> dict[str, Any]:
    """Validate optional progress, timing, stall-warning, and activity timeline fields."""
    out: dict[str, Any] = {}
    for key, limit in TELEMETRY_STR_FIELDS.items():
        if key in thread and thread[key] is not None:
            val = _string_field(thread, key, limit, optional=True)
            if val:
                out[key] = val
    for key in ("startedAt", "updatedAt"):
        if key in thread and thread[key] is not None:
            val = _string_field(thread, key, 64, optional=True)
            if val is not None:
                parsed = _parse_timestamp(val)
                out[key] = _format_timestamp(parsed)
    for key, (low, high) in TELEMETRY_INT_BOUNDS.items():
        if key in thread and thread[key] is not None:
            val = thread[key]
            if type(val) is not int or val < low or val > high:
                raise ValueError(f"{field_prefix}.{key} must be an integer between {low} and {high}")
            out[key] = val
    if "step" in out and "maxSteps" in out and out["maxSteps"] < out["step"]:
        raise ValueError(f"{field_prefix}.maxSteps must not be less than step")
    if "stallSuspected" in thread and thread["stallSuspected"] is not None:
        val = thread["stallSuspected"]
        if type(val) is not bool:
            raise ValueError(f"{field_prefix}.stallSuspected must be a boolean")
        out["stallSuspected"] = val
    if "recentActivity" in thread and thread["recentActivity"] is not None:
        items = _expect_list(thread["recentActivity"], f"{field_prefix}.recentActivity", 12)
        cleaned: list[dict[str, Any]] = []
        for idx, raw_item in enumerate(items):
            item = _expect_dict(raw_item, f"{field_prefix}.recentActivity[{idx}]")
            label = _string_field(item, "label", 120)
            status = _string_field(item, "status", 32)
            assert label is not None and status is not None
            if status not in ACTIVITY_STATUSES:
                raise ValueError(f"{field_prefix}.recentActivity[{idx}].status is invalid")
            entry: dict[str, Any] = {"label": label, "status": status}
            if "durationMs" in item and item["durationMs"] is not None:
                dur = item["durationMs"]
                if type(dur) is not int or dur < 0 or dur > 86_400_000:
                    raise ValueError(f"{field_prefix}.recentActivity[{idx}].durationMs is invalid")
                entry["durationMs"] = dur
            cleaned.append(entry)
        out["recentActivity"] = cleaned
    return out


def _sanitize_threads(raw_threads: Any) -> list[dict[str, Any]]:
    threads = _expect_list(raw_threads, "threads", MAX_THREADS)
    sanitized: list[dict[str, Any]] = []
    for index, raw_thread in enumerate(threads):
        thread = _expect_dict(raw_thread, f"threads[{index}]")
        thread_id = _string_field(thread, "id", MAX_ID_LENGTH)
        project_id = _string_field(thread, "projectId", MAX_ID_LENGTH, optional=True)
        title = _string_field(thread, "title", MAX_TITLE_LENGTH, optional=True)
        model = _string_field(thread, "model", MAX_MODEL_LENGTH, optional=True)
        model_source = _string_field(
            thread, "modelSource", MAX_MODEL_SOURCE_LENGTH, optional=True
        )
        status = _string_field(thread, "status", MAX_ID_LENGTH)
        parent_thread_id = _string_field(
            thread, "parentThreadId", MAX_ID_LENGTH, optional=True
        )
        agent_name = _string_field(
            thread, "agentName", MAX_AGENT_NAME_LENGTH, optional=True
        )
        role = _string_field(thread, "role", MAX_ROLE_LENGTH, optional=True)
        assert thread_id is not None and status is not None
        if status not in THREAD_STATUSES:
            raise ValueError(f"threads[{index}].status is not supported")
        entry: dict[str, Any] = {
            "id": thread_id,
            "projectId": project_id,
            "title": title,
            "model": model,
            "modelSource": model_source,
            "status": status,
            "parentThreadId": parent_thread_id,
            "agentName": agent_name,
            "role": role,
        }
        entry.update(sanitize_thread_telemetry(thread, field_prefix=f"threads[{index}]"))
        sanitized.append(entry)
    _reject_duplicate_nonempty_ids(sanitized, "threads")
    return sanitized


def _validate_thread_relationships(
    threads: list[dict[str, str | None]],
) -> None:
    parent_by_id = {
        thread["id"]: thread["parentThreadId"]
        for thread in threads
        if thread["id"] and thread["parentThreadId"]
    }
    completed: set[str] = set()
    for start in parent_by_id:
        path: set[str] = set()
        current = start
        while current in parent_by_id and current not in completed:
            if current in path:
                raise ValueError("thread parent relationships must not contain cycles")
            path.add(current)
            current = parent_by_id[current]
        completed.update(path)


def _sanitize_payload(payload: Any) -> dict[str, Any]:
    body = _expect_dict(payload, "payload")
    availability = body.get("availability", "ready")
    if (
        not isinstance(availability, str)
        or availability not in HOST_AVAILABILITIES
    ):
        raise ValueError(
            "availability must be ready, not-running, not-installed, unsupported, or error"
        )
    reason = _string_field(body, "reason", MAX_REASON_LENGTH, optional=True)
    complete = body.get("complete", False)
    if type(complete) is not bool:
        raise ValueError("complete must be a boolean")
    omitted_agents = body.get("omittedAgents", 0)
    if type(omitted_agents) is not int:
        raise ValueError("omittedAgents must be an integer")
    if omitted_agents < 0 or omitted_agents > MAX_OMITTED_AGENTS:
        raise ValueError(
            f"omittedAgents must be between 0 and {MAX_OMITTED_AGENTS}"
        )
    if complete and omitted_agents > 0:
        raise ValueError("complete cannot be true when omittedAgents is positive")
    scope = body.get("scope", "selected")
    if not isinstance(scope, str) or scope not in SNAPSHOT_SCOPES:
        raise ValueError("scope must be recent, selected, or all-loaded")
    projects = _sanitize_projects(body.get("projects"))
    threads = _sanitize_threads(body.get("threads"))
    _validate_thread_relationships(threads)
    return {
        "harness": _sanitize_harness(body),
        "availability": availability,
        "reason": reason,
        "projects": projects,
        "threads": threads,
        "complete": complete,
        "omittedAgents": omitted_agents,
        "scope": scope,
    }


def _coerce_now(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(UTC)
    if not isinstance(now, datetime):
        raise TypeError("now must be a datetime")
    if now.tzinfo is None or now.utcoffset() is None:
        return now.replace(tzinfo=UTC)
    return now.astimezone(UTC)


def _coerce_lease_seconds(lease_seconds: int | float) -> float:
    if isinstance(lease_seconds, bool) or not isinstance(lease_seconds, (int, float)):
        raise TypeError("lease_seconds must be a number")
    lease = float(lease_seconds)
    if not math.isfinite(lease) or lease <= 0 or lease > _MAX_LEASE_SECONDS:
        raise ValueError(
            f"lease_seconds must be positive, finite, and at most {_MAX_LEASE_SECONDS}"
        )
    return lease


def _format_timestamp(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _parse_timestamp(value: Any) -> datetime:
    if not isinstance(value, str):
        raise ValueError("timestamp must be a string")
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("timestamp must include a timezone")
    return parsed.astimezone(UTC)


def _snapshot_path(state_dir: str | os.PathLike[str], harness: str) -> Path:
    if not _SLUG_PATTERN.fullmatch(harness):
        raise ValueError("invalid harness slug")
    return Path(state_dir) / "host-snapshots" / f"{harness}.json"


def write_snapshot(
    state_dir: str | os.PathLike[str],
    payload: dict[str, Any],
    now: datetime | None = None,
    lease_seconds: int | float = DEFAULT_LEASE_SECONDS,
) -> dict[str, Any]:
    """Sanitize and atomically persist one harness snapshot."""
    sanitized = _sanitize_payload(payload)
    observed_at = _coerce_now(now)
    lease = _coerce_lease_seconds(lease_seconds)
    try:
        expires_at = observed_at + timedelta(seconds=lease)
    except OverflowError as exc:
        raise ValueError("lease_seconds produces an invalid expiry") from exc

    unavailable = sanitized["availability"] != "ready"
    if unavailable:
        sanitized["threads"] = [
            {**thread, "status": "unknown", "stallSuspected": False}
            if "stallSuspected" in thread
            else {**thread, "status": "unknown"}
            for thread in sanitized["threads"]
        ]
    record: dict[str, Any] = {
        **sanitized,
        "observedAt": _format_timestamp(observed_at),
        "expiresAt": _format_timestamp(expires_at),
        "schemaVersion": SCHEMA_VERSION,
        "status": "unavailable" if unavailable else "connected",
    }

    target = _snapshot_path(state_dir, sanitized["harness"])
    snapshot_dir = target.parent
    if snapshot_dir.is_symlink():
        raise ValueError("host-snapshots must not be a symlink")
    snapshot_dir.mkdir(parents=True, exist_ok=True)

    descriptor, temporary_name = tempfile.mkstemp(
        dir=snapshot_dir,
        prefix=f".{sanitized['harness']}.",
        suffix=".tmp",
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(record, stream, ensure_ascii=False, separators=(",", ":"))
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary_path, target)
    finally:
        temporary_path.unlink(missing_ok=True)

    return record


def _read_record(
    path: Path,
    expected_harness: str,
    current: datetime,
) -> dict[str, Any] | None:
    try:
        with path.open("r", encoding="utf-8") as stream:
            stored = json.load(stream)
        if not isinstance(stored, dict):
            return None
        if type(stored.get("schemaVersion")) is not int:
            return None
        if stored.get("schemaVersion") != SCHEMA_VERSION:
            return None
        if stored.get("status") not in {"connected", "stale", "unavailable"}:
            return None

        sanitized = _sanitize_payload(stored)
        if sanitized["harness"] != expected_harness:
            return None

        observed_at = _parse_timestamp(stored.get("observedAt"))
        expires_at = _parse_timestamp(stored.get("expiresAt"))
        if expires_at < observed_at:
            return None
        if observed_at > current:
            return None
        if expires_at - observed_at > timedelta(seconds=_MAX_LEASE_SECONDS):
            return None
        if expires_at > current + timedelta(seconds=_MAX_LEASE_SECONDS):
            return None
        return {
            **sanitized,
            "observedAt": _format_timestamp(observed_at),
            "expiresAt": _format_timestamp(expires_at),
            "schemaVersion": SCHEMA_VERSION,
        }
    except (
        OSError,
        UnicodeError,
        json.JSONDecodeError,
        TypeError,
        ValueError,
        OverflowError,
        RecursionError,
    ):
        return None


def read_snapshots(
    state_dir: str | os.PathLike[str],
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Read valid snapshots and derive freshness from their recorded expiry."""
    current = _coerce_now(now)
    snapshot_dir = Path(state_dir) / "host-snapshots"
    if snapshot_dir.is_symlink() or not snapshot_dir.is_dir():
        return []

    try:
        entries = sorted(os.scandir(snapshot_dir), key=lambda entry: entry.name)
    except OSError:
        return []

    snapshots: list[dict[str, Any]] = []
    for entry in entries:
        match = _SNAPSHOT_NAME_PATTERN.fullmatch(entry.name)
        if match is None:
            continue
        try:
            if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                continue
        except OSError:
            continue

        record = _read_record(Path(entry.path), match.group("harness"), current)
        if record is None:
            continue
        expires_at = _parse_timestamp(record["expiresAt"])
        if current >= expires_at:
            record["status"] = "stale"
            record["threads"] = [
                {**thread, "status": "unknown", "stallSuspected": False}
                if "stallSuspected" in thread
                else {**thread, "status": "unknown"}
                for thread in record["threads"]
            ]
        elif record["availability"] != "ready":
            record["status"] = "unavailable"
            record["threads"] = [
                {**thread, "status": "unknown", "stallSuspected": False}
                if "stallSuspected" in thread
                else {**thread, "status": "unknown"}
                for thread in record["threads"]
            ]
        else:
            record["status"] = "connected"
        snapshots.append(record)
    return snapshots


__all__ = [
    "DEFAULT_LEASE_SECONDS",
    "HOST_AVAILABILITIES",
    "MAX_OMITTED_AGENTS",
    "MAX_PROJECTS",
    "MAX_REASON_LENGTH",
    "MAX_THREADS",
    "SNAPSHOT_SCOPES",
    "THREAD_STATUSES",
    "read_snapshots",
    "sanitize_thread_telemetry",
    "write_snapshot",
]
