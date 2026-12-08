#!/usr/bin/env python3
"""Read-only Antigravity project and hook-activity collector for Coding Hub.

Publishes allowlisted project metadata and short-lived hook activity into
`<state_dir>/host-snapshots/antigravity.json` without reading chat bodies,
transcripts, cookies, tokens, or secrets.
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import importlib.util
import json
import math
import os
import re
import sqlite3
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse


HARNESS = "antigravity"
HOOK_EVENT_DB = "antigravity-hook-events.sqlite3"
EVENT_LEASE_SECONDS = 12.0
WORKER_RECENT_SECONDS = 21600.0
MAX_WORKER_THREADS = 64
DEFAULT_MAX_FAILURES = 5
ACTIVE_WORKER_STATUSES = frozenset({"running", "working", "active", "waiting"})
SKIP_INTERNAL_PREFIXES = ("agy-powertools/", "swarm/")
STALL_SILENT_SECONDS = 90
_PHASE_MAP = {
    "waiting": "waiting",
    "waiting-model": "waiting",
    "thinking": "thinking",
    "streaming": "streaming",
    "tool": "tool",
    "retrying": "retrying",
    "subagent": "subagent",
    "background": "background",
    "completed": "completed",
    "succeeded": "completed",
    "failed": "failed",
    "error": "failed",
    "stopped": "failed",
    "cancelled": "failed",
}
_ACTIVITY_STATUSES = frozenset({"running", "completed", "failed", "waiting", "unknown"})


def _iso_utc(ts: float | None) -> str | None:
    if ts is None or not math.isfinite(ts) or ts <= 0:
        return None
    try:
        return datetime.fromtimestamp(ts, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    except (OSError, OverflowError, ValueError):
        return None


def _nonneg_int(value: Any, *, maximum: int = 10_000_000) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(float(value)):
        return None
    ival = int(value)
    return ival if 0 <= ival <= maximum else None


def _sanitize_title(raw: Any, *, fallback: str = "") -> str:
    if not isinstance(raw, str):
        return fallback
    text = raw.strip()
    if not text or not text.isprintable():
        return fallback
    low = text.lower()
    if "@" in text or "sk-" in low or "bearer " in low:
        return fallback
    return text[:120]


_TS_FRAC_RE = re.compile(r"(\.\d{6})\d+")


def _parse_iso_epoch(raw: Any) -> float | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    text = _TS_FRAC_RE.sub(r"\1", text)
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.timestamp()


def _sanitize_activity(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw[-12:]:
        if not isinstance(item, dict):
            continue
        label = item.get("label") or item.get("toolName") or item.get("name")
        if not isinstance(label, str) or not label.strip() or not label.isprintable():
            continue
        status = str(item.get("status") or "unknown").strip().lower()
        if status not in _ACTIVITY_STATUSES:
            status = "unknown"
        cleaned: dict[str, Any] = {"label": label.strip()[:120], "status": status}
        dur = _nonneg_int(item.get("durationMs"), maximum=86_400_000)
        if dur is not None:
            cleaned["durationMs"] = dur
        out.append(cleaned)
    return out


def _find_hub_scripts_dir() -> Path | None:
    configured = os.environ.get("CODING_HUB_ROOT")
    candidates: list[Path] = []
    if configured:
        candidates.append(Path(configured).expanduser())
    plugin_root = Path(__file__).resolve().parents[1]
    loc = plugin_root / "hub-location.json"
    if loc.is_file():
        try:
            data = json.loads(loc.read_text(encoding="utf-8-sig"))
            if isinstance(data, dict) and isinstance(data.get("hubRoot"), str):
                candidates.append(Path(data["hubRoot"]).expanduser())
        except (OSError, ValueError):
            pass
    for root in [*candidates, Path(__file__).resolve().parents[3]]:
        sdir = root / "skills" / "task-model-routing" / "scripts"
        if (sdir / "host_state.py").is_file():
            return sdir.resolve()
    return None


def _load_host_state():
    sdir = _find_hub_scripts_dir()
    if sdir is None:
        return None
    spec = importlib.util.spec_from_file_location("_coding_hub_host_state", sdir / "host_state.py")
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _uri_to_path(uri: str) -> str:
    if not isinstance(uri, str) or not uri:
        return ""
    if not uri.lower().startswith("file://"):
        return uri
    parsed = urlparse(uri)
    raw_path = unquote(parsed.path or "")
    if parsed.netloc and parsed.netloc.lower() != "localhost":
        return f"//{parsed.netloc}{raw_path}"
    if os.name == "nt" and len(raw_path) >= 3 and raw_path[0] == "/" and raw_path[2] == ":":
        return raw_path[1:].replace("/", "\\")
    return raw_path


def _norm_path(path: str) -> str:
    if not path:
        return ""
    return os.path.normcase(os.path.normpath(path))


def _antigravity_config_dir() -> Path:
    configured = os.environ.get("ANTIGRAVITY_CONFIG_DIR")
    if configured:
        return Path(configured).expanduser()
    return Path.home() / ".gemini" / "config"


_RUNNING_CACHE: tuple[float, tuple[bool, bool]] | None = None
_RUNNING_CACHE_TTL_SECONDS = 5.0


def _antigravity_running() -> tuple[bool, bool]:
    """Return (running, installed) across Windows, macOS, and Linux."""
    global _RUNNING_CACHE
    config_dir = _antigravity_config_dir()
    installed = config_dir.is_dir() or (Path.home() / ".gemini" / "antigravity").is_dir()
    tokens = ("antigravity", "language_server_windows", "language_server_macos", "language_server_linux")

    if os.environ.get("ANTIGRAVITY_LS_ADDRESS") or os.environ.get("ANTIGRAVITY_CONVERSATION_ID"):
        return True, True

    now_m = time.monotonic()
    if _RUNNING_CACHE is not None and (now_m - _RUNNING_CACHE[0]) < _RUNNING_CACHE_TTL_SECONDS:
        return _RUNNING_CACHE[1]

    def _cache(result: tuple[bool, bool]) -> tuple[bool, bool]:
        global _RUNNING_CACHE
        _RUNNING_CACHE = (time.monotonic(), result)
        return result

    try:
        if os.name == "nt":
            tasklist = Path(os.environ.get("SystemRoot", "C:/Windows")) / "System32" / "tasklist.exe"
            res = subprocess.run(
                [str(tasklist), "/FO", "CSV", "/NH"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=3,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            for line in res.stdout.decode("utf-8", errors="ignore").splitlines():
                low = line.lower()
                if any(tok in low for tok in tokens):
                    return _cache((True, True))
            return _cache((False, installed))

        res = subprocess.run(
            ["ps", "-A", "-o", "comm="],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=3,
            check=False,
        )
        for line in res.stdout.decode("utf-8", errors="ignore").splitlines():
            low = line.strip().lower()
            if any(tok in low for tok in tokens):
                return _cache((True, True))
        return _cache((False, installed))
    except Exception:
        return False, installed


def read_projects(config_dir: Path) -> list[dict[str, str]]:
    projects_dir = config_dir / "projects"
    if not projects_dir.is_dir():
        return []
    items: list[dict[str, str]] = []
    for fp in sorted(projects_dir.glob("*.json"))[:300]:
        try:
            data = json.loads(fp.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        pid = data.get("id")
        name = data.get("name")
        if not isinstance(pid, str) or not pid or not isinstance(name, str) or not name:
            continue
        if data.get("sidecar") or name.startswith(SKIP_INTERNAL_PREFIXES):
            continue
        resources = (data.get("projectResources") or {}).get("resources") or []
        first_path = ""
        for res in resources:
            if not isinstance(res, dict):
                continue
            uri = None
            if isinstance(res.get("gitFolder"), dict):
                uri = res["gitFolder"].get("folderUri")
            elif isinstance(res.get("folderUri"), str):
                uri = res["folderUri"]
            if isinstance(uri, str) and uri:
                first_path = _uri_to_path(uri)
                if first_path:
                    break
        items.append({"id": pid[:256], "name": name[:512], "path": first_path[:4096]})
    return items


def _match_project_id(cwd: str, by_norm: dict[str, str]) -> str | None:
    norm = _norm_path(cwd)
    if norm in by_norm:
        return by_norm[norm]
    for p_norm, p_id in by_norm.items():
        if p_norm and norm.startswith(p_norm + os.sep):
            return p_id
    return None


def _powertools_live_status_dir(config_dir: Path) -> Path:
    return config_dir.parent / "antigravity" / "plugin_data" / "agy-powertools" / "external-workers" / "live-status"


def _epoch_seconds(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        ts = float(value)
    except (ValueError, OverflowError):
        return None
    if not math.isfinite(ts):
        return None
    return ts / 1000.0 if ts >= 1e11 else ts


def read_worker_threads(config_dir: Path, projects: list[dict[str, str]], now: float) -> list[dict[str, Any]]:
    """Read only bounded live-status metadata, never worker session transcripts."""
    by_norm = {_norm_path(p["path"]): p["id"] for p in projects if p.get("path")}
    candidates = []
    try:
        for fp in _powertools_live_status_dir(config_dir).glob("*.json"):
            try:
                if fp.is_symlink() or not fp.is_file():
                    continue
                stat = fp.stat()
                if stat.st_size <= 65536:
                    candidates.append((stat.st_mtime, fp))
            except OSError:
                continue
    except OSError:
        return []
    workers = []
    for mtime, fp in sorted(candidates, key=lambda item: item[0], reverse=True)[:200]:
        try:
            if fp.is_symlink():
                continue
            with fp.open("rb") as stream:
                raw = stream.read(65537)
            if len(raw) > 65536:
                continue
            raw_obj = json.loads(raw.decode("utf-8-sig"))
        except (OSError, ValueError):
            continue
        if not isinstance(raw_obj, dict):
            continue
        record = raw_obj.get("record") if isinstance(raw_obj.get("record"), dict) else raw_obj
        # Copy only the metadata allowlist; summary/error/prompt/messages/usage are never used.
        fields = {key: record.get(key) for key in (
            "sessionId", "parentConversationId", "role", "model", "target", "cwd",
            "status", "phase", "phaseDetail", "step", "maxSteps", "backend",
            "startedAt", "updatedAt", "finishedAt", "durationMs", "elapsedMs",
            "silentMs", "silentSinceMs", "retryCount", "toolCount", "toolName",
            "recentActivity",
        )}
        if fields["updatedAt"] is None and "updatedAt" in raw_obj:
            fields["updatedAt"] = raw_obj.get("updatedAt")
        def text(key: str) -> str:
            value = fields[key]
            return value.strip() if isinstance(value, str) else ""
        sid, pid = text("sessionId"), text("parentConversationId")
        if not sid or not pid or sid[:256] == pid[:256]:
            continue
        status = text("status")
        raw_phase = text("phase").lower()
        if status in {"failed", "error", "stopped", "cancelled"}:
            status = "failed"
        elif status in {"completed", "succeeded"} or raw_phase == "completed":
            status = "completed"
        elif status not in ACTIVE_WORKER_STATUSES:
            status = "unknown"
        started = _epoch_seconds(fields["startedAt"])
        updated = _epoch_seconds(fields["updatedAt"])
        finished = _epoch_seconds(fields["finishedAt"])
        active = status in ACTIVE_WORKER_STATUSES
        if active:
            ts = updated if updated is not None else (started if started is not None else mtime)
        else:
            ts = finished if finished is not None else (updated if updated is not None else mtime)
        if ts > now + 30.0 or now - ts > (3600.0 if active else WORKER_RECENT_SECONDS):
            continue
        role, model = text("role"), text("model") or text("target")
        thread_doc: dict[str, Any] = {
            "id": sid[:256], "parentThreadId": pid[:256],
            "projectId": _match_project_id(text("cwd"), by_norm),
            "title": (role or sid)[:1024], "agentName": sid[:256],
            "role": (role or "Powertools 子代理")[:256],
            "model": model[:256] or None,
            "modelSource": "powertools-worker" if model else None, "status": status,
        }
        phase = _PHASE_MAP.get(raw_phase) or ("waiting" if status == "waiting" else ("running" if active else None))
        if phase:
            thread_doc["phase"] = phase[:64]
        phase_detail = text("phaseDetail") or text("toolName")
        if phase_detail:
            thread_doc["phaseDetail"] = phase_detail[:128]
        backend = text("backend")
        if backend:
            thread_doc["backend"] = backend[:64]
        target = text("target")
        if target and "@" not in target and "sk-" not in target.lower():
            thread_doc["target"] = target[:256]
        step = _nonneg_int(fields["step"], maximum=10000)
        max_steps = _nonneg_int(fields["maxSteps"], maximum=10000)
        if step and step >= 1:
            thread_doc["step"] = step
        if max_steps and max_steps >= 1:
            thread_doc["maxSteps"] = max(max_steps, step or 0)
        started_iso = _iso_utc(started)
        updated_iso = _iso_utc(updated)
        if started_iso:
            thread_doc["startedAt"] = started_iso
        if updated_iso:
            thread_doc["updatedAt"] = updated_iso
        elapsed_ms = _nonneg_int(fields["elapsedMs"], maximum=604_800_000)
        if elapsed_ms is None:
            elapsed_ms = _nonneg_int(fields["durationMs"], maximum=604_800_000)
        elapsed_sec: int | None = None
        if active and started is not None:
            elapsed_sec = max(0, int(round(now - started)))
        elif elapsed_ms is not None:
            elapsed_sec = int(round(elapsed_ms / 1000.0))
        elif started is not None and finished is not None and finished >= started:
            elapsed_sec = max(0, int(round(finished - started)))
        if elapsed_sec is not None:
            thread_doc["elapsedSeconds"] = min(elapsed_sec, 604800)
        if active:
            silent_since = _epoch_seconds(fields["silentSinceMs"])
            silent_ms = _nonneg_int(fields["silentMs"], maximum=604_800_000)
            if silent_since is not None:
                silent_sec = max(0, int(round(now - silent_since)))
            elif silent_ms is not None:
                silent_sec = int(round(silent_ms / 1000.0))
            elif updated is not None:
                silent_sec = max(0, int(round(now - updated)))
            else:
                silent_sec = max(0, int(round(now - ts)))
            silent_sec = min(silent_sec, 604800)
            thread_doc["silentSeconds"] = silent_sec
            thread_doc["stallSuspected"] = (phase != "retrying") and silent_sec >= STALL_SILENT_SECONDS
        retry_count = _nonneg_int(fields["retryCount"], maximum=1000)
        if retry_count is not None:
            thread_doc["retryCount"] = retry_count
        tool_count = _nonneg_int(fields["toolCount"], maximum=100000)
        if tool_count is not None:
            thread_doc["toolCount"] = tool_count
        recent_activity = _sanitize_activity(fields["recentActivity"])
        if recent_activity:
            thread_doc["recentActivity"] = recent_activity
        workers.append((active, ts, thread_doc))
    result, seen = [], set()
    for _, _, thread in sorted(workers, key=lambda item: (item[0], item[1]), reverse=True):
        if thread["id"] not in seen:
            seen.add(thread["id"])
            result.append(thread)
            if len(result) == MAX_WORKER_THREADS:
                break
    return result


def read_hook_model_history(state_dir: Path, now: float) -> dict[str, dict[str, Any]]:
    """Read latest observed model per Antigravity conversation without extending turn leases."""
    db_path = state_dir / HOOK_EVENT_DB
    if db_path.is_symlink() or not db_path.is_file():
        return {}
    out: dict[str, dict[str, Any]] = {}
    try:
        uri = db_path.resolve().as_uri() + "?mode=ro"
        with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=0.3)) as db:
            db.execute("PRAGMA query_only=ON")
            db.row_factory = sqlite3.Row
            rows = db.execute(
                """
                SELECT conversation_id, model, cwd, observed_at
                  FROM ag_turns
                 WHERE observed_at > ? AND observed_at <= ?
                 ORDER BY observed_at DESC
                 LIMIT 300
                """,
                (now - WORKER_RECENT_SECONDS, now),
            ).fetchall()
            for r in rows:
                cid = str(r["conversation_id"] or "").strip()[:256]
                if not cid or cid in out:
                    continue
                model = str(r["model"] or "").strip()[:256]
                if not model:
                    continue
                out[cid] = {
                    "model": model,
                    "cwd": str(r["cwd"] or ""),
                    "observedAt": float(r["observed_at"]),
                }
    except sqlite3.Error:
        return {}
    return out


def read_conversation_summaries(
    config_dir: Path, projects: list[dict[str, str]], now: float,
) -> dict[str, dict[str, Any]]:
    """Read only allowlisted Antigravity session metadata (never chat bodies or previews)."""
    db_path = config_dir.parent / "antigravity" / "conversation_summaries.db"
    if db_path.is_symlink() or not db_path.is_file():
        return {}
    known_pids = {p["id"] for p in projects if p.get("id")}
    by_norm = {_norm_path(p["path"]): p["id"] for p in projects if p.get("path")}
    entries: dict[str, dict[str, Any]] = {}
    try:
        uri = db_path.resolve().as_uri() + "?mode=ro"
        with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=0.3)) as db:
            db.execute("PRAGMA query_only=ON")
            db.row_factory = sqlite3.Row
            rows = db.execute(
                """
                SELECT conversation_id, title, workspace_uris, status, project_id,
                       agent_name, parent_conversation_id, not_fully_idle, killed,
                       last_modified_time
                  FROM conversation_summaries
                 ORDER BY last_modified_time DESC
                 LIMIT 200
                """
            ).fetchall()
            for r in rows:
                cid = str(r["conversation_id"] or "").strip()[:256]
                if not cid or cid in entries:
                    continue
                raw_pid = str(r["project_id"] or "").strip()[:256]
                resolved_pid = raw_pid if raw_pid in known_pids else None
                if resolved_pid is None and isinstance(r["workspace_uris"], str) and r["workspace_uris"].strip().startswith("["):
                    try:
                        uris = json.loads(r["workspace_uris"])
                    except ValueError:
                        uris = []
                    if isinstance(uris, list):
                        for u in uris:
                            if isinstance(u, str) and u:
                                resolved_pid = _match_project_id(_uri_to_path(u), by_norm)
                                if resolved_pid:
                                    break
                killed = bool(r["killed"])
                status_str = str(r["status"] or "")
                running = (not killed) and (status_str == "CASCADE_RUN_STATUS_RUNNING" or bool(r["not_fully_idle"]))
                modified_ts = _parse_iso_epoch(r["last_modified_time"])
                parent_id = str(r["parent_conversation_id"] or "").strip()[:256]
                if parent_id == cid:
                    parent_id = ""
                agent_name = _sanitize_title(r["agent_name"])
                title = _sanitize_title(r["title"])
                entries[cid] = {
                    "id": cid,
                    "projectId": resolved_pid,
                    "title": title,
                    "agentName": agent_name,
                    "parentId": parent_id,
                    "running": running,
                    "modifiedTs": modified_ts,
                }
    except sqlite3.Error:
        return {}
    return entries


def read_hook_threads(
    state_dir: Path, projects: list[dict[str, str]], now: float, *,
    keep_parent_ids=(), active_parent_ids=(),
    summaries: dict[str, dict[str, Any]] | None = None,
    active_summary_ids=(),
) -> list[dict[str, Any]]:
    db_path = state_dir / HOOK_EVENT_DB
    if not db_path.is_file():
        return []
    by_norm = {_norm_path(p["path"]): p["id"] for p in projects if p.get("path")}
    summaries = summaries or {}
    active_summary_set = set(active_summary_ids)
    threads: list[dict[str, Any]] = []
    try:
        uri = db_path.resolve().as_uri() + "?mode=ro"
        with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=0.3)) as db:
            db.execute("PRAGMA query_only=ON")
            db.row_factory = sqlite3.Row
            rows = db.execute(
                """
                SELECT conversation_id, status, model, cwd, observed_at
                  FROM ag_turns
                 WHERE observed_at > ? AND observed_at <= ?
                 ORDER BY observed_at DESC
                 LIMIT 200
                """,
                (now - EVENT_LEASE_SECONDS, now),
            ).fetchall()
            keep = tuple(set(keep_parent_ids) | active_summary_set)
            if keep:
                placeholders = ",".join("?" for _ in keep)
                rows += db.execute(
                    f"SELECT conversation_id, status, model, cwd, observed_at FROM ag_turns "
                    f"WHERE conversation_id IN ({placeholders}) "
                    "AND observed_at > ? AND observed_at <= ? ORDER BY observed_at DESC",
                    (*keep, now - WORKER_RECENT_SECONDS, now - EVENT_LEASE_SECONDS),
                ).fetchall()
            for r in rows:
                cid = str(r["conversation_id"])[:256]
                summary = summaries.get(cid)
                if summary and summary.get("parentId"):
                    # Subagents are emitted as child worker threads under their parent conversation.
                    continue
                proj_id = _match_project_id(r["cwd"] or "", by_norm) or (summary.get("projectId") if summary else None)
                status = r["status"] if r["status"] in {"working", "idle", "active", "waiting", "unknown"} else "unknown"
                if cid in active_parent_ids:
                    status = "working"
                elif r["observed_at"] <= now - EVENT_LEASE_SECONDS:
                    status = "working" if cid in active_summary_set else "idle"
                elif cid in active_summary_set and status == "unknown":
                    status = "working"
                model = r["model"]
                obs_iso = _iso_utc(r["observed_at"])
                title = (summary.get("title") if summary and summary.get("title") else None) or f"Antigravity {str(r['conversation_id'])[:8]}"
                hook_doc: dict[str, Any] = {
                    "id": cid,
                    "projectId": proj_id,
                    "title": title,
                    "status": status,
                    "model": str(model)[:256] if model else None,
                    "modelSource": "hook-event" if model else None,
                }
                if obs_iso:
                    hook_doc["updatedAt"] = obs_iso
                if status == "working":
                    if cid in active_parent_ids:
                        hook_doc["phase"] = "subagent"
                    else:
                        hook_doc["phase"] = "thinking"
                        silent_sec = max(0, min(604800, int(round(now - float(r["observed_at"])))))
                        hook_doc["silentSeconds"] = silent_sec
                        hook_doc["stallSuspected"] = silent_sec >= STALL_SILENT_SECONDS
                threads.append(hook_doc)
    except sqlite3.Error:
        pass
    return threads


def build_snapshot(state_dir: Path, config_dir: Path | None = None, *, now_ts: float | None = None) -> dict[str, Any]:
    cfg = config_dir or _antigravity_config_dir()
    now = time.time() if now_ts is None else now_ts
    running, installed = _antigravity_running()
    if not installed:
        return {
            "harness": HARNESS,
            "availability": "not-installed",
            "reason": "未检测到本机 Antigravity 配置目录。",
            "scope": "selected",
            "complete": False,
            "omittedAgents": 0,
            "projects": [],
            "threads": [],
        }

    projects = read_projects(cfg)
    worker_threads = read_worker_threads(cfg, projects, now)
    summaries = read_conversation_summaries(cfg, projects, now)
    hook_models = read_hook_model_history(state_dir, now)

    seen_worker_ids = {t["id"] for t in worker_threads}
    native_subagents: list[dict[str, Any]] = []
    for cid, entry in summaries.items():
        parent_id = entry.get("parentId") or ""
        if not parent_id or cid in seen_worker_ids:
            continue
        mod_ts = entry.get("modifiedTs")
        is_running = bool(running and entry.get("running") and (mod_ts is None or 0 <= (now - mod_ts) <= 3600.0))
        if not is_running and (mod_ts is None or (now - mod_ts) > WORKER_RECENT_SECONDS):
            continue
        hm = hook_models.get(cid)
        model = hm["model"] if hm else None
        agent_label = entry.get("agentName") or entry.get("title") or f"Antigravity {cid[:8]}"
        child_doc: dict[str, Any] = {
            "id": cid,
            "parentThreadId": parent_id,
            "projectId": entry.get("projectId"),
            "title": agent_label[:1024],
            "agentName": (entry.get("agentName") or cid[:8])[:256],
            "role": (entry.get("agentName") or "Antigravity 子代理")[:256],
            "model": model,
            "modelSource": "hook-event" if model else None,
            "status": "working" if is_running else "completed",
        }
        if is_running:
            child_doc["phase"] = "running"
        updated_iso = _iso_utc(hm["observedAt"] if hm else mod_ts)
        if updated_iso:
            child_doc["updatedAt"] = updated_iso
        native_subagents.append(child_doc)

    all_children = worker_threads + native_subagents
    keep_parent_ids = {t["parentThreadId"] for t in all_children}
    active_parent_ids = {t["parentThreadId"] for t in all_children if t["status"] in ACTIVE_WORKER_STATUSES}
    active_summary_parents = {
        cid
        for cid, entry in summaries.items()
        if not entry.get("parentId")
        and running
        and entry.get("running")
        and (entry.get("modifiedTs") is None or 0 <= (now - entry["modifiedTs"]) <= 3600.0)
    }

    hook_threads = read_hook_threads(
        state_dir, projects, now,
        keep_parent_ids=keep_parent_ids,
        active_parent_ids=active_parent_ids,
        summaries=summaries,
        active_summary_ids=active_summary_parents,
    )
    parents = {t["id"] for t in hook_threads}
    fallback_threads = []
    for cid in sorted(active_summary_parents):
        if cid in parents:
            continue
        parents.add(cid)
        entry = summaries[cid]
        hm = hook_models.get(cid)
        model = hm["model"] if hm else None
        fallback_doc: dict[str, Any] = {
            "id": cid,
            "projectId": entry.get("projectId"),
            "title": entry.get("title") or f"Antigravity {cid[:8]}",
            "status": "working",
        }
        if model:
            fallback_doc["model"] = model
            fallback_doc["modelSource"] = "hook-event"
        fallback_doc["phase"] = "subagent" if cid in active_parent_ids else "thinking"
        updated_iso = _iso_utc(hm["observedAt"] if hm else entry.get("modifiedTs"))
        if updated_iso:
            fallback_doc["updatedAt"] = updated_iso
        fallback_threads.append(fallback_doc)

    for worker in all_children:
        pid = worker["parentThreadId"]
        if pid not in parents:
            parents.add(pid)
            entry = summaries.get(pid)
            hm = hook_models.get(pid)
            model = hm["model"] if hm else None
            fallback_doc = {
                "id": pid,
                "projectId": worker["projectId"] or (entry.get("projectId") if entry else None),
                "title": (entry.get("title") if entry and entry.get("title") else None) or f"Antigravity {pid[:8]}",
                "status": "working" if (pid in active_parent_ids or pid in active_summary_parents) else "idle",
            }
            if model:
                fallback_doc["model"] = model
                fallback_doc["modelSource"] = "hook-event"
            fallback_threads.append(fallback_doc)

    threads, seen = [], set()
    for thread in hook_threads + fallback_threads + all_children:
        if thread["id"] not in seen:
            seen.add(thread["id"])
            threads.append(thread)
        if len(threads) == 500:
            break
    if not running and not hook_threads and not all_children:
        return {
            "harness": HARNESS,
            "availability": "not-running",
            "reason": "Antigravity 当前未运行。",
            "scope": "selected",
            "complete": False,
            "omittedAgents": 0,
            "projects": projects,
            "threads": [],
        }

    return {
        "harness": HARNESS,
        "availability": "ready",
        "reason": None,
        "scope": "selected",
        "complete": False,
        "omittedAgents": 0,
        "projects": projects,
        "threads": threads,
    }


def _write_snapshot_resilient(hs, state_dir: Path, payload: dict[str, Any], *, now: datetime) -> dict[str, Any]:
    for attempt in range(4):
        try:
            return hs.write_snapshot(state_dir, payload, now=now)
        except PermissionError:
            if attempt >= 3:
                raise
            time.sleep(0.02 * (attempt + 1))


def write_once(state_dir: Path, config_dir: Path | None = None) -> dict[str, Any] | None:
    hs = _load_host_state()
    if hs is None:
        return None
    observed_at = datetime.now(UTC)
    payload = build_snapshot(state_dir, config_dir, now_ts=observed_at.timestamp())
    return _write_snapshot_resilient(hs, state_dir, payload, now=observed_at)


@contextlib.contextmanager
def _singleton_lock(state_dir: Path):
    state_dir.mkdir(parents=True, exist_ok=True)
    with (state_dir / ".antigravity-bridge.lock").open("a+b") as lock:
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


def run_bridge(
    state_dir: Path,
    config_dir: Path,
    *,
    poll_interval: float = 2.0,
    max_iterations: int | None = None,
    max_failures: int = DEFAULT_MAX_FAILURES,
) -> int:
    hs = _load_host_state()
    if hs is None:
        print("无法加载 host_state.py；请检查 CODING_HUB_ROOT 或 hub-location.json。", file=sys.stderr)
        return 1
    iterations = 0
    failures = 0
    while max_iterations is None or iterations < max_iterations:
        iterations += 1
        started = time.monotonic()
        observed_at = datetime.now(UTC)
        try:
            payload = build_snapshot(state_dir, config_dir, now_ts=observed_at.timestamp())
            _write_snapshot_resilient(hs, state_dir, payload, now=observed_at)
        except (OSError, ValueError):
            failures += 1
            print("无法写入 Antigravity 宿主状态快照。", file=sys.stderr)
            if (max_iterations is not None and iterations >= max_iterations) or failures >= max_failures:
                return 1
            delay = min(10.0, poll_interval * (2 ** min(failures - 1, 3)))
        else:
            failures = 0
            if max_iterations is not None and iterations >= max_iterations:
                return 0
            delay = max(0.0, poll_interval - (time.monotonic() - started))
        time.sleep(delay)
    return 0


def main(argv: list[str] | None = None) -> int:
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

    config_dir = _antigravity_config_dir()
    ownership = _singleton_lock(args.state_dir) if args.singleton else contextlib.nullcontext(True)
    try:
        with ownership as acquired:
            if not acquired:
                return 0
            return run_bridge(
                args.state_dir,
                config_dir,
                poll_interval=args.poll_interval,
                max_iterations=1 if args.once else args.max_iterations,
            )
    except KeyboardInterrupt:
        return 0
    except (OSError, ValueError):
        print("无法写入 Antigravity 宿主状态快照。", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
