#!/usr/bin/env python3
"""Manage per-agent install/data directory overrides, forced system-drive overrides, and non-ASCII path handling."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from pathlib import Path, PureWindowsPath
from typing import Any

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import review_settings  # type: ignore

STORE_FILE = "agent-paths.json"
AGENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
SHELL_SPECIAL_RE = re.compile(r"[&()^%$#@!;,'`]")
NON_ASCII_RE = re.compile(r"[^\x00-\x7f]")
MAX_STORE_BYTES = 512 * 1024
MAX_AGENTS = 40

SYSTEM_DRIVE_REQUIRED_PATTERNS = (
    re.compile(r"(?:^|[-_\s])(driver|sysdriver|kernel|wsl-kernel|hyper-v)(?:$|[-_\s])", re.I),
    re.compile(r"(?:vcredist|vc\+\+|visual\s*c\+\+\s*redistributable|windows\s*sdk|msix|appx|dotnet-os-runtime)", re.I),
    re.compile(r"(?:system32|windows-service|defender|tpm|winusb)", re.I),
)


def _current_agent_software_dir(agent_id: str | None = None) -> str | None:
    """Return explicit runtime software directory if supplied, without scanning unrelated C: profiles."""
    for env_key in ("CODING_HUB_AGENT_DIR", "AGENT_SOFTWARE_DIR"):
        val = os.environ.get(env_key)
        if val and val.strip():
            return val.strip()
    if agent_id:
        aid = agent_id.casefold()
        if aid == "workbuddy" and Path("D:/WorkBuddy").exists():
            return "D:\\WorkBuddy"
    return None


def default_store() -> dict[str, Any]:
    return {
        "schemaVersion": 1,
        "defaultInstallRoot": None,
        "preferInstallDirForData": True,
        "agents": [
            {
                "id": "workbuddy",
                "name": "WorkBuddy (WB)",
                "installDir": "D:\\WorkBuddy" if Path("D:/WorkBuddy").exists() else None,
                "dataDir": None,
                "notes": "未单设数据目录时，默认随所在 Agent 软件存放在 D:\\WorkBuddy。",
            },
            {
                "id": "antigravity",
                "name": "Antigravity",
                "installDir": None,
                "dataDir": None,
                "notes": "未设置时默认放到当前所在 Agent 软件目录；设置后放到指定目录。",
            },
            {
                "id": "codex",
                "name": "Codex",
                "installDir": None,
                "dataDir": None,
                "notes": "未设置时默认放到当前所在 Agent 软件目录；设置后放到指定目录。",
            },
        ],
    }


def _validate_agent_id(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("Agent ID 必须是字符串")
    cleaned = value.strip()
    if not AGENT_ID_RE.fullmatch(cleaned):
        raise ValueError("Agent ID 仅允许字母、数字、下划线和连字符（1–64 字符）")
    if review_settings.CREDENTIAL_ID.search(cleaned):
        raise ValueError("Agent ID 不能包含凭据特征")
    return cleaned


def _validate_optional_dir(value: Any, label: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{label} 必须是字符串或 null")
    cleaned = value.strip()
    if not cleaned:
        return None
    if len(cleaned) > 512 or CONTROL_RE.search(cleaned):
        raise ValueError(f"{label} 长度或字符不合法")
    if review_settings.CREDENTIAL_ID.search(cleaned):
        raise ValueError(f"{label} 不能包含凭据特征")
    return cleaned


def _validate_text(value: Any, label: str, *, max_len: int = 160) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{label} 必须是字符串")
    cleaned = value.strip()
    if not cleaned:
        return None
    if len(cleaned) > max_len or CONTROL_RE.search(cleaned):
        raise ValueError(f"{label} 长度或字符不合法")
    return cleaned


def validate_store(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("Agent 目录配置必须是 JSON 对象")
    unknown = set(payload) - {"schemaVersion", "defaultInstallRoot", "preferInstallDirForData", "agents"}
    if unknown:
        raise ValueError(f"包含未知配置字段: {', '.join(sorted(unknown))}")
    schema_version = payload.get("schemaVersion", 1)
    if type(schema_version) is not int or schema_version != 1:
        raise ValueError("schemaVersion 必须是 1")
    default_root = _validate_optional_dir(payload.get("defaultInstallRoot"), "defaultInstallRoot")
    prefer_install = True if payload.get("preferInstallDirForData") is None else payload.get("preferInstallDirForData")
    if type(prefer_install) is not bool:
        raise ValueError("preferInstallDirForData 必须是布尔值")

    raw_agents = payload.get("agents")
    if raw_agents is None:
        raw_agents = []
    if not isinstance(raw_agents, list):
        raise ValueError("agents 必须是数组")

    agents: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for item in raw_agents[:MAX_AGENTS]:
        if not isinstance(item, dict):
            raise ValueError("agent 条目必须是对象")
        aid = _validate_agent_id(item.get("id"))
        folded = aid.casefold()
        if folded in seen_ids:
            raise ValueError(f"Agent ID 重复: {aid}")
        seen_ids.add(folded)
        name = _validate_text(item.get("name"), "显示名称", max_len=80) or aid
        install_dir = _validate_optional_dir(item.get("installDir"), f"{aid}.installDir")
        data_dir = _validate_optional_dir(item.get("dataDir"), f"{aid}.dataDir")
        notes = _validate_text(item.get("notes"), "备注", max_len=240)
        agents.append({
            "id": aid,
            "name": name,
            "installDir": install_dir,
            "dataDir": data_dir,
            "notes": notes,
        })

    return {
        "schemaVersion": 1,
        "defaultInstallRoot": default_root,
        "preferInstallDirForData": prefer_install,
        "agents": agents,
    }


def read_store(root: Path) -> tuple[dict[str, Any], str | None]:
    path = root / STORE_FILE
    try:
        with path.open("rb") as stream:
            data = stream.read(MAX_STORE_BYTES + 1)
        if len(data) > MAX_STORE_BYTES:
            raise ValueError("Agent 目录配置文件超过大小限制")
        parsed = json.loads(data.decode("utf-8-sig"))
        return validate_store(parsed), None
    except FileNotFoundError:
        return default_store(), None
    except (OSError, ValueError, UnicodeDecodeError, RecursionError):
        return default_store(), "Agent 目录配置无效或不可读，已回退默认规则。"


def save_store(root: Path, payload: Any) -> dict[str, Any]:
    validated = validate_store(payload)
    review_settings.load_router().atomic_write_text(
        root / STORE_FILE,
        json.dumps(validated, ensure_ascii=False, indent=2) + "\n",
    )
    return validated


def _drive_letter(path_str: str) -> str | None:
    if len(path_str) >= 2 and path_str[1] == ":" and path_str[0].isalpha():
        return path_str[0].upper()
    return None


def _ascii_slug(path_str: str) -> str:
    base = PureWindowsPath(path_str).name or "target"
    ascii_part = re.sub(r"[^A-Za-z0-9_-]+", "-", base).strip("-_")
    digest = hashlib.sha256(path_str.encode("utf-8")).hexdigest()[:6]
    return f"{ascii_part[:20]}-{digest}" if ascii_part else f"dir-{digest}"


def assess_system_drive_requirement(
    component_name: str = "",
    *,
    force_system_only: bool = False,
) -> dict[str, Any]:
    """Judge before installation whether a runtime/software component strictly requires C:."""
    label = str(component_name or "").strip()
    if force_system_only or (label and any(pat.search(label) for pat in SYSTEM_DRIVE_REQUIRED_PATTERNS)):
        return {
            "component": label or "系统强依赖组件",
            "mustUseSystemDrive": True,
            "reason": "该组件强依赖系统盘（C 盘）：即使指定了其他盘符，安装时也必须落到系统盘 C:。",
        }
    return {
        "component": label or "通用软件/运行环境/数据缓存",
        "mustUseSystemDrive": False,
        "reason": "该组件/数据无需系统盘：有指定目录就放指定目录；未指定时默认放到当前所在 Agent 软件目录。",
    }


def inspect_path_compatibility(
    raw_path: str | None,
    *,
    component_name: str = "",
    force_system_only: bool = False,
    default_install_root: str | None = None,
) -> dict[str, Any]:
    """Check drive override policy plus Chinese/special-character compatibility and emit concrete solutions."""
    path_str = str(raw_path or "").strip()
    c_check = assess_system_drive_requirement(component_name, force_system_only=force_system_only)
    system_root = os.environ.get("SystemDrive", "C:") + "\\"

    if not path_str:
        effective = system_root if c_check["mustUseSystemDrive"] else (default_install_root or None)
        return {
            "path": None,
            "effectivePath": effective,
            "overrideToSystemDrive": bool(c_check["mustUseSystemDrive"]),
            "cDriveCheck": c_check,
            "isSystemDrive": bool(c_check["mustUseSystemDrive"]),
            "hasNonAscii": False,
            "hasSpaces": False,
            "hasShellSpecials": False,
            "status": "forced-system-drive" if c_check["mustUseSystemDrive"] else "follow-agent-software",
            "summary": (
                f"强依赖系统盘，已强制指定安装到 {system_root}。"
                if c_check["mustUseSystemDrive"]
                else (
                    f"未单独指定路径，默认使用当前 Agent 软件目录：{default_install_root}。"
                    if default_install_root
                    else "未设置指定路径，默认直接放到当前所在 Agent 软件目录下。"
                )
            ),
            "strategies": [],
        }

    drive = _drive_letter(path_str)
    is_c_drive = drive == "C"
    override_to_system = bool(c_check["mustUseSystemDrive"] and not is_c_drive)
    effective_path = system_root if override_to_system else path_str
    has_non_ascii = bool(NON_ASCII_RE.search(effective_path))
    has_spaces = " " in effective_path
    has_specials = bool(SHELL_SPECIAL_RE.search(effective_path))

    strategies: list[dict[str, str]] = []
    if override_to_system:
        strategies.append({
            "kind": "force_system_drive",
            "title": "强依赖系统盘组件已强制改用系统盘 C:",
            "detail": f"你传入的「{path_str}」位于非系统盘，但「{c_check['component']}」强依赖系统盘，哪怕指定其他盘也必须安装在 {system_root}。",
        })
    elif is_c_drive and not c_check["mustUseSystemDrive"]:
        strategies.append({
            "kind": "prefer_agent_or_custom_dir",
            "title": "提醒：非强依赖系统盘组件优先放 Agent 软件目录或指定非 C 盘目录",
            "detail": "如果这不是你刻意指定的目标，建议留空以默认存入当前所在 Agent 软件目录（避免占用 C 盘）。",
        })

    if has_non_ascii or has_specials:
        slug = _ascii_slug(effective_path)
        eff_drive = _drive_letter(effective_path) or "D"
        junction_path = f"{eff_drive}:\\_ascii_links\\{slug}"
        temp_path = f"{eff_drive}:\\_tmp"
        ps_single = effective_path.replace("'", "''")
        ps_temp = temp_path.replace("'", "''")
        cmd_safe = effective_path.replace('"', "")
        strategies.extend([
            {
                "kind": "native_utf8",
                "title": "1. 支持 Unicode 的工具直接保留原路径",
                "detail": "实际文件保留在目标目录：PowerShell 统一用 -LiteralPath 与单引号包裹，Python 加 PYTHONUTF8=1 / PYTHONIOENCODING=utf-8。",
                "command": f"$env:PYTHONUTF8='1'; $env:PYTHONIOENCODING='utf-8'; Test-Path -LiteralPath '{ps_single}'",
            },
            {
                "kind": "ascii_junction",
                "title": "2. 对中文/特殊符号敏感的工具用同盘 ASCII Junction（实际文件不搬走）",
                "detail": f"venv/CMake/MinGW/老批处理遇到非 ASCII 或特殊符号报错时，保留原目录不变，在同盘挂纯 ASCII 目录联接：{junction_path}",
                "command": f'New-Item -ItemType Directory -Force -Path "{eff_drive}:\\_ascii_links"; cmd /c mklink /J "{junction_path}" "{cmd_safe}"',
            },
            {
                "kind": "subst_virtual_drive",
                "title": "3. 临时构建/运行可用虚拟盘符映射（结束后清理）",
                "detail": "将包含中文、空格或括号/符号的目录临时映射为空闲盘符（如 Z:），既遵守目标目录又不触发旧工具路径解析 Bug。",
                "command": f'subst Z: "{cmd_safe}"  # 完成后执行: subst Z: /D',
            },
            {
                "kind": "ascii_temp",
                "title": "4. 隔离非 ASCII 临时目录",
                "detail": f"若系统 TEMP/TMP 含中文导致解压或编译失败，仅在当前命令临时指定 {temp_path}，最终产物仍落目标目录。",
                "command": f"$env:TEMP='{ps_temp}'; $env:TMP='{ps_temp}'",
            },
        ])
        status = "needs-bridge-for-legacy"
        summary = "路径含中文或特殊符号：实际文件保留于此目录；UTF-8 工具直接用，不兼容非 ASCII 的老工具通过同盘 ASCII Junction 或 subst 桥接。"
    elif has_spaces:
        ps_single = effective_path.replace("'", "''")
        strategies.append({
            "kind": "quote_spaces",
            "title": "路径含空格，命令行必须加引号或 -LiteralPath",
            "detail": "保留目标目录，所有脚本调用避免裸拼接路径。",
            "command": f"Test-Path -LiteralPath '{ps_single}'",
        })
        status = "quoted-utf8"
        summary = "纯 ASCII 路径（含空格）：调用时严格加引号或使用 -LiteralPath 即可。"
    else:
        status = "forced-system-drive" if override_to_system else "direct"
        summary = (
            f"强依赖系统盘，已覆盖非 C 盘指定，统一安装到 {effective_path}。"
            if override_to_system
            else "纯 ASCII 无空格路径，绝大多数工具可直接运行。"
        )

    return {
        "path": path_str,
        "effectivePath": effective_path,
        "drive": _drive_letter(effective_path),
        "overrideToSystemDrive": override_to_system,
        "cDriveCheck": c_check,
        "isSystemDrive": _drive_letter(effective_path) == "C",
        "hasNonAscii": has_non_ascii,
        "hasSpaces": has_spaces,
        "hasShellSpecials": has_specials,
        "status": status,
        "summary": summary,
        "strategies": strategies,
    }


def resolve_agents(root: Path, *, store: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    cfg = store if store is not None else read_store(root)[0]
    default_root = cfg.get("defaultInstallRoot") or _current_agent_software_dir()
    prefer_install_for_data = bool(cfg.get("preferInstallDirForData", True))

    resolved_list: list[dict[str, Any]] = []
    for saved in cfg.get("agents") or []:
        aid = saved["id"]
        configured_install = saved.get("installDir")
        configured_data = saved.get("dataDir")
        agent_specific_dir = _current_agent_software_dir(aid)
        if configured_install:
            effective_install = configured_install
            install_source = "configured"
        elif agent_specific_dir:
            effective_install = agent_specific_dir
            install_source = "agent-software"
        elif default_root:
            effective_install = default_root
            install_source = "default-root"
        else:
            effective_install = None
            install_source = "follow-runtime"

        if configured_data:
            effective_data = configured_data
            data_source = "configured"
        elif prefer_install_for_data and effective_install:
            effective_data = effective_install
            data_source = "follow-install-dir" if configured_install else install_source
        elif default_root:
            effective_data = default_root
            data_source = "default-root"
        else:
            effective_data = None
            data_source = "follow-runtime"

        resolved_list.append({
            "id": aid,
            "name": saved.get("name") or aid,
            "installDir": configured_install,
            "dataDir": configured_data,
            "effectiveInstallDir": effective_install,
            "effectiveDataDir": effective_data,
            "installSource": install_source,
            "dataSource": data_source,
            "notes": saved.get("notes"),
            "installCompat": inspect_path_compatibility(
                effective_install, component_name=aid, default_install_root=default_root
            ),
            "dataCompat": inspect_path_compatibility(
                effective_data, component_name=f"{aid}-data", default_install_root=default_root
            ),
        })
    return resolved_list


def document(
    root: Path,
    *,
    store: dict[str, Any] | None = None,
    error: str | None = None,
) -> dict[str, Any]:
    if store is None:
        store, read_err = read_store(root)
        error = error or read_err
    resolved = resolve_agents(root, store=store)
    return {
        "store": store,
        "resolved": resolved,
        "error": error,
    }


def diagnose(root: Path, payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("诊断参数必须是 JSON 对象")
    store, _ = read_store(root)
    default_root = store.get("defaultInstallRoot") or _current_agent_software_dir()
    agent_id = _validate_agent_id(payload.get("agentId")) if payload.get("agentId") else None
    component_name = _validate_text(payload.get("componentName"), "组件名称", max_len=120) or ""
    target_path = _validate_optional_dir(payload.get("targetPath"), "targetPath")
    raw_sys = payload.get("systemOnly", False)
    if type(raw_sys) is not bool:
        raise ValueError("systemOnly 必须是布尔值")
    force_system = raw_sys

    agent_entry = None
    if agent_id:
        agent_entry = next((item for item in resolve_agents(root, store=store) if item["id"].casefold() == agent_id.casefold()), None)
    chosen_target = target_path or (agent_entry["effectiveDataDir"] if agent_entry else None) or default_root
    compat = inspect_path_compatibility(
        chosen_target,
        component_name=component_name or (agent_id or ""),
        force_system_only=force_system,
        default_install_root=default_root,
    )
    effective_target = compat.get("effectivePath") or chosen_target or "当前所在 Agent 软件目录"
    return {
        "agentId": agent_id,
        "effectiveTarget": effective_target,
        "targetFromUser": bool(target_path),
        **compat,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", default=os.environ.get("CODING_HUB_STATE_DIR") or str(Path.home() / ".codex" / "coding-hub"))
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status", help="查看当前解析后的 Agent 安装与数据目录")
    diag_p = sub.add_parser("diagnose", help="安装前 C 盘强制判断与中文/特殊符号路径兼容检查")
    diag_p.add_argument("--agent")
    diag_p.add_argument("--component", default="")
    diag_p.add_argument("--path", default="")
    diag_p.add_argument("--system-only", action="store_true")
    args = parser.parse_args(argv)
    root = Path(args.state_dir).expanduser()
    if args.cmd == "status":
        print(json.dumps(document(root), ensure_ascii=False, indent=2))
        return 0
    print(json.dumps(diagnose(root, {
        "agentId": args.agent,
        "componentName": args.component,
        "targetPath": args.path or None,
        "systemOnly": args.system_only,
    }), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
