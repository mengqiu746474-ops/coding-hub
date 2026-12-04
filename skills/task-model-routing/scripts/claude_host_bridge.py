#!/usr/bin/env python3
"""Read Claude Code Agent View metadata and publish local Coding Hub snapshots."""

from __future__ import annotations

import argparse
import contextlib
import errno
import hashlib
import json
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
from codex_metadata import normalize_path


HARNESS = "claude-code"
NPM_PACKAGE = "@anthropic-ai/claude-code"
CLI_TIMEOUT = 5
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
PROCESS_STATES = {"busy": "active", "waiting": "waiting", "idle": "idle"}
JOB_STATES = {
    "working": "active", "blocked": "waiting", "done": "completed",
    "failed": "failed", "stopped": "idle",
}


class BridgeError(RuntimeError):
    """A fixed diagnostic that never includes CLI output."""

    def __init__(self, availability, reason):
        super().__init__(reason)
        self.availability = availability


@contextlib.contextmanager
def instance_lock(state_dir):
    state_dir.mkdir(parents=True, exist_ok=True)
    with (state_dir / ".claude-code-bridge.lock").open("a+b") as marker:
        marker.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(marker.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(marker.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise
            yield False
        else:
            yield True


def _npm_command(shim):
    # Invoke the installed package entry point directly. Windows npm shims are
    # batch scripts, and passing a shim to subprocess can still invoke cmd.exe.
    try:
        package = (shim.parent / "node_modules" / NPM_PACKAGE).resolve()
        metadata = json.loads((package / "package.json").read_text(encoding="utf-8"))
        if not isinstance(metadata, dict) or metadata.get("name") != NPM_PACKAGE:
            return None
        entry = metadata.get("bin")
        if isinstance(entry, dict):
            entry = entry.get("claude")
        if not isinstance(entry, str) or not entry:
            return None
        target = (package / entry).resolve()
        if not target.is_relative_to(package) or not target.is_file():
            return None
    except (OSError, ValueError, RuntimeError):
        return None
    suffix = target.suffix.lower()
    if suffix == ".exe":
        return [str(target)]
    if suffix in {".js", ".mjs", ".cjs"}:
        node = shutil.which("node")
        if node and Path(node).suffix.lower() == ".exe":
            return [str(Path(node).absolute()), str(target)]
    return None


def find_claude():
    on_windows = os.name == "nt"
    on_path = shutil.which("claude")
    native = Path.home() / ".local" / "bin" / ("claude.exe" if on_windows else "claude")
    candidates = [Path(on_path), native] if on_path else [native]
    if on_windows and (appdata := os.environ.get("APPDATA")):
        candidates.append(Path(appdata) / "npm" / "claude.cmd")

    for candidate in candidates:
        if not candidate.is_file():
            continue
        suffix = candidate.suffix.lower()
        if not on_windows or suffix == ".exe":
            return [str(candidate.absolute())]
        if suffix in {".cmd", ".bat"} and (command := _npm_command(candidate)):
            return command
    if any(candidate.is_file() for candidate in candidates):
        raise BridgeError("unsupported", "Claude Code 启动方式无法由采集器直接调用。")
    raise BridgeError("not-installed", "未找到本机 Claude Code 客户端。")


def read_agent_view(command):
    try:
        result = subprocess.run(
            [*command, "agents", "--json"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=CLI_TIMEOUT, shell=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        raise BridgeError("error", "Claude Code 状态查询超时。") from None
    except OSError:
        raise BridgeError("error", "无法运行 Claude Code 状态查询。") from None
    if result.returncode != 0:
        raise BridgeError("error", "Claude Code 状态查询未成功。")
    if len(result.stdout) > MAX_RESPONSE_BYTES:
        raise BridgeError("error", "Claude Code 状态数据超出采集上限。")
    try:
        rows = json.loads(result.stdout)
    except (ValueError, RecursionError):
        raise BridgeError("error", "Claude Code 状态查询未返回有效 JSON。") from None
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise BridgeError("error", "Claude Code 状态返回格式无效。")
    return rows


def _text(value, maximum):
    if isinstance(value, str) and (stripped := value.strip()) and len(stripped) <= maximum:
        return stripped
    return None


def _absolute_cwd(value):
    raw = _text(value, host_state.MAX_PATH_LENGTH)
    if not raw or "\x00" in raw or not Path(raw).is_absolute():
        return None
    return raw


def _registered_names(state_dir):
    database = state_dir / "runtime.sqlite3"
    if not database.is_file():
        return {}
    try:
        uri = database.absolute().as_uri() + "?mode=ro"
        with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=0.25)) as connection:
            rows = connection.execute("SELECT path, label FROM projects WHERE label IS NOT NULL").fetchall()
    except sqlite3.Error:
        return {}
    names = {}
    for raw, label in rows:
        if cwd := _absolute_cwd(raw):
            key = normalize_path(cwd)
            name = _text(label, host_state.MAX_NAME_LENGTH)
            if key and name:
                names[key] = name
    return names


def _session_id(row):
    session = _text(row.get("sessionId"), host_state.MAX_ID_LENGTH)
    job = _text(row.get("id"), host_state.MAX_ID_LENGTH)
    if session or job:
        return session or job
    pid = row.get("pid")
    return f"process-{pid}" if type(pid) is int and 0 < pid <= 2**32 - 1 else None


def _session_status(row):
    status = _text(row.get("status"), 32)
    state = _text(row.get("state"), 32)
    return PROCESS_STATES.get(status) or JOB_STATES.get(state, "unknown")


def _payload(availability, reason, projects=(), threads=()):
    return {
        "harness": HARNESS, "scope": "all-loaded", "complete": False,
        "availability": availability, "reason": reason,
        "projects": list(projects), "threads": list(threads),
    }


def project_agent_view(rows, names):
    projects = {}
    threads = {}
    for row in rows:
        cwd = _absolute_cwd(row.get("cwd"))
        thread_id = _session_id(row)
        if not cwd or not thread_id or row.get("kind") not in ("interactive", "background"):
            raise BridgeError("error", "Claude Code 状态缺少有效的会话标识或工作目录。")
        key = normalize_path(cwd)
        if not key:
            raise BridgeError("error", "无法核实 Claude Code 会话的工作目录。")
        if thread_id in threads or len(threads) >= host_state.MAX_THREADS:
            continue
        if key not in projects:
            if len(projects) >= host_state.MAX_PROJECTS:
                continue
            project_name = names.get(key) or (Path(cwd).name or cwd)[:host_state.MAX_NAME_LENGTH]
            projects[key] = {
                "id": hashlib.sha256(key.encode("utf-8")).hexdigest(),
                "name": project_name,
                "path": cwd,
            }
        title = _text(row.get("name"), host_state.MAX_TITLE_LENGTH)
        parent = _text(row.get("parentSessionId"), host_state.MAX_ID_LENGTH)
        parent = parent if parent != thread_id else None
        threads[thread_id] = {
            "id": thread_id, "projectId": projects[key]["id"], "title": title,
            "status": _session_status(row),
            "parentThreadId": parent,
            "agentName": _text(title, host_state.MAX_AGENT_NAME_LENGTH) if parent else None,
        }
    return _payload(
        "ready", "已读取 Claude Code Agent View 会话状态。当前接口未提供模型信息。",
        projects.values(), threads.values(),
    )


def poll(state_dir):
    try:
        rows = read_agent_view(find_claude())
        return project_agent_view(rows, _registered_names(state_dir) if rows else {})
    except BridgeError as exc:
        return _payload(exc.availability, str(exc))


def run_bridge(state_dir, *, poll_interval=2.0, max_iterations=None):
    iterations = 0
    while max_iterations is None or iterations < max_iterations:
        iterations += 1
        started = time.monotonic()
        observed_at = datetime.now(UTC)
        payload = poll(state_dir)
        if payload["availability"] == "ready" and time.monotonic() - started >= host_state.DEFAULT_LEASE_SECONDS:
            payload = _payload("error", "Claude Code 状态超过有效期，已丢弃本轮数据。")
        try:
            host_state.write_snapshot(state_dir, payload, now=observed_at)
        except ValueError:
            payload = _payload("error", "Claude Code 状态未通过快照校验。")
            host_state.write_snapshot(state_dir, payload, now=observed_at)
        if max_iterations is not None and iterations >= max_iterations:
            return int(payload["availability"] != "ready")
        time.sleep(max(0.0, poll_interval - (time.monotonic() - started)))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", required=True, type=Path)
    parser.add_argument("--poll-interval", default=2.0, type=float)
    parser.add_argument("--singleton", action="store_true", help="Launcher compatibility. The lock is always enabled.")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--max-iterations", type=int)
    args = parser.parse_args(argv)
    if not math.isfinite(args.poll_interval) or args.poll_interval <= 0:
        parser.error("--poll-interval must be positive and finite")
    if args.max_iterations is not None and args.max_iterations < 1:
        parser.error("--max-iterations must be positive")
    try:
        with instance_lock(args.state_dir) as acquired:
            if not acquired:
                return 0
            return run_bridge(
                args.state_dir, poll_interval=args.poll_interval,
                max_iterations=1 if args.once else args.max_iterations,
            )
    except KeyboardInterrupt:
        return 0
    except (OSError, ValueError):
        print("无法保存 Claude Code 采集状态。", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
