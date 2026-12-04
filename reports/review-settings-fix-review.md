# 最终修复复核
请只核验以下五类已报告问题是否关闭，报告可证明的实质缺陷；不要对未提供且未改的模块猜测问题。已完成383项本地回归，382通过、1平台权限跳过。
问题：跨harness同path/id误搬聊天；旧快照改新拓扑；仅两次预算时超时没机会换模；部分样本误称idle；namespaced模型ID藏凭据形态。以下均为实际源码，不含账号状态或凭据。


## skills/task-model-routing/scripts/host_runtime.py:1
```python
"""Merge explicitly observed host state with local runtime telemetry."""
from __future__ import annotations

from typing import Any
from datetime import datetime
import hashlib
from pathlib import Path

from codex_metadata import normalize_path


ACTIVE = {"active", "working", "running"}
HARNESS_NAMES = {"codex": "Codex", "claude-code": "Claude Code", "workbuddy": "WorkBuddy"}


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
        node = next((project for project in tree if project.get("id") == project_id), None)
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
            if node is None and harness == "codex" and path:
                node = next((p for p in tree if not p.get("id") and p.get("harness", "codex") == harness
                             and normalize_path(p.get("path")) == path), None)
            if node is None:
                node = {"id": node_id, "name": project["name"], "path": project["path"], "source": source, "chats": []}
                tree.append(node)
            node["id"] = node_id
            if fresh:
                node.update(id=node_id, name=project["name"], path=project["path"] or None)
            node.update(harness=harness, harnessName=harness_name)
            nodes[project_id] = node

        threads = {t["id"]: t for t in feed["threads"]}

        def existing_chat(session_id):
            return next(((project, chat) for project in tree if project.get("harness", "codex") == harness
                         for chat in project.get("chats", []) if chat.get("sessionId") == session_id), None)

        def existing_child(thread_id):
            return next(((project, chat, agent) for project in tree if project.get("harness", "codex") == harness
                         for chat in project.get("chats", []) for agent in chat.get("agents", [])
                         if agent.get("agentId") == thread_id and agent.get("harness", "codex") == harness), None)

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
            return True

        for thread in threads.values():
            thread_id = thread["id"]
            is_child = bool(thread.get("parentThreadId"))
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
                    record = next((a for a in chat["agents"] if a.get("agentId") == thread_id
                                   and a.get("harness", "codex") == harness), None)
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
                if observe(chat, thread) and thread.get("title"):
                    chat["title"] = thread["title"]
                matching = [t for t in turns if turn_matches(t, thread_id)]
                preserved = [t for t in matching if newer_event(t)]
                turns[:] = [t for t in turns if t not in matching or t in preserved]
                if preserved:
                    latest = max(preserved, key=lambda t: t.get("heartbeatAt", ""))
                    for key in ("status", "heartbeatAt", "expiresAt", "model", "actualModel", "requestedModel"):
                        if key in latest:
                            chat[key] = latest[key]
                    chat["stateSource"] = "runtime-lease"
                if fresh and not preserved:
                    if thread["status"] in ACTIVE:
                        turn = {"sessionId": thread["id"], "project": node.get("path"), "projectId": node.get("id")}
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
```


## skills/task-model-routing/scripts/model-router.py:2520
```python
            attempt = {
                **details, "role": role_id, "outcome": "failed",
                "durationMs": round((time.monotonic() - attempt_started) * 1000),
                "usage": extract_response_usage(None),
            }
            if exc.status is not None:
                attempt["httpStatus"] = exc.status
            if exc.error_code:
                attempt["errorCode"] = exc.error_code
            if exc.network_timeout:
                attempt["networkTimeout"] = True
            attempts.append(attempt)

            if exc.status == 401:
                entry = health_record_for_http(
                    exc.status,
                    reason="API provider authentication failed",
                )
                set_provider_health(health_state, settings.provider, entry)
                set_model_health(
                    health_state, settings.provider, model.name, entry
                )
                if health_state_path:
                    save_health_state(health_state_path, health_state)
                return execution_failure_document(
                    task_id=task_id,
                    role_id=role_id,
                    status="blocked",
                    attempts=attempts,
                    warnings=warnings,
                    checkpoint=checkpoint,
                    session_action="fixProviderAuth",
                    message=(
                        "HTTP 401：provider 认证失败。已停止重试和换模，"
                        "请先更新 API 凭据"
                    ),
                )

            remaining_requests = max_attempts - request_count
            if (exc.network_timeout and remaining_requests > 0
                    and not timeout_retries.get(model.name)):
                alternative = None
                if remaining_requests == 1:
                    alternative = select_execution_role(
                        policy,
                        {name: candidate for name, candidate in eligible_models.items() if name != model.name},
                        provider=settings.provider,
                        health_state=health_state,
                        role_id=role_id,
                        max_candidates=1,
                    ).get("selected")
                if alternative is None:
                    timeout_retries[model.name] = 1
                    attempt["outcome"] = "timeout_retry"
                    warnings.append(f"{model.name} 首次超时；仅对同一模型重试一次")
                    pending_retry = model, route_source, selection_label
                    continue
                warnings.append(f"{model.name} 首次超时；保留最后一次请求用于合格候选")

            if route_source == "user-specified":
                if exc.context_exceeded:
                    fallback_reason = "指定模型的上下文超限"
                elif exc.network_timeout:
                    fallback_reason = ("指定模型连续响应超时" if timeout_retries.get(model.name)
                                       else "指定模型响应超时")
                elif exc.status is not None:
                    fallback_reason = f"指定模型请求失败（HTTP {exc.status}）"
                else:
                    fallback_reason = "指定模型请求失败"

            if exc.context_exceeded:
                entry = health_record_for_http(
                    exc.status or 400,
                    reason="context window exceeded",
                )
                set_model_health(
                    health_state, settings.provider, model.name, entry
                )
                if health_state_path:
                    save_health_state(health_state_path, health_state)
                attempt["outcome"] = "context_exceeded"
                context_rebuild_required = True
                context_floor = max(
                    context_floor or 0, model.context_window or 0
                )
            else:
                entry = health_record_for_http(
                    exc.status,
                    retry_after=exc.retry_after,
                    reason=last_error,
                )
                set_model_health(
                    health_state, settings.provider, model.name, entry
                )
                if health_state_path:
                    save_health_state(health_state_path, health_state)

            if request_count >= max_attempts:
                break
            next_result = select_execution_role(
                policy,
                {
                    name: candidate
                    for name, candidate in models.items()
                    if context_floor is None
                    or (
                        candidate.context_window is not None
                        and candidate.context_window > context_floor
                    )
                },
                provider=settings.provider,
                health_state=health_state,
                role_id=role_id,
                max_candidates=max_attempts,
            )
            next_selected = next_result.get("selected")
            target_model = (
                models.get(str(next_selected["model"]))
                if next_selected and next_selected.get("model") != model.name
                else None
            )
            if target_model:
                checkpoint = save_failover_checkpoint(
                    checkpoint_path,
                    project=project,
                    task_id=task_id,
                    role_id=role_id,
                    prompt=prompt,
                    source_model=model,
                    target_model=target_model,
                    provider=settings.provider,
```


