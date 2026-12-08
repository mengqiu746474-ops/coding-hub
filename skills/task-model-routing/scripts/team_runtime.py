#!/usr/bin/env python3
"""Shared, best-effort runtime telemetry for the Coding Hub.

The database stores operational metadata only. Prompts, file contents,
credentials, headers and response bodies never enter it. Every write is
best-effort: an observability failure must never change task execution.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Iterator


# ``team_runtime.py`` is also loaded by name via importlib in tests and the
# control-centre HTTP server. Ensure the sibling metadata adapter is importable
# regardless of how this module is discovered.
_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from codex_metadata import build_project_tree  # noqa: E402
from host_runtime import merge_host_state  # noqa: E402
from host_state import read_snapshots  # noqa: E402


DEFAULT_LEASE_SECONDS = 8.0
DEFAULT_HEARTBEAT_SECONDS = 2.0
NATIVE_LEASE_SECONDS = 45.0
ACTIVE_TURN_SECONDS = 30 * 60.0
OBSERVATION_SECONDS = 45.0
STALL_SILENT_SECONDS = 90
SQLITE_BUSY_MS = 400
ROUTE_FIELDS = {
    "requestedModel": "requested_model",
    "actualModel": "actual_model",
    "routeSource": "route_source",
    "selectionLabel": "selection_label",
}
_RUNTIME_TELEMETRY_KEYS = (
    "phase", "phaseDetail", "step", "maxSteps", "backend", "target",
    "elapsedSeconds", "silentSeconds", "stallSuspected", "toolCount",
    "retryCount", "recentActivity",
)


def _elapsed_since_iso(iso_text: str | None, now_epoch: float) -> int | None:
    if not isinstance(iso_text, str) or not iso_text.strip():
        return None
    try:
        dt = datetime.fromisoformat(iso_text.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return max(0, min(604_800, int(round(now_epoch - dt.timestamp()))))
    except (ValueError, OverflowError):
        return None


def _update_telemetry_meta(meta: dict[str, Any], event: str, payload: dict[str, Any], now_iso: str) -> dict[str, Any]:
    out = dict(meta)
    explicit_phase = _field(payload.get("phase"))
    tool_name = _field(payload.get("toolName") or payload.get("tool_name"))
    phase_detail = _field(payload.get("phaseDetail")) or tool_name
    if event in {"PreToolUse", "PostToolUse"}:
        phase = explicit_phase or ("tool" if event == "PreToolUse" else "thinking")
    elif event == "PreModelRequest":
        phase = explicit_phase or "thinking"
    elif event == "PostModelRequest":
        phase = explicit_phase or "streaming"
    elif event in {"UserPromptSubmit", "SubagentStart"}:
        phase = explicit_phase or "waiting"
    else:
        phase = explicit_phase
    if phase:
        out["phase"] = phase[:64]
    if phase_detail:
        out["phaseDetail"] = phase_detail[:128]
    out["lastProgressAt"] = now_iso
    if tool_name and event in {"PreToolUse", "PostToolUse"}:
        trail = list(out.get("recentActivity") or []) if isinstance(out.get("recentActivity"), list) else []
        if event == "PreToolUse":
            count = int(out.get("toolCount") or 0) + 1
            out["toolCount"] = count
            trail.append({"label": tool_name[:120], "status": "running", "_startedAt": now_iso})
        else:
            updated = False
            for item in reversed(trail):
                if isinstance(item, dict) and item.get("label") == tool_name[:120] and item.get("status") == "running":
                    item["status"] = "completed"
                    started = item.pop("_startedAt", None)
                    if started:
                        try:
                            s_dt = datetime.fromisoformat(started.replace("Z", "+00:00"))
                            n_dt = datetime.fromisoformat(now_iso.replace("Z", "+00:00"))
                            item["durationMs"] = max(0, min(86_400_000, int(round((n_dt - s_dt).total_seconds() * 1000))))
                        except (ValueError, OverflowError):
                            pass
                    updated = True
                    break
            if not updated:
                out["toolCount"] = int(out.get("toolCount") or 0) + 1
                trail.append({"label": tool_name[:120], "status": "completed"})
        out["recentActivity"] = trail[-8:]
    for key in ("step", "maxSteps", "retryCount"):
        val = payload.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
            out[key] = min(val, 10_000)
    backend = _field(payload.get("backend"))
    if backend:
        out["backend"] = backend[:64]
    return out


def _sanitize_runtime_trail(raw: Any) -> list[dict[str, Any]] | None:
    if not isinstance(raw, list):
        return None
    cleaned = []
    for item in raw[-8:]:
        if not isinstance(item, dict) or not isinstance(item.get("label"), str):
            continue
        row: dict[str, Any] = {
            "label": item["label"][:120],
            "status": item.get("status") if item.get("status") in {"running", "completed", "failed", "waiting", "unknown"} else "unknown",
        }
        if isinstance(item.get("durationMs"), int) and not isinstance(item.get("durationMs"), bool):
            row["durationMs"] = max(0, min(86_400_000, item["durationMs"]))
        cleaned.append(row)
    return cleaned or None


def _field(value: Any) -> str | None:
    if isinstance(value, str) and value.strip() and len(value) <= 256 and value.isprintable():
        return value.strip()
    return None


def _route_fields(data: dict[str, Any]) -> dict[str, str]:
    result = {}
    for name, alias in ROUTE_FIELDS.items():
        value = _field(data.get(name)) or _field(data.get(alias))
        if value is not None:
            result[name] = value
    return result


def _host_fields(data: dict[str, Any]) -> dict[str, str]:
    harness = _field(data.get("harness"))
    if harness is None and _field(data.get("routeSource") or data.get("route_source")) == "antigravity-host":
        harness = "antigravity"
    harness_name = _field(data.get("harnessName") or data.get("harness_name"))
    if harness_name is None and harness == "antigravity":
        harness_name = "Antigravity"
    result: dict[str, str] = {}
    if harness is not None:
        result["harness"] = harness
    if harness_name is not None:
        result["harnessName"] = harness_name
    return result


def _metadata(raw: str | None) -> dict[str, Any]:
    try:
        data = json.loads(raw or "{}")
        return data if isinstance(data, dict) else {}
    except (TypeError, ValueError):
        return {}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _state_root() -> Path:
    configured = os.environ.get("CODING_HUB_STATE_DIR")
    if configured:
        return Path(configured).expanduser().resolve()
    codex_home = os.environ.get("CODEX_HOME")
    if codex_home:
        return (Path(codex_home).expanduser() / "coding-hub").resolve()
    return (Path.home() / ".codex" / "coding-hub").resolve()


def state_dir() -> Path:
    root = _state_root()
    try:
        root.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    return root


def database_path() -> Path:
    return state_dir() / "runtime.sqlite3"


def process_identity(pid: int | None = None) -> str | None:
    """Return a process-start token used to detect PID reuse.

    The token is deliberately opaque: it only needs to distinguish one process
    incarnation from a later process that reused the same PID.
    """
    pid = pid or os.getpid()
    try:
        import psutil  # type: ignore
        return f"ct:{psutil.Process(pid).create_time()}"
    except Exception:
        pass
    try:
        fields = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").split()
        return f"st:{fields[21]}"
    except (OSError, IndexError):
        pass
    return f"pid:{pid}:self"


def _connect(path: Path | None = None) -> sqlite3.Connection:
    db = path or database_path()
    try:
        db.parent.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    conn = sqlite3.connect(str(db), timeout=0.5, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_MS}")
    except Exception:
        pass
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS projects (
            project_key TEXT PRIMARY KEY,
            path TEXT NOT NULL,
            label TEXT,
            routes TEXT NOT NULL DEFAULT '[]',
            registered_at TEXT NOT NULL,
            last_seen_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS agents (
            lease_id TEXT PRIMARY KEY,
            source TEXT NOT NULL,
            agent_id TEXT NOT NULL,
            model TEXT,
            project_key TEXT,
            project_path TEXT,
            role TEXT,
            task_id TEXT,
            status TEXT NOT NULL,
            pid INTEGER,
            process_start TEXT,
            started_at TEXT NOT NULL,
            heartbeat_at TEXT NOT NULL,
            expires_at REAL NOT NULL,
            ended_at TEXT,
            metadata_json TEXT
        );
        CREATE INDEX IF NOT EXISTS agents_open_idx ON agents(source, agent_id, ended_at);
        CREATE INDEX IF NOT EXISTS agents_active_idx ON agents(ended_at, expires_at);
        CREATE TABLE IF NOT EXISTS active_turns (
            session_id TEXT NOT NULL,
            turn_id TEXT NOT NULL,
            project_key TEXT,
            project_path TEXT,
            model TEXT,
            requested_model TEXT,
            actual_model TEXT,
            route_source TEXT,
            selection_label TEXT,
            status TEXT NOT NULL,
            started_at TEXT NOT NULL,
            heartbeat_at TEXT NOT NULL,
            expires_at REAL NOT NULL,
            ended_at TEXT,
            metadata_json TEXT,
            PRIMARY KEY(session_id, turn_id)
        );
        CREATE INDEX IF NOT EXISTS active_turns_open_idx
            ON active_turns(ended_at, expires_at, heartbeat_at);
        CREATE TABLE IF NOT EXISTS native_lifecycle_ends (
            session_id TEXT NOT NULL,
            turn_id TEXT NOT NULL,
            ended_at TEXT NOT NULL,
            PRIMARY KEY(session_id, turn_id)
        );
        CREATE TABLE IF NOT EXISTS native_child_ends (
            session_id TEXT NOT NULL,
            turn_id TEXT NOT NULL,
            agent_id TEXT NOT NULL,
            status TEXT NOT NULL,
            ended_at TEXT NOT NULL,
            PRIMARY KEY(session_id, turn_id, agent_id)
        );
        CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source TEXT NOT NULL,
            event_type TEXT NOT NULL,
            agent_id TEXT,
            model TEXT,
            project_key TEXT,
            task_id TEXT,
            occurred_at TEXT NOT NULL,
            metadata_json TEXT
        );
        """
    )
    if conn.execute("PRAGMA user_version").fetchone()[0] < 2:
        # Recheck under the write lock in case another hook is upgrading concurrently.
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                columns = {row["name"] for row in conn.execute("PRAGMA table_info(projects)")}
                if "routes" not in columns:
                    conn.execute("ALTER TABLE projects ADD COLUMN routes TEXT NOT NULL DEFAULT '[]'")
                # Earlier hooks also opened rows for parent turns and model requests.
                # Keep their history but retire leases without a matching start event.
                conn.execute(
                    """UPDATE agents SET ended_at=heartbeat_at
                       WHERE source='native' AND ended_at IS NULL AND NOT EXISTS (
                           SELECT 1 FROM events WHERE source='native' AND event_type='SubagentStart'
                           AND agent_id=agents.agent_id AND project_key IS agents.project_key
                           AND occurred_at BETWEEN agents.started_at AND agents.heartbeat_at)"""
                )
            if version < 2:
                conn.execute("PRAGMA user_version=2")
    return conn


