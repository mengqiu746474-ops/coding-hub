#!/usr/bin/env python3
"""Cross-OS, multi-host bridge from native lifecycle hooks to Coding Hub runtime.

Supports Antigravity (camelCase payloads), Codex, Claude Code, and WorkBuddy.
Reads a single hook event from stdin and forwards only fixed, whitelisted fields.
Prompts, user input, response text, headers, file contents and transcript files
are never read or stored.
"""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any


MAX_INPUT_BYTES = 1_000_000
EVENT_LEASE_SECONDS = 12.0
ANTIGRAVITY_EVENT_DB = "antigravity-hook-events.sqlite3"

WHITELIST = {
    # Codex / Claude Code / WorkBuddy snake_case fields
    "hook_event_name",
    "agent_id",
    "agent_type",
    "cwd",
    "model",
    "permission_mode",
    "requestedModel",
    "requested_model",
    "actualModel",
    "actual_model",
    "routeSource",
    "route_source",
    "selectionLabel",
    "selection_label",
    "session_id",
    "task_id",
    "taskId",
    "turn_id",
    "status",
    "phase",
    "phaseDetail",
    "tool_name",
    "toolName",
    # Antigravity camelCase metadata-only fields (never lastUserInput / transcriptPath)
    "hookEventName",
    "conversationId",
    "workspacePaths",
    "modelName",
    "invocationNum",
    "stepIdx",
    "executionNum",
    "terminationReason",
}

HOST_PROCESS_TOKENS = ("antigravity", "language_server", "agy", "codex", "claude", "workbuddy")


def _safe_str(value: Any, limit: int = 256) -> str | None:
    if isinstance(value, str):
        text = value.strip()
        if 0 < len(text) <= limit and text.isprintable():
            return text
    return None


def parse_event(raw: str) -> dict[str, Any] | None:
    if not raw:
        return None
    try:
        payload = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        return None
    if not isinstance(payload, dict):
        return None
    return {key: payload.get(key) for key in WHITELIST if key in payload}


def detect_host(event: dict[str, Any], cli_host: str = "auto") -> str:
    if cli_host and cli_host != "auto":
        return cli_host
    if any(k in event for k in ("hookEventName", "conversationId", "workspacePaths")):
        return "antigravity"
    if "hook_event_name" in event:
        if os.environ.get("CLAUDE_PROJECT_DIR") or os.environ.get("CLAUDE_PLUGIN_ROOT") or os.environ.get("CLAUDECODE"):
            return "claude-code"
        if os.environ.get("WORKBUDDY_CONFIG_DIR") or os.environ.get("WORKBUDDY_SESSION_ID"):
            return "workbuddy"
        return "codex"
    if os.environ.get("ANTIGRAVITY_CONVERSATION_ID") or os.environ.get("ANTIGRAVITY_LS_ADDRESS"):
        return "antigravity"
    if os.environ.get("CLAUDE_PROJECT_DIR") or os.environ.get("CLAUDE_PLUGIN_ROOT") or os.environ.get("CLAUDECODE"):
        return "claude-code"
    if os.environ.get("WORKBUDDY_CONFIG_DIR") or os.environ.get("WORKBUDDY_SESSION_ID"):
        return "workbuddy"
    return "codex"


def runtime_at(root: str | Path) -> Path | None:
    candidate = (
        Path(root).expanduser()
        / "skills"
        / "task-model-routing"
        / "scripts"
        / "team_runtime.py"
    )
    return candidate.resolve() if candidate.is_file() else None


def runtime_from_location(location: Path) -> Path | None:
    try:
        hub = json.loads(location.read_text(encoding="utf-8-sig"))
        root = hub.get("hubRoot") if isinstance(hub, dict) else None
        if isinstance(root, str) and root:
            return runtime_at(root)
    except (OSError, UnicodeError, ValueError):
        pass
    return None


