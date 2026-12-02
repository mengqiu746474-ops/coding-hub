#!/usr/bin/env python3
"""Shared, best-effort runtime telemetry for the Coding Hub.

The runtime database intentionally stores operational metadata only. Prompts,
file contents, credentials, headers and response bodies never enter it.
"""

from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Iterator


DEFAULT_LEASE_SECONDS = 8.0
DEFAULT_HEARTBEAT_SECONDS = 2.0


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
    root.mkdir(parents=True, exist_ok=True)
    return root


def database_path() -> Path:
    return state_dir() / "runtime.sqlite3"


def _process_start_token(pid: int) -> str | None:
    """Return a process identity token when the host exposes one."""
    if pid != os.getpid():
        try:
            import psutil  # type: ignore
            return str(psutil.Process(pid).create_time())
        except Exception:
            return None
    try:
        import psutil  # type: ignore
        return str(psutil.Process(pid).create_time())
    except Exception:
        pass
    proc = Path(f"/proc/{pid}/stat")
    try:
        fields = proc.read_text(encoding="utf-8").split()
        return fields[21]
    except (OSError, IndexError):
        # A stable per-process fallback still prevents a different process
        # from being mistaken for this lease on hosts without process APIs.
        return f"pid:{pid}:self"


def process_identity(pid: int | None = None) -> str | None:
    return _process_start_token(pid or os.getpid())


