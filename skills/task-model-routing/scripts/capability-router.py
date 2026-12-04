#!/usr/bin/env python3
"""Route new-media generation to Muse/mxbridge and other work to Teams."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import uuid
from contextlib import nullcontext, suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


HERE = Path(__file__).resolve().parent
MODEL_ROUTER = HERE / "model-router.py"
hub_observer = None
with suppress(Exception):
    spec = importlib.util.spec_from_file_location("hub_observer", HERE / "hub_observer.py")
    observer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(observer)
    hub_observer = observer


SECRET_TEXT = re.compile(
    r"(?i)(authorization\s*[:=]\s*bearer\s+|"
    r"(?:api[_-]?key|access[_-]?token|bearer[_-]?token|cookie|password|secret)"
    r"\s*[:=]\s*)\S+"
)


class CapabilityRouteError(RuntimeError):
    pass


def load_classifier():
    path = HERE / "muse-capability.py"
    spec = importlib.util.spec_from_file_location("muse_capability", path)
    if spec is None or spec.loader is None:
        raise CapabilityRouteError(f"无法加载能力分类器: {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.classify_muse_media


def atomic_json(path: Path, document: dict[str, Any]) -> None:
    path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    rendered = json.dumps(document, ensure_ascii=False, indent=2) + "\n"
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=path.parent, delete=False
    ) as handle:
        temporary = Path(handle.name)
        handle.write(rendered)
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def teams_route(role: str, *, offline: bool = False) -> dict[str, Any]:
    command = [
        sys.executable,
        str(MODEL_ROUTER),
        "--dry-run",
        "--role",
        role,
        "--format",
        "json",
    ]
    if offline:
        command.append("--offline")
    completed = subprocess.run(
        command,
        cwd=HERE,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**os.environ, "PYTHONUTF8": "1"},
        timeout=40,
        check=False,
    )
    try:
        document = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise CapabilityRouteError(
            f"Teams 路由器未返回 JSON（退出码 {completed.returncode}）"
        ) from exc
    if completed.returncode not in (0, 2):
        raise CapabilityRouteError(
            f"Teams 路由器失败（退出码 {completed.returncode}）"
        )
    return document


class MxbridgeClient:
    """Small JSON-RPC client; deliberately has no automatic request retry."""

    def __init__(self, base_url: str, timeout: float = 65):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.sequence = 0

    def call(
        self, tool: str, arguments: dict[str, Any], *, timeout: float | None = None
    ) -> dict[str, Any]:
        self.sequence += 1
        body = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": self.sequence,
                "method": "tools/call",
                "params": {"name": tool, "arguments": arguments},
            },
            ensure_ascii=False,
        ).encode("utf-8")
        request = urllib.request.Request(
            f"{self.base_url}/mcp",
            data=body,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(
                request, timeout=timeout or self.timeout
            ) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            raise CapabilityRouteError(
                f"mxbridge 请求结果未知（{tool}）；不要重复创建任务，请先查任务板"
            ) from exc
        if payload.get("error"):
            raise CapabilityRouteError(
                f"mxbridge {tool} 返回 JSON-RPC 错误 {payload['error'].get('code')}"
            )
        result = payload.get("result") or {}
        if result.get("isError"):
            structured = result.get("structuredContent") or {}
            raise CapabilityRouteError(
                f"mxbridge {tool} 失败: {structured.get('message') or '未知错误'}"
            )
        structured = result.get("structuredContent")
        if not isinstance(structured, dict):
            raise CapabilityRouteError(f"mxbridge {tool} 缺少 structuredContent")
        return structured


def assert_muse_authorized(prompt: str, non_sensitive: bool, approved: bool) -> None:
    if not (non_sensitive and approved):
        raise CapabilityRouteError(
            "实际派发需要 --non-sensitive 和 --approved-for-muse；只发送本次任务文本"
        )
    if SECRET_TEXT.search(prompt):
        raise CapabilityRouteError("任务文本疑似包含凭据，拒绝发送给 Muse")


def wait_task(
    client: MxbridgeClient, task_id: str, wait_seconds: float, *, project: Path | None = None
) -> dict[str, Any]:
    activity = hub_observer.activity(
        source="muse", agent_id=task_id, model=None, project=project,
        role="muse_media", task_id=task_id, status="waiting",
    ) if hub_observer else nullcontext()
    with activity as lease:
        if lease is not None:
            hub_observer.set_outcome(lease, "unknown")
        result = client.call(
            "mb_task_wait",
            {"task_id": task_id, "timeout_seconds": wait_seconds},
            timeout=wait_seconds + 15,
        )
        task = result.get("task") or {}
        terminal = bool(result.get("terminal"))
        status = task.get("status")
        artifacts = task.get("artifacts") or []
        accepted = bool(terminal and status == "completed" and artifacts)
        if lease is not None:
            if accepted:
                hub_observer.set_outcome(lease, "succeeded")
            elif terminal:
                outcome = "invalid_response" if status == "completed" else "failed"
                hub_observer.set_outcome(lease, outcome)
        return {
            "taskId": task_id,
            "terminal": terminal,
            "status": status,
            "result": task.get("result") or "",
            "error": task.get("error") or "",
            "artifacts": artifacts,
            "attachments": task.get("attachments") or [],
            "accepted": accepted,
        }


def dispatch_muse(
    client: MxbridgeClient,
    prompt: str,
    *,
    route_task_id: str,
    media_types: list[str],
    wait_seconds: float,
    project: Path | None = None,
) -> dict[str, Any]:
    tags = ["muse", "media", *media_types]
    created = client.call(
        "mb_task_create",
        {
            "actor": "capability-router",
            "title": f"{route_task_id}: Muse {', '.join(media_types)}"[:200],
            "description": prompt,
            "tags": list(dict.fromkeys(tags)),
        },
    )
    task = created.get("task") or {}
    task_id = task.get("id")
    if not isinstance(task_id, str) or not task_id:
        raise CapabilityRouteError("mxbridge 未返回新任务 ID；请先查任务板，不要重发")
    try:
        return wait_task(client, task_id, wait_seconds, project=project)
    except CapabilityRouteError as exc:
        raise CapabilityRouteError(
            f"{exc}；已创建任务 {task_id}，核实后使用 "
            f"--resume-task {task_id}，不要重新派发"
        ) from exc


def route_document(
    prompt: str,
    *,
    project: Path,
    task_id: str,
    team_role: str,
    offline_teams: bool,
) -> dict[str, Any]:
    capability = load_classifier()(prompt)
    common = {
        "schemaVersion": 1,
        "taskId": task_id,
        "project": str(project.resolve()),
    }
    if capability["matched"]:
        return {
            **common,
            "route": "muse_media",
            "role": "muse_media",
            "executor": "mxbridge",
            "capability": capability,
            "nextAction": "dispatch_muse",
        }
    selected = teams_route(team_role, offline=offline_teams)
    return {
        **common,
        "route": "teams",
        "role": team_role,
        "executor": "agentteams-model-router",
        "capability": capability,
        "modelRoute": selected,
        "nextAction": "use_existing_team_runner_or_model_router",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="新媒体生成走 Muse/mxbridge；其他任务沿用 Teams 动态模型路由"
    )
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--prompt")
    source.add_argument("--input-file", type=Path)
    parser.add_argument("--resume-task", help="只等待既有 mxbridge 任务，绝不重新创建")
    parser.add_argument("--project", type=Path)
    parser.add_argument(
        "--task-id",
        default="route-" + datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        + "-" + uuid.uuid4().hex[:8],
    )
    parser.add_argument("--team-role", default="manager")
    parser.add_argument("--offline-teams", action="store_true")
    parser.add_argument("--dispatch-muse", action="store_true")
    parser.add_argument("--non-sensitive", action="store_true")
    parser.add_argument("--approved-for-muse", action="store_true")
    parser.add_argument("--mxbridge-url", default="http://127.0.0.1:8799")
    parser.add_argument("--wait-seconds", type=float, default=600)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)

    if not 0.5 <= args.wait_seconds <= 600:
        raise CapabilityRouteError("--wait-seconds 必须在 0.5 到 600 之间")
    if args.resume_task:
        if args.prompt or args.input_file or args.dispatch_muse:
            raise CapabilityRouteError("--resume-task 不能与新任务参数同时使用")
        client = MxbridgeClient(args.mxbridge_url, timeout=args.wait_seconds + 15)
        document = {
            "schemaVersion": 1,
            "route": "muse_media",
            "role": "muse_media",
            "executor": "mxbridge",
            "resumed": True,
            "dispatch": wait_task(
                client, args.resume_task, args.wait_seconds,
                project=args.project.resolve() if args.project else None,
            ),
        }
    else:
        if args.input_file:
            prompt = args.input_file.read_text(encoding="utf-8")
        else:
            prompt = args.prompt or ""
        if not prompt.strip():
            raise CapabilityRouteError("请用 --prompt 或 --input-file 提供任务")
        project = (args.project or Path.cwd()).resolve()
        document = route_document(
            prompt,
            project=project,
            task_id=args.task_id,
            team_role=args.team_role,
            offline_teams=args.offline_teams,
        )
        if document["route"] == "muse_media" and args.dispatch_muse:
            assert_muse_authorized(prompt, args.non_sensitive, args.approved_for_muse)
            client = MxbridgeClient(args.mxbridge_url, timeout=args.wait_seconds + 15)
            document["dispatch"] = dispatch_muse(
                client,
                prompt,
                route_task_id=args.task_id,
                media_types=document["capability"]["mediaTypes"],
                wait_seconds=args.wait_seconds,
                project=project,
            )
        elif args.dispatch_muse:
            document["nextAction"] = "not_media_generation_no_muse_task_created"

    rendered = json.dumps(document, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        atomic_json(args.output, document)
    sys.stdout.write(rendered)
    dispatch = document.get("dispatch")
    if dispatch and not dispatch["accepted"]:
        return 3
    if document["route"] == "teams":
        selected = document["modelRoute"].get("roles", {}).get(args.team_role, {})
        return 0 if selected.get("selected") else 2
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except CapabilityRouteError as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(2)