def _project_key(path: Path) -> str:
    return os.path.normcase(str(path.resolve())).casefold()


def register_project(
    project: str | os.PathLike[str],
    *,
    label: str | None = None,
    route: str | None = None,
) -> dict[str, Any]:
    path = Path(project).expanduser()
    if not path.is_absolute():
        raise ValueError("project must be an absolute path")
    path = path.resolve()
    if not path.is_dir():
        raise ValueError("project directory does not exist")
    key = _project_key(path)
    now = utc_now()
    conn = _connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute("SELECT routes FROM projects WHERE project_key=?", (key,)).fetchone()
        routes: list[str] = json.loads(existing["routes"]) if existing else []
        if route and route not in routes:
            routes.append(route)
        conn.execute(
            """INSERT INTO projects(project_key,path,label,routes,registered_at,last_seen_at)
               VALUES(?,?,?,?,?,?)
               ON CONFLICT(project_key) DO UPDATE SET path=excluded.path,
               label=COALESCE(excluded.label, projects.label),
               routes=excluded.routes, last_seen_at=excluded.last_seen_at""",
            (key, str(path), label, json.dumps(routes, ensure_ascii=False), now, now),
        )
        conn.commit()
    finally:
        conn.close()
    return {"key": key, "path": str(path), "label": label, "routes": routes}