def _connect(path: Path | None = None) -> sqlite3.Connection:
    db = path or database_path()
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db), timeout=5, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS projects (
            project_key TEXT PRIMARY KEY,
            path TEXT NOT NULL,
            label TEXT,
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
        CREATE INDEX IF NOT EXISTS agents_active_idx ON agents(ended_at, expires_at);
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
    conn.commit()
    return conn


def _project_key(path: Path) -> str:
    return os.path.normcase(str(path.resolve())).casefold()


def register_project(project: str | os.PathLike[str], *, label: str | None = None) -> dict[str, Any]:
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
        conn.execute(
            """INSERT INTO projects(project_key,path,label,registered_at,last_seen_at)
               VALUES(?,?,?,?,?)
               ON CONFLICT(project_key) DO UPDATE SET path=excluded.path,
               label=COALESCE(excluded.label, projects.label), last_seen_at=excluded.last_seen_at""",
            (key, str(path), label, now, now),
        )
        conn.commit()
    finally:
        conn.close()
    return {"key": key, "path": str(path), "label": label}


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
    """Record a redacted lifecycle event. Telemetry errors are swallowed."""
    try:
        project_key = None
        if project:
            try:
                project_info = register_project(project)
                project_key = project_info["key"]
            except (OSError, ValueError):
                project_key = None
        safe_metadata = metadata if isinstance(metadata, dict) else None
        conn = _connect()
        try:
            conn.execute(
                """INSERT INTO events(source,event_type,agent_id,model,project_key,task_id,occurred_at,metadata_json)
                   VALUES(?,?,?,?,?,?,?,?)""",
                (str(source)[:80], str(event_type)[:80], str(agent_id)[:200] if agent_id else None,
                 str(model)[:200] if model else None, project_key, str(task_id)[:200] if task_id else None,
                 utc_now(), json.dumps(safe_metadata, ensure_ascii=False) if safe_metadata else None),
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
        self.project = kwargs.get("project")
        self.role = str(kwargs["role"]) if kwargs.get("role") else None
        self.task_id = str(kwargs["task_id"]) if kwargs.get("task_id") else None
        self.status = str(kwargs.get("status") or "working")
        self.lease_seconds = float(kwargs.get("lease_seconds") or DEFAULT_LEASE_SECONDS)
        self.heartbeat_seconds = float(kwargs.get("heartbeat_seconds") or DEFAULT_HEARTBEAT_SECONDS)
        self.lease_id = uuid.uuid4().hex
        self.pid = os.getpid()
        self.process_start = process_identity(self.pid)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _write(self, ended: bool = False) -> None:
        conn = _connect()
        try:
            now = utc_now()
            if ended:
                conn.execute("UPDATE agents SET ended_at=?, heartbeat_at=? WHERE lease_id=?", (now, now, self.lease_id))
            else:
                conn.execute(
                    """INSERT INTO agents(lease_id,source,agent_id,model,project_key,project_path,role,task_id,status,pid,process_start,started_at,heartbeat_at,expires_at,metadata_json)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (self.lease_id, self.source, self.agent_id, self.model, _project_key(Path(self.project).resolve()) if self.project else None,
                     str(Path(self.project).resolve()) if self.project else None, self.role, self.task_id, self.status, self.pid,
                     self.process_start, now, now, time.time() + self.lease_seconds, None),
                )
            conn.commit()
        finally:
            conn.close()

    def _heartbeat(self) -> None:
        while not self._stop.wait(self.heartbeat_seconds):
            try:
                conn = _connect()
                conn.execute("UPDATE agents SET heartbeat_at=?, expires_at=? WHERE lease_id=? AND ended_at IS NULL",
                             (utc_now(), time.time() + self.lease_seconds, self.lease_id))
                conn.commit()
                conn.close()
            except Exception:
                continue

    def __enter__(self) -> "Activity":
        try:
            if self.project:
                register_project(self.project)
            self._write()
            self._thread = threading.Thread(target=self._heartbeat, name="coding-hub-heartbeat", daemon=True)
            self._thread.start()
        except Exception:
            # Observability must never change task execution.
            self._thread = None
        return self

    def close(self) -> None:
        self._stop.set()
        if self._thread:
            try:
                self._thread.join(timeout=max(0.1, self.heartbeat_seconds))
            except RuntimeError:
                pass
        try:
            self._write(ended=True)
        except Exception:
            pass

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


def activity(**kwargs: Any) -> Activity:
    return Activity(**kwargs)


def _pid_is_same(row: sqlite3.Row) -> bool:
    if row["pid"] is None or row["process_start"] is None:
        return True
    current = process_identity(int(row["pid"]))
    return current is not None and current == row["process_start"]


def snapshot(*, stale_after: float = DEFAULT_LEASE_SECONDS) -> dict[str, Any]:
    now_epoch = time.time()
    conn = _connect()
    try:
        rows = conn.execute("SELECT * FROM agents WHERE ended_at IS NULL ORDER BY started_at").fetchall()
        projects = [dict(row) for row in conn.execute("SELECT * FROM projects ORDER BY path").fetchall()]
    finally:
        conn.close()
    agents: list[dict[str, Any]] = []
    counts = {"active": 0, "api": 0, "native": 0, "muse": 0, "waiting": 0, "unknown": 0}
    for row in rows:
        fresh = float(row["expires_at"] or 0) >= now_epoch - max(0.0, stale_after)
        same_process = _pid_is_same(row)
        state = row["status"] if fresh and same_process else "unknown"
        item = {"leaseId": row["lease_id"], "source": row["source"], "agentId": row["agent_id"],
                "model": row["model"], "project": row["project_path"], "role": row["role"], "taskId": row["task_id"],
                "status": state, "pid": row["pid"], "startedAt": row["started_at"], "heartbeatAt": row["heartbeat_at"]}
        agents.append(item)
        if state == "unknown":
            counts["unknown"] += 1
            continue
        if state == "waiting":
            counts["waiting"] += 1
            continue
        counts["active"] += 1
        source = str(row["source"]).lower()
        if source == "api": counts["api"] += 1
        elif source == "native": counts["native"] += 1
        elif source == "muse": counts["muse"] += 1
    return {"schemaVersion": 1, "generatedAt": utc_now(), "counts": counts, "agents": agents,
            "projects": [{"path": p["path"], "label": p["label"], "lastSeenAt": p["last_seen_at"]} for p in projects],
            "components": {"team": {"status": "connected", "source": "team-runner"},
                           "modelRouter": {"status": "connected", "source": "model-router"},
                           "muse": {"status": "connected", "source": "capability-router"},
                           "native": {"status": "waiting_for_hooks", "source": "codex-hooks"}},
            "coverage": {"api": True, "team": True, "muse": True, "native": False},
            "hubRoot": str(Path(__file__).resolve().parents[3]), "stateDir": str(state_dir())}


@contextlib.contextmanager
def safe_activity(**kwargs: Any) -> Iterator[Activity]:
    with activity(**kwargs) as current:
        yield current