def _candidate_hub_locations() -> list[Path]:
    locations: list[Path] = []
    explicit_loc = os.environ.get("CODING_HUB_LOCATION")
    if explicit_loc:
        locations.append(Path(explicit_loc).expanduser())

    codex_home = os.environ.get("CODEX_HOME")
    if codex_home:
        locations.append(Path(codex_home).expanduser() / "skills" / "coding-team-auto" / "hub-location.json")

    plugin_root = Path(__file__).resolve().parents[1]
    locations.append(plugin_root / "hub-location.json")

    home = Path.home()
    host_homes: list[Path] = []
    for env_var in ("ANTIGRAVITY_HOME", "CLAUDE_CONFIG_DIR", "WORKBUDDY_CONFIG_DIR"):
        val = os.environ.get(env_var)
        if val:
            host_homes.append(Path(val).expanduser())
    host_homes.extend([
        home / ".codex",
        home / ".gemini" / "config",
        home / ".claude",
        home / ".workbuddy",
    ])
    for host_home in host_homes:
        locations.append(host_home / "skills" / "coding-team-auto" / "hub-location.json")
        locations.append(host_home / "hub-location.json")

    plugin_data = os.environ.get("PLUGIN_DATA")
    if plugin_data:
        locations.append(Path(plugin_data).expanduser() / "hub-location.json")

    # De-duplicate preserving order
    seen: set[str] = set()
    unique: list[Path] = []
    for loc in locations:
        key = os.path.normcase(str(loc))
        if key not in seen:
            seen.add(key)
            unique.append(loc)
    return unique


def find_runtime() -> Path | None:
    configured_root = os.environ.get("CODING_HUB_ROOT")
    if configured_root:
        candidate = runtime_at(configured_root)
        if candidate is not None:
            return candidate

    for location in _candidate_hub_locations():
        candidate = runtime_from_location(location)
        if candidate is not None:
            return candidate

    # Source-tree fallback: plugins/coding-hub/hooks -> ../../.. = repository root.
    return runtime_at(Path(__file__).resolve().parents[3])


def state_dir() -> Path:
    configured = os.environ.get("CODING_HUB_STATE_DIR")
    if configured:
        return Path(configured).expanduser().resolve()
    codex_home = os.environ.get("CODEX_HOME")
    if codex_home:
        return (Path(codex_home).expanduser() / "coding-hub").resolve()
    default_codex = Path.home() / ".codex" / "coding-hub"
    if default_codex.exists():
        return default_codex.resolve()
    gemini_state = Path.home() / ".gemini" / "config" / "coding-hub"
    if (Path.home() / ".gemini" / "config").is_dir():
        return gemini_state.resolve()
    return default_codex.resolve()


def load_runtime(path: Path):
    name = "_coding_hub_native_runtime"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _windows_ancestors() -> list[tuple[int, str]]:
    if os.name != "nt":
        return []
    try:
        import ctypes
        from ctypes import wintypes

        TH32CS_SNAPPROCESS = 0x00000002
        INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

        class PROCESSENTRY32W(ctypes.Structure):
            _fields_ = [
                ("dwSize", wintypes.DWORD),
                ("cntUsage", wintypes.DWORD),
                ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
                ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", wintypes.LONG),
                ("dwFlags", wintypes.DWORD),
                ("szExeFile", wintypes.WCHAR * 260),
            ]

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if snap == INVALID_HANDLE_VALUE:
            return []
        try:
            procs: dict[int, tuple[int, str]] = {}
            entry = PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
            if k32.Process32FirstW(snap, ctypes.byref(entry)):
                while True:
                    procs[int(entry.th32ProcessID)] = (int(entry.th32ParentProcessID), entry.szExeFile)
                    if not k32.Process32NextW(snap, ctypes.byref(entry)):
                        break
            out: list[tuple[int, str]] = []
            cur = os.getpid()
            seen = {cur}
            for _ in range(32):
                info = procs.get(cur)
                if not info:
                    break
                ppid, _ = info
                if not ppid or ppid in seen or ppid not in procs:
                    break
                seen.add(ppid)
                out.append((ppid, procs[ppid][1]))
                cur = ppid
            return out
        finally:
            k32.CloseHandle(snap)
    except Exception:
        return []


