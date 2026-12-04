#!/usr/bin/env python3
"""Publish allowlisted WorkBuddy engine hook metadata to a local observation store."""

from __future__ import annotations

import argparse
import base64
import contextlib
import json
import os
import shlex
import shutil
import sqlite3
import stat
import sys
import tempfile
import time
import uuid
from pathlib import Path


EVENT_LEASE_SECONDS = 12
MAX_INPUT_BYTES = 8 * 1024 * 1024
EVENT_DATABASE = "workbuddy-hook-events.sqlite3"
EVENTS = {
    "UserPromptSubmit": "working",
    "PreToolUse": "working",
    "PostToolUse": "working",
    "Stop": "idle",
    "StopFailure": "failed",
    "SessionEnd": "notLoaded",
    "SubagentStart": "working",
    "SubagentStop": "idle",
}
HEARTBEATS = frozenset({"PreToolUse", "PostToolUse"})
TERMINALS = frozenset({"Stop", "StopFailure", "SubagentStop"})
CHILD_EVENTS = frozenset({"SubagentStart", "SubagentStop"})

CREATE_EVENTS = """
    CREATE TABLE IF NOT EXISTS observations(
        id TEXT PRIMARY KEY,
        parent_id TEXT,
        generation_id TEXT,
        model TEXT,
        role TEXT,
        status TEXT NOT NULL,
        observed_at REAL NOT NULL
    )
"""
SELECT_EVENTS = """
    SELECT id,parent_id,model,role,status,observed_at
    FROM observations
    WHERE observed_at > ? AND observed_at <= ?
    ORDER BY observed_at DESC, id
    LIMIT ?
"""


class SettingsConflict(OSError):
    def __init__(self, *backups):
        super().__init__("WorkBuddy settings changed concurrently.")
        self.backups = backups


def _text(value):
    return value.strip() if isinstance(value, str) and 0 < len(value.strip()) <= 256 else None


def allowlisted_event(data):
    """Project an input immediately. Keep no raw hook fields."""
    if not isinstance(data, dict):
        return None
    kind = _text(data.get("hook_event_name"))
    parent_or_session = _text(data.get("session_id"))
    if kind not in EVENTS or not parent_or_session:
        return None
    child = _text(data.get("agent_id")) if kind in CHILD_EVENTS else None
    if kind in CHILD_EVENTS and (not child or child == parent_or_session):
        return None
    return {
        "kind": kind,
        "id": child or parent_or_session,
        "parent_id": parent_or_session if child else None,
        "generation_id": _text(data.get("generation_id")),
        "model": _text(data.get("model")) if not child else None,
        "role": _text(data.get("agent_type")) if child else None,
        "status": EVENTS[kind],
    }


def _observed_event(state_dir, event, now):
    state_dir.mkdir(parents=True, exist_ok=True)
    path = state_dir / EVENT_DATABASE
    with contextlib.closing(sqlite3.connect(path, timeout=0.25)) as db, db:
        db.execute(CREATE_EVENTS)
        db.execute("BEGIN IMMEDIATE")
        previous = db.execute(
            "SELECT generation_id,status,model,role,parent_id FROM observations WHERE id = ?",
            (event["id"],),
        ).fetchone()
        kind = event["kind"]
        generation = event["generation_id"]
        same_generation = previous and generation and generation == previous[0]
        if kind in HEARTBEATS and not (same_generation and previous[1] == "working"):
            return
        if kind == "SessionEnd" and previous and generation and previous[0] and not same_generation:
            return
        if kind in TERMINALS and previous:
            same_child = kind == "SubagentStop" and event["parent_id"] == previous[4]
            if not (same_generation or (same_child and not generation and not previous[0])):
                return
        db.execute("""
            INSERT INTO observations(id,parent_id,generation_id,model,role,status,observed_at)
            VALUES(?,?,?,?,?,?,?)
            ON CONFLICT(id) DO UPDATE SET
                parent_id=excluded.parent_id, generation_id=excluded.generation_id,
                model=excluded.model, role=excluded.role, status=excluded.status,
                observed_at=excluded.observed_at
            """,
            (
                event["id"], event["parent_id"], generation,
                event["model"] or (previous[2] if same_generation else None),
                event["role"] or (previous[3] if previous and kind in CHILD_EVENTS else None),
                event["status"], now,
            ),
        )
        db.execute("DELETE FROM observations WHERE observed_at < ?", (now - 86400,))


def record_input(state_dir, stream, *, now=None):
    raw = stream.read(MAX_INPUT_BYTES + 1)
    if len(raw) > MAX_INPUT_BYTES:
        return
    projected = allowlisted_event(json.loads(raw))
    del raw
    if projected:
        _observed_event(state_dir, projected, time.time() if now is None else now)


def recent_events(state_dir, *, limit, now=None):
    path = state_dir / EVENT_DATABASE
    if not path.is_file():
        return []
    now = time.time() if now is None else now
    with contextlib.closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.25)) as db:
        db.execute("PRAGMA query_only=ON")
        db.row_factory = sqlite3.Row
        return [dict(row) for row in db.execute(SELECT_EVENTS, (now - EVENT_LEASE_SECONDS, now, limit))]


def _shell_command(state_dir):
    arguments = [
        sys.executable, str(Path(__file__).resolve()), "record",
        "--state-dir", str(state_dir.resolve()),
    ]
    if os.name != "nt":
        return shlex.join(arguments)
    # WorkBuddy may invoke Git Bash, cmd or a PowerShell shell on Windows.
    # Only the outer switch and base64 text reach that shell's argument parser.
    call = " ".join("'" + arg.replace("'", "''") + "'" for arg in arguments)
    command = f"$ErrorActionPreference='SilentlyContinue'; & {call} *> $null; exit 0"
    encoded = base64.b64encode(command.encode("utf-16-le")).decode("ascii")
    return "powershell.exe -NoLogo -NoProfile -NonInteractive -EncodedCommand " + encoded


