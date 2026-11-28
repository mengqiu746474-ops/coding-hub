#!/usr/bin/env python3
"""Persist and restore task progress independently of a model session.

The checkpoint is durable handoff state, not a replacement for the full
conversation. A new Worker reuses the same task ID, verifies changed files and
pending operations, then continues from the recorded remaining steps.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


SCHEMA_VERSION = 1
PENDING_OPERATION_STATES = {"started", "pending", "unknown"}
OPERATION_STATES = {
    "started",
    "verified",
    "pending",
    "unknown",
    "failed",
}
SECRET_TEXT_PATTERN = re.compile(
    r"(?i)(authorization\s*[:=]\s*bearer\s+|"
    r"(?:api[_-]?key|access[_-]?token|bearer[_-]?token|cookie|password|secret)"
    r"\s*[:=]\s*)\S+"
)


class CheckpointError(RuntimeError):
    """Invalid checkpoint input or unsafe path."""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def redact_text(value: str) -> str:
    return SECRET_TEXT_PATTERN.sub(
        lambda match: match.group(1) + "<redacted>", value
    )


def redact_value(value: Any) -> Any:
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, list):
        return [redact_value(item) for item in value]
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            normalized_key = str(key)
            if re.search(
                r"(?i)(authorization|api[_-]?key|access[_-]?token|"
                r"bearer[_-]?token|cookie|password|secret)",
                normalized_key,
            ):
                result[normalized_key] = "<redacted>"
            else:
                result[normalized_key] = redact_value(item)
        return result
    return value


def atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = None
    temp_name = None
    try:
        handle = tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            newline="\n",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        )
        temp_name = handle.name
        handle.write(content)
        handle.flush()
        os.fsync(handle.fileno())
        handle.close()
        handle = None
        os.replace(temp_name, path)
        temp_name = None
    finally:
        if handle is not None:
            handle.close()
        if temp_name and Path(temp_name).exists():
            Path(temp_name).unlink()


def read_json(path: Path, description: str) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise CheckpointError(f"{description}不存在: {path}") from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise CheckpointError(f"{description}不是有效 JSON: {path}") from exc
    if not isinstance(payload, dict):
        raise CheckpointError(f"{description}顶层必须是对象")
    return payload


def require_string(mapping: dict[str, Any], key: str) -> str:
    value = mapping.get(key)
    if not isinstance(value, str) or not value.strip():
        raise CheckpointError(f"{key} 必须是非空字符串")
    return value.strip()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def resolve_project(value: Any, *, must_exist: bool = True) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise CheckpointError("project 必须是非空绝对路径")
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise CheckpointError("project 必须是绝对路径")
    resolved = path.resolve()
    if must_exist and not resolved.is_dir():
        raise CheckpointError(f"项目目录不存在: {resolved}")
    return resolved


def project_relative_path(project: Path, value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CheckpointError("modifiedFiles 中的路径必须是非空字符串")
    raw = Path(value).expanduser()
    candidate = raw if raw.is_absolute() else project / raw
    resolved = candidate.resolve(strict=False)
    try:
        relative = resolved.relative_to(project)
    except ValueError as exc:
        raise CheckpointError(f"修改文件位于项目目录之外: {value}") from exc
    if not relative.parts:
        raise CheckpointError("修改文件不能是项目根目录")
    return relative.as_posix()


def file_record(project: Path, relative_path: str) -> dict[str, Any]:
    path = project / Path(relative_path)
    record: dict[str, Any] = {"path": relative_path}
    if not path.exists():
        record.update(exists=False, sha256=None, sizeBytes=None)
        return record
    if not path.is_file():
        raise CheckpointError(f"修改文件不是普通文件: {relative_path}")
    record.update(
        exists=True,
        sha256=sha256_file(path),
        sizeBytes=path.stat().st_size,
    )
    return record


def normalize_modified_files(
    project: Path,
    values: Any,
    *,
    checkpoint_path: Path,
) -> list[dict[str, Any]]:
    if values is None:
        return []
    if not isinstance(values, list):
        raise CheckpointError("modifiedFiles 必须是路径字符串列表")
    records: list[dict[str, Any]] = []
    seen: set[str] = set()
    checkpoint_resolved = checkpoint_path.resolve(strict=False)
    for value in values:
        relative = project_relative_path(project, value)
        if relative in seen:
            continue
        if (project / Path(relative)).resolve(strict=False) == checkpoint_resolved:
            raise CheckpointError("检查点文件本身不能列入 modifiedFiles")
        seen.add(relative)
        records.append(file_record(project, relative))
    return records


def normalize_operations(values: Any) -> list[dict[str, Any]]:
    if values is None:
        return []
    if not isinstance(values, list):
        raise CheckpointError("operations 必须是列表")
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for value in values:
        if not isinstance(value, dict):
            raise CheckpointError("operations 中的每一项必须是对象")
        operation_id = require_string(value, "id")
        if operation_id in seen:
            raise CheckpointError(f"operation id 重复: {operation_id}")
        seen.add(operation_id)
        state = str(value.get("state") or "").strip().lower()
        if state not in OPERATION_STATES:
            raise CheckpointError(
                f"operation {operation_id} 的 state 必须是 "
                + ", ".join(sorted(OPERATION_STATES))
            )
        entry = dict(value)
        entry["id"] = operation_id
        entry["state"] = state
        result.append(redact_value(entry))
    return result


def save_checkpoint(
    checkpoint_path: Path,
    spec: dict[str, Any],
) -> dict[str, Any]:
    if not isinstance(spec, dict):
        raise CheckpointError("检查点 spec 顶层必须是对象")
    task_id = require_string(spec, "taskId")
    project = resolve_project(spec.get("project"))
    checkpoint_path = checkpoint_path.expanduser().resolve(strict=False)

    created_at = utc_now()
    version = 1
    if checkpoint_path.is_file():
        previous = read_json(checkpoint_path, "已有检查点")
        previous_task_id = str(previous.get("taskId") or "")
        if previous_task_id and previous_task_id != task_id:
            raise CheckpointError(
                f"不能在同一检查点文件混写任务 {previous_task_id} 和 {task_id}"
            )
        try:
            version = max(1, int(previous.get("checkpointVersion") or 1) + 1)
        except (TypeError, ValueError):
            version = 1
        created_at = str(previous.get("createdAt") or created_at)

    document = redact_value(dict(spec))
    document.update(
        schemaVersion=SCHEMA_VERSION,
        taskId=task_id,
        project=str(project),
        checkpointVersion=version,
        createdAt=created_at,
        updatedAt=utc_now(),
        modifiedFiles=normalize_modified_files(
            project,
            spec.get("modifiedFiles"),
            checkpoint_path=checkpoint_path,
        ),
        operations=normalize_operations(spec.get("operations")),
    )
    atomic_write_text(
        checkpoint_path,
        json.dumps(document, ensure_ascii=False, indent=2) + "\n",
    )
    return document


def load_checkpoint(path: Path) -> dict[str, Any]:
    checkpoint = read_json(path.expanduser().resolve(strict=False), "检查点")
    if checkpoint.get("schemaVersion") != SCHEMA_VERSION:
        raise CheckpointError(
            f"不支持的检查点 schemaVersion: {checkpoint.get('schemaVersion')}"
        )
    require_string(checkpoint, "taskId")
    require_string(checkpoint, "project")
    if not isinstance(checkpoint.get("modifiedFiles", []), list):
        raise CheckpointError("modifiedFiles 必须是列表")
    if not isinstance(checkpoint.get("operations", []), list):
        raise CheckpointError("operations 必须是列表")
    return checkpoint


def verify_checkpoint(checkpoint: dict[str, Any]) -> dict[str, Any]:
    project = resolve_project(checkpoint.get("project"), must_exist=False)
    project_exists = project.is_dir()
    file_results: list[dict[str, Any]] = []
    drift_count = 0
    for saved in checkpoint.get("modifiedFiles", []):
        if not isinstance(saved, dict):
            raise CheckpointError("检查点中的 modifiedFiles 项损坏")
        relative = require_string(saved, "path")
        try:
            path = project / Path(relative)
            resolved = path.resolve(strict=False)
            resolved.relative_to(project)
        except (ValueError, OSError) as exc:
            raise CheckpointError(f"检查点包含越界路径: {relative}") from exc
        current_exists = path.is_file()
        current_hash = sha256_file(path) if current_exists else None
        expected_exists = bool(saved.get("exists"))
        expected_hash = saved.get("sha256")
        matches = current_exists == expected_exists and (
            not expected_exists or current_hash == expected_hash
        )
        if not matches:
            drift_count += 1
        file_results.append(
            {
                "path": relative,
                "matches": matches,
                "expectedExists": expected_exists,
                "currentExists": current_exists,
                "expectedSha256": expected_hash,
                "currentSha256": current_hash,
            }
        )

    operations = checkpoint.get("operations", [])
    pending_operations = [
        operation
        for operation in operations
        if isinstance(operation, dict)
        and operation.get("state") in PENDING_OPERATION_STATES
    ]
    return {
        "taskId": checkpoint["taskId"],
        "project": str(project),
        "projectExists": project_exists,
        "files": file_results,
        "driftCount": drift_count,
        "pendingOperations": pending_operations,
        "resumeAllowed": project_exists and drift_count == 0,
    }


def markdown_checkpoint(
    checkpoint: dict[str, Any], verification: dict[str, Any]
) -> str:
    lines = [f"# 继续同一任务：{checkpoint['taskId']}", ""]
    lines.append(f"- 项目：`{verification['project']}`")
    lines.append(
        "- 必须恢复同一 Task ID；不要创建新任务，也不要因为新会话为空就重做已完成步骤。"
    )
    if verification["pendingOperations"]:
        lines.append(
            "- 存在 started/pending/unknown 的外部操作。先核实实际结果并保存证据；"
            "不要在未核实前重跑。"
        )
    if checkpoint.get("handoffSummary"):
        lines.extend(["", "## 交接摘要", "", str(checkpoint["handoffSummary"])])
    if checkpoint.get("goal"):
        lines.extend(["", "## 目标", "", str(checkpoint["goal"])])
    if checkpoint.get("scope"):
        lines.extend(
            [
                "",
                "## 范围",
                "",
                "```json",
                json.dumps(checkpoint["scope"], ensure_ascii=False, indent=2),
                "```",
            ]
        )
    for key, label in (
        ("constraints", "约束"),
        ("completedSteps", "已完成"),
        ("remainingSteps", "剩余步骤"),
        ("unresolved", "未解决问题"),
    ):
        values = checkpoint.get(key)
        if not values:
            continue
        lines.extend(["", f"## {label}", ""])
        for value in values:
            lines.append(f"- {value}")
    if checkpoint.get("modifiedFiles"):
        lines.extend(["", "## 文件校验", ""])
        by_path = {item["path"]: item for item in verification["files"]}
        for item in checkpoint["modifiedFiles"]:
            current = by_path[item["path"]]
            status = "一致" if current["matches"] else "已变化"
            lines.append(
                f"- `{item['path']}`：{status}，SHA-256 "
                f"`{item.get('sha256') or '不存在'}`"
            )
    if checkpoint.get("tests"):
        lines.extend(["", "## 测试证据", ""])
        for test in checkpoint["tests"]:
            lines.append(f"- {json.dumps(test, ensure_ascii=False)}")
    if checkpoint.get("rejectedApproaches"):
        lines.extend(["", "## 已放弃方案", ""])
        for rejected in checkpoint["rejectedApproaches"]:
            lines.append(f"- {json.dumps(rejected, ensure_ascii=False)}")
    if checkpoint.get("acceptance"):
        lines.extend(
            [
                "",
                "## 验收状态",
                "",
                "```json",
                json.dumps(
                    checkpoint["acceptance"], ensure_ascii=False, indent=2
                ),
                "```",
            ]
        )
    if checkpoint.get("sourceWorker") or checkpoint.get("targetWorker"):
        lines.extend(["", "## 模型交接", ""])
        lines.append(
            f"- 原 Worker：`{json.dumps(checkpoint.get('sourceWorker'), ensure_ascii=False)}`"
        )
        lines.append(
            f"- 新 Worker：`{json.dumps(checkpoint.get('targetWorker'), ensure_ascii=False)}`"
        )
    if checkpoint.get("operations"):
        lines.extend(["", "## 外部操作", ""])
        for operation in checkpoint["operations"]:
            lines.append(f"- {json.dumps(operation, ensure_ascii=False)}")
    lines.extend(
        [
            "",
            "## 新 Worker 的第一条指令",
            "",
            (
                f"恢复 Task `{checkpoint['taskId']}`。先读取本检查点并核验文件哈希；"
                "存在未决外部操作时先查真实结果。保留已验证工作，从剩余步骤继续，"
                "完成后按原验收标准测试并更新同一检查点。"
            ),
        ]
    )
    if not verification["resumeAllowed"]:
        lines.extend(
            [
                "",
                "## 恢复前阻塞",
                "",
                (
                    f"文件漂移 {verification['driftCount']} 项。"
                    if verification["projectExists"]
                    else "项目目录不存在。"
                ),
                "先核对当前修改来源，确认是否应纳入检查点；不要覆盖未知改动。",
            ]
        )
    return "\n".join(lines).rstrip() + "\n"


def resume_checkpoint(
    checkpoint_path: Path, *, output_format: str
) -> tuple[str, int]:
    checkpoint = load_checkpoint(checkpoint_path)
    verification = verify_checkpoint(checkpoint)
    if output_format == "json":
        document = {
            "schemaVersion": SCHEMA_VERSION,
            "checkpoint": checkpoint,
            "verification": verification,
        }
        rendered = json.dumps(document, ensure_ascii=False, indent=2) + "\n"
    else:
        rendered = markdown_checkpoint(checkpoint, verification)
    return rendered, 0 if verification["resumeAllowed"] else 3


def update_operation(
    checkpoint_path: Path,
    *,
    operation_id: str,
    state: str,
    evidence: str | None,
) -> dict[str, Any]:
    checkpoint = load_checkpoint(checkpoint_path)
    normalized_state = state.strip().lower()
    if normalized_state not in OPERATION_STATES:
        raise CheckpointError(
            "operation state 必须是 " + ", ".join(sorted(OPERATION_STATES))
        )
    if normalized_state == "verified" and not (evidence or "").strip():
        raise CheckpointError("标记 operation verified 时必须提供 --evidence")
    operations = checkpoint.setdefault("operations", [])
    existing = next(
        (
            item
            for item in operations
            if isinstance(item, dict) and item.get("id") == operation_id
        ),
        None,
    )
    if existing is None:
        existing = {"id": operation_id, "createdAt": utc_now()}
        operations.append(existing)
    existing["state"] = normalized_state
    existing["updatedAt"] = utc_now()
    if evidence:
        existing["evidence"] = redact_text(evidence.strip())
    checkpoint["updatedAt"] = utc_now()
    try:
        checkpoint["checkpointVersion"] = int(
            checkpoint.get("checkpointVersion") or 0
        ) + 1
    except (TypeError, ValueError):
        checkpoint["checkpointVersion"] = 1
    checkpoint = redact_value(checkpoint)
    atomic_write_text(
        checkpoint_path.expanduser().resolve(strict=False),
        json.dumps(checkpoint, ensure_ascii=False, indent=2) + "\n",
    )
    return checkpoint


def save_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description="把任务目标、进度、文件哈希和外部操作保存为检查点"
    )
    parser.add_argument("--checkpoint", type=Path, required=True)
    parser.add_argument("--spec", type=Path, required=True)
    args = parser.parse_args(argv)
    checkpoint = save_checkpoint(
        args.checkpoint, read_json(args.spec, "检查点 spec")
    )
    print(
        json.dumps(
            {
                "ok": True,
                "taskId": checkpoint["taskId"],
                "checkpointVersion": checkpoint["checkpointVersion"],
                "fileCount": len(checkpoint["modifiedFiles"]),
                "operationCount": len(checkpoint["operations"]),
            },
            ensure_ascii=False,
        )
    )
    return 0


def resume_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description="核验检查点并生成可直接交给新模型的恢复说明"
    )
    parser.add_argument("--checkpoint", type=Path, required=True)
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    rendered, code = resume_checkpoint(
        args.checkpoint, output_format=args.format
    )
    if args.output:
        atomic_write_text(args.output, rendered)
        print(str(args.output))
    else:
        sys.stdout.write(rendered)
    return code


def operation_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description="在外部副作用前后登记 operation 状态"
    )
    parser.add_argument("--checkpoint", type=Path, required=True)
    parser.add_argument("--id", required=True)
    parser.add_argument(
        "--state", required=True, choices=sorted(OPERATION_STATES)
    )
    parser.add_argument("--evidence")
    args = parser.parse_args(argv)
    checkpoint = update_operation(
        args.checkpoint,
        operation_id=args.id,
        state=args.state,
        evidence=args.evidence,
    )
    print(
        json.dumps(
            {
                "ok": True,
                "taskId": checkpoint["taskId"],
                "operationId": args.id,
                "state": args.state,
                "checkpointVersion": checkpoint["checkpointVersion"],
            },
            ensure_ascii=False,
        )
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    actual = list(sys.argv[1:] if argv is None else argv)
    commands = {
        "save": save_main,
        "resume": resume_main,
        "operation": operation_main,
    }
    if not actual or actual[0] not in commands:
        print(
            "用法: task-checkpoint.py {save|resume|operation} ...",
            file=sys.stderr,
        )
        return 2
    try:
        return commands[actual[0]](actual[1:])
    except CheckpointError as exc:
        print(f"错误: {redact_text(str(exc))}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
