"""Merge explicitly observed host state with local runtime telemetry."""
from __future__ import annotations

from typing import Any
from datetime import datetime
import hashlib
from pathlib import Path

from codex_metadata import normalize_path


ACTIVE = {"active", "working", "running"}
HARNESS_NAMES = {"codex": "Codex", "antigravity": "Antigravity", "claude-code": "Claude Code", "workbuddy": "WorkBuddy"}
TELEMETRY_KEYS = (
    "phase", "phaseDetail", "backend", "target", "step", "maxSteps",
    "startedAt", "updatedAt", "elapsedSeconds", "silentSeconds",
    "stallSuspected", "toolCount", "retryCount", "recentActivity",
)


def _is_team_task(project: dict[str, Any], chat: dict[str, Any]) -> bool:
    harnesses = (project.get("harness"), chat.get("harness"))
    if any(harness not in (None, "coding-hub") for harness in harnesses):
        return False
    if "coding-hub" in harnesses and chat.get("source") == "team":
        return chat.get("stateSource") == "runtime-lease"
    # build_project_tree gives task-only API chats a metadata-only container.
    # Their children carry the API lease provenance.
    members = chat.get("agents", [])
    return (chat.get("source") in (None, "api") and chat.get("stateSource") == "metadata-only"
            and chat.get("updatedAt") is None and not chat.get("_knownAgentIds") and bool(members)
            and all(member.get("source") == "api" and member.get("stateSource") == "runtime-lease"
                    and member.get("harness") in (None, "coding-hub") for member in members))


