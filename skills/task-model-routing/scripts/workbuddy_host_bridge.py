#!/usr/bin/env python3
"""Observe WorkBuddy's local project catalog and desktop availability."""

from __future__ import annotations

import argparse
import contextlib
import errno
import math
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import host_state
import workbuddy_hook


SPACE_COLUMNS = frozenset({
    "id", "name", "primary_folder_path", "transport", "status", "deleted_at", "sort_order",
})
SESSION_COLUMNS = frozenset({
    "id", "space_id", "title", "custom_title", "status", "model", "cwd",
    "transport", "deleted_at", "visibility", "last_activity_at", "updated_at",
})
ALLOWED_COLUMNS = {"spaces": SPACE_COLUMNS, "sessions": SESSION_COLUMNS}

PROJECTS_SQL = """
    SELECT id, name, primary_folder_path
    FROM spaces
    WHERE transport = 'local' AND status = 'active'
      AND (deleted_at IS NULL OR deleted_at <= 0)
    ORDER BY sort_order, id
    LIMIT ?
"""

SESSIONS_SQL = """
    SELECT id, space_id, title, custom_title, status, model, cwd
    FROM sessions
    WHERE transport = 'local' AND (deleted_at IS NULL OR deleted_at <= 0)
      AND (visibility IS NULL OR visibility <> 'PRIVATE')
    ORDER BY last_activity_at DESC, updated_at DESC, id
    LIMIT ?
"""


def _safe_text(value, limit):
    if isinstance(value, str):
        return value.strip()[:limit] or None
    return None


def _metadata_authorizer(action, table, column, database, _source):
    if action == sqlite3.SQLITE_SELECT:
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_READ and database == "main" and column in ALLOWED_COLUMNS.get(table, ()):
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


@contextlib.contextmanager
def _open_metadata(path):
    database = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.5)
    try:
        database.row_factory = sqlite3.Row
        database.execute("PRAGMA query_only = ON")
        database.set_authorizer(_metadata_authorizer)
        yield database
    finally:
        database.close()


def read_catalog(path):
    if not path.is_file():
        return [], []
    with _open_metadata(path) as database:
        space_rows = database.execute(PROJECTS_SQL, (host_state.MAX_PROJECTS,)).fetchall()
        session_rows = database.execute(SESSIONS_SQL, (host_state.MAX_THREADS,)).fetchall()

    projects = {}
    for row in space_rows:
        project_id = _safe_text(row["id"], host_state.MAX_ID_LENGTH)
        name = _safe_text(row["name"], host_state.MAX_NAME_LENGTH)
        if project_id and name:
            projects[project_id] = {
                "id": project_id, "name": name,
                "path": _safe_text(row["primary_folder_path"], host_state.MAX_PATH_LENGTH) or "",
            }

    threads = {}
    for row in session_rows:
        thread_id = _safe_text(row["id"], host_state.MAX_ID_LENGTH)
        if not thread_id:
            continue
        project_id = _safe_text(row["space_id"], host_state.MAX_ID_LENGTH)
        title = _safe_text(row["custom_title"], host_state.MAX_TITLE_LENGTH)
        model = _safe_text(row["model"], host_state.MAX_MODEL_LENGTH)
        threads[thread_id] = {
            "id": thread_id,
            "projectId": project_id if project_id in projects else None,
            "title": title or _safe_text(row["title"], host_state.MAX_TITLE_LENGTH),
            "status": "unknown",
            "model": model,
            "modelSource": "persistent-metadata" if model else None,
        }
    return list(projects.values()), list(threads.values())


