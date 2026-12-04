#!/usr/bin/env python3
"""Read-only multi-host local model catalog discovery for Coding Hub.

Inspects strictly allowlisted, non-secret local model configuration and caches
for Antigravity, WorkBuddy (WB), Codex, Pi, and Claude Code (CC). Never reads
API keys, OAuth tokens, cookies, request headers, or chat/prompt contents.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import time
import tomllib
from pathlib import Path
from typing import Any

SAFE_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}$")
CREDENTIAL_ID_RE = re.compile(
    r"(?i)(?:(?<![a-z0-9_])(?:sk-|ghp_|xox[baprs]-|aiza)[a-z0-9_-]{8,}|://|\?)"
)

SUPPORTED_HOSTS: tuple[str, ...] = ("antigravity", "workbuddy", "codex", "pi", "claude-code")
HOST_LABELS: dict[str, str] = {
    "antigravity": "Antigravity",
    "workbuddy": "WorkBuddy (WB)",
    "codex": "Codex",
    "pi": "Pi",
    "claude-code": "Claude Code (CC)",
}
HOST_SHORT_LABELS: dict[str, str] = {
    "antigravity": "Antigravity",
    "workbuddy": "WorkBuddy 本地",
    "codex": "Codex 本地",
    "pi": "Pi 本地",
    "claude-code": "Claude Code 本地",
}
HOST_ORDER: dict[str, int] = {host: idx for idx, host in enumerate(SUPPORTED_HOSTS)}

HOST_ALIASES: dict[str, str] = {
    "antigravity": "antigravity",
    "agy": "antigravity",
    "wb": "workbuddy",
    "workbuddy": "workbuddy",
    "codex": "codex",
    "pi": "pi",
    "pi-agent": "pi",
    "pi-coding-agent": "pi",
    "cc": "claude-code",
    "claude": "claude-code",
    "claude-code": "claude-code",
}

ANTIGRAVITY_MODELS: tuple[dict[str, Any], ...] = (
    {
        "id": "host-native/gemini-4-hydrogen",
        "displayName": "Gemini 4 Hydrogen (High)",
        "clientModels": ("Gemini 4 Hydrogen (High)",),
        "contextWindow": 1000000,
        "maxContextWindow": 1000000,
        "maxOutputTokens": 65536,
        "inputModalities": ("text", "image"),
        "outputModalities": ("text",),
        "supportsTools": True,
        "reasoningLevels": ("low", "medium", "high", "xhigh"),
        "hostSubagentModel": "pro",
        "hostQuotaGroups": ("gemini",),
    },
    {
        "id": "host-native/gemini-4-neon",
        "displayName": "Gemini 4 Neon (Medium)",
        "clientModels": ("Gemini 4 Neon (Medium)",),
        "contextWindow": 1000000,
        "maxContextWindow": 1000000,
        "maxOutputTokens": 32768,
        "inputModalities": ("text", "image"),
        "outputModalities": ("text",),
        "supportsTools": True,
        "reasoningLevels": ("low", "medium", "high"),
        "hostSubagentModel": "flash",
        "hostQuotaGroups": ("gemini",),
    },
    {
        "id": "host-native/gemini-4-carbon",
        "displayName": "Gemini 4 Carbon (Medium)",
        "clientModels": ("Gemini 4 Carbon (Medium)",),
        "contextWindow": 256000,
        "maxContextWindow": 256000,
        "maxOutputTokens": 16384,
        "inputModalities": ("text",),
        "outputModalities": ("text",),
        "supportsTools": True,
        "reasoningLevels": ("low", "medium"),
        "hostSubagentModel": "flash_lite",
        "hostQuotaGroups": ("gemini",),
    },
    {
        "id": "host-native/orchestrator",
        "displayName": "Orchestrator (Gemini 4 Neon High)",
        "clientModels": ("Orchestrator (Gemini 4 Neon High)",),
        "contextWindow": 1000000,
        "maxContextWindow": 1000000,
        "maxOutputTokens": 32768,
        "inputModalities": ("text", "image"),
        "outputModalities": ("text",),
        "supportsTools": True,
        "reasoningLevels": ("high",),
        "hostSubagentModel": "flash",
        "hostQuotaGroups": ("gemini",),
    },
    {
        "id": "host-native/claude-opus-5.5",
        "displayName": "Claude Opus 5.5 (Medium)",
        "clientModels": ("Claude Opus 5.5 (Medium)",),
        "contextWindow": 1000000,
        "maxContextWindow": 1000000,
        "maxOutputTokens": 65536,
        "inputModalities": ("text", "image"),
        "outputModalities": ("text",),
        "supportsTools": True,
        "reasoningLevels": ("low", "medium", "high"),
        "hostSubagentModel": "pro",
        "hostQuotaGroups": ("3p",),
    },
    {
        "id": "host-native/claude-sonnet-5.5",
        "displayName": "Claude Sonnet 5.5 (Medium)",
        "clientModels": ("Claude Sonnet 5.5 (Medium)",),
        "contextWindow": 1000000,
        "maxContextWindow": 1000000,
        "maxOutputTokens": 65536,
        "inputModalities": ("text", "image"),
        "outputModalities": ("text",),
        "supportsTools": True,
        "reasoningLevels": ("low", "medium", "high"),
        "hostSubagentModel": "flash",
        "hostQuotaGroups": ("3p",),
    },
)

CLAUDE_BUILTIN_ALIASES: tuple[tuple[str, str, int, tuple[str, ...]], ...] = (
    ("opus", "Claude Code Opus (opus)", 200000, ("low", "medium", "high")),
    ("sonnet", "Claude Code Sonnet (sonnet)", 200000, ("low", "medium", "high")),
    ("haiku", "Claude Code Haiku (haiku)", 200000, ("low", "medium")),
    ("opusplan", "Claude Code OpusPlan (opusplan)", 200000, ("high",)),
)
CLAUDE_ALLOWED_ENV_KEYS: tuple[str, ...] = (
    "ANTHROPIC_MODEL",
    "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL",
    "CLAUDE_CODE_SUBAGENT_MODEL",
)

MAX_JSON_BYTES = 2 * 1024 * 1024
_PI_CLI_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}


def safe_model_id(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned or not SAFE_MODEL_ID_RE.fullmatch(cleaned) or CREDENTIAL_ID_RE.search(cleaned):
        return None
    return cleaned


def _safe_label(value: Any, fallback: str, *, max_len: int = 120) -> str:
    if not isinstance(value, str):
        return fallback
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", value).strip()
    if not cleaned or CREDENTIAL_ID_RE.search(cleaned):
        return fallback
    return cleaned[:max_len]


def _positive_int(value: Any, *, minimum: int = 1024, maximum: int = 10_000_000) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if minimum <= value <= maximum:
        return value
    return None


def _normalize_modalities(raw: Any, *, supports_images: bool | None = None) -> tuple[str, ...]:
    out: list[str] = []
    if isinstance(raw, (list, tuple)):
        for item in raw:
            if isinstance(item, str):
                norm = item.strip().lower()
                if norm in {"text", "image", "audio", "video"} and norm not in out:
                    out.append(norm)
    if "text" not in out:
        out.insert(0, "text")
    if supports_images is True and "image" not in out:
        out.append("image")
    return tuple(out)


def _normalize_reasoning_levels(raw: Any, *, supports_reasoning: bool | None = None) -> tuple[str, ...]:
    out: list[str] = []
    if isinstance(raw, (list, tuple)):
        for item in raw:
            val = item.get("effort") if isinstance(item, dict) else item
            if isinstance(val, str):
                norm = val.strip().lower()
                if norm and len(norm) <= 24 and norm not in out:
                    out.append(norm)
    if not out and supports_reasoning is True:
        return ("medium", "high")
    return tuple(out)


def _read_json_file(path: Path) -> Any:
    if not path.is_file():
        return None
    try:
        with path.open("rb") as fh:
            raw = fh.read(MAX_JSON_BYTES + 1)
        if len(raw) > MAX_JSON_BYTES:
            return None
        return json.loads(raw.decode("utf-8-sig"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None


def _default_state_dir() -> Path:
    return (Path.home() / ".codex" / "coding-hub").resolve()


def _allow_home_fallback(state_dir: Path | None) -> bool:
    """Avoid leaking personal ~/.* host files into isolated unit test tempdirs."""
    if state_dir is None:
        return True
    env_state = os.environ.get("CODING_HUB_STATE_DIR")
    try:
        resolved = state_dir.expanduser().resolve()
    except OSError:
        return False
    if env_state and env_state.strip():
        try:
            if Path(env_state).expanduser().resolve() != _default_state_dir():
                return False
        except OSError:
            return False
    return resolved == _default_state_dir()


def _read_agent_paths_map(state_dir: Path | None) -> dict[str, dict[str, Path | None]]:
    if state_dir is None:
        return {}
    cfg = _read_json_file(state_dir / "agent-paths.json")
    if not isinstance(cfg, dict):
        return {}
    out: dict[str, dict[str, Path | None]] = {}
    for item in cfg.get("agents") or ():
        if not isinstance(item, dict):
            continue
        raw_id = str(item.get("id") or "").strip().casefold()
        host = HOST_ALIASES.get(raw_id, raw_id)
        if not host:
            continue
        install_raw = item.get("installDir")
        data_raw = item.get("dataDir")
        out[host] = {
            "installDir": Path(install_raw).expanduser() if isinstance(install_raw, str) and install_raw.strip() else None,
            "dataDir": Path(data_raw).expanduser() if isinstance(data_raw, str) and data_raw.strip() else None,
        }
    return out


def _read_snapshot_models(state_dir: Path | None, harness: str) -> list[str]:
    if state_dir is None:
        return []
    snap = _read_json_file(state_dir / "host-snapshots" / f"{harness}.json")
    if not isinstance(snap, dict):
        return []
    seen: list[str] = []
    for thread in snap.get("threads") or ():
        if not isinstance(thread, dict):
            continue
        raw_model = thread.get("model")
        mid = safe_model_id(raw_model)
        if mid and mid not in seen:
            seen.append(mid)
    return seen


def _active_snapshot_host(state_dir: Path | None) -> str | None:
    if state_dir is None:
        return None
    for harness in ("workbuddy", "codex", "claude-code", "antigravity"):
        snap = _read_json_file(state_dir / "host-snapshots" / f"{harness}.json")
        if (
            isinstance(snap, dict)
            and snap.get("status") == "connected"
            and snap.get("availability") == "ready"
        ):
            return harness
    return None


def detect_current_host(state_dir: Path | None = None) -> str:
    explicit = os.environ.get("CODING_HUB_HOST")
    if explicit and explicit.strip():
        norm = HOST_ALIASES.get(explicit.strip().casefold())
        if norm:
            return norm
    # Active session/process markers take precedence over directory configuration overrides.
    if any(os.environ.get(k) for k in ("WORKBUDDY_IPC_SOCKET", "WORKBUDDY_SESSION_ID", "WORKBUDDY_APP_VERSION")):
        return "workbuddy"
    if any(os.environ.get(k) for k in ("PI_SESSION_ID", "PI_RUNNING")):
        return "pi"
    if any(os.environ.get(k) for k in ("CODEX_THREAD_ID", "CODEX_APP_TOOLS_PIPE_PATH", "CODEX_SESSION_ID", "CODEX_SANDBOX")):
        return "codex"
    if any(os.environ.get(k) for k in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_PROJECT_DIR")):
        return "claude-code"
    if any(os.environ.get(k) for k in ("ANTIGRAVITY_CONVERSATION_ID", "ANTIGRAVITY_LS_ADDRESS", "ANTIGRAVITY_HOME", "ANTIGRAVITY_CONFIG_DIR")):
        return "antigravity"
    for k in ("WORKBUDDY_CONFIG_DIR", "WORKBUDDY_HOME", "WORKBUDDY_DATA_DIR"):
        if (val := os.environ.get(k)) and Path(val).expanduser().is_dir():
            return "workbuddy"
    for k in ("PI_CODING_AGENT_DIR", "PI_AGENT_DIR"):
        if (val := os.environ.get(k)) and Path(val).expanduser().is_dir():
            return "pi"
    if snap_host := _active_snapshot_host(state_dir):
        return snap_host
    return "antigravity"


def _make_host_entry(
    *,
    host: str,
    model_id: str,
    upstream_model: str,
    display_name: str,
    model_source: str,
    context_window: int | None = 200000,
    max_context_window: int | None = None,
    max_output_tokens: int | None = 32768,
    input_modalities: tuple[str, ...] = ("text", "image"),
    output_modalities: tuple[str, ...] = ("text",),
    supports_tools: bool = True,
    reasoning_levels: tuple[str, ...] = (),
    host_subagent_model: str | None = None,
    host_quota_groups: tuple[str, ...] = (),
    client_models: tuple[str, ...] = (),
    provider_tag: str | None = None,
    is_default: bool = False,
) -> dict[str, Any]:
    return {
        "id": model_id,
        "upstreamModel": upstream_model,
        "displayName": display_name,
        "host": host,
        "hostName": HOST_LABELS[host],
        "hostShortLabel": HOST_SHORT_LABELS[host],
        "channel": "host-native",
        "pool": "local",
        "executionTransport": "host-subagent",
        "protocol": "host-subagent",
        "providerTag": provider_tag or HOST_LABELS[host],
        "modelSource": model_source,
        "isDefault": is_default,
        "contextWindow": context_window or 200000,
        "maxContextWindow": max_context_window or context_window or 200000,
        "maxOutputTokens": max_output_tokens or 32768,
        "inputModalities": input_modalities,
        "outputModalities": output_modalities,
        "supportsTools": supports_tools,
        "reasoningLevels": reasoning_levels,
        "hostSubagentModel": host_subagent_model,
        "hostQuotaGroups": host_quota_groups,
        "clientModels": client_models or (display_name,),
    }


def _collect_antigravity(
    *,
    config_dir: Path | None,
    allow_home: bool,
    current_host: str,
    include_fallback: bool = True,
) -> dict[str, Any]:
    home_agy = Path.home() / ".gemini" / "antigravity"
    home_cfg = Path.home() / ".gemini" / "config"
    installed = (
        bool(config_dir and config_dir.is_dir())
        or (allow_home and (home_agy.is_dir() or home_cfg.is_dir()))
        or current_host == "antigravity"
    )
    if not installed and not include_fallback:
        return {
            "host": "antigravity",
            "hostName": HOST_LABELS["antigravity"],
            "installed": False,
            "available": False,
            "isCurrent": False,
            "configDir": None,
            "defaultModel": None,
            "modelCount": 0,
            "reason": "未检测到 Antigravity 配置",
            "models": [],
        }

    models = [
        _make_host_entry(
            host="antigravity",
            model_id=item["id"],
            upstream_model=item["hostSubagentModel"],
            display_name=item["displayName"],
            model_source="antigravity:native-picker",
            context_window=item.get("contextWindow"),
            max_context_window=item.get("maxContextWindow"),
            max_output_tokens=item.get("maxOutputTokens"),
            input_modalities=tuple(item.get("inputModalities") or ("text", "image")),
            output_modalities=tuple(item.get("outputModalities") or ("text",)),
            supports_tools=bool(item.get("supportsTools", True)),
            reasoning_levels=tuple(item.get("reasoningLevels") or ()),
            host_subagent_model=item.get("hostSubagentModel"),
            host_quota_groups=tuple(item.get("hostQuotaGroups") or ()),
            client_models=tuple(item.get("clientModels") or ()),
            provider_tag="Antigravity 原生",
            is_default=(item["id"] == "host-native/gemini-4-hydrogen"),
        )
        for item in ANTIGRAVITY_MODELS
    ]
    return {
        "host": "antigravity",
        "hostName": HOST_LABELS["antigravity"],
        "installed": True,
        "available": True,
        "isCurrent": current_host == "antigravity",
        "configDir": str(config_dir) if config_dir else (str(home_cfg) if allow_home and home_cfg.is_dir() else None),
        "defaultModel": "Gemini 4 Hydrogen (High)",
        "modelCount": len(models),
        "reason": "宿主原生模型选择器（Gemini 4 / Orchestrator / Claude 5.5）",
        "models": models,
    }


def _workbuddy_db_authorizer(action, table, column, database, _source):
    allowed = {
        "sessions": frozenset({"model", "transport", "deleted_at", "visibility", "last_activity_at", "updated_at"}),
    }
    if action == sqlite3.SQLITE_SELECT:
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_READ and database == "main" and column in allowed.get(table, ()):
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def _read_workbuddy_db_models(db_path: Path) -> list[str]:
    if db_path.is_symlink() or not db_path.is_file():
        return []
    con = None
    try:
        con = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.5)
        con.execute("PRAGMA query_only = ON")
        con.set_authorizer(_workbuddy_db_authorizer)
        rows = con.execute(
            """
            SELECT DISTINCT model
            FROM sessions
            WHERE transport = 'local'
              AND (deleted_at IS NULL OR deleted_at <= 0)
              AND (visibility IS NULL OR visibility <> 'PRIVATE')
              AND model IS NOT NULL
              AND model <> ''
            LIMIT 50
            """
        ).fetchall()
    except (OSError, sqlite3.Error):
        return []
    finally:
        if con is not None:
            con.close()
    seen: list[str] = []
    for (raw,) in rows:
        mid = safe_model_id(raw)
        if mid and mid not in seen:
            seen.append(mid)
    return seen


def _collect_workbuddy(
    *,
    config_dir: Path | None,
    install_dir: Path | None,
    snapshot_models: list[str],
    current_host: str,
) -> dict[str, Any]:
    installed = bool(
        (config_dir and ((config_dir / "models.json").is_file() or (config_dir / "workbuddy.db").is_file()))
        or (install_dir and install_dir.is_dir())
        or bool(snapshot_models)
        or current_host == "workbuddy"
    )
    if not config_dir and not snapshot_models:
        return {
            "host": "workbuddy",
            "hostName": HOST_LABELS["workbuddy"],
            "installed": installed,
            "available": False,
            "isCurrent": current_host == "workbuddy",
            "configDir": None,
            "defaultModel": None,
            "modelCount": 0,
            "reason": "WorkBuddy 已安装，但未探测到当前目录的本地模型配置" if installed else "未检测到 WorkBuddy 模型目录",
            "models": [],
        }

    models: list[dict[str, Any]] = []
    seen_raw: set[str] = set()

    def add_wb_model(
        raw_id: Any,
        *,
        display_name: Any = None,
        vendor: Any = None,
        ctx: Any = None,
        max_out: Any = None,
        supports_tools: bool = True,
        supports_images: bool | None = True,
        reasoning_levels: tuple[str, ...] = (),
        model_source: str,
    ) -> None:
        mid = safe_model_id(raw_id)
        if not mid:
            return
        norm_base = mid.removeprefix("custom-local:")
        if mid.casefold() in seen_raw or norm_base.casefold() in seen_raw:
            return
        seen_raw.add(mid.casefold())
        seen_raw.add(norm_base.casefold())
        label = _safe_label(display_name, norm_base)
        vendor_txt = _safe_label(vendor, "WorkBuddy")
        models.append(
            _make_host_entry(
                host="workbuddy",
                model_id=f"host-native/workbuddy/{norm_base}",
                upstream_model=norm_base,
                display_name=f"{label} · WB ({vendor_txt})" if vendor_txt != "WorkBuddy" else f"{label} · WB",
                model_source=model_source,
                context_window=_positive_int(ctx) or 200000,
                max_output_tokens=_positive_int(max_out, minimum=64, maximum=1_000_000) or 32768,
                input_modalities=("text", "image") if supports_images is not False else ("text",),
                supports_tools=supports_tools,
                reasoning_levels=reasoning_levels,
                provider_tag=f"WorkBuddy ({vendor_txt})",
            )
        )

    if config_dir:
        models_doc = _read_json_file(config_dir / "models.json")
        if isinstance(models_doc, list):
            for item in models_doc[:100]:
                if not isinstance(item, dict):
                    continue
                r_obj = item.get("reasoning") if isinstance(item.get("reasoning"), dict) else {}
                efforts = _normalize_reasoning_levels(
                    r_obj.get("supportedEfforts"),
                    supports_reasoning=item.get("supportsReasoning") if isinstance(item.get("supportsReasoning"), bool) else None,
                )
                add_wb_model(
                    item.get("id") or item.get("name"),
                    display_name=item.get("name") or item.get("id"),
                    vendor=item.get("vendor") or "Custom",
                    ctx=item.get("contextWindow"),
                    max_out=item.get("maxTokens") or item.get("maxOutputTokens"),
                    supports_tools=item.get("supportsToolCall", True) is not False,
                    supports_images=item.get("supportsImages") if isinstance(item.get("supportsImages"), bool) else True,
                    reasoning_levels=efforts,
                    model_source="workbuddy:models.json",
                )
        elif isinstance(models_doc, dict) and isinstance(models_doc.get("providers"), dict):
            for pname, pdata in list(models_doc["providers"].items())[:40]:
                if not isinstance(pdata, dict) or not isinstance(pdata.get("models"), list):
                    continue
                for item in pdata["models"][:80]:
                    if not isinstance(item, dict):
                        continue
                    add_wb_model(
                        item.get("id") or item.get("name"),
                        display_name=item.get("name") or item.get("id"),
                        vendor=pdata.get("name") or pname,
                        ctx=item.get("contextWindow"),
                        max_out=item.get("maxTokens") or item.get("maxOutputTokens"),
                        reasoning_levels=_normalize_reasoning_levels(None, supports_reasoning=bool(item.get("reasoning"))),
                        model_source="workbuddy:models.json",
                    )

        for db_mid in _read_workbuddy_db_models(config_dir / "workbuddy.db"):
            add_wb_model(
                db_mid,
                display_name=db_mid.removeprefix("custom-local:"),
                vendor="WorkBuddy 平台" if not db_mid.startswith("custom-local:") else "Custom",
                model_source="workbuddy:db-sessions",
            )

    for snap_mid in snapshot_models:
        add_wb_model(
            snap_mid,
            display_name=snap_mid.removeprefix("custom-local:"),
            vendor="WorkBuddy 快照",
            model_source="workbuddy:host-snapshot",
        )

    reason_parts = []
    if config_dir and (config_dir / "models.json").is_file():
        reason_parts.append("models.json")
    if config_dir and (config_dir / "workbuddy.db").is_file():
        reason_parts.append("workbuddy.db 会话模型")
    if snapshot_models:
        reason_parts.append("host-snapshot")
    reason = f"已从 {', '.join(reason_parts)} 读取实时可用模型" if reason_parts and models else "未读取到 WorkBuddy 本地模型配置"
    return {
        "host": "workbuddy",
        "hostName": HOST_LABELS["workbuddy"],
        "installed": installed,
        "available": bool(models),
        "isCurrent": current_host == "workbuddy",
        "configDir": str(config_dir) if config_dir else None,
        "defaultModel": models[0]["upstreamModel"] if models else None,
        "modelCount": len(models),
        "reason": reason,
        "models": models,
    }


def _read_codex_config_model(config_toml: Path) -> tuple[str | None, str | None, str | None]:
    if not config_toml.is_file():
        return None, None, None
    try:
        with config_toml.open("rb") as fh:
            raw = fh.read(MAX_JSON_BYTES + 1)
        if len(raw) > MAX_JSON_BYTES:
            return None, None, None
        doc = tomllib.loads(raw.decode("utf-8-sig"))
    except (OSError, ValueError, tomllib.TOMLDecodeError, UnicodeDecodeError):
        return None, None, None
    if not isinstance(doc, dict):
        return None, None, None
    model = safe_model_id(doc.get("model"))
    provider = _safe_label(doc.get("model_provider"), "openai", max_len=64) if isinstance(doc.get("model_provider"), str) else None
    effort = doc.get("model_reasoning_effort") if isinstance(doc.get("model_reasoning_effort"), str) else None
    return model, provider, effort


def _collect_codex(
    *,
    config_dir: Path | None,
    snapshot_models: list[str],
    current_host: str,
) -> dict[str, Any]:
    cli_bin = shutil.which("codex")
    installed = bool(cli_bin or (config_dir and config_dir.is_dir()) or snapshot_models or current_host == "codex")
    if not config_dir and not snapshot_models:
        return {
            "host": "codex",
            "hostName": HOST_LABELS["codex"],
            "installed": installed,
            "available": False,
            "isCurrent": current_host == "codex",
            "configDir": None,
            "defaultModel": None,
            "modelCount": 0,
            "reason": "未检测到 Codex 本地模型缓存或配置",
            "models": [],
        }

    default_model: str | None = None
    default_provider: str | None = None
    default_effort: str | None = None
    cache_path: Path | None = None
    if config_dir:
        default_model, default_provider, default_effort = _read_codex_config_model(config_dir / "config.toml")
        for fname in ("models_cache.json", "models_cache.codex_work_desktop.json"):
            cand = config_dir / fname
            if cand.is_file():
                cache_path = cand
                break

    models: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add_codex_model(
        slug: Any,
        *,
        display_name: Any = None,
        ctx: Any = None,
        max_ctx: Any = None,
        modalities: Any = None,
        reasoning_levels: tuple[str, ...] = (),
        model_source: str,
    ) -> None:
        mid = safe_model_id(slug)
        if not mid or mid.casefold() in seen:
            return
        seen.add(mid.casefold())
        label = _safe_label(display_name, mid)
        is_def = bool(default_model and mid.casefold() == default_model.casefold())
        efforts = reasoning_levels or ((default_effort.strip().lower(),) if is_def and default_effort else ("medium", "high"))
        models.append(
            _make_host_entry(
                host="codex",
                model_id=f"host-native/codex/{mid}",
                upstream_model=mid,
                display_name=f"{label} · Codex",
                model_source=model_source,
                context_window=_positive_int(ctx) or 272000,
                max_context_window=_positive_int(max_ctx) or _positive_int(ctx) or 272000,
                max_output_tokens=32768,
                input_modalities=_normalize_modalities(modalities),
                supports_tools=True,
                reasoning_levels=efforts,
                provider_tag=f"Codex ({default_provider or 'openai'})",
                is_default=is_def,
            )
        )

    if cache_path:
        cache_doc = _read_json_file(cache_path)
        raw_models = cache_doc.get("models") if isinstance(cache_doc, dict) else None
        if isinstance(raw_models, list):
            for item in raw_models[:120]:
                if not isinstance(item, dict):
                    continue
                slug = safe_model_id(item.get("slug") or item.get("id"))
                if not slug:
                    continue
                vis = str(item.get("visibility") or "list").strip().lower()
                if vis == "hide" and not (default_model and slug.casefold() == default_model.casefold()):
                    continue
                efforts = _normalize_reasoning_levels(item.get("supported_reasoning_levels"))
                add_codex_model(
                    slug,
                    display_name=item.get("display_name") or slug,
                    ctx=item.get("context_window"),
                    max_ctx=item.get("max_context_window"),
                    modalities=item.get("input_modalities"),
                    reasoning_levels=efforts,
                    model_source=f"codex:{cache_path.name}",
                )

    if default_model and default_model.casefold() not in seen:
        add_codex_model(default_model, display_name=default_model, model_source="codex:config.toml")

    if not models:
        for snap_mid in snapshot_models:
            add_codex_model(snap_mid, display_name=snap_mid, model_source="codex:host-snapshot")

    source_notes = []
    if cache_path:
        source_notes.append(cache_path.name)
    if default_model:
        source_notes.append("config.toml")
    if not source_notes and snapshot_models:
        source_notes.append("host-snapshot")
    reason = f"已从 {', '.join(source_notes)} 读取可见本地模型" if models else "未读取到 Codex 模型缓存"
    return {
        "host": "codex",
        "hostName": HOST_LABELS["codex"],
        "installed": installed,
        "available": bool(models),
        "isCurrent": current_host == "codex",
        "configDir": str(config_dir) if config_dir else None,
        "defaultModel": default_model or (models[0]["upstreamModel"] if models else None),
        "modelCount": len(models),
        "reason": reason,
        "models": models,
    }


def _pi_list_models_fallback(pi_bin: str) -> list[dict[str, Any]]:
    now = time.monotonic()
    cached = _PI_CLI_CACHE.get(pi_bin)
    if cached and now - cached[0] < 60.0:
        return [dict(item) for item in cached[1]]
    if Path(pi_bin).suffix.lower() in {".cmd", ".bat"}:
        # Avoid invoking cmd.exe wrappers automatically during polling.
        return []
    try:
        res = subprocess.run(
            [pi_bin, "--list-models"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=2.0,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if res.returncode != 0 or not res.stdout:
        return []
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for line in res.stdout.decode("utf-8", errors="ignore").splitlines()[:80]:
        cleaned = line.strip()
        if not cleaned or cleaned.startswith(("#", "-", "─", "│", "Provider", "provider", "MODEL")):
            continue
        parts = [part.strip() for part in re.split(r"\s{2,}|\t+", cleaned) if part.strip()]
        if len(parts) >= 2:
            prov, raw_id = parts[0], parts[1]
        else:
            prov, raw_id = "pi", parts[0]
        mid = safe_model_id(raw_id)
        if not mid or mid.casefold() in seen:
            continue
        seen.add(mid.casefold())
        rows.append({"provider": _safe_label(prov, "pi", max_len=48), "id": mid})
    _PI_CLI_CACHE[pi_bin] = (now, rows)
    return [dict(item) for item in rows]


def _collect_pi(
    *,
    agent_dir: Path | None,
    install_dir: Path | None,
    current_host: str,
) -> dict[str, Any]:
    pi_bin = shutil.which("pi")
    has_files = bool(agent_dir and ((agent_dir / "models.json").is_file() or (agent_dir / "settings.json").is_file()))
    installed = bool(pi_bin or has_files or (install_dir and install_dir.is_dir()))
    if not installed and not agent_dir:
        return {
            "host": "pi",
            "hostName": HOST_LABELS["pi"],
            "installed": False,
            "available": False,
            "isCurrent": current_host == "pi",
            "configDir": None,
            "defaultModel": None,
            "modelCount": 0,
            "reason": "本机未检测到 Pi (~/.pi/agent 或 pi CLI)",
            "models": [],
        }

    settings_doc = _read_json_file(agent_dir / "settings.json") if agent_dir else None
    default_provider = _safe_label(settings_doc.get("defaultProvider"), "", max_len=48) if isinstance(settings_doc, dict) else ""
    default_model_raw = settings_doc.get("defaultModel") if isinstance(settings_doc, dict) else None
    default_thinking = settings_doc.get("defaultThinkingLevel") if isinstance(settings_doc, dict) and isinstance(settings_doc.get("defaultThinkingLevel"), str) else None
    enabled_models = settings_doc.get("enabledModels") if isinstance(settings_doc, dict) and isinstance(settings_doc.get("enabledModels"), list) else []

    models: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add_pi_model(
        raw_id: Any,
        *,
        provider_id: str = "custom",
        display_name: Any = None,
        ctx: Any = None,
        max_out: Any = None,
        input_mods: Any = None,
        reasoning: Any = None,
        model_source: str,
    ) -> None:
        mid = safe_model_id(raw_id)
        if not mid:
            return
        safe_prov = re.sub(r"[^A-Za-z0-9._-]+", "-", str(provider_id or "custom")).strip("-") or "custom"
        full_id = f"host-native/pi/{safe_prov}/{mid}" if "/" not in mid else f"host-native/pi/{mid}"
        if not safe_model_id(full_id) or full_id.casefold() in seen:
            return
        seen.add(full_id.casefold())
        is_def = False
        if isinstance(default_model_raw, str) and default_model_raw.strip():
            dm = default_model_raw.strip()
            is_def = dm.casefold() in {mid.casefold(), f"{safe_prov}/{mid}".casefold()}
        efforts = ("low", "medium", "high") if reasoning is True else ((default_thinking.strip().lower(),) if is_def and default_thinking else ())
        label = _safe_label(display_name, mid)
        models.append(
            _make_host_entry(
                host="pi",
                model_id=full_id,
                upstream_model=mid,
                display_name=f"{label} · Pi ({safe_prov})",
                model_source=model_source,
                context_window=_positive_int(ctx) or 128000,
                max_output_tokens=_positive_int(max_out, minimum=64, maximum=1_000_000) or 16384,
                input_modalities=_normalize_modalities(input_mods),
                supports_tools=True,
                reasoning_levels=efforts,
                provider_tag=f"Pi ({safe_prov})",
                is_default=is_def,
            )
        )

    models_doc = _read_json_file(agent_dir / "models.json") if agent_dir else None
    if isinstance(models_doc, dict) and isinstance(models_doc.get("providers"), dict):
        for pname, pdata in list(models_doc["providers"].items())[:40]:
            if not isinstance(pdata, dict) or not isinstance(pdata.get("models"), list):
                continue
            for item in pdata["models"][:80]:
                if isinstance(item, dict):
                    add_pi_model(
                        item.get("id") or item.get("name"),
                        provider_id=str(pname),
                        display_name=item.get("name") or item.get("id"),
                        ctx=item.get("contextWindow"),
                        max_out=item.get("maxTokens") or item.get("maxOutputTokens"),
                        input_mods=item.get("input"),
                        reasoning=item.get("reasoning"),
                        model_source="pi:models.json",
                    )
                elif isinstance(item, str):
                    add_pi_model(item, provider_id=str(pname), model_source="pi:models.json")

    if isinstance(default_model_raw, str):
        dm = default_model_raw.strip()
        if "/" in dm and not any(m["upstreamModel"].casefold() == dm.split("/", 1)[1].casefold() for m in models):
            dp, dm_id = dm.split("/", 1)
            add_pi_model(dm_id, provider_id=dp, model_source="pi:settings.json")
        elif dm and not any(m["upstreamModel"].casefold() == dm.casefold() for m in models):
            add_pi_model(dm, provider_id=default_provider or "default", model_source="pi:settings.json")

    for em in enabled_models[:40]:
        if isinstance(em, str) and em.strip():
            em_s = em.strip()
            if "/" in em_s:
                ep, eid = em_s.split("/", 1)
                add_pi_model(eid, provider_id=ep, model_source="pi:settings.json")
            else:
                add_pi_model(em_s, provider_id=default_provider or "enabled", model_source="pi:settings.json")

    if not models and pi_bin:
        for row in _pi_list_models_fallback(pi_bin):
            add_pi_model(row["id"], provider_id=row["provider"], model_source="pi:cli-list-models")

    reason = "已读取 Pi 本地 models.json / settings.json 模型配置" if models else (
        "已检测到 Pi，但 ~/.pi/agent/models.json 未配置本地模型" if installed else "本机未检测到 Pi (~/.pi/agent 或 pi CLI)"
    )
    return {
        "host": "pi",
        "hostName": HOST_LABELS["pi"],
        "installed": installed,
        "available": bool(models),
        "isCurrent": current_host == "pi",
        "configDir": str(agent_dir) if agent_dir and agent_dir.is_dir() else None,
        "defaultModel": safe_model_id(default_model_raw) or (models[0]["upstreamModel"] if models else None),
        "modelCount": len(models),
        "reason": reason,
        "models": models,
    }


def _find_claude_binary(install_dir: Path | None = None) -> str | None:
    on_windows = os.name == "nt"
    candidates: list[Path] = []
    if on_path := shutil.which("claude"):
        candidates.append(Path(on_path))
    if install_dir:
        candidates.append(install_dir / ("claude.exe" if on_windows else "claude"))
    candidates.append(Path.home() / ".local" / "bin" / ("claude.exe" if on_windows else "claude"))
    if on_windows and (appdata := os.environ.get("APPDATA")):
        candidates.append(Path(appdata) / "npm" / "claude.cmd")
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    return None


def _collect_claude_code(
    *,
    config_dir: Path | None,
    install_dir: Path | None,
    snapshot_models: list[str],
    current_host: str,
) -> dict[str, Any]:
    cli_bin = _find_claude_binary(install_dir)
    settings_files: list[Path] = []
    if config_dir:
        for fname in ("settings.json", "settings.local.json"):
            cand = config_dir / fname
            if cand.is_file():
                settings_files.append(cand)
    env_model = safe_model_id(os.environ.get("ANTHROPIC_MODEL"))
    installed = bool(cli_bin or settings_files or snapshot_models or env_model or current_host == "claude-code")
    if not installed:
        return {
            "host": "claude-code",
            "hostName": HOST_LABELS["claude-code"],
            "installed": False,
            "available": False,
            "isCurrent": False,
            "configDir": None,
            "defaultModel": None,
            "modelCount": 0,
            "reason": "本机未检测到 Claude Code CLI 或 settings.json 配置",
            "models": [],
        }

    configured_default: str | None = env_model
    available_restriction: list[str] = []
    picker_options: list[tuple[str, str | None]] = []
    env_overrides: list[str] = []
    for k in CLAUDE_ALLOWED_ENV_KEYS:
        val = safe_model_id(os.environ.get(k))
        if val:
            env_overrides.append(val)

    for sfile in settings_files:
        doc = _read_json_file(sfile)
        if not isinstance(doc, dict):
            continue
        if mid := safe_model_id(doc.get("model")):
            configured_default = configured_default or mid
        if isinstance(doc.get("availableModels"), list):
            for am in doc["availableModels"][:40]:
                if amid := safe_model_id(am):
                    available_restriction.append(amid)
        picker = doc.get("modelPicker")
        if isinstance(picker, dict) and isinstance(picker.get("options"), list):
            for opt in picker["options"][:40]:
                if isinstance(opt, dict) and (om := safe_model_id(opt.get("model"))):
                    picker_options.append((om, opt.get("label") if isinstance(opt.get("label"), str) else None))
        settings_env = doc.get("env")
        if isinstance(settings_env, dict):
            # Strict allowlist: never read API keys, tokens, or URLs from settings.env.
            for k in CLAUDE_ALLOWED_ENV_KEYS:
                if em := safe_model_id(settings_env.get(k)):
                    env_overrides.append(em)

    models: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add_cc_model(raw_id: Any, *, label: str | None = None, ctx: int = 200000, reasoning: tuple[str, ...] = ("low", "medium", "high"), model_source: str) -> None:
        mid = safe_model_id(raw_id)
        if not mid or mid.casefold() in seen:
            return
        seen.add(mid.casefold())
        is_def = bool(configured_default and mid.casefold() == configured_default.casefold())
        models.append(
            _make_host_entry(
                host="claude-code",
                model_id=f"host-native/claude-code/{mid}",
                upstream_model=mid,
                display_name=f"{_safe_label(label, mid)} · CC",
                model_source=model_source,
                context_window=ctx,
                max_output_tokens=65536,
                input_modalities=("text", "image"),
                supports_tools=True,
                reasoning_levels=reasoning,
                provider_tag="Claude Code",
                is_default=is_def,
            )
        )

    if configured_default:
        add_cc_model(configured_default, model_source="claude-code:settings.json")
    for om, olab in picker_options:
        add_cc_model(om, label=olab, model_source="claude-code:modelPicker")
    for am in available_restriction:
        add_cc_model(am, model_source="claude-code:availableModels")
    for em in env_overrides:
        add_cc_model(em, model_source="claude-code:env")
    for sm in snapshot_models:
        add_cc_model(sm, model_source="claude-code:host-snapshot")

    if cli_bin or current_host == "claude-code":
        allowed_set = {x.casefold() for x in available_restriction}
        for alias_id, alias_label, alias_ctx, alias_efforts in CLAUDE_BUILTIN_ALIASES:
            if allowed_set and alias_id not in allowed_set:
                continue
            add_cc_model(alias_id, label=alias_label, ctx=alias_ctx, reasoning=alias_efforts, model_source="claude-code:aliases")

    return {
        "host": "claude-code",
        "hostName": HOST_LABELS["claude-code"],
        "installed": installed,
        "available": bool(models),
        "isCurrent": current_host == "claude-code",
        "configDir": str(config_dir) if config_dir else None,
        "defaultModel": configured_default or (models[0]["upstreamModel"] if models else None),
        "modelCount": len(models),
        "reason": "已读取 Claude Code 模型配置与可用别名" if models else "已检测到 Claude Code，但未找到可用模型配置",
        "models": models,
    }


def discover_all(
    *,
    state_dir: Path | None = None,
    host_dirs: dict[str, Path | str] | None = None,
    include_antigravity_fallback: bool = True,
    active_only: bool = False,
) -> dict[str, Any]:
    """Discover real local models across supported hosts (or only the detected active host)."""
    allow_home = _allow_home_fallback(state_dir)
    current_host = detect_current_host(state_dir)
    agent_paths = _read_agent_paths_map(state_dir)
    overrides = {
        HOST_ALIASES.get(str(k).strip().casefold(), str(k).strip().casefold()): Path(v).expanduser()
        for k, v in (host_dirs or {}).items()
        if isinstance(v, (str, Path)) and str(v).strip()
    }

    def pick_config_dir(host: str, env_keys: tuple[str, ...], home_candidates: tuple[Path, ...]) -> Path | None:
        if host in overrides:
            return overrides[host]
        for key in env_keys:
            val = os.environ.get(key)
            if val and val.strip():
                return Path(val.strip()).expanduser()
        data_dir = (agent_paths.get(host) or {}).get("dataDir")
        if data_dir and data_dir.is_dir():
            return data_dir
        if allow_home:
            for cand in home_candidates:
                if cand.is_dir():
                    return cand
        return None

    home = Path.home()
    agy_dir = pick_config_dir("antigravity", ("ANTIGRAVITY_HOME", "ANTIGRAVITY_CONFIG_DIR"), (home / ".gemini" / "config", home / ".gemini" / "antigravity"))
    wb_dir = pick_config_dir("workbuddy", ("WORKBUDDY_CONFIG_DIR", "WORKBUDDY_DATA_DIR", "WORKBUDDY_HOME"), (home / ".workbuddy",))
    codex_dir = pick_config_dir("codex", ("CODEX_HOME",), (home / ".codex",))
    pi_dir = pick_config_dir("pi", ("PI_CODING_AGENT_DIR", "PI_AGENT_DIR"), (home / ".pi" / "agent", home / ".pi"))
    cc_dir = pick_config_dir("claude-code", ("CLAUDE_CONFIG_DIR",), (home / ".claude",))

    # WorkBuddy may store models.json/workbuddy.db under ~/.workbuddy even when dataDir is left unset or set to installDir.
    if wb_dir and not ((wb_dir / "models.json").is_file() or (wb_dir / "workbuddy.db").is_file()):
        if allow_home and (home / ".workbuddy" / "workbuddy.db").is_file():
            wb_dir = home / ".workbuddy"

    wb_install = (agent_paths.get("workbuddy") or {}).get("installDir") or (Path("D:/WorkBuddy") if allow_home and Path("D:/WorkBuddy").is_dir() else None)
    pi_install = (agent_paths.get("pi") or {}).get("installDir")
    cc_install = (agent_paths.get("claude-code") or {}).get("installDir")

    host_docs = [
        _collect_antigravity(
            config_dir=agy_dir,
            allow_home=allow_home,
            current_host=current_host,
            include_fallback=include_antigravity_fallback,
        ),
        _collect_workbuddy(
            config_dir=wb_dir,
            install_dir=wb_install,
            snapshot_models=_read_snapshot_models(state_dir, "workbuddy"),
            current_host=current_host,
        ),
        _collect_codex(
            config_dir=codex_dir,
            snapshot_models=_read_snapshot_models(state_dir, "codex"),
            current_host=current_host,
        ),
        _collect_pi(
            agent_dir=pi_dir,
            install_dir=pi_install,
            current_host=current_host,
        ),
        _collect_claude_code(
            config_dir=cc_dir,
            install_dir=cc_install,
            snapshot_models=_read_snapshot_models(state_dir, "claude-code"),
            current_host=current_host,
        ),
    ]

    active_doc = next((h for h in host_docs if h["host"] == current_host), host_docs[0])
    target_docs = [active_doc] if active_only else host_docs

    flat_models: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for hdoc in target_docs:
        for item in hdoc["models"]:
            mid = item["id"]
            if mid.casefold() in seen_ids:
                continue
            seen_ids.add(mid.casefold())
            flat_models.append(item)

    return {
        "currentHost": current_host,
        "activeHost": active_doc,
        "hosts": host_docs,
        "models": flat_models,
    }


def discover_active(
    *,
    state_dir: Path | None = None,
    host_dirs: dict[str, Path | str] | None = None,
    include_antigravity_fallback: bool = True,
) -> dict[str, Any]:
    """Return only the automatically detected active host and its real local models."""
    doc = discover_all(
        state_dir=state_dir,
        host_dirs=host_dirs,
        include_antigravity_fallback=include_antigravity_fallback,
        active_only=True,
    )
    return {
        "currentHost": doc["currentHost"],
        "activeHost": doc["activeHost"],
        "models": doc["models"],
    }