## skills/task-model-routing/scripts/review_settings.py:15
```python
AUTO = {"mode": "auto", "model": None}
MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@-]{0,199}")
CREDENTIAL_ID = re.compile(r"(?:sk-(?:proj-|svcacct-)?|ghp_|gho_|eyJ)[A-Za-z0-9_.-]{12,}", re.I)
POLICY = Path(__file__).parents[1] / "assets" / "agentteams-routing.json"
READ_ERRORS = (OSError, ValueError, RecursionError, OverflowError)
SETTINGS_ERROR = "审查设置文件无效或不可读，已使用自动选择。"
CATALOG_ERROR = "审查模型缓存无效或不可读，已使用本地目录。"
ROUTER_LOCK = Lock()


def safe_model_id(value):
    return (isinstance(value, str) and MODEL_ID.fullmatch(value) is not None
            and "://" not in value
            and not any(CREDENTIAL_ID.fullmatch(part) for part in re.split(r"[/:@]", value)))


def validate(payload):
    if not isinstance(payload, dict) or payload.keys() - {"mode", "model"}:
        raise ValueError("审查设置须包含 mode 和可选的 model。")
    mode = payload.get("mode")
    model = payload.get("model")
    if mode == "auto" and model is None:
        return AUTO.copy()
    if mode == "manual" and safe_model_id(model):
        return {"mode": "manual", "model": model}
    if mode == "manual":
        raise ValueError("手动选择须提供最多 200 个安全字符的模型 ID。")
    raise ValueError("审查模式须为 auto（model 为空）或 manual。")
```


## skills/task-model-routing/scripts/team-runner.py:430
```python
        sys.modules[key] = module
        spec.loader.exec_module(module)
    return sys.modules[key]


def configure_review_tasks(manifest, state, tasks):
    settings_module = load_extension("review_settings")
    if "reviewSettings" in state:
        try:
            settings = settings_module.validate(state["reviewSettings"])
        except ValueError as exc:
            raise TeamError(f"已保存的审查设置无效：{exc}") from exc
        source = state.get("reviewSettingsSource", "global")
        if source not in ("plan", "global"):
            raise TeamError("已保存的审查设置来源无效")
    elif "reviewSettings" in manifest:
        settings = settings_module.validate(manifest["reviewSettings"])
        source = "plan"
    else:
        runtime_root = load_extension("runtime").state_dir()
        settings, error = settings_module.read(runtime_root)
        if error:
            state["reviewSettingsWarning"] = error
        source = "global"
    state.update(reviewSettings=settings, reviewSettingsSource=source)
    for key, task in tasks.items():
        if task["kind"] != "review":
            continue
        task_model = task["requestedModel"]
        if task_model:
            effective = {"mode": "manual", "model": task_model, "source": "task"}
        else:
            effective = {**settings, "source": source}
        task["requestedModel"] = effective["model"]
        task["assignmentMode"] = "requested" if effective["model"] else "automatic"
        task["assignmentLabel"] = "指定" if effective["model"] else "自动"
        task["reviewSettings"] = effective
        state["tasks"][key]["reviewSettings"] = effective


def task_revision(task, record):
    generation = record.get("round", 0)
    return {**task, "memberId": task["id"], "round": generation,
            "id": task["id"] if generation == 0 else f"{task['id']}.r{generation}"}


def manage_saved_team(manifest, state_path, *, action, task_id=None, reason=None,
                      max_reworks=1, role="fast_worker", max_requests=None, invoke=None):
```


## 回归场景
跨软件同ID聊天保持独立；合法API成员仍归1流程1子成员；stale/unavailable不能删除独立working回合或搬旧父级；含遗漏或未知样本不显示idle；2请求预算手动首选超时后另一个候选成功；只有1候选时允许有限重试；401停止；team/sk-xxx等凭据形态在保存、本地目录、缓存均过滤，普通namespace/model允许。