def _desktop_running():
    if os.name == "nt":
        tasklist = Path(os.environ.get("SystemRoot", "C:/Windows")) / "System32" / "tasklist.exe"
        result = subprocess.run(
            [str(tasklist), "/FI", "IMAGENAME eq WorkBuddy.exe", "/FO", "CSV", "/NH"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=3, check=True, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        return any(line.lower().startswith(b'"workbuddy.exe",') for line in result.stdout.splitlines())
    result = subprocess.run(
        ["ps", "-A", "-o", "comm="], stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=3, check=True,
    )
    return any(
        Path(os.fsdecode(line.strip())).name.casefold() == "workbuddy"
        for line in result.stdout.splitlines()
    )


def _desktop_installed():
    if os.name != "nt":
        return bool(
            shutil.which("workbuddy")
            or Path("/Applications/WorkBuddy.app").is_dir()
            or (Path.home() / "Applications" / "WorkBuddy.app").is_dir()
        )
    import winreg

    paths = (
        r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
        r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall",
    )
    for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for path in paths:
            try:
                key = winreg.OpenKey(root, path)
            except FileNotFoundError:
                continue
            with key:
                for index in range(winreg.QueryInfoKey(key)[0]):
                    try:
                        with winreg.OpenKey(key, winreg.EnumKey(key, index)) as entry:
                            name, _kind = winreg.QueryValueEx(entry, "DisplayName")
                    except FileNotFoundError:
                        continue
                    if isinstance(name, str) and (
                        name.casefold() == "workbuddy" or name.casefold().startswith("workbuddy ")
                    ):
                        return True
    return False


def _availability():
    if _desktop_running():
        return "unsupported", "WorkBuddy 运行中，尚未收到近期任务事件，历史任务状态未知"
    if _desktop_installed():
        return "not-running", "WorkBuddy 未运行"
    return "not-installed", "未检测到 WorkBuddy 安装"


def _overlay_events(threads, events):
    rows = {thread["id"]: thread for thread in threads}
    for event in events:
        identity = event["id"]
        row = rows.setdefault(identity, {"id": identity})
        row["status"] = event["status"]
        if event["model"]:
            row.update(model=event["model"], modelSource="runtime-event")
        if event["parent_id"]:
            row.update(parentThreadId=event["parent_id"], role=event["role"])
    for event in events:
        if event["parent_id"] and not rows[event["id"]].get("projectId"):
            rows[event["id"]]["projectId"] = rows.get(event["parent_id"], {}).get("projectId")
    priority = {event["id"]: rows[event["id"]] for event in events}
    return list({**priority, **rows}.values())[:host_state.MAX_THREADS]


def capture_snapshot(config_dir, state_dir=None):
    expires_at = None
    try:
        availability, reason = _availability()
    except (OSError, subprocess.SubprocessError):
        availability, reason = "error", "无法确认 WorkBuddy 桌面进程状态"
    try:
        projects, threads = read_catalog(config_dir / "workbuddy.db")
    except (OSError, sqlite3.Error):
        projects, threads = [], []
        if availability in {"not-running", "not-installed"}:
            reason += "，本地项目元数据无法读取"
        else:
            availability, reason = "error", "无法读取 WorkBuddy 本地项目元数据"
    if availability == "unsupported" and state_dir is not None:
        try:
            events = workbuddy_hook.recent_events(state_dir, limit=host_state.MAX_THREADS)
            if events:
                threads = _overlay_events(threads, events)
                availability = "ready"
                reason = "WorkBuddy 钩子已收到近期事件，仅覆盖实际观察到的任务；12 秒无事件后状态未知"
                expires_at = min(event["observed_at"] for event in events) + workbuddy_hook.EVENT_LEASE_SECONDS
        except (OSError, sqlite3.Error):
            availability, reason = "error", "无法读取近期 WorkBuddy 钩子事件"
    return {
        "harness": "workbuddy", "availability": availability, "reason": reason,
        "scope": "selected", "complete": False, "omittedAgents": 0,
        "projects": projects, "threads": threads, "_hookExpiresAt": expires_at,
    }


@contextlib.contextmanager
def _singleton(state_dir):
    state_dir.mkdir(parents=True, exist_ok=True)
    with (state_dir / ".workbuddy-bridge.lock").open("a+b") as lock:
        lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise
            yield False
        else:
            yield True


def run_bridge(state_dir, config_dir, *, poll_interval=2.0, max_iterations=None):
    iterations = 0
    failed = False
    try:
        while max_iterations is None or iterations < max_iterations:
            observed_at = datetime.now(UTC)
            started = time.monotonic()
            snapshot = capture_snapshot(config_dir, state_dir)
            iterations += 1
            try:
                lease = host_state.DEFAULT_LEASE_SECONDS
                if (hook_expires_at := snapshot.pop("_hookExpiresAt", None)) is not None:
                    lease = min(lease, hook_expires_at - observed_at.timestamp())
                if time.monotonic() - started >= lease:
                    failed = True
                    print("WorkBuddy metadata arrived after the snapshot lease expired.", file=sys.stderr)
                else:
                    host_state.write_snapshot(state_dir, snapshot, now=observed_at, lease_seconds=lease)
                    failed = False
            except (OSError, ValueError):
                failed = True
                print("WorkBuddy bridge could not refresh the snapshot.", file=sys.stderr)
            if max_iterations is None or iterations < max_iterations:
                time.sleep(max(0.0, poll_interval - (time.monotonic() - started)))
    except KeyboardInterrupt:
        return 0
    return int(failed)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", required=True, type=Path)
    parser.add_argument("--poll-interval", type=float, default=2.0)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--max-iterations", type=int)
    parser.add_argument("--singleton", action="store_true")
    args = parser.parse_args(argv)
    if not math.isfinite(args.poll_interval) or args.poll_interval <= 0:
        parser.error("--poll-interval must be positive and finite")
    if args.max_iterations is not None and args.max_iterations < 1:
        parser.error("--max-iterations must be positive")

    configured = os.environ.get("WORKBUDDY_CONFIG_DIR")
    config_dir = Path(configured).expanduser() if configured else Path.home() / ".workbuddy"
    ownership = _singleton(args.state_dir) if args.singleton else contextlib.nullcontext(True)
    try:
        with ownership as acquired:
            if not acquired:
                return 0
            return run_bridge(
                args.state_dir, config_dir, poll_interval=args.poll_interval,
                max_iterations=1 if args.once else args.max_iterations,
            )
    except OSError:
        print("WorkBuddy bridge could not acquire its instance lock.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