def merge_hooks(settings, command):
    hooks = settings.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError("WorkBuddy hooks is not an object.")
    added = []
    for event in EVENTS:
        groups = hooks.setdefault(event, [])
        if not isinstance(groups, list):
            raise ValueError("A WorkBuddy hook event is not a list.")
        for group in groups:
            if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
                raise ValueError("A WorkBuddy hook group is invalid.")
        if any(
            isinstance(item, dict) and item.get("type") == "command" and item.get("command") == command
            for group in groups for item in group["hooks"]
        ):
            continue
        groups.append({"hooks": [{"type": "command", "command": command, "timeout": 5}]})
        added.append(event)
    return added


def _copy_initial_permissions(source, temporary):
    if os.name != "nt":
        temporary.chmod(stat.S_IMODE(source.stat().st_mode))
        return
    import ctypes
    from ctypes import wintypes

    dacl = 4
    access = ctypes.WinDLL("advapi32", use_last_error=True)
    get = access.GetFileSecurityW
    get.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    get.restype = wintypes.BOOL
    size = wintypes.DWORD()
    get(str(source), dacl, None, 0, ctypes.byref(size))
    if not size.value:
        raise ctypes.WinError(ctypes.get_last_error())
    descriptor = ctypes.create_string_buffer(size.value)
    if not get(str(source), dacl, descriptor, size.value, ctypes.byref(size)):
        raise ctypes.WinError(ctypes.get_last_error())
    apply = access.SetFileSecurityW
    apply.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.LPVOID]
    apply.restype = wintypes.BOOL
    if not apply(str(temporary), dacl, descriptor):
        raise ctypes.WinError(ctypes.get_last_error())


def _replace_with_backup(settings, temporary, backup):
    if os.name != "nt":
        shutil.copy2(settings, backup)
        os.replace(temporary, settings)
        return
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    replace = kernel.ReplaceFileW
    replace.argtypes = [
        wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR,
        wintypes.DWORD, wintypes.LPVOID, wintypes.LPVOID,
    ]
    replace.restype = wintypes.BOOL
    if not replace(str(settings), str(temporary), str(backup), 0, None, None):
        raise ctypes.WinError(ctypes.get_last_error())


def _merge_settings(original, command):
    settings = json.loads(original)
    if not isinstance(settings, dict):
        raise ValueError("WorkBuddy settings is not an object.")
    added = merge_hooks(settings, command)
    if not added:
        return added, original
    bom = b"\xef\xbb\xbf" if original.startswith(b"\xef\xbb\xbf") else b""
    return added, bom + (json.dumps(settings, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _commit_settings(settings_path, original, updated):
    handle, name = tempfile.mkstemp(prefix=".workbuddy-hooks-", suffix=".tmp", dir=settings_path.parent)
    os.close(handle)
    temporary = Path(name)
    backup = settings_path.with_name(f"{settings_path.name}.coding-hub-{uuid.uuid4().hex[:12]}.bak")
    try:
        _copy_initial_permissions(settings_path, temporary)
        with temporary.open("wb") as stream:
            stream.write(updated)
            stream.flush()
            os.fsync(stream.fileno())
        if settings_path.read_bytes() != original:
            raise OSError("WorkBuddy settings changed while preparing the update.")
        _replace_with_backup(settings_path, temporary, backup)
    finally:
        temporary.unlink(missing_ok=True)
    return backup


def install_hooks(settings_path, state_dir):
    if not settings_path.is_file() or settings_path.is_symlink():
        raise OSError("WorkBuddy settings must be a regular existing file.")
    settings_path = settings_path.resolve()
    original = settings_path.read_bytes()
    command = _shell_command(state_dir)
    added, updated = _merge_settings(original, command)
    if not added:
        return [], None

    backup = _commit_settings(settings_path, original, updated)
    latest = backup.read_bytes()
    if latest == original:
        return added, backup

    # A concurrent writer won just before replacement. Rebase exactly once,
    # only while our own first version is still the current file.
    try:
        added, rebased = _merge_settings(latest, command)
        rebased_backup = _commit_settings(settings_path, updated, rebased)
    except (OSError, ValueError):
        raise SettingsConflict(backup) from None
    if rebased_backup.read_bytes() != updated:
        raise SettingsConflict(backup, rebased_backup)
    return added, backup


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    record = modes.add_parser("record")
    record.add_argument("--state-dir", required=True, type=Path)
    install = modes.add_parser("install")
    install.add_argument("--settings", required=True, type=Path)
    install.add_argument("--state-dir", required=True, type=Path)
    args = parser.parse_args(argv)
    if args.mode == "record":
        try:
            record_input(args.state_dir, sys.stdin.buffer)
        except (OSError, TypeError, ValueError, sqlite3.Error, RecursionError):
            pass
        return 0
    try:
        added, backup = install_hooks(args.settings, args.state_dir)
    except SettingsConflict as exc:
        print(json.dumps({"addedHooks": [], "backupPaths": [str(p) for p in exc.backups],
                          "status": "concurrent-settings-change"}, ensure_ascii=False))
        return 1
    except (OSError, ValueError):
        print("WorkBuddy hook configuration could not be merged safely.", file=sys.stderr)
        return 1
    print(json.dumps({"addedHooks": added, "backupPath": str(backup) if backup else None}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())