def record_event(
    source: str,
    event_type: str,
    *,
    agent_id: str | None = None,
    model: str | None = None,
    project: str | os.PathLike[str] | None = None,
    task_id: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> None:
    """Record a redacted lifecycle event. Telemetry errors are swallowed.

    ``metadata`` is deliberately not persisted: it could carry prompts, file
    contents or exception text that must never reach the runtime database.
    """
    del metadata
    try:
        project_key = None
        if project:
            try:
                project_key = register_project(project)["key"]
            except (OSError, ValueError):
                project_key = None
        conn = _connect()
        try:
            conn.execute(
                """INSERT INTO events(source,event_type,agent_id,model,project_key,task_id,occurred_at,metadata_json)
                   VALUES(?,?,?,?,?,?,?,?)""",
                (str(source)[:80], str(event_type)[:80], str(agent_id)[:200] if agent_id else None,
                 str(model)[:200] if model else None, project_key, str(task_id)[:200] if task_id else None,
                 utc_now(), None),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception:
        return


class Activity:
    def __init__(self, **kwargs: Any) -> None:
        self.source = str(kwargs.get("source") or "unknown")
        self.agent_id = str(kwargs.get("agent_id") or uuid.uuid4().hex)
        self.model = str(kwargs["model"]) if kwargs.get("model") else None
        self.routing = _route_fields(kwargs)
        self.project = kwargs.get("project")
        self.role = str(kwargs["role"]) if kwargs.get("role") else None
        self.task_id = str(kwargs["task_id"]) if kwargs.get("task_id") else None
        self.status = str(kwargs.get("status") or "working")
        self.outcome = "succeeded"
        self.lease_seconds = float(kwargs.get("lease_seconds") or DEFAULT_LEASE_SECONDS)
        self.heartbeat_seconds = float(kwargs.get("heartbeat_seconds") or DEFAULT_HEARTBEAT_SECONDS)
        self.lease_id = uuid.uuid4().hex
        self.pid = os.getpid()
        self.process_start = process_identity(self.pid)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._entered = False

    def _project_fields(self, conn: sqlite3.Connection) -> tuple[str | None, str | None]:
        if self.project:
            path = Path(self.project).resolve()
            return _project_key(path), str(path)
        # Muse resumes may only have the bridge's stable task ID.
        if self.source == "muse" and self.task_id and self.agent_id == self.task_id:
            matches = conn.execute(
                """SELECT DISTINCT project_key, project_path FROM agents
                   WHERE source=? AND agent_id=? AND task_id=? AND role IS ?
                   AND ended_at IS NULL LIMIT 2""",
                (self.source, self.agent_id, self.task_id, self.role),
            ).fetchall()
            if len(matches) == 1:
                return matches[0]["project_key"], matches[0]["project_path"]
        return None, None

    def _write(self) -> None:
        conn = _connect()
        try:
            now = utc_now()
            conn.execute("BEGIN IMMEDIATE")
            project_key, project_path = self._project_fields(conn)
            self._close_prior(conn, project_key, now)
            conn.execute(
                """INSERT INTO agents(lease_id,source,agent_id,model,project_key,project_path,role,task_id,status,pid,process_start,started_at,heartbeat_at,expires_at,metadata_json)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (self.lease_id, self.source, self.agent_id, self.model or self.routing.get("actualModel"), project_key, project_path,
                 self.role, self.task_id, self.status, self.pid, self.process_start, now, now,
                 time.time() + self.lease_seconds, json.dumps(self.routing) if self.routing else None),
            )
            conn.commit()
        finally:
            conn.close()

    def _close_prior(self, conn: sqlite3.Connection, project_key: str | None, now: str) -> None:
        conn.execute(
            """UPDATE agents SET ended_at=?, heartbeat_at=?
               WHERE source=? AND project_key IS ? AND agent_id=? AND task_id IS ?
               AND role IS ? AND ended_at IS NULL""",
            (now, now, self.source, project_key, self.agent_id, self.task_id, self.role),
        )

    def _heartbeat(self) -> None:
        while not self._stop.wait(self.heartbeat_seconds):
            conn = None
            try:
                conn = _connect()
                conn.execute(
                    "UPDATE agents SET heartbeat_at=?, expires_at=? WHERE lease_id=? AND ended_at IS NULL",
                    (utc_now(), time.time() + self.lease_seconds, self.lease_id),
                )
                conn.commit()
            except Exception:
                continue
            finally:
                if conn is not None:
                    conn.close()

    def __enter__(self) -> "Activity":
        try:
            if self.project:
                register_project(self.project, route=self.source)
            self._write()
            self._thread = threading.Thread(target=self._heartbeat, name="coding-hub-heartbeat", daemon=True)
            self._thread.start()
            self._entered = True
        except Exception:
            self._thread = None
        return self

    def close(self) -> None:
        if not self._entered:
            return
        self._stop.set()
        if self._thread:
            try:
                self._thread.join(timeout=max(0.1, min(0.5, self.heartbeat_seconds)))
            except RuntimeError:
                pass
        try:
            conn = _connect()
            now = utc_now()
            if self.outcome == "unknown":
                conn.execute(
                    "UPDATE agents SET status='unknown', heartbeat_at=? WHERE lease_id=? AND ended_at IS NULL",
                    (now, self.lease_id),
                )
            else:
                conn.execute(
                    "UPDATE agents SET status=?, ended_at=?, heartbeat_at=? WHERE lease_id=? AND ended_at IS NULL",
                    (self.outcome, now, now, self.lease_id),
                )
            conn.commit()
            conn.close()
        except Exception:
            pass

    def update_route(self, **fields: Any) -> None:
        self.routing.update(_route_fields(fields))
        extra_meta = {}
        for key in ("phase", "phaseDetail", "backend"):
            val = _field(fields.get(key))
            if val:
                extra_meta[key] = val
        for key in ("step", "maxSteps", "toolCount", "retryCount"):
            val = fields.get(key)
            if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
                extra_meta[key] = val
        if extra_meta:
            extra_meta["lastProgressAt"] = utc_now()
            self.routing.update(extra_meta)
        if not self._entered:
            return
        conn = None
        try:
            conn = _connect()
            conn.execute(
                "UPDATE agents SET metadata_json=? WHERE lease_id=? AND ended_at IS NULL",
                (json.dumps(self.routing, ensure_ascii=False), self.lease_id),
            )
            conn.commit()
        except Exception:
            pass
        finally:
            if conn is not None:
                with contextlib.suppress(Exception):
                    conn.close()

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if exc_type is not None and self.outcome == "succeeded":
            self.outcome = "failed"
        self.close()


def activity(**kwargs: Any) -> Activity:
    return Activity(**kwargs)


@contextlib.contextmanager
def safe_activity(**kwargs: Any) -> Iterator[Activity]:
    with activity(**kwargs) as current:
        yield current


def _pid_is_same(row: sqlite3.Row) -> bool:
    if row["pid"] is None or row["process_start"] is None:
        return True
    current = process_identity(int(row["pid"]))
    return current is not None and current == row["process_start"]


def _native_lease(conn: sqlite3.Connection, agent_id: str, session: str | None,
                  turn: str | None, project_key: str | None, *,
                  require_project_match: bool, include_ended: bool = False) -> sqlite3.Row | None:
    rows = conn.execute(
        """SELECT * FROM agents WHERE source='native' AND agent_id=?
           AND (? OR ended_at IS NULL)
           AND (?=0 OR project_key IS ?)""",
        (agent_id, include_ended or session is None or turn is None,
         require_project_match, project_key),
    )
    matches = []
    for row in rows:
        metadata = _metadata(row["metadata_json"])
        if session is not None and metadata.get("sessionId") != session:
            continue
        if turn is not None and metadata.get("turnId") != turn:
            continue
        matches.append(row)
    if len(matches) != 1 or (not include_ended and matches[0]["ended_at"] is not None):
        return None
    return matches[0]


def _active_turn(conn: sqlite3.Connection, session: str, turn: str) -> sqlite3.Row | None:
    return conn.execute(
        """SELECT * FROM active_turns
           WHERE session_id=? AND turn_id=? AND ended_at IS NULL""",
        (session, turn),
    ).fetchone()


def _native_scope_open(
    conn: sqlite3.Connection, session: str | None, turn: str | None, *, allow_new_turn: bool,
) -> bool:
    if session is None:
        return True
    ended = {
        row["turn_id"] for row in conn.execute(
            """SELECT turn_id FROM native_lifecycle_ends WHERE session_id=?
               AND (? IS NULL OR turn_id IN ('',?)) LIMIT 2""",
            (session, turn, turn),
        )
    }
    if turn is None:
        return not ended
    parent = conn.execute(
        "SELECT ended_at FROM active_turns WHERE session_id=? AND turn_id=?", (session, turn),
    ).fetchone()
    if turn in ended or (parent is not None and parent["ended_at"] is not None):
        return False
    # A session tombstone stays in place. After it, only a new user submission
    # may register a fresh turn; delayed events cannot create unknown turns.
    return "" not in ended or allow_new_turn or parent is not None


def _visible_project_path(
    path: str | os.PathLike[str],
    *,
    _temp_root: Path | None = None,
) -> bool:
    """Keep historical sandboxes and deleted projects out of the live view."""
    try:
        expanded = Path(path).expanduser()
        # Short-circuit non-existent directories before Path.resolve() so Windows
        # nt._getfinalpathname() is not invoked for hundreds of deleted sandbox rows.
        if not expanded.is_dir():
            return False
        candidate = expanded.resolve()
        if not candidate.is_dir():
            return False
        temporary = _temp_root if _temp_root is not None else Path(tempfile.gettempdir()).expanduser().resolve()
        try:
            candidate.relative_to(temporary)
        except ValueError:
            return True
        return False
    except (OSError, ValueError):
        return False


def _upsert_active_turn(
    conn: sqlite3.Connection,
    *,
    session: str,
    turn: str,
    project_key: str | None,
    project_path: str | None,
    model: str | None,
    routing: dict[str, str],
    extra: dict[str, str] | None = None,
    now: str,
    expires: float,
) -> None:
    existing = _active_turn(conn, session, turn)
    previous = _metadata(existing["metadata_json"]) if existing is not None else {}
    merged = {**_route_fields(previous), **_host_fields(previous), **routing, **(extra or {})}
    conn.execute(
        """INSERT INTO active_turns(
               session_id,turn_id,project_key,project_path,model,requested_model,
               actual_model,route_source,selection_label,status,started_at,
               heartbeat_at,expires_at,ended_at,metadata_json
           ) VALUES(?,?,?,?,?,?,?,?,?,'working',?,?,?,NULL,?)
           ON CONFLICT(session_id,turn_id) DO UPDATE SET
               project_key=COALESCE(excluded.project_key,active_turns.project_key),
               project_path=COALESCE(excluded.project_path,active_turns.project_path),
               model=COALESCE(excluded.model,active_turns.model),
               requested_model=COALESCE(excluded.requested_model,active_turns.requested_model),
               actual_model=COALESCE(excluded.actual_model,active_turns.actual_model),
               route_source=COALESCE(excluded.route_source,active_turns.route_source),
               selection_label=COALESCE(excluded.selection_label,active_turns.selection_label),
               status='working',heartbeat_at=excluded.heartbeat_at,
               expires_at=excluded.expires_at,ended_at=NULL,
               metadata_json=excluded.metadata_json
           WHERE active_turns.ended_at IS NULL""",
        (
            session, turn, project_key, project_path, model,
            merged.get("requestedModel"), merged.get("actualModel"),
            merged.get("routeSource"), merged.get("selectionLabel"),
            now, now, expires, json.dumps(merged, ensure_ascii=False) if merged else None,
        ),
    )


def _end_active_turns(
    conn: sqlite3.Connection,
    *,
    session: str,
    turn: str | None,
    status: str,
    now: str,
) -> None:
    conn.execute(
        """UPDATE active_turns
           SET status=?,ended_at=?,heartbeat_at=?
           WHERE session_id=? AND ended_at IS NULL AND (? IS NULL OR turn_id=?)""",
        (status, now, now, session, turn, turn),
    )


def _end_native_leases(
    conn: sqlite3.Connection,
    *,
    session: str,
    turn: str | None,
    status: str,
    now: str,
) -> None:
    rows = conn.execute(
        """SELECT lease_id,metadata_json FROM agents
           WHERE source='native' AND ended_at IS NULL"""
    ).fetchall()
    for row in rows:
        metadata = _metadata(row["metadata_json"])
        if metadata.get("sessionId") != session:
            continue
        if turn is not None and metadata.get("turnId") != turn:
            continue
        if turn is None and metadata.get("turnId"):
            conn.execute(
                """INSERT OR IGNORE INTO native_lifecycle_ends(session_id,turn_id,ended_at)
                   VALUES(?,?,?)""",
                (session, metadata["turnId"], now),
            )
        metadata["terminalSource"] = "parent"
        conn.execute(
            """UPDATE agents SET status=?,ended_at=?,heartbeat_at=?,metadata_json=?
               WHERE lease_id=? AND ended_at IS NULL""",
            (status, now, now, json.dumps(metadata, ensure_ascii=False), row["lease_id"]),
        )


def _unique_native_turn(conn: sqlite3.Connection, session: str) -> str | None:
    """Resolve an omitted turn only when all open evidence agrees on one ID."""
    turns = {
        row["turn_id"] for row in conn.execute(
            "SELECT turn_id FROM active_turns WHERE session_id=? AND ended_at IS NULL",
            (session,),
        )
    }
    for row in conn.execute(
        "SELECT metadata_json FROM agents WHERE source='native' AND ended_at IS NULL"
    ):
        metadata = _metadata(row["metadata_json"])
        if metadata.get("sessionId") == session and metadata.get("turnId"):
            turns.add(metadata["turnId"])
    return next(iter(turns)) if len(turns) == 1 else None


def native_event(payload: dict[str, Any], *, owner_pid: int | None = None) -> None:
    """Record a known hook. Only explicit SubagentStart events create leases."""
    if not isinstance(payload, dict):
        return
    try:
        event = _field(payload.get("hook_event_name"))
        if event not in {
            "UserPromptSubmit", "SubagentStart", "SubagentStop",
            "PreModelRequest", "PostModelRequest", "PreToolUse", "PostToolUse",
            "Stop", "Interrupt", "SessionEnd",
        }:
            return
        agent_id = _field(payload.get("agent_id"))
        session = _field(payload.get("session_id"))
        turn = _field(payload.get("turn_id"))
        routing = _route_fields(payload)
        host_meta = _host_fields(payload)
        model = _field(payload.get("model")) or routing.get("actualModel")
        role = _field(payload.get("agent_type"))
        task_id = _field(payload.get("task_id")) or _field(payload.get("taskId"))
        cwd = payload.get("cwd")
        project_key = project_path = None
        if isinstance(cwd, str) and cwd:
            try:
                project = register_project(cwd, route=host_meta.get("harness") or "native")
                project_key, project_path = project["key"], project["path"]
            except (OSError, ValueError):
                pass

        conn = _connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            now = utc_now()
            expires = time.time() + NATIVE_LEASE_SECONDS

            # SessionEnd may omit cwd or an agent ID. It is authoritative for
            # both the parent turn and every native child in that session.
            if session and event == "SessionEnd":
                conn.executemany(
                    """INSERT OR IGNORE INTO native_lifecycle_ends(session_id,turn_id,ended_at)
                       VALUES(?,?,?)""",
                    [(session, target, now) for target in (["", turn] if turn else [""])],
                )
                _end_active_turns(
                    conn, session=session, turn=None, status="ended", now=now,
                )
                _end_native_leases(conn, session=session, turn=None, status="ended", now=now)

            row = None
            if agent_id and event in {"SubagentStart", "SubagentStop", "PreModelRequest", "PostModelRequest", "PreToolUse", "PostToolUse"}:
                row = _native_lease(
                    conn, agent_id, session, turn, project_key,
                    require_project_match=event == "SubagentStart" and project_key is not None,
                    include_ended=event != "SubagentStart" or (
                        session is not None and turn is not None
                    ),
                )
            if row is not None and project_key is None:
                project_key = row["project_key"]
                project_path = row["project_path"]
            previous_scope = _metadata(row["metadata_json"]) if row is not None else {}
            scope_open = _native_scope_open(
                conn, session or previous_scope.get("sessionId"), turn or previous_scope.get("turnId"),
                allow_new_turn=event == "UserPromptSubmit",
            )
            child_ended = bool(agent_id and session and turn and conn.execute(
                """SELECT 1 FROM native_child_ends
                   WHERE session_id=? AND turn_id=? AND agent_id=?""",
                (session, turn, agent_id),
            ).fetchone())

            if event == "SubagentStop":
                reported = _field(payload.get("status"))
                outcome = (
                    reported
                    if reported in {
                        "completed", "succeeded", "failed", "cancelled", "interrupted",
                    }
                    else "unknown"
                )
                if agent_id and session and turn:
                    conn.execute(
                        """INSERT OR IGNORE INTO native_child_ends(session_id,turn_id,agent_id,status,ended_at)
                           VALUES(?,?,?,?,?)""",
                        (session, turn, agent_id, outcome, now),
                    )
                metadata = _metadata(row["metadata_json"]) if row is not None else {}
                # A child's explicit result can correct its parent's inference.
                # Once explicit, repeated terminal hooks are idempotent.
                if row is not None and (row["ended_at"] is None or metadata.get("terminalSource") == "parent"):
                    metadata["terminalSource"] = "subagent"
                    conn.execute(
                        """UPDATE agents SET status=?,ended_at=COALESCE(ended_at,?),
                               heartbeat_at=?,metadata_json=? WHERE lease_id=?""",
                        (outcome, now, now, json.dumps(metadata, ensure_ascii=False), row["lease_id"]),
                    )
            elif scope_open and not child_ended and (
                (event == "SubagentStart" and agent_id and (row is None or row["ended_at"] is None))
                or (row is not None and row["ended_at"] is None
                    and event in {"PreModelRequest", "PostModelRequest", "PreToolUse", "PostToolUse"})
            ):
                previous = _metadata(row["metadata_json"]) if row is not None else {}
                metadata = _update_telemetry_meta({**_route_fields(previous), **_host_fields(previous), **routing, **host_meta}, event, payload, now)
                for key in ("toolCount", "step", "maxSteps", "retryCount", "recentActivity"):
                    if key in previous and key not in metadata:
                        metadata[key] = previous[key]
                for key, value in (("sessionId", session), ("turnId", turn),
                                   ("permissionMode", _field(payload.get("permission_mode")))):
                    value = value or _field(previous.get(key))
                    if value is not None:
                        metadata[key] = value
                encoded = json.dumps(metadata, ensure_ascii=False)
                if row is None:
                    conn.execute(
                        """INSERT INTO agents(lease_id,source,agent_id,model,project_key,project_path,
                               role,task_id,status,pid,process_start,started_at,heartbeat_at,expires_at,metadata_json)
                           VALUES(?,'native',?,?,?,?,?,?,'working',?,?,?,?,?,?)""",
                        (uuid.uuid4().hex, agent_id, model, project_key, project_path, role, task_id,
                         owner_pid, process_identity(owner_pid) if owner_pid else None, now, now, expires, encoded),
                    )
                else:
                    conn.execute(
                        """UPDATE agents SET model=COALESCE(?,model), role=COALESCE(?,role),
                               task_id=COALESCE(?,task_id),
                               project_key=COALESCE(?,project_key),
                               project_path=COALESCE(?,project_path),
                               heartbeat_at=?, expires_at=?, metadata_json=? WHERE lease_id=?""",
                        (model, role, task_id, project_key, project_path, now, expires,
                         encoded, row["lease_id"]),
                    )

            if event != "SessionEnd" and session:
                # A recorded child owns its request model; it must not replace
                # the parent turn's model or manufacture a parent activity.
                if (
                    turn
                    and project_key
                    and event in {"UserPromptSubmit", "PreModelRequest", "PostModelRequest", "PreToolUse", "PostToolUse"}
                    and row is None
                    and scope_open
                    and not child_ended
                ):
                    turn_existing = _active_turn(conn, session, turn)
                    turn_prev = _metadata(turn_existing["metadata_json"]) if turn_existing is not None else {}
                    turn_extra = _update_telemetry_meta({**turn_prev, **host_meta}, event, payload, now)
                    _upsert_active_turn(
                        conn, session=session, turn=turn,
                        project_key=project_key, project_path=project_path,
                        model=model, routing=routing, extra=turn_extra, now=now,
                        expires=time.time() + ACTIVE_TURN_SECONDS,
                    )
                elif event in {"Stop", "Interrupt"}:
                    target_turn = turn or _unique_native_turn(conn, session)
                    outcome = "completed" if event == "Stop" else "interrupted"
                    child_outcome = "succeeded" if event == "Stop" else "interrupted"
                    if target_turn is not None:
                        conn.execute(
                            """INSERT OR IGNORE INTO native_lifecycle_ends(session_id,turn_id,ended_at)
                               VALUES(?,?,?)""",
                            (session, target_turn, now),
                        )
                        _end_native_leases(
                            conn, session=session, turn=target_turn,
                            status=child_outcome, now=now,
                        )
                        _end_active_turns(
                            conn, session=session, turn=target_turn,
                            status=outcome, now=now,
                        )

            conn.execute(
                """INSERT INTO events(source,event_type,agent_id,model,project_key,task_id,occurred_at)
                   VALUES('native',?,?,?,?,?,?)""",
                (event, agent_id, model, project_key, task_id or turn, now),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception:
        return


def _agent_snapshot_doc(
    row: sqlite3.Row,
    *,
    state: str,
    now_epoch: float,
    end_iso: str | None = None,
) -> tuple[dict[str, Any], dict[str, str]]:
    """Build one sanitized agent snapshot entry shared by active and recently ended rows."""
    meta = _metadata(row["metadata_json"])
    routing = _route_fields(meta)
    elapsed_ref = now_epoch
    if end_iso:
        try:
            elapsed_ref = datetime.fromisoformat(end_iso.replace("Z", "+00:00")).timestamp()
        except (TypeError, ValueError):
            elapsed_ref = now_epoch
    elapsed_sec = _elapsed_since_iso(row["started_at"], elapsed_ref)
    silent_sec = _elapsed_since_iso(meta.get("lastProgressAt"), now_epoch) if state in {"active", "working", "running"} else None
    phase = meta.get("phase")
    stall = bool(end_iso is None and state in {"active", "working", "running"} and phase != "retrying" and silent_sec is not None and silent_sec >= STALL_SILENT_SECONDS)
    agent_doc: dict[str, Any] = {
        "leaseId": row["lease_id"], "source": row["source"], "agentId": row["agent_id"],
        "model": row["model"], "project": row["project_path"], "role": row["role"],
        "taskId": row["task_id"], "status": state, "pid": row["pid"],
        "startedAt": row["started_at"], "heartbeatAt": row["heartbeat_at"],
        "expiresAt": datetime.fromtimestamp(
            row["expires_at"], tz=timezone.utc
        ).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "harness": meta.get("harness") or (
            "antigravity" if routing.get("routeSource") == "antigravity-host"
            else "codex" if row["source"] == "native" else None
        ),
        **({"harnessName": meta["harnessName"]} if meta.get("harnessName") else {}),
        "sessionId": meta.get("sessionId"), "turnId": meta.get("turnId"),
        **{name: routing.get(name) for name in ROUTE_FIELDS},
    }
    if end_iso:
        agent_doc["endedAt"] = end_iso
    if phase:
        agent_doc["phase"] = phase
    if meta.get("phaseDetail"):
        agent_doc["phaseDetail"] = meta["phaseDetail"]
    for int_key in ("step", "maxSteps", "toolCount", "retryCount"):
        if isinstance(meta.get(int_key), int):
            agent_doc[int_key] = meta[int_key]
    if elapsed_sec is not None:
        agent_doc["elapsedSeconds"] = elapsed_sec
    if silent_sec is not None:
        agent_doc["silentSeconds"] = silent_sec
        agent_doc["stallSuspected"] = stall
    trail = _sanitize_runtime_trail(meta.get("recentActivity"))
    if trail:
        agent_doc["recentActivity"] = trail
    return agent_doc, routing


def snapshot(*, stale_after: float = DEFAULT_LEASE_SECONDS) -> dict[str, Any]:
    # Keep the existing keyword for callers. The writer's expiry is authoritative.
    del stale_after
    conn = _connect()
    try:
        conn.execute("BEGIN")
        rows = conn.execute("SELECT * FROM agents WHERE ended_at IS NULL ORDER BY started_at").fetchall()
        completed_rows = conn.execute(
            """SELECT * FROM agents
               WHERE ended_at IS NOT NULL
                 AND source IN ('api', 'team', 'muse')
                 AND role != 'team-controller'
               ORDER BY COALESCE(ended_at, heartbeat_at) DESC
               LIMIT 64"""
        ).fetchall()
        turn_rows = conn.execute(
            """SELECT * FROM active_turns WHERE ended_at IS NULL
               ORDER BY heartbeat_at"""
        ).fetchall()
        projects = {}
        try:
            temp_root: Path | None = Path(tempfile.gettempdir()).expanduser().resolve()
        except (OSError, ValueError):
            temp_root = None
        visible_cache: dict[str, bool] = {}
        for row in conn.execute("SELECT * FROM projects ORDER BY path"):
            raw_project_path = row["path"]
            visible = visible_cache.get(raw_project_path)
            if visible is None:
                visible = _visible_project_path(raw_project_path, _temp_root=temp_root)
                visible_cache[raw_project_path] = visible
            if not visible:
                continue
            try:
                routes = json.loads(row["routes"])
            except (TypeError, ValueError):
                routes = []
            projects[row["project_key"]] = {
                "path": row["path"], "label": row["label"], "routes": routes if isinstance(routes, list) else [],
                "activeAgents": 0, "activeTurns": 0, "models": {}, "routeSources": {},
                "lastSeenAt": row["last_seen_at"], "lastActivityAt": row["last_seen_at"],
            }
        history = conn.execute(
            """SELECT project_key, source, MAX(seen) AS last_seen FROM (
                 SELECT project_key, source, MAX(occurred_at) AS seen FROM events GROUP BY project_key, source
                 UNION ALL
                 SELECT project_key, source, MAX(heartbeat_at) AS seen FROM agents GROUP BY project_key, source
                 UNION ALL
                 SELECT project_key, 'native' AS source, MAX(heartbeat_at) AS seen
                 FROM active_turns GROUP BY project_key
               ) GROUP BY project_key, source"""
        ).fetchall()
    finally:
        conn.close()

    now_epoch = time.time()
    seen_by_source = {}
    for row in history:
        seen = row["last_seen"]
        source = row["source"]
        seen_by_source[source] = max(seen, seen_by_source.get(source, ""))
        project = projects.get(row["project_key"])
        if project:
            project["lastActivityAt"] = project["lastSeenAt"] = max(seen, project["lastActivityAt"])

    agents: list[dict[str, Any]] = []
    controller_states = []
    team_runs = []
    counts = {"active": 0, "api": 0, "native": 0, "muse": 0, "waiting": 0, "unknown": 0}
    active_sources = set()
    active_projects = set()
    for row in rows:
        fresh = row["expires_at"] > now_epoch and _pid_is_same(row)
        state = row["status"] if fresh else "unknown"
        if row["source"] == "team" and row["role"] == "team-controller":
            controller_states.append(state)
            team_runs.append({"taskId": row["task_id"], "project": row["project_path"],
                              "status": state, "heartbeatAt": row["heartbeat_at"],
                              "expiresAt": datetime.fromtimestamp(row["expires_at"], tz=timezone.utc).isoformat()})
            if state in {"active", "working", "running"}:
                active_sources.add("team")
            continue
        agent_doc, routing = _agent_snapshot_doc(row, state=state, now_epoch=now_epoch)
        agents.append(agent_doc)
        if state in {"unknown", "waiting"}:
            counts[state] += 1
            continue
        counts["active"] += 1
        source = row["source"].lower()
        active_sources.add(source)
        active_projects.add(row["project_key"])
        if source in {"api", "native", "muse"}:
            counts[source] += 1
        project = projects.get(row["project_key"])
        if project:
            project["activeAgents"] += 1
            model = routing.get("actualModel") or row["model"]
            for field, value in (("models", model), ("routeSources", routing.get("routeSource"))):
                if value:
                    project[field][value] = project[field].get(value, 0) + 1

    active_turns: list[dict[str, Any]] = []
    for row in turn_rows:
        if row["expires_at"] <= now_epoch or row["status"] != "working":
            continue
        if row["project_key"] not in projects:
            continue
        meta = _metadata(row["metadata_json"])
        routing = _route_fields(meta)
        requested_model = routing.get("requestedModel") or row["requested_model"]
        actual_model = routing.get("actualModel") or row["actual_model"]
        route_source = routing.get("routeSource") or row["route_source"]
        selection_label = routing.get("selectionLabel") or row["selection_label"]
        host_meta = _host_fields({**meta, "routeSource": route_source})
        turn_elapsed = _elapsed_since_iso(row["started_at"], now_epoch)
        turn_silent = _elapsed_since_iso(meta.get("lastProgressAt"), now_epoch)
        turn_phase = meta.get("phase")
        turn_stall = bool(turn_phase != "retrying" and turn_silent is not None and turn_silent >= STALL_SILENT_SECONDS)
        turn = {
            "sessionId": row["session_id"],
            "turnId": row["turn_id"],
            "project": row["project_path"],
            "model": row["model"],
            "status": row["status"],
            "startedAt": row["started_at"],
            "heartbeatAt": row["heartbeat_at"],
            "expiresAt": datetime.fromtimestamp(
                row["expires_at"], tz=timezone.utc
            ).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "requestedModel": requested_model,
            "actualModel": actual_model,
            "routeSource": route_source,
            "selectionLabel": selection_label,
            **host_meta,
        }
        if turn_phase:
            turn["phase"] = turn_phase
        if meta.get("phaseDetail"):
            turn["phaseDetail"] = meta["phaseDetail"]
        if isinstance(meta.get("toolCount"), int):
            turn["toolCount"] = meta["toolCount"]
        if turn_elapsed is not None:
            turn["elapsedSeconds"] = turn_elapsed
        if turn_silent is not None:
            turn["silentSeconds"] = turn_silent
            turn["stallSuspected"] = turn_stall
        turn_trail = _sanitize_runtime_trail(meta.get("recentActivity"))
        if turn_trail:
            turn["recentActivity"] = turn_trail
        active_turns.append(turn)
        active_sources.add("native")
        active_projects.add(row["project_key"])
        project = projects[row["project_key"]]
        project["activeTurns"] += 1
        model = actual_model or row["model"] or requested_model
        for field, value in (("models", model), ("routeSources", route_source)):
            if value:
                project[field][value] = project[field].get(value, 0) + 1

    components = {}
    coverage = {}
    for key, source, entry in (("team", "team", "team-runner"), ("modelRouter", "api", "model-router"),
                               ("muse", "muse", "capability-router"), ("native", "native", "codex-hooks")):
        seen = seen_by_source.get(source)
        recent = False
        if seen:
            try:
                age = now_epoch - datetime.fromisoformat(seen.replace("Z", "+00:00")).timestamp()
                recent = 0 <= age <= OBSERVATION_SECONDS
            except (ValueError, OverflowError, OSError):
                pass
        current = source in active_sources or recent
        source_agents = [agent for agent in agents if agent["source"] == source]
        working_agents = sum(agent["status"] in {"active", "working", "running"} for agent in source_agents)
        source_turns = len(active_turns) if source == "native" else 0
        active_runs = sum(state in {"active", "working", "running"} for state in controller_states) if source == "team" else 0
        source_states = [agent["status"] for agent in source_agents] + (controller_states if source == "team" else [])
        runtime_status = (
            "running" if working_agents or source_turns or active_runs else
            "waiting" if "waiting" in source_states else
            "unknown" if "unknown" in source_states else
            "idle" if seen else "not-observed"
        )
        coverage[source] = current
        components[key] = {
            "source": entry, "capability": "available", "observed": bool(seen),
            "runtimeStatus": runtime_status, "activeAgents": working_agents, "activeTurns": source_turns,
            "activeRuns": active_runs,
            "currentSession": current, "lastSeenAt": seen,
            "status": "connected" if current else (
                "waiting_for_hooks" if source == "native" and not seen else "available"
            ),
        }

    active_project_count = len(active_projects & projects.keys())
    counts["activeProjects"] = active_project_count
    counts["activeTurns"] = len(active_turns)

    recent_completed: list[dict[str, Any]] = []
    for crow in completed_rows:
        raw_proj = crow["project_path"]
        if not raw_proj:
            continue
        proj_visible = visible_cache.get(raw_proj)
        if proj_visible is None:
            proj_visible = _visible_project_path(raw_proj, _temp_root=temp_root)
            visible_cache[raw_proj] = proj_visible
        if not proj_visible:
            continue
        end_iso = crow["ended_at"] or crow["heartbeat_at"]
        if not end_iso:
            continue
        try:
            age_sec = now_epoch - datetime.fromisoformat(end_iso.replace("Z", "+00:00")).timestamp()
        except (TypeError, ValueError, OverflowError, OSError):
            continue
        if age_sec < -60 or age_sec > 3600:
            continue
        c_doc, _ = _agent_snapshot_doc(
            crow,
            state=crow["status"] or "completed",
            now_epoch=now_epoch,
            end_iso=end_iso,
        )
        c_doc["taskTitle"] = f"路由任务 · {crow['task_id'] or crow['agent_id']}"
        recent_completed.append(c_doc)
        if len(recent_completed) >= 12:
            break

    # Attach finished routed-model calls to their project in the tree (latest attempt per task wins).
    active_ids = {(a.get("source"), a.get("agentId")) for a in agents}
    tree_completed: list[dict[str, Any]] = []
    seen_completed: set[tuple[Any, Any]] = set()
    for c_doc in recent_completed:
        key = (c_doc.get("source"), c_doc.get("agentId"))
        if key in active_ids or key in seen_completed:
            continue
        seen_completed.add(key)
        tree_completed.append(c_doc)

    try:
        tree_result = build_project_tree(
            runtime_projects=projects,
            runtime_agents=agents + tree_completed,
            runtime_turns=active_turns,
        )
    except Exception:
        tree_result = {"tree": [], "meta": {}}

    payload = {
        "schemaVersion": 2,
        "generatedAt": utc_now(),
        "activeProjects": active_project_count,
        "activeTurns": len(active_turns),
        "counts": counts,
        "agents": agents,
        "recentCompletedAgents": recent_completed,
        "activeTurnDetails": active_turns,
        "teamRuns": team_runs,
        "projects": list(projects.values()),
        "projectTree": tree_result["tree"],
        "projectTreeMeta": tree_result["meta"],
        "components": components,
        "coverage": coverage,
        "hubRoot": str(Path(__file__).resolve().parents[3]),
        "stateDir": str(state_dir()),
    }
    try:
        return merge_host_state(payload, read_snapshots(state_dir()))
    except Exception:
        payload["nativeSync"] = {"status": "unavailable", "source": "none", "reason": "宿主状态读取失败"}
        for project in payload.get("projectTree", []):
            for chat in project.get("chats", []):
                chat.pop("_knownAgentIds", None)
        return payload