def merge_host_state(data: dict[str, Any], feeds: list[dict[str, Any]]) -> dict[str, Any]:
    """Use fresh host status, never recency or spawn-edge state, for counts."""
    tree = data.setdefault("projectTree", [])
    agents = data.setdefault("agents", [])
    turns = data.setdefault("activeTurnDetails", [])
    sources = []
    team_runs = data.get("teamRuns", [])
    for run in team_runs:
        path = normalize_path(run.get("project"))
        if not path:
            continue
        project_id = "coding-hub:" + hashlib.sha256(path.encode("utf-8")).hexdigest()[:24]
        node = next((project for project in tree if project.get("id") == project_id
                     and project.get("harness") == "coding-hub"), None)
        if node is None:
            registered = next((project for project in data.get("projects", [])
                               if normalize_path(project.get("path")) == path), {})
            node = {"id": project_id, "name": registered.get("label") or Path(run["project"]).name,
                    "path": run["project"], "source": "team", "harness": "coding-hub",
                    "harnessName": "Coding Hub 团队", "chats": []}
            tree.append(node)
        session_id = "task:" + str(run.get("taskId") or "team")
        previous = next(((project, chat) for project in tree
                         if normalize_path(project.get("path")) == path
                         for chat in project.get("chats", [])
                         if chat.get("sessionId") == session_id and _is_team_task(project, chat)), None)
        if previous:
            previous[0]["chats"].remove(previous[1])
        chat = previous[1] if previous else {"agents": [], "totalAgents": 0}
        chat.update({**run, "sessionId": session_id, "title": "团队流程 · " + str(run.get("taskId") or "team"),
                     "harness": "coding-hub", "harnessName": "Coding Hub 团队", "source": "team",
                     "stateSource": "runtime-lease"})
        node["chats"].append(chat)
        tree[:] = [project for project in tree if project is node or project.get("id") or project.get("harness")
                   or project.get("chats") or normalize_path(project.get("path")) != path]
        if run.get("status") in ACTIVE:
            turns.append({**chat, "projectId": project_id})
    for feed in feeds:
        harness = feed["harness"]
        harness_name = HARNESS_NAMES.get(harness, harness)
        fresh = feed["status"] == "connected"
        sources.append({key: feed.get(key) for key in ("harness", "status", "observedAt", "expiresAt", "availability", "reason", "scope", "complete", "omittedAgents")})
        sources[-1]["harnessName"] = harness_name
        source = "native" if harness == "codex" else "host"
        projects = {p["id"]: p for p in feed["projects"]}
        nodes = {}
        for project_id, project in projects.items():
            node_id = project_id if harness == "codex" else f"{harness}:{project_id}"
            path = normalize_path(project.get("path"))
            node = next((p for p in tree if p.get("id") == node_id
                         and p.get("harness", "codex") == harness), None)
            if node is None and path and (fresh or harness != "codex"):
                node = next((p for p in tree if not p.get("id") and p.get("harness", "codex") == harness
                             and normalize_path(p.get("path")) == path), None)
            if node is None:
                node = {"id": node_id, "name": project["name"], "path": project["path"], "source": source, "chats": []}
                tree.append(node)
            if fresh:
                node.update(id=node_id, name=project["name"], path=project["path"] or None)
            elif node.get("id") is None:
                node.update(id=node_id, name=project["name"])
            node.update(harness=harness, harnessName=harness_name)
            nodes[project_id] = node

        threads = {t["id"]: t for t in feed["threads"]}

        def existing_chat(session_id):
            return next(((project, chat) for project in tree if project.get("harness", "codex") == harness
                         for chat in project.get("chats", []) if chat.get("sessionId") == session_id), None)

        def child_matches(agent, thread_id):
            return (agent.get("agentId") == thread_id and agent.get("harness", "codex") == harness
                    and agent.get("source", source) == source)

        def existing_child(thread_id):
            return next(((project, chat, agent) for project in tree if project.get("harness", "codex") == harness
                         for chat in project.get("chats", []) for agent in chat.get("agents", [])
                         if child_matches(agent, thread_id)), None)

        def existing_parent(thread_id):
            child = existing_child(thread_id)
            if child or harness != "codex":
                return child
            # A child hidden by the metadata display limit still has a known parent.
            return next(((project, chat, None) for project in tree if project.get("harness", "codex") == harness
                         for chat in project.get("chats", []) if thread_id in chat.get("_knownAgentIds", [])), None)

        def turn_matches(turn, thread_id):
            return turn.get("sessionId") == thread_id and turn.get("harness", "codex") == harness

        def root_thread(thread):
            current = thread
            seen = {thread["id"]}
            while current.get("parentThreadId") in threads:
                parent = threads[current["parentThreadId"]]
                if parent["id"] in seen:
                    break
                seen.add(parent["id"])
                current = parent
            if current.get("parentThreadId") and current["parentThreadId"] not in threads:
                return {"id": current["parentThreadId"], "projectId": current.get("projectId")}
            return current

        def chat_for(thread):
            root = root_thread(thread)
            project_id = root.get("projectId") or thread.get("projectId")
            explicit_node = nodes.get(project_id)
            previous = existing_chat(root["id"])
            # A non-fresh feed may replay an old assignment. Reuse the chat that
            # is already mounted instead of creating a second copy in that project.
            if not fresh:
                if previous:
                    return previous
                parent = existing_parent(root["id"])
                if parent:
                    parent_node, parent_chat, _ = parent
                    return parent_node, parent_chat

            node = explicit_node
            if node is None:
                # Prefer a known chat's project when the host has no project assignment.
                if previous:
                    return previous
            if node is None:
                node = next((p for p in tree if p.get("_unassociatedHost") == harness), None)
                if node is None:
                    node = {"id": None, "_unassociatedHost": harness, "name": f"{harness_name} · 未关联项目", "path": None,
                            "harness": harness, "harnessName": harness_name, "source": source, "chats": []}
                    tree.append(node)
            chat = next((c for c in node["chats"] if c.get("sessionId") == root["id"]), None)
            if chat is None and fresh and explicit_node is not None and previous:
                previous[0]["chats"].remove(previous[1])
                chat = previous[1]
                node["chats"].append(chat)
            if chat is None:
                chat = {"sessionId": root["id"], "title": root.get("title") or "未命名聊天", "model": root.get("model"),
                        "status": "unobserved", "agents": [], "totalAgents": 0, "agentsTruncated": False}
                node["chats"].append(chat)
            return node, chat

        def newer_event(record):
            if fresh and (record.get("stateSource") == "host-snapshot" or record.get("status") not in ACTIVE):
                return False
            try:
                return datetime.fromisoformat(record["heartbeatAt"].replace("Z", "+00:00")) > datetime.fromisoformat(feed["observedAt"].replace("Z", "+00:00"))
            except (AttributeError, KeyError, TypeError, ValueError):
                return False

        def observe(record, thread):
            if newer_event(record):
                return False
            record.update(status=thread["status"] if fresh else "unknown", stateSource="host-snapshot",
                          source=source, harness=harness, harnessName=harness_name, heartbeatAt=feed["observedAt"], expiresAt=feed["expiresAt"])
            if thread.get("model"):
                record["model"] = thread["model"]
                record["modelSource"] = thread.get("modelSource") or "persistent-metadata"
            for key in TELEMETRY_KEYS:
                if key in thread and thread[key] is not None:
                    record[key] = thread[key]
                elif not fresh and key in ("stallSuspected", "silentSeconds"):
                    record.pop(key, None)
            if not fresh:
                record["stallSuspected"] = False if "stallSuspected" in thread else record.get("stallSuspected")
                if record.get("stallSuspected") is None:
                    record.pop("stallSuspected", None)
            return True

        def retire_child_role(thread_id):
            mounted = []
            aliases = set()
            for project in tree:
                if project.get("harness", "codex") != harness:
                    continue
                for chat in project.get("chats", []):
                    child_records = [a for a in chat.get("agents", []) if child_matches(a, thread_id)]
                    known_ids = chat.get("_knownAgentIds", []) if harness == "codex" else []
                    if child_records or thread_id in known_ids:
                        mounted.append((chat, child_records, known_ids))
                    if harness == "codex":
                        aliases.update((a["agentPath"], chat["sessionId"]) for a in child_records if a.get("agentPath"))
            flat = [a for a in agents if a.get("source") == source and a.get("harness", "codex") == harness
                    and (a.get("agentId") == thread_id or (a.get("agentId"), a.get("sessionId")) in aliases)]
            if any(newer_event(a) for a in flat) or any(newer_event(a) for _, children, _ in mounted for a in children):
                return False
            for chat, children, known_ids in mounted:
                remaining = [a for a in chat.get("agents", []) if a not in children]
                chat["agents"] = remaining
                chat["totalAgents"] = max(len(remaining), chat.get("totalAgents", 1) - 1)
                if thread_id in known_ids:
                    chat["_knownAgentIds"] = [known_id for known_id in known_ids if known_id != thread_id]
            agents[:] = [a for a in agents if a not in flat]
            return True

        for thread in threads.values():
            thread_id = thread["id"]
            is_child = bool(thread.get("parentThreadId"))
            if fresh and not is_child and not retire_child_role(thread_id):
                continue
            record = None
            current_child = None
            runtime = None
            if not fresh:
                # Keep independent chats and existing parent assignments when
                # replaying an observation that is no longer authoritative.
                if is_child and (existing_chat(thread_id) or any(turn_matches(t, thread_id) for t in turns)):
                    continue
                current_child = existing_parent(thread_id)
                if current_child is None and is_child:
                    runtime = next((a for a in agents if a.get("source") == source
                                    and a.get("harness", "codex") == harness and a.get("agentId") == thread_id), None)
                    if runtime and runtime.get("sessionId"):
                        parent = existing_chat(runtime["sessionId"])
                        if parent is None:
                            continue
                        current_child = (*parent, None)
            if current_child:
                node, chat, record = current_child
                is_child = True
            else:
                node, chat = chat_for(thread)
            if is_child:
                if fresh:
                    # A fresh child observation can replace a top-level role.
                    turns[:] = [turn for turn in turns if not turn_matches(turn, thread_id)]
                    for project in tree:
                        if project.get("harness", "codex") != harness:
                            continue
                        project["chats"][:] = [c for c in project.get("chats", []) if c.get("sessionId") != thread_id]
                    record = next((a for a in chat["agents"] if child_matches(a, thread_id)), None)
                if record is None:
                    previous = existing_child(thread_id) if fresh else None
                    if previous:
                        _, previous_chat, record = previous
                        previous_chat["agents"].remove(record)
                        previous_chat["totalAgents"] = max(len(previous_chat["agents"]), previous_chat.get("totalAgents", 1) - 1)
                    else:
                        record = {"agentId": thread_id, "agentName": thread.get("agentName") or thread_id,
                                  "source": source, "role": thread.get("role")}
                    record["parentSessionId"] = chat["sessionId"]
                    chat["agents"].append(record)
                    increment = int(thread_id not in chat.get("_knownAgentIds", []))
                    chat["totalAgents"] = max(chat.get("totalAgents", 0) + increment, len(chat["agents"]))
                observe(record, thread)
                if runtime is None:
                    runtime = next((a for a in agents if a.get("source") == source and a.get("harness", "codex") == harness
                                    and (a.get("agentId") == thread_id or
                                         (harness == "codex" and record.get("agentPath") and
                                          a.get("agentId") == record["agentPath"] and a.get("sessionId") == chat["sessionId"]))), None)
                if runtime is None:
                    runtime = {"agentId": thread_id, "agentName": thread.get("agentName") or thread_id,
                               "source": source, "sessionId": chat["sessionId"], "taskId": chat["sessionId"],
                               "project": node.get("path"), "projectId": node.get("id"), "role": thread.get("role")}
                    agents.append(runtime)
                elif fresh:
                    runtime["agentId"] = thread_id
                    runtime["sessionId"] = runtime["taskId"] = chat["sessionId"]
                    runtime["projectId"] = node.get("id")
                    if node.get("id") is not None or node.get("path"):
                        runtime["project"] = node.get("path")
                observe(runtime, thread)
            else:
                if observe(chat, thread):
                    if thread.get("title"):
                        chat["title"] = thread["title"]
                elif thread.get("title") and (
                    not chat.get("title") or str(chat["title"]).startswith(("未命名", "Antigravity "))
                ):
                    chat["title"] = thread["title"]
                if thread.get("title") and str(chat.get("title", "")).startswith("Antigravity "):
                    chat["title"] = thread["title"]
                matching = [t for t in turns if turn_matches(t, thread_id)]
                preserved = [t for t in matching if newer_event(t)]
                turns[:] = [t for t in turns if t not in matching or t in preserved]
                if preserved:
                    latest = max(preserved, key=lambda t: t.get("heartbeatAt", ""))
                    for key in ("status", "heartbeatAt", "expiresAt", "model", "actualModel", "requestedModel", *TELEMETRY_KEYS):
                        if key in latest:
                            chat[key] = latest[key]
                    chat["stateSource"] = latest.get("stateSource", "runtime-lease")
                if fresh and not preserved:
                    if thread["status"] in ACTIVE:
                        turn = {"sessionId": thread["id"], "project": node.get("path"), "projectId": node.get("id")}
                        if thread.get("title"):
                            turn["title"] = thread["title"]
                        observe(turn, thread)
                        turns.append(turn)

    counts = data["counts"]
    # This recomputation applies only when at least one host was actually observed.
    if feeds or team_runs:
        active_agents = [a for a in agents if a.get("status") in ACTIVE]
        counts["active"] = len(active_agents)
        for source in ("api", "native", "muse"):
            counts[source] = sum(a.get("source") == source for a in active_agents)
        counts["waiting"] = sum(a.get("status") == "waiting" for a in agents)
        counts["unknown"] = sum(a.get("status") == "unknown" for a in agents)
        turns[:] = [t for t in turns if t.get("status") in ACTIVE]
        keys = {normalize_path(x.get("project")) or f"{x.get('harness', 'codex')}:{x.get('projectId')}"
                for x in active_agents + turns if x.get("project") or x.get("projectId")}
        counts["activeProjects"] = data["activeProjects"] = len(keys)
        counts["activeTurns"] = data["activeTurns"] = len(turns)
        listed = data.setdefault("projects", [])
        for node in tree:
            path = normalize_path(node.get("path"))
            if not path:
                continue
            project = next((p for p in listed if normalize_path(p.get("path")) == path), None)
            if project is None:
                project = {"path": node["path"], "routes": [node.get("source", "native")], "models": {}, "routeSources": {}}
                listed.append(project)
            project["label"] = node["name"]
            project["activeAgents"] = sum(normalize_path(a.get("project")) == path for a in active_agents)
            project["activeTurns"] = sum(normalize_path(t.get("project")) == path for t in turns)

    native = next((feed for feed in feeds if feed["harness"] == "codex"), None)
    hook = data.get("components", {}).get("native", {})
    data["nativeSync"] = {
        "status": native["status"] if native else "connected" if hook.get("currentSession") and hook.get("lastSeenAt") else "unavailable",
        "source": "codex-host-bridge" if native else "codex-hooks" if hook.get("currentSession") else "none",
        "observedAt": native.get("observedAt") if native else hook.get("lastSeenAt"),
        "complete": native.get("complete", False) if native else False,
        "scope": native.get("scope") if native else None,
        "omittedAgents": native.get("omittedAgents", 0) if native else 0,
        "reason": "宿主状态每 2 秒同步" if native and native["status"] == "connected" else
                  "宿主同步已过期，不能判断为零活跃" if native else "尚未连接 Codex 实时状态源",
    }
    data["hostSources"] = sources
    if native and native["status"] == "connected":
        hook.update(source="codex-host-bridge", status="connected", currentSession=True,
                    lastSeenAt=native["observedAt"], observed=True)
        native_agents = [agent for agent in agents if agent.get("harness", "codex") == "codex"
                         and agent.get("source") == "native"]
        native_working = sum(agent.get("status") in ACTIVE for agent in native_agents)
        native_turns = sum(turn.get("harness", "codex") == "codex" for turn in turns)
        complete = native.get("complete") is True and native.get("omittedAgents", 0) == 0
        unknown = any(record.get("status") in (None, "unknown", "unobserved")
                      for record in native["threads"] + native_agents)
        runtime_status = "running" if native_working or native_turns else "idle" if complete and not unknown else "unknown"
        hook.update(runtimeStatus=runtime_status, activeAgents=native_working, activeTurns=native_turns)
        data.get("coverage", {})["native"] = True
    elif native and hook.get("runtimeStatus") != "running":
        hook.update(runtimeStatus="unknown", activeAgents=counts.get("native", 0), activeTurns=0)
    for project in tree:
        project.pop("_unassociatedHost", None)
        for chat in project.get("chats", []):
            chat.pop("_knownAgentIds", None)
            chat["agentsTruncated"] = chat.get("totalAgents", 0) > len(chat.get("agents", []))
        project["chats"].sort(key=lambda c: c.get("status") in ACTIVE or any(a.get("status") in ACTIVE for a in c.get("agents", [])), reverse=True)
    tree.sort(key=lambda p: any(c.get("status") in ACTIVE or any(a.get("status") in ACTIVE for a in c.get("agents", []))
                              for c in p.get("chats", [])), reverse=True)
    return data
