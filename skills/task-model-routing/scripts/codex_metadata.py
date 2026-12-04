#!/usr/bin/env python3
"""Read-only Codex metadata adapter for the Coding Hub.

This module turns Codex's on-disk state (state_*.sqlite + .codex-global-state.json)
into a bounded ``projectTree`` for the control centre UI. It is deliberately a
read-only, best-effort enrichment: it never writes to Codex's databases, never
reads prompt/answer/transcript/token content, and degrades to empty output when
the sources are missing, locked or unreadable.

Safety rules enforced here:
* Every SQLite connection uses ``file:...?mode=ro`` with a short timeout.
* Only whitelisted metadata columns are selected (no ``SELECT *``).
* The ``source`` column is only parsed for ``subagent.thread_spawn.parent_thread_id``.
* The global-state JSON is read for project id/name/root-paths only.
* Results are cached for a few seconds so a busy UI never rescans the whole DB.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any


# ---------------------------------------------------------------------------
# Whitelists
# ---------------------------------------------------------------------------

THREAD_COLUMNS: tuple[str, ...] = (
    "id", "title", "name", "source", "thread_source", "model",
    "cwd", "project_id", "agent_role", "agent_path", "agent_nickname",
    "attached_thread_parent_id", "archived", "is_pinned",
    "recency_at_ms", "updated_at_ms", "created_at_ms",
)

PROJECT_COLUMNS: tuple[str, ...] = ("id", "name")
PROJECT_ROOT_COLUMNS: tuple[str, ...] = ("project_id", "path")
SPAWN_COLUMNS: tuple[str, ...] = ("parent_thread_id", "child_thread_id", "status")

# Columns that must never be SELECTed by this module.
SENSITIVE_COLUMNS: frozenset[str] = frozenset(
    {
        "preview", "first_user_message", "tokens_used", "rollout_path",
        "metadata", "payload", "item_json", "record", "error_json",
        "input_schema", "initial_state", "feedback_log_body",
    }
)

CACHE_TTL_SECONDS = 2.5
DEFAULT_MAX_USER_THREADS = 120
DEFAULT_MAX_CHILDREN_PER_PARENT = 20
DEFAULT_MAX_TOTAL_AGENTS = 300

_cache_lock = threading.Lock()
_cache: dict[str, Any] = {"key": None, "at": 0.0, "value": None}


# ---------------------------------------------------------------------------
# Path normalisation
# ---------------------------------------------------------------------------


def normalize_path(path: Any) -> str | None:
    """Return a canonical, case-folded absolute path.

    Strips the ``\\\\?\\`` verbatim prefix, resolves junctions/symlinks and
    normalises case, so ``C:\\Users\\...\\Documents`` and its junction target
    ``D:\\...`` collapse to one key.
    """
    if not path:
        return None
    raw = str(path)
    try:
        if raw.startswith("\\\\?\\"):
            raw = raw[4:]
            if raw.startswith("UNC\\"):
                raw = "\\\\" + raw[4:]
        raw = os.path.expanduser(raw)
        if not raw:
            return None
        resolved = os.path.realpath(raw)
        norm = os.path.normcase(os.path.normpath(resolved))
        return norm.casefold()
    except (OSError, ValueError):
        try:
            return os.path.normcase(os.path.normpath(raw)).casefold()
        except (OSError, ValueError):
            return None


def _basename(path: Any) -> str | None:
    if not path:
        return None
    try:
        name = os.path.basename(str(path).rstrip("\\/"))
        return name or None
    except (OSError, ValueError):
        return None


# ---------------------------------------------------------------------------
# SQLite / JSON readers
# ---------------------------------------------------------------------------


def _connect_ro(path: str) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=0.5)


def _parse_parent_thread(source: Any) -> str | None:
    """Only the parent_thread_id is taken from the JSON ``source`` column."""
    if not source or not isinstance(source, str):
        return None
    try:
        data = json.loads(source)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    subagent = data.get("subagent")
    if not isinstance(subagent, dict):
        return None
    spawn = subagent.get("thread_spawn", {})
    if not isinstance(spawn, dict):
        return None
    parent = spawn.get("parent_thread_id")
    return parent if isinstance(parent, str) and parent else None


def _select_rows(db: str, columns: tuple[str, ...], table: str,
                 where: str = "", params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    col_list = ", ".join(columns)
    sql = f"SELECT {col_list} FROM {table}"
    if where:
        sql += f" WHERE {where}"
    conn = None
    try:
        conn = _connect_ro(db)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]
    except Exception:
        return []
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _read_state_db(db: str) -> dict[str, Any]:
    threads = _select_rows(db, THREAD_COLUMNS, "threads")
    projects = _select_rows(db, PROJECT_COLUMNS, "projects")
    roots = _select_rows(db, PROJECT_ROOT_COLUMNS, "project_roots")
    spawn = _select_rows(db, SPAWN_COLUMNS, "thread_spawn_edges")
    return {"threads": threads, "projects": projects, "roots": roots, "spawn": spawn}


def _read_global_state(path: str) -> dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            data = json.load(fh)
    except (OSError, ValueError, TypeError):
        return {}
    if not isinstance(data, dict):
        return {}

    local_projects: dict[str, dict[str, Any]] = {}
    raw_lp = data.get("local-projects")
    if isinstance(raw_lp, dict):
        for pid, val in raw_lp.items():
            if not isinstance(val, dict):
                continue
            root_paths = val.get("rootPaths")
            local_projects[str(pid)] = {
                "name": val.get("name") if isinstance(val.get("name"), str) else None,
                "rootPaths": [str(p) for p in root_paths] if isinstance(root_paths, list) else [],
            }

    assignments: dict[str, str] = {}
    raw_assign = data.get("thread-project-assignments")
    if isinstance(raw_assign, dict):
        for tid, val in raw_assign.items():
            if isinstance(val, dict) and isinstance(val.get("projectId"), str):
                assignments[str(tid)] = val["projectId"]

    bridge: dict[str, str] = {}
    raw_bridge = data.get("app-server-project-id-by-legacy-project-id-by-host")
    if isinstance(raw_bridge, dict):
        for host, mapping in raw_bridge.items():
            if isinstance(mapping, dict):
                for app_id, legacy_id in mapping.items():
                    if isinstance(legacy_id, str):
                        bridge[str(app_id)] = legacy_id

    return {
        "local_projects": local_projects,
        "assignments": assignments,
        "bridge_app_to_legacy": bridge,
    }


def read_codex_metadata(codex_home: str | os.PathLike[str] | None = None,
                        *, force: bool = False) -> dict[str, Any]:
    """Read and cache whitelisted Codex metadata.

    ``codex_home`` defaults to ``~/.codex`` (which on this machine is a junction
    to the real data directory). The cache prevents scanning the large SQLite
    databases on every snapshot refresh.
    """
    if codex_home:
        home = Path(codex_home).expanduser()
    else:
        env_home = os.environ.get("CODEX_HOME")
        home = Path(env_home).expanduser() if env_home else (Path.home() / ".codex")
    try:
        key = str(Path(home).resolve())
    except (OSError, ValueError):
        key = str(home)

    now = time.monotonic()
    with _cache_lock:
        if not force and _cache["key"] == key and (now - _cache["at"]) < CACHE_TTL_SECONDS:
            value = _cache["value"]
            if value is not None:
                return value

    state_db = os.path.join(str(home), "state_5.sqlite")
    global_state = os.path.join(str(home), ".codex-global-state.json")

    state = _read_state_db(state_db) if os.path.exists(state_db) else {}
    gs = _read_global_state(global_state)

    metadata = {
        "threads": state.get("threads", []),
        "projects": state.get("projects", []),
        "roots": state.get("roots", []),
        "spawn": state.get("spawn", []),
        "local_projects": gs.get("local_projects", {}),
        "assignments": gs.get("assignments", {}),
        "bridge_app_to_legacy": gs.get("bridge_app_to_legacy", {}),
    }

    with _cache_lock:
        _cache["key"] = key
        _cache["at"] = time.monotonic()
        _cache["value"] = metadata
    return metadata


# ---------------------------------------------------------------------------
# Identity resolution (A/B namespaces)
# ---------------------------------------------------------------------------


def _build_identity(metadata: dict[str, Any]) -> dict[str, Any]:
    """Map canonical paths and legacy ids back to A-namespace project ids/names."""
    path_to_aid: dict[str, str] = {}
    path_to_name: dict[str, str] = {}
    aid_to_name: dict[str, str] = {}
    aid_to_paths: dict[str, list[str]] = {}
    for aid, lp in metadata.get("local_projects", {}).items():
        name = lp.get("name")
        if name:
            aid_to_name[aid] = name
        paths: list[str] = []
        for rp in lp.get("rootPaths", []):
            c = normalize_path(rp)
            if not c:
                continue
            paths.append(c)
            path_to_aid.setdefault(c, aid)
            if name:
                path_to_name.setdefault(c, name)
        aid_to_paths[aid] = paths

    bid_to_name: dict[str, str] = {}
    bid_to_path: dict[str, str] = {}
    for row in metadata.get("projects", []):
        bid = row.get("id")
        name = row.get("name")
        if bid and name:
            bid_to_name[str(bid)] = name
    for row in metadata.get("roots", []):
        bid = row.get("project_id")
        c = normalize_path(row.get("path"))
        if bid and c:
            bid_to_path[str(bid)] = c

    bid_to_aid: dict[str, str] = {}
    for app_id, legacy_id in metadata.get("bridge_app_to_legacy", {}).items():
        bid_to_aid[legacy_id] = app_id

    return {
        "path_to_aid": path_to_aid,
        "path_to_name": path_to_name,
        "aid_to_name": aid_to_name,
        "aid_to_paths": aid_to_paths,
        "bid_to_name": bid_to_name,
        "bid_to_path": bid_to_path,
        "bid_to_aid": bid_to_aid,
        "assignments": metadata.get("assignments", {}),
    }


def _resolve_project_identity(identity: dict[str, Any], thread_id: Any, cwd: Any,
                              project_id: Any) -> tuple[str | None, str | None, str | None]:
    """Return (canonical_path, A-project-id, display-name) for a thread.

    An explicit App-server assignment (``thread-project-assignments``) takes
    priority over the working-directory inference, so a thread whose ``cwd``
    points at an old folder still lands in its migrated project.
    """
    canon = normalize_path(cwd)
    aid: str | None = None
    name: str | None = None

    if thread_id:
        assigned = identity["assignments"].get(str(thread_id))
        if assigned:
            aid = assigned
            name = identity["aid_to_name"].get(aid)
            if canon is None:
                paths = identity["aid_to_paths"].get(aid) or []
                canon = paths[0] if paths else None
            return canon, aid, name

    bid = str(project_id) if project_id else None
    bridged = identity["bid_to_aid"].get(bid)
    if bridged:
        name = identity["aid_to_name"].get(bridged) or identity["bid_to_name"].get(bid)
        return canon or identity["bid_to_path"].get(bid), bridged, name

    if canon:
        aid = identity["path_to_aid"].get(canon)
        name = identity["path_to_name"].get(canon)

    if bid:
        if aid is None:
            aid = identity["bid_to_aid"].get(bid)
        if name is None:
            name = identity["bid_to_name"].get(bid)
        if aid is None:
            c2 = identity["bid_to_path"].get(bid)
            if c2:
                aid = identity["path_to_aid"].get(c2)
                if name is None:
                    name = identity["path_to_name"].get(c2)

    if name is None:
        name = _basename(cwd)
    return canon, aid, name


# ---------------------------------------------------------------------------
# Project tree assembly
# ---------------------------------------------------------------------------


def _thread_parent(row: dict[str, Any], spawn_by_child: dict[str, str]) -> str | None:
    parent = row.get("attached_thread_parent_id")
    if parent:
        return str(parent)
    parent = _parse_parent_thread(row.get("source"))
    if parent:
        return parent
    return spawn_by_child.get(str(row.get("id")))



def build_project_tree(
    runtime_projects: dict[str, dict[str, Any]] | None = None,
    runtime_agents: list[dict[str, Any]] | None = None,
    runtime_turns: list[dict[str, Any]] | None = None,
    *,
    codex_home: str | os.PathLike[str] | None = None,
    metadata: dict[str, Any] | None = None,
    max_user_threads: int = DEFAULT_MAX_USER_THREADS,
    max_children_per_parent: int = DEFAULT_MAX_CHILDREN_PER_PARENT,
    max_total_agents: int = DEFAULT_MAX_TOTAL_AGENTS,
) -> dict[str, Any]:
    """Enrich names and relationships without changing runtime counts.

    Limits apply to historical metadata. Observed runtime records are always
    retained, including records not yet present in the Codex state database.
    """
    runtime_projects = runtime_projects or {}
    runtime_agents = runtime_agents or []
    runtime_turns = runtime_turns or []
    metadata = read_codex_metadata(codex_home) if metadata is None else metadata
    identity = _build_identity(metadata)
    rows = {str(row['id']): row for row in metadata.get('threads', []) if row.get('id')}
    spawn = {str(e['child_thread_id']): str(e['parent_thread_id'])
             for e in metadata.get('spawn', []) if e.get('child_thread_id') and e.get('parent_thread_id')}
    parents = {sid: _thread_parent(row, spawn) for sid, row in rows.items()}
    children: dict[str, list[dict[str, Any]]] = {}
    for sid, parent in parents.items():
        if parent:
            children.setdefault(parent, []).append(rows[sid])
    live_statuses = {'active', 'working', 'running'}
    route_fields = ('model', 'requestedModel', 'actualModel', 'routeSource', 'selectionLabel', 'role',
                    'heartbeatAt', 'expiresAt', 'harness', 'harnessName',
                    'phase', 'phaseDetail', 'backend', 'target', 'step', 'maxSteps',
                    'startedAt', 'updatedAt', 'elapsedSeconds', 'silentSeconds',
                    'stallSuspected', 'toolCount', 'retryCount', 'recentActivity')
    host_titles = {'antigravity': 'Antigravity', 'claude-code': 'Claude Code', 'workbuddy': 'WorkBuddy'}

    def foreign_harness(record):
        harness = record.get('harness') or ('antigravity' if record.get('routeSource') == 'antigravity-host' else None)
        return harness if harness not in (None, 'codex', 'coding-hub') else None

    def recency(row):
        return next((int(row[k]) for k in ('recency_at_ms', 'updated_at_ms', 'created_at_ms')
                     if isinstance(row.get(k), (int, float))), 0)

    def active(record):
        return record.get('status') in live_statuses

    def merge_runtime(record, runtime):
        for field in route_fields:
            if runtime.get(field) is not None:
                record[field] = runtime[field]
        record['status'] = runtime.get('status') or 'unknown'
        record['stateSource'] = 'runtime-lease'

    grouped: dict[str, dict[str, Any]] = {}
    chat_index: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}

    def project_for(cwd=None, sid=None, project_id=None):
        canon, aid, name = _resolve_project_identity(identity, sid, cwd, project_id)
        key = f'aid:{aid}' if aid else f'path:{canon}' if canon else 'unassociated'
        roots = identity['aid_to_paths'].get(aid, [])
        node = grouped.setdefault(key, {
            'id': aid, 'name': identity['aid_to_name'].get(aid) or name or _basename(canon) or '未关联项目',
            'path': roots[0] if roots else canon, '_paths': set(roots),
            '_routes': [], 'chats': [], '_chat_index': {},
        })
        if canon:
            node['_paths'].add(canon)
        return node

    def host_project_for(harness, cwd=None, harness_name=None):
        canon = normalize_path(cwd)
        label = harness_name or host_titles.get(harness, harness)
        key = f'host:{harness}:{canon}' if canon else f'host:{harness}:unassociated'
        node = grouped.setdefault(key, {
            'id': None, 'name': _basename(canon) or f'{label} · 未关联项目',
            'path': canon, '_paths': {canon} if canon else set(),
            '_routes': ['host'], 'chats': [], '_chat_index': {},
            'harness': harness, 'harnessName': label,
        })
        if canon:
            node['_paths'].add(canon)
        return node

    def chat_for(node, sid, row=None, title=None):
        chat = node['_chat_index'].get(sid)
        if chat is None:
            row = row or {}
            chat = {
                'sessionId': sid, 'title': row.get('title') or row.get('name') or title or '未命名聊天',
                'model': row.get('model'), 'status': 'unobserved', 'stateSource': 'metadata-only',
                'updatedAt': recency(row) or None, 'agents': [], 'totalAgents': 0,
                'agentsTruncated': False,
                '_known_ids': {str(child['id']) for child in children.get(sid, [])}, '_extra_keys': set(),
            }
            node['chats'].append(chat)
            node['_chat_index'][sid] = chat
        return chat

    def session_for(sid, cwd=None):
        if sid in chat_index:
            return chat_index[sid]
        row = rows.get(sid, {})
        node = project_for(row.get('cwd') or cwd, sid, row.get('project_id'))
        chat = chat_for(node, sid, row)
        chat_index[sid] = (node, chat)
        return node, chat

    turn_index = {str(t['sessionId']): t for t in runtime_turns if t.get('sessionId')}
    observed_sessions = set(turn_index)
    for runtime in runtime_agents:
        if runtime.get('sessionId'):
            observed_sessions.add(str(runtime['sessionId']))
        parent = parents.get(str(runtime.get('agentId')))
        if parent:
            observed_sessions.add(parent)
    user_rows = [r for sid, r in rows.items() if not r.get('archived') and not parents[sid]
                 and r.get('thread_source') != 'subagent']
    user_rows.sort(key=lambda row: (str(row['id']) in observed_sessions, recency(row)), reverse=True)
    for row in user_rows[:max_user_threads]:
        session_for(str(row['id']), row.get('cwd'))
    for rp in runtime_projects.values():
        routes = [r for r in (rp.get('routes') or []) if r]
        if routes and all(r in host_titles for r in routes):
            node = host_project_for(routes[0], rp.get('path'))
        else:
            node = project_for(rp.get('path'))
        if rp.get('label'):
            node['name'] = rp['label']
        for route in routes:
            if route not in node['_routes']:
                node['_routes'].append(route)
    for sid, turn in turn_index.items():
        harness = foreign_harness(turn)
        if harness:
            node = host_project_for(harness, turn.get('project'), turn.get('harnessName'))
            chat = chat_for(node, sid, title=turn.get('title') or f"{node['harnessName']} {sid[:8]}")
            chat_index[sid] = (node, chat)
        else:
            _, chat = session_for(sid, turn.get('project'))
        merge_runtime(chat, turn)

    native = [(i, a) for i, a in enumerate(runtime_agents) if a.get('source') == 'native' and not foreign_harness(a)]
    consumed: set[int] = set()
    known_matches: dict[int, tuple[dict[str, Any], dict[str, Any], dict[str, Any]]] = {}

    def matched_native(child, sid, node):
        cid = str(child['id'])
        for exact in (True, False):
            for i, runtime in native:
                runtime_id = str(runtime.get('agentId') or '')
                if exact:
                    if runtime_id != cid:
                        continue
                elif not child.get('agent_path') or runtime_id != child['agent_path']:
                    continue
                if not exact and sum(k.get('agent_path') == child.get('agent_path') for k in children.get(sid, [])) != 1:
                    continue
                session = runtime.get('sessionId')
                if session and str(session) not in {sid, cid}:
                    continue
                runtime_project = normalize_path(runtime.get('project'))
                # A reusable role path is only an identity within its session
                # and project. UUID identity does not require optional fields.
                if not exact and (str(session or '') not in {sid, cid}
                                  or not runtime_project or runtime_project not in node['_paths']):
                    continue
                current_turn = turn_index.get(sid)
                if current_turn and runtime.get('turnId') and current_turn.get('turnId'):
                    if runtime['turnId'] != current_turn['turnId']:
                        continue
                return i, runtime
        return None

    metadata_shown = 0
    for sid, (node, chat) in list(chat_index.items()):
        kids = sorted(children.get(sid, []), key=recency, reverse=True)
        chat['_known_ids'] = {str(child['id']) for child in kids}
        candidates = []
        for child in kids:
            record = {
                'agentId': str(child['id']), 'agentName': child.get('agent_nickname') or _basename(child.get('agent_path')),
                'agentPath': child.get('agent_path'),
                'model': child.get('model'), 'role': child.get('agent_role'), 'source': 'native',
                'status': 'unobserved', 'stateSource': 'metadata-only', 'parentSessionId': sid,
            }
            match = matched_native(child, sid, node)
            if match:
                i, runtime = match
                merge_runtime(record, runtime)
                known_matches[i] = (node, chat, record)
            candidates.append((record, match))
        candidates.sort(key=lambda item: active(item[0]), reverse=True)
        historical_shown = 0
        for record, match in candidates:
            if active(record) or (historical_shown < max_children_per_parent and metadata_shown < max_total_agents):
                chat['agents'].append(record)
                if match:
                    consumed.add(match[0])
                else:
                    historical_shown += 1
                    metadata_shown += 1

    # Include records without a metadata row, and preserve capped runtime rows.
    for i, runtime in enumerate(runtime_agents):
        if i in consumed:
            continue
        if i in known_matches:
            node, chat, record = known_matches[i]
            chat['agents'].append(record)
            continue
        runtime_id = str(runtime.get('agentId') or '')
        parent = parents.get(runtime_id) if runtime.get('source') == 'native' else None
        sid = runtime.get('sessionId') or parent
        if sid and str(sid) in chat_index:
            node, chat = chat_index[str(sid)]
            current_turn = turn_index.get(str(sid))
            runtime_turn = runtime.get('turnId')
            if current_turn and runtime_turn and current_turn.get('turnId') and runtime_turn != current_turn['turnId']:
                chat = chat_for(node, f'{sid}:turn:{runtime_turn}', title=f"{chat['title']} · 轮次 {runtime_turn}")
        elif foreign_harness(runtime):
            harness = foreign_harness(runtime)
            node = host_project_for(harness, runtime.get('project'), runtime.get('harnessName'))
            chat_sid = str(sid) if sid else ('task:' + str(runtime.get('taskId') or runtime_id or 'unassociated'))
            chat_title = (
                f"{node['harnessName']} {chat_sid[:8]}" if sid
                else runtime.get('taskTitle') or str(runtime.get('taskId') or runtime_id or 'unassociated')
            )
            chat = chat_for(node, chat_sid, title=chat_title)
        elif sid:
            node, chat = session_for(str(sid), runtime.get('project'))
            current_turn = turn_index.get(str(sid))
            runtime_turn = runtime.get('turnId')
            if current_turn and runtime_turn and current_turn.get('turnId') and runtime_turn != current_turn['turnId']:
                chat = chat_for(node, f'{sid}:turn:{runtime_turn}', title=f"{chat['title']} · 轮次 {runtime_turn}")
        else:
            node = project_for(runtime.get('project'))
            task_id = str(runtime.get('taskId') or runtime_id or 'unassociated')
            suffix = '--' + runtime_id
            if runtime_id and task_id.endswith(suffix):
                task_id = task_id[:-len(suffix)]
            chat = chat_for(node, 'task:' + task_id, title=runtime.get('taskTitle') or task_id)
        existing = next((record for record in chat['agents']
                         if record.get('source') == runtime.get('source') and record.get('agentId') == runtime_id), None)
        if existing is not None:
            if existing.get('stateSource') != 'runtime-lease':
                merge_runtime(existing, runtime)
            continue
        key = (runtime.get('source'), runtime_id)
        if key in chat['_extra_keys']:
            continue
        chat['_extra_keys'].add(key)
        record = {field: runtime.get(field) for field in ('agentId', 'agentName', 'model', 'role', 'source')}
        record['agentName'] = record.get('agentName') or runtime_id
        record['parentSessionId'] = chat['sessionId']
        merge_runtime(record, runtime)
        chat['agents'].append(record)
        if runtime_id in chat['_known_ids']:
            chat['_extra_keys'].discard(key)

    def chat_activity(chat):
        return (active(chat) or any(active(a) for a in chat['agents']), chat.get('updatedAt') or 0)

    result = []
    for node in grouped.values():
        for chat in node['chats']:
            known_ids = chat.pop('_known_ids')
            chat['_knownAgentIds'] = sorted(known_ids)
            chat['totalAgents'] = len(known_ids) + len(chat.pop('_extra_keys'))
            chat['agentsTruncated'] = chat['totalAgents'] > len(chat['agents'])
            chat['agents'].sort(key=lambda a: active(a), reverse=True)
        node['chats'].sort(key=chat_activity, reverse=True)
        entry = {
            'id': node['id'], 'name': node['name'], 'path': node['path'],
            'paths': sorted(node['_paths']), 'source': next(iter(node['_routes']), 'native'),
            'chats': node['chats'],
        }
        if node.get('harness'):
            entry['harness'] = node['harness']
        if node.get('harnessName'):
            entry['harnessName'] = node['harnessName']
        result.append(entry)
    result.sort(key=lambda node: max((chat_activity(c) for c in node['chats']), default=(False, 0)), reverse=True)
    return {'tree': result, 'meta': {
        'maxUserThreads': max_user_threads, 'maxChildrenPerParent': max_children_per_parent,
        'maxTotalAgents': max_total_agents, 'totalThreadsObserved': len(user_rows),
        'totalAgentsObserved': sum(bool(parent) for parent in parents.values()),
        'note': (f'历史元数据加载最近 {max_user_threads} 个未归档聊天，每个聊天最多 {max_children_per_parent} 个子代理，'
                 f'全局最多 {max_total_agents} 条；已采集的运行记录另行保留。活跃计数来自运行时租约。'),
    }}