def _posix_ancestors() -> list[tuple[int, str]]:
    out: list[tuple[int, str]] = []
    cur = os.getpid()
    seen = {cur}
    if Path("/proc").is_dir():
        for _ in range(32):
            stat_path = Path(f"/proc/{cur}/stat")
            if not stat_path.is_file():
                break
            try:
                text = stat_path.read_text(encoding="utf-8", errors="ignore")
                rparen = text.rfind(")")
                ppid = int(text[rparen + 2 :].split()[1])
                if ppid <= 1 or ppid in seen:
                    break
                seen.add(ppid)
                comm = Path(f"/proc/{ppid}/comm").read_text(encoding="utf-8", errors="ignore").strip()
                out.append((ppid, comm))
                cur = ppid
            except Exception:
                break
        return out
    # macOS / BSD fallback
    try:
        for _ in range(16):
            res = subprocess.run(
                ["ps", "-p", str(cur), "-o", "ppid=,comm="],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=0.5,
                check=False,
            )
            line = res.stdout.strip()
            if not line:
                break
            parts = line.split(None, 1)
            ppid = int(parts[0])
            if ppid <= 1 or ppid in seen:
                break
            seen.add(ppid)
            p2 = subprocess.run(
                ["ps", "-p", str(ppid), "-o", "comm="],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=0.5,
                check=False,
            )
            out.append((ppid, Path(p2.stdout.strip()).name))
            cur = ppid
    except Exception:
        pass
    return out


def detect_owner() -> int | None:
    """Return the PID of a verifiable host ancestor (Codex/Antigravity/Claude/WorkBuddy), or None."""
    try:
        import psutil  # type: ignore

        current = psutil.Process(os.getpid())
        for ancestor in current.parents():
            try:
                name = (ancestor.name() or "").lower()
            except Exception:
                continue
            if any(tok in name for tok in HOST_PROCESS_TOKENS):
                return ancestor.pid
    except Exception:
        pass

    ancestors = _windows_ancestors() if os.name == "nt" else _posix_ancestors()
    for pid, name in ancestors:
        lowered = name.lower()
        if any(tok in lowered for tok in HOST_PROCESS_TOKENS):
            return pid
    return None


def _record_antigravity_state(event: dict[str, Any]) -> tuple[str | None, str]:
    """Maintain per-conversation turn sequence and 12s status lease for Antigravity."""
    conv_id = _safe_str(event.get("conversationId")) or _safe_str(event.get("session_id"))
    hook_name = _safe_str(event.get("hookEventName")) or _safe_str(event.get("hook_event_name")) or ""
    if not conv_id:
        return None, "PreModelRequest"

    model = _safe_str(event.get("modelName")) or _safe_str(event.get("model"))
    cwd = _safe_str(event.get("cwd"), limit=4096)
    if not cwd and isinstance(event.get("workspacePaths"), list) and event["workspacePaths"]:
        cwd = _safe_str(event["workspacePaths"][0], limit=4096)

    now = time.time()
    seq = 1
    mapped_event = "PreModelRequest"
    try:
        sdir = state_dir()
        sdir.mkdir(parents=True, exist_ok=True)
        db_path = sdir / ANTIGRAVITY_EVENT_DB
        with contextlib.closing(sqlite3.connect(db_path, timeout=0.3)) as db, db:
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS ag_turns (
                    conversation_id TEXT PRIMARY KEY,
                    turn_seq INTEGER NOT NULL,
                    turn_started INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    model TEXT,
                    cwd TEXT,
                    observed_at REAL NOT NULL
                )
                """
            )
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT turn_seq, turn_started, model, cwd FROM ag_turns WHERE conversation_id=?",
                (conv_id,),
            ).fetchone()
            seq = int(row[0]) if row else 1
            turn_started = bool(row[1]) if row else False
            model = model or (row[2] if row else None)
            cwd = cwd or (row[3] if row else None)

            if hook_name == "SessionStart":
                status = "idle"
                mapped_event = "SessionStart"
                next_seq, next_started = seq, int(turn_started)
            elif hook_name == "Stop":
                status = "idle"
                mapped_event = "Stop"
                next_seq, next_started = seq + 1, 0
            elif hook_name == "PostInvocation":
                status = "working"
                mapped_event = "PostModelRequest" if turn_started else "UserPromptSubmit"
                next_seq, next_started = seq, 1
            else:  # PreInvocation / PreToolUse / PostToolUse
                status = "working"
                mapped_event = "PreModelRequest" if turn_started else "UserPromptSubmit"
                next_seq, next_started = seq, 1

            db.execute(
                """
                INSERT INTO ag_turns(conversation_id, turn_seq, turn_started, status, model, cwd, observed_at)
                VALUES(?,?,?,?,?,?,?)
                ON CONFLICT(conversation_id) DO UPDATE SET
                    turn_seq=excluded.turn_seq,
                    turn_started=excluded.turn_started,
                    status=excluded.status,
                    model=COALESCE(excluded.model, ag_turns.model),
                    cwd=COALESCE(excluded.cwd, ag_turns.cwd),
                    observed_at=excluded.observed_at
                """,
                (conv_id, next_seq, next_started, status, model, cwd, now),
            )
            db.execute("DELETE FROM ag_turns WHERE observed_at < ?", (now - 86400,))
    except Exception:
        if hook_name == "Stop":
            mapped_event = "Stop"
        elif hook_name == "PostInvocation":
            mapped_event = "PostModelRequest"
        elif hook_name == "SessionStart":
            mapped_event = "SessionStart"
        else:
            mapped_event = "UserPromptSubmit"

    turn_id = f"ag-{conv_id[:12]}-{seq}"
    return turn_id, mapped_event


def _normalize_for_runtime(event: dict[str, Any], host: str) -> dict[str, Any] | None:
    if host != "antigravity" and "hookEventName" not in event and "conversationId" not in event:
        return event

    hook_name = _safe_str(event.get("hookEventName")) or _safe_str(event.get("hook_event_name"))
    conv_id = _safe_str(event.get("conversationId")) or _safe_str(event.get("session_id"))
    if not hook_name or not conv_id:
        return None

    turn_id, mapped_event = _record_antigravity_state(event)
    if mapped_event == "SessionStart":
        # Avoid manufacturing an active 30-min turn before the first user prompt.
        return None

    cwd = _safe_str(event.get("cwd"), limit=4096)
    if not cwd and isinstance(event.get("workspacePaths"), list) and event["workspacePaths"]:
        cwd = _safe_str(event["workspacePaths"][0], limit=4096)
    model = _safe_str(event.get("modelName")) or _safe_str(event.get("model"))
    tool_name = _safe_str(event.get("toolName") or event.get("tool_name"), limit=120)
    explicit_phase = _safe_str(event.get("phase"), limit=64)

    normalized: dict[str, Any] = {
        "hook_event_name": mapped_event,
        "session_id": conv_id,
        "turn_id": turn_id,
        "harness": "antigravity",
        "harnessName": "Antigravity",
        "routeSource": "antigravity-host",
    }
    if cwd:
        normalized["cwd"] = cwd
    if model:
        normalized["model"] = model
        normalized["actualModel"] = model
    if tool_name:
        normalized["toolName"] = tool_name
    if explicit_phase:
        normalized["phase"] = explicit_phase
    elif "Tool" in hook_name or tool_name:
        normalized["phase"] = "tool"
    elif mapped_event == "PreModelRequest":
        normalized["phase"] = "thinking"
    elif mapped_event == "PostModelRequest":
        normalized["phase"] = "streaming"
    return normalized


def _refresh_antigravity_snapshot_best_effort() -> None:
    bridge_path = Path(__file__).resolve().parents[1] / "scripts" / "antigravity_host_bridge.py"
    if not bridge_path.is_file():
        return
    try:
        spec = importlib.util.spec_from_file_location("_coding_hub_ag_bridge", bridge_path)
        if spec is None or spec.loader is None:
            return
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.write_once(state_dir())
    except Exception:
        pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--host", default="auto")
    args, _ = parser.parse_known_args(argv)

    want_json_out = args.host == "antigravity"
    try:
        raw = getattr(sys.stdin, "buffer", sys.stdin).read(MAX_INPUT_BYTES + 1)
        if len(raw) > MAX_INPUT_BYTES:
            if want_json_out:
                sys.stdout.write("{}\n")
            return 0
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
    except (OSError, UnicodeError):
        if want_json_out:
            sys.stdout.write("{}\n")
        return 0

    event = parse_event(raw)
    if not event:
        if want_json_out:
            sys.stdout.write("{}\n")
        return 0

    host = detect_host(event, args.host)
    if host == "antigravity":
        want_json_out = True

    runtime_event = _normalize_for_runtime(event, host)
    if runtime_event and any(runtime_event.get(k) for k in ("agent_id", "session_id", "turn_id")):
        runtime_path = find_runtime()
        if runtime_path is not None:
            try:
                runtime = load_runtime(runtime_path)
                # Ensure team_runtime writes to the same resolved state_dir if unset.
                if not os.environ.get("CODING_HUB_STATE_DIR"):
                    os.environ["CODING_HUB_STATE_DIR"] = str(state_dir())
                runtime.native_event(runtime_event, owner_pid=detect_owner())
            except Exception:
                pass

    if host == "antigravity":
        _refresh_antigravity_snapshot_best_effort()
        sys.stdout.write("{}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
