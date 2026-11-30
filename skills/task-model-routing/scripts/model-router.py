#!/usr/bin/env python3
"""Route coding roles to models currently advertised by the configured API.

The router never persists credentials. It combines the live /v1/models list
with local metadata, applies health/failure state, and emits role assignments
that can be copied into a Codex or AgentTeams workflow.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import queue
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import urllib.error
import urllib.request
from collections import deque
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable


SCHEMA_VERSION = 1
AGENTTEAMS_RUNTIME_PROVIDER = "agentteams-gateway"
ROLE_REASONING = {
    "manager": "high",
    "team_leader": "high",
    "coding_implementer": "high",
    "coding_investigator": "max",
    "coding_reviewer": "high",
    "fast_worker": "low",
    "visual_planner": "high",
}
BLOCKING_HEALTH_STATES = {
    "auth_error",
    "cooldown",
    "incompatible",
    "missing",
    "rate_limited",
    "unauthorized",
    "unavailable",
}
GENERATION_ID_PATTERN = re.compile(
    r"(^|[-_.])(image|imagen)([-_.]|$)|image[-_.]?(gen|generation)|gpt-image",
    re.IGNORECASE,
)
SECRET_TEXT_PATTERN = re.compile(
    r"(?i)(authorization\s*[:=]\s*bearer\s+|"
    r"(?:api[_-]?key|access[_-]?token|bearer[_-]?token|cookie|password|secret)"
    r"\s*[:=]\s*)\S+"
)
SENSITIVE_KEY_PATTERN = re.compile(
    r"(?i)(?:^|[-_.])(?:authorization|cookie|api[_-]?key|"
    r"access[_-]?token|refresh[_-]?token|bearer[_-]?token|password|secret)"
    r"(?:$|[-_.])"
)
CONTEXT_ERROR_PATTERN = re.compile(
    r"(?i)(context_length_exceeded|model_context_window_exceeded|"
    r"maximum context length|too many tokens|context window)"
)
FALLBACK_HTTP_STATUSES = {400, 403, 404, 408, 429}
SAFE_ERROR_CODE_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9_.:/-]{0,79}$")
EXECUTION_PAYLOAD_FIELDS = {
    "model",
    "input",
    "store",
    "max_output_tokens",
    "reasoning",
}
CHECKPOINT_GENERATED_FIELDS = {
    "schemaVersion",
    "taskId",
    "project",
    "checkpointVersion",
    "createdAt",
    "updatedAt",
}


class RouterError(RuntimeError):
    """A routing setup or input error."""


class ApiRequestError(RouterError):
    """An HTTP/network error whose response body is deliberately not retained."""

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        retry_after: str | None = None,
        error_code: str | None = None,
        context_exceeded: bool = False,
        network_timeout: bool = False,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after
        self.error_code = error_code
        self.context_exceeded = context_exceeded
        self.network_timeout = network_timeout


@dataclass(frozen=True)
class ApiSettings:
    provider: str
    base_url: str
    wire_api: str
    token: str | None = field(default=None, repr=False)
    headers: dict[str, str] = field(default_factory=dict, repr=False)


@dataclass(frozen=True)
class ModelInfo:
    name: str
    context_window: int | None
    max_context_window: int | None
    auto_compact_token_limit: int | None
    max_output_tokens: int | None
    input_modalities: tuple[str, ...] | None
    output_modalities: tuple[str, ...] | None
    tool_mode: str | None
    supports_tools: bool | None
    reasoning_levels: tuple[str, ...]
    visibility: str
    specialty: str
    metadata_known: bool
    source: str
    availability: str = "unknown"

    @property
    def is_image_generation_model(self) -> bool:
        specialty = self.specialty.lower()
        if "image_generation" in specialty or specialty in {
            "image",
            "image-generation",
            "text-to-image",
        }:
            return True
        if GENERATION_ID_PATTERN.search(self.name):
            return not any(
                marker in self.name.lower()
                for marker in ("vision", "visual", "multimodal", "5v")
            )
        if self.output_modalities:
            return (
                "image" in self.output_modalities
                and "text" not in self.output_modalities
            )
        return False


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso_utc(value: datetime | None = None) -> str:
    return (value or utc_now()).isoformat().replace("+00:00", "Z")


def parse_iso_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def redact_text(value: str) -> str:
    return SECRET_TEXT_PATTERN.sub(lambda match: match.group(1) + "<redacted>", value)


def redact_value(value: Any) -> Any:
    """Recursively remove credentials before rendering a task handoff."""
    if isinstance(value, dict):
        return {
            str(key): (
                "<redacted>"
                if SENSITIVE_KEY_PATTERN.search(str(key))
                else redact_value(item)
            )
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact_value(item) for item in value]
    if isinstance(value, str):
        return redact_text(value)
    return value


def first_int(mapping: dict[str, Any], *keys: str) -> int | None:
    for key in keys:
        value = mapping.get(key)
        if isinstance(value, bool):
            continue
        if isinstance(value, int) and value > 0:
            return value
        if isinstance(value, float) and value > 0:
            return int(value)
        if isinstance(value, str) and value.strip().isdigit():
            parsed = int(value.strip())
            if parsed > 0:
                return parsed
    return None


def parse_modalities(value: Any) -> tuple[str, ...] | None:
    if value is None:
        return None
    values: Iterable[Any]
    if isinstance(value, str):
        values = re.split(r"[,+ ]+", value.strip())
    elif isinstance(value, (list, tuple, set)):
        values = value
    else:
        return None
    result: set[str] = set()
    for item in values:
        if isinstance(item, str):
            normalized = item.strip().lower()
        elif isinstance(item, dict):
            normalized = str(
                item.get("type")
                or item.get("modality")
                or item.get("name")
                or ""
            ).strip().lower()
        else:
            continue
        if normalized:
            result.add(normalized)
    return tuple(sorted(result)) if result else None


def parse_reasoning_levels(value: Any) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    levels: set[str] = set()
    for item in value:
        if isinstance(item, str):
            levels.add(item.strip())
        elif isinstance(item, dict):
            effort = item.get("effort") or item.get("id") or item.get("name")
            if isinstance(effort, str) and effort.strip():
                levels.add(effort.strip())
    return tuple(sorted(levels))


def model_id(item: Any) -> str | None:
    if isinstance(item, str):
        return item.strip() or None
    if not isinstance(item, dict):
        return None
    for key in ("id", "slug", "model", "name"):
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def extract_model_items(payload: Any) -> list[Any]:
    if isinstance(payload, list):
        return payload
    if not isinstance(payload, dict):
        raise RouterError("模型响应必须是列表或包含 data/models 的对象")
    for key in ("data", "models", "items", "results"):
        value = payload.get(key)
        if isinstance(value, list):
            return value
    if model_id(payload):
        return [payload]
    raise RouterError("模型响应中没有 data、models、items 或 results 列表")


def normalize_model(item: Any, *, source: str) -> ModelInfo | None:
    name = model_id(item)
    if not name:
        return None
    mapping = item if isinstance(item, dict) else {"id": item}
    capabilities = (
        mapping.get("capabilities")
        if isinstance(mapping.get("capabilities"), dict)
        else {}
    )
    input_modalities = parse_modalities(
        mapping.get("input_modalities")
        or mapping.get("inputModalities")
        or mapping.get("input")
        or mapping.get("modalities")
    )
    output_modalities = parse_modalities(
        mapping.get("output_modalities")
        or mapping.get("outputModalities")
        or mapping.get("output")
    )
    tool_mode_value = mapping.get("tool_mode") or mapping.get("toolMode")
    tool_mode = str(tool_mode_value).strip() if tool_mode_value is not None else None
    supports_tools = mapping.get("supports_tools")
    if isinstance(supports_tools, str):
        supports_tools = supports_tools.strip().lower() not in {"false", "no", "0"}
    if not isinstance(supports_tools, bool):
        supports_tools = capabilities.get("tools")
        if not isinstance(supports_tools, bool):
            supports_tools = None
    if tool_mode and tool_mode.lower() in {"none", "disabled", "false"}:
        supports_tools = False
    elif tool_mode and supports_tools is None:
        supports_tools = True

    context_window = first_int(
        mapping,
        "context_window",
        "contextWindow",
        "context_length",
        "contextLength",
    )
    max_context_window = first_int(
        mapping, "max_context_window", "maxContextWindow"
    )
    max_output_tokens = first_int(
        mapping,
        "max_output_tokens",
        "maxOutputTokens",
        "maxTokens",
        "max_tokens",
    )
    specialty = str(
        mapping.get("model_specialty")
        or mapping.get("specialty")
        or mapping.get("kind")
        or ""
    ).strip()
    visibility = str(mapping.get("visibility") or "list").strip().lower()
    reasoning_levels = parse_reasoning_levels(
        mapping.get("supported_reasoning_levels")
        or mapping.get("supportedReasoningLevels")
        or mapping.get("reasoning_levels")
    )

    metadata_known = bool(context_window) and (
        input_modalities is not None or ("text" in name.lower())
    )
    if source == "local":
        metadata_known = True

    return ModelInfo(
        name=name,
        context_window=context_window,
        max_context_window=max_context_window,
        auto_compact_token_limit=first_int(
            mapping, "auto_compact_token_limit", "autoCompactTokenLimit"
        ),
        max_output_tokens=max_output_tokens,
        input_modalities=input_modalities,
        output_modalities=output_modalities,
        tool_mode=tool_mode,
        supports_tools=supports_tools,
        reasoning_levels=reasoning_levels,
        visibility=visibility,
        specialty=specialty,
        metadata_known=metadata_known,
        source=source,
        availability="advertised" if source == "live" else "local-only",
    )


def normalize_model_items(items: Iterable[Any], *, source: str) -> dict[str, ModelInfo]:
    models: dict[str, ModelInfo] = {}
    for item in items:
        model = normalize_model(item, source=source)
        if model:
            models[model.name] = model
    return models


def load_json_file(path: Path, description: str) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise RouterError(f"{description}不存在: {path}") from exc
    except json.JSONDecodeError as exc:
        raise RouterError(f"{description}不是有效 JSON: {path}") from exc


def load_policy(path: Path) -> dict[str, Any]:
    policy = load_json_file(path, "路由策略")
    if not isinstance(policy, dict):
        raise RouterError("路由策略顶层必须是对象")
    roles = policy.get("roles")
    if not isinstance(roles, list) or not roles:
        raise RouterError("路由策略必须包含非空 roles")
    seen: set[str] = set()
    for role in roles:
        if not isinstance(role, dict):
            raise RouterError("roles 中的每一项必须是对象")
        role_id = role.get("id")
        if not isinstance(role_id, str) or not role_id:
            raise RouterError("每个 role 必须有字符串 id")
        if role_id in seen:
            raise RouterError(f"role id 重复: {role_id}")
        seen.add(role_id)
        preferred = role.get("preferredModels", [])
        if not isinstance(preferred, list) or not all(
            isinstance(item, str) and item for item in preferred
        ):
            raise RouterError(f"{role_id}.preferredModels 必须是非空字符串列表")
        patterns = role.get("preferencePatterns", [])
        if not isinstance(patterns, list):
            raise RouterError(f"{role_id}.preferencePatterns 必须是列表")
        for pattern in patterns:
            try:
                re.compile(str(pattern.get("pattern", "")))
            except re.error as exc:
                raise RouterError(
                    f"{role_id} 中的正则无效: {pattern.get('pattern')}"
                ) from exc
    return policy


def load_catalog(path: Path) -> dict[str, ModelInfo]:
    payload = load_json_file(path, "模型 catalog")
    return normalize_model_items(extract_model_items(payload), source="local")


def find_default_catalog() -> Path:
    repository_root = Path(__file__).resolve().parents[3]
    codex_home = Path(
        os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))
    ).expanduser()
    candidates = [
        codex_home / "cockpit-model-catalog.json",
        repository_root / "audit" / "model-catalog-snapshot.json",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise RouterError(
        "找不到模型 catalog；请用 --catalog 指定 cockpit-model-catalog.json "
        "或 model-catalog-snapshot.json"
    )


def find_default_config() -> Path:
    codex_home = Path(
        os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))
    ).expanduser()
    return codex_home / "config.toml"


def string_headers(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    return {
        str(key): str(item)
        for key, item in value.items()
        if isinstance(key, str) and isinstance(item, (str, int, float))
    }


def load_api_settings(
    config_path: Path,
    *,
    base_url_override: str | None = None,
    token_env: str | None = None,
) -> ApiSettings:
    config: dict[str, Any] = {}
    if config_path.is_file():
        try:
            config = tomllib.loads(config_path.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise RouterError(f"无法读取 Codex 配置: {config_path}") from exc
    provider_name = str(config.get("model_provider") or "")
    providers = config.get("model_providers")
    provider = {}
    if isinstance(providers, dict) and provider_name:
        candidate = providers.get(provider_name)
        if isinstance(candidate, dict):
            provider = candidate
    base_url = base_url_override or provider.get("base_url")
    if not isinstance(base_url, str) or not base_url.strip():
        raise RouterError(
            "找不到 API base_url；请用 --base-url 指定，或检查 Codex config.toml"
        )
    token = None
    if token_env:
        token = os.environ.get(token_env)
    if not token:
        token = os.environ.get("CODEX_ACCESS_TOKEN")
    if not token:
        token = provider.get("experimental_bearer_token")
    if not token:
        token = provider.get("api_key")
    if not token:
        token = os.environ.get("OPENAI_API_KEY")
    return ApiSettings(
        provider=provider_name or "configured-api",
        base_url=base_url.strip().rstrip("/"),
        wire_api=str(provider.get("wire_api") or "responses"),
        token=str(token) if token else None,
        headers=string_headers(provider.get("http_headers")),
    )


def request_json(
    settings: ApiSettings,
    relative_path: str,
    *,
    payload: dict[str, Any] | None = None,
    timeout: float = 20,
) -> Any:
    url = settings.base_url + "/" + relative_path.lstrip("/")
    headers = {
        "Accept": "application/json",
        "User-Agent": "codex-task-model-router/1",
        **settings.headers,
    }
    if settings.token:
        headers["Authorization"] = f"Bearer {settings.token}"
    body = None
    method = "GET"
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
        method = "POST"
    request = urllib.request.Request(
        url, data=body, headers=headers, method=method
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        retry_after = exc.headers.get("Retry-After") if exc.headers else None
        error_code = None
        context_exceeded = False
        try:
            error_body = exc.read(65536)
        except (OSError, ValueError):
            error_body = b""
        if error_body:
            error_text = error_body.decode("utf-8", errors="ignore")
            context_exceeded = bool(CONTEXT_ERROR_PATTERN.search(error_text))
            for match in re.finditer(
                r'"(?:code|type|error_code)"\s*:\s*"([^"]{1,80})"',
                error_text,
            ):
                candidate = match.group(1).strip()
                if SAFE_ERROR_CODE_PATTERN.fullmatch(candidate):
                    error_code = candidate
                    break
            if context_exceeded and not error_code:
                error_code = "context_window_exceeded"
        message = f"HTTP {exc.code}"
        if error_code:
            message += f" ({error_code})"
        raise ApiRequestError(
            message,
            status=exc.code,
            retry_after=retry_after,
            error_code=error_code,
            context_exceeded=context_exceeded,
        ) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        reason_value = getattr(exc, "reason", exc)
        network_timeout = isinstance(
            reason_value, (TimeoutError, socket.timeout)
        ) or "timed out" in str(reason_value).lower()
        reason = redact_text(str(reason_value))[:240]
        message = "网络超时" if network_timeout else f"网络错误: {reason}"
        raise ApiRequestError(
            message,
            network_timeout=network_timeout,
        ) from exc
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ApiRequestError("API 返回了非 JSON 响应") from exc


def fetch_live_models(
    settings: ApiSettings, timeout: float
) -> dict[str, ModelInfo]:
    payload = request_json(settings, "models", timeout=timeout)
    return normalize_model_items(extract_model_items(payload), source="live")


def merge_model_metadata(
    local: dict[str, ModelInfo], live: dict[str, ModelInfo] | None
) -> dict[str, ModelInfo]:
    if live is None:
        return {
            name: replace(model, availability="local-only")
            for name, model in local.items()
        }
    merged: dict[str, ModelInfo] = {}
    for name, live_model in live.items():
        local_model = local.get(name)
        if local_model is None:
            merged[name] = live_model
            continue
        merged[name] = ModelInfo(
            name=name,
            context_window=(
                live_model.context_window or local_model.context_window
            ),
            max_context_window=(
                live_model.max_context_window or local_model.max_context_window
            ),
            auto_compact_token_limit=(
                live_model.auto_compact_token_limit
                or local_model.auto_compact_token_limit
            ),
            max_output_tokens=(
                live_model.max_output_tokens or local_model.max_output_tokens
            ),
            input_modalities=(
                live_model.input_modalities or local_model.input_modalities
            ),
            output_modalities=(
                live_model.output_modalities or local_model.output_modalities
            ),
            tool_mode=live_model.tool_mode or local_model.tool_mode,
            supports_tools=(
                live_model.supports_tools
                if live_model.supports_tools is not None
                else local_model.supports_tools
            ),
            reasoning_levels=(
                live_model.reasoning_levels or local_model.reasoning_levels
            ),
            visibility=live_model.visibility
            if live_model.visibility != "list"
            else local_model.visibility,
            specialty=live_model.specialty or local_model.specialty,
            metadata_known=live_model.metadata_known or local_model.metadata_known,
            source="live+local",
            availability="advertised",
        )
    return merged


def empty_health_state() -> dict[str, Any]:
    return {"schemaVersion": SCHEMA_VERSION, "providers": {}}


def load_health_state(path: Path | None) -> dict[str, Any]:
    if path is None or not path.is_file():
        return empty_health_state()
    payload = load_json_file(path, "健康状态")
    if not isinstance(payload, dict):
        raise RouterError("健康状态顶层必须是对象")
    payload.setdefault("schemaVersion", SCHEMA_VERSION)
    payload.setdefault("providers", {})
    return payload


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


def save_health_state(path: Path, state: dict[str, Any]) -> None:
    atomic_write_text(
        path,
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
    )


def get_model_health(
    state: dict[str, Any],
    provider: str,
    model: str,
    *,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    current = now or utc_now()
    providers = state.get("providers")
    if not isinstance(providers, dict):
        return None
    provider_state = providers.get(provider)
    if not isinstance(provider_state, dict):
        return None
    models = provider_state.get("models", provider_state)
    if not isinstance(models, dict):
        return None
    entry = models.get(model)
    if not isinstance(entry, dict):
        return None
    expires_at = parse_iso_datetime(entry.get("expiresAt"))
    if expires_at and expires_at <= current:
        return None
    return entry


def get_provider_health(
    state: dict[str, Any],
    provider: str,
    *,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    current = now or utc_now()
    providers = state.get("providers")
    if not isinstance(providers, dict):
        return None
    provider_state = providers.get(provider)
    if not isinstance(provider_state, dict):
        return None
    entry = provider_state.get("providerStatus")
    if not isinstance(entry, dict):
        return None
    expires_at = parse_iso_datetime(entry.get("expiresAt"))
    if expires_at and expires_at <= current:
        return None
    return entry


def retry_after_seconds(value: str | None, default: int) -> int:
    if not value:
        return default
    value = value.strip()
    if value.isdigit():
        return max(1, min(int(value), 86400))
    try:
        parsed = datetime.strptime(value, "%a, %d %b %Y %H:%M:%S GMT")
        parsed = parsed.replace(tzinfo=timezone.utc)
        return max(1, min(int((parsed - utc_now()).total_seconds()), 86400))
    except ValueError:
        return default


def health_record_for_http(
    status: int | None,
    *,
    retry_after: str | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    if status == 400:
        state, ttl = "incompatible", 900
    elif status == 401:
        state, ttl = "auth_error", 120
    elif status == 403:
        state, ttl = "unauthorized", 900
    elif status == 404:
        state, ttl = "missing", 900
    elif status == 408:
        state, ttl = "unavailable", 120
    elif status == 429:
        state, ttl = "rate_limited", retry_after_seconds(retry_after, 120)
    elif status is not None and 500 <= status <= 599:
        state, ttl = "unavailable", 120
    else:
        state, ttl = "unavailable", 120
    recorded = utc_now()
    return {
        "state": state,
        "httpStatus": status,
        "recordedAt": iso_utc(recorded),
        "expiresAt": iso_utc(recorded + timedelta(seconds=ttl)),
        "reason": redact_text(reason or f"HTTP {status if status else 'network'}"),
    }


def set_model_health(
    state: dict[str, Any],
    provider: str,
    model: str,
    entry: dict[str, Any],
) -> None:
    providers = state.setdefault("providers", {})
    provider_state = providers.setdefault(provider, {})
    models = provider_state.setdefault("models", {})
    models[model] = entry


def set_provider_health(
    state: dict[str, Any], provider: str, entry: dict[str, Any]
) -> None:
    providers = state.setdefault("providers", {})
    provider_state = providers.setdefault(provider, {})
    provider_state["providerStatus"] = entry


def choose_reasoning(role_id: str, model: ModelInfo) -> str | None:
    desired = ROLE_REASONING.get(role_id, "high")
    if not model.reasoning_levels:
        return desired
    if desired in model.reasoning_levels:
        return desired
    order = ["low", "medium", "high", "xhigh", "max"]
    desired_index = order.index(desired) if desired in order else 2
    for candidate in reversed(order[: desired_index + 1]):
        if candidate in model.reasoning_levels:
            return candidate
    for candidate in order[desired_index + 1 :]:
        if candidate in model.reasoning_levels:
            return candidate
    return None


def role_acceptance(
    role: dict[str, Any],
    model: ModelInfo,
    health: dict[str, Any] | None,
) -> tuple[bool, str, list[str], list[str]]:
    role_id = str(role.get("id"))
    reasons: list[str] = []
    warnings: list[str] = []
    minimum_context = int(role.get("minimumContext") or 1)
    if model.visibility in {"hide", "hidden", "private"}:
        reasons.append("模型在本地 catalog 中被隐藏")
    if model.is_image_generation_model:
        reasons.append("图像生成模型不能承担普通文本/编码角色")
    if model.context_window is None:
        reasons.append("缺少可信的当前 context_window，不能用 max_context_window 代替")
    elif model.context_window < minimum_context:
        reasons.append(
            f"当前上下文 {model.context_window} 小于角色下限 {minimum_context}"
        )
    if model.input_modalities is not None and "text" not in model.input_modalities:
        reasons.append("不支持文本输入")
    if model.output_modalities is not None and "text" not in model.output_modalities:
        reasons.append("不支持文本输出")
    if role.get("requireImageInput") and (
        model.input_modalities is None or "image" not in model.input_modalities
    ):
        reasons.append("目录没有确认图片输入能力")
    if role.get("requireTools"):
        if model.supports_tools is False:
            reasons.append("模型明确不支持工具调用")
        elif model.supports_tools is None:
            if model.source == "live":
                reasons.append(
                    "实时新模型未声明工具调用能力；需先补充 metadata 或通过评测"
                )
            else:
                warnings.append(
                    "既有模型未标注工具调用能力，分配后需以小任务实测"
                )
    if not model.metadata_known:
        reasons.append("新模型缺少可用上下文或模态元数据")
    if model.availability == "local-only":
        warnings.append("未通过本次 /v1/models 实时确认，仅能作为离线候选")
    if health:
        health_state = str(health.get("state") or "")
        if health_state in BLOCKING_HEALTH_STATES:
            reasons.append(
                f"健康状态为 {health_state}"
                + (
                    f"（HTTP {health.get('httpStatus')}）"
                    if health.get("httpStatus")
                    else ""
                )
            )
        elif health_state not in {"healthy", "unknown", ""}:
            warnings.append(f"当前健康状态为 {health_state}")
    return not reasons, "; ".join(reasons) or "符合角色硬条件", reasons, warnings


def preference_score(
    role: dict[str, Any],
    model: ModelInfo,
    health: dict[str, Any] | None,
) -> int:
    score = 0
    for pattern in role.get("preferencePatterns", []):
        if re.search(str(pattern.get("pattern", "")), model.name, re.IGNORECASE):
            score += int(pattern.get("bonus") or 0)
    minimum = max(1, int(role.get("minimumContext") or 1))
    if model.context_window:
        score += min(35, int(20 * (model.context_window / minimum - 1)))
    if model.metadata_known:
        score += 10
    if health and health.get("state") == "healthy":
        score += 8
    if model.availability == "local-only":
        score -= 5
    if model.supports_tools is None:
        score -= 5
    return score


def apply_negative_patterns(
    score: int, model: ModelInfo, policy: dict[str, Any]
) -> int:
    for pattern in policy.get("negativePatterns", []):
        if re.search(str(pattern.get("pattern", "")), model.name, re.IGNORECASE):
            score -= int(pattern.get("penalty") or 0)
    return score


def preferred_failure_reason(
    name: str,
    role: dict[str, Any],
    models: dict[str, ModelInfo],
    health: dict[str, Any] | None,
    avoid_models: set[str],
) -> str:
    model = models.get(name)
    if model is None:
        return "当前候选集合中不存在；本次 /v1/models 未公布或本地未登记"
    accepted, reason, _, _ = role_acceptance(role, model, health)
    if not accepted:
        return reason
    if name in avoid_models:
        return "为使独立审查避开负责实现的模型"
    return "可用但排序低于当前候选"


def select_role(
    role: dict[str, Any],
    policy: dict[str, Any],
    models: dict[str, ModelInfo],
    *,
    provider: str,
    health_state: dict[str, Any],
    avoid_models: set[str],
    max_candidates: int,
) -> dict[str, Any]:
    preferred = [str(item) for item in role.get("preferredModels", [])]
    scored: list[
        tuple[
            int,
            int,
            int,
            ModelInfo,
            dict[str, Any] | None,
            list[str],
        ]
    ] = []
    rejected: list[dict[str, Any]] = []
    for model in models.values():
        model_health = get_model_health(health_state, provider, model.name)
        accepted, reason, _, warnings = role_acceptance(
            role, model, model_health
        )
        if not accepted:
            rejected.append({"model": model.name, "reason": reason})
            continue
        score = apply_negative_patterns(
            preference_score(role, model, model_health),
            model,
            policy,
        )
        preferred_rank = (
            preferred.index(model.name)
            if model.name in preferred
            else len(preferred)
        )
        is_preferred = preferred_rank < len(preferred)
        is_avoided = model.name in avoid_models
        if is_preferred and not is_avoided:
            priority = 3
        elif not is_avoided:
            priority = 2
        elif is_preferred:
            priority = 1
        else:
            priority = 0
        scored.append(
            (
                priority,
                preferred_rank,
                score,
                model,
                model_health,
                warnings,
            )
        )
    scored.sort(
        key=lambda item: (
            -item[0],
            item[1],
            -item[2],
            item[3].name,
        )
    )

    degradation: list[dict[str, Any]] = []
    if not scored:
        for name in preferred:
            degradation.append(
                {
                    "model": name,
                    "status": preferred_failure_reason(
                        name,
                        role,
                        models,
                        get_model_health(health_state, provider, name),
                        avoid_models,
                    ),
                }
            )
        return {
            "role": role["id"],
            "label": role.get("label", role["id"]),
            "responsibility": role.get("responsibility", ""),
            "selected": None,
            "preferredModel": preferred[0] if preferred else None,
            "fallbackUsed": bool(preferred),
            "degradation": degradation,
            "candidates": [],
            "warnings": ["没有通过当前硬条件与健康检查的候选模型"],
            "rejectedCandidateCount": len(rejected),
        }

    (
        _selected_priority,
        _selected_rank,
        selected_score,
        selected,
        selected_health,
        selected_warnings,
    ) = scored[0]
    for name in preferred:
        if name == selected.name:
            break
        degradation.append(
            {
                "model": name,
                "status": preferred_failure_reason(
                    name,
                    role,
                    models,
                    get_model_health(health_state, provider, name),
                    avoid_models,
                ),
            }
        )
    if len(degradation) > max_candidates:
        degradation = degradation[:max_candidates]

    candidates = []
    for (
        _priority,
        _rank,
        score,
        model,
        model_health,
        warnings,
    ) in scored[:max_candidates]:
        candidates.append(
            {
                "model": model.name,
                "score": score,
                "contextWindow": model.context_window,
                "inputModalities": list(model.input_modalities or ()),
                "toolCapability": (
                    "supported"
                    if model.supports_tools is True
                    else "unsupported"
                    if model.supports_tools is False
                    else "unknown"
                ),
                "health": (
                    model_health.get("state") if model_health else "unverified"
                ),
                "warnings": sorted(set(warnings)),
            }
        )

    selected_pair = {
        "model": selected.name,
        "reasoningEffort": choose_reasoning(str(role["id"]), selected),
        "contextWindow": selected.context_window,
        "maxContextWindow": selected.max_context_window,
        "autoCompactTokenLimit": selected.auto_compact_token_limit,
        "maxOutputTokens": selected.max_output_tokens,
        "inputModalities": list(selected.input_modalities or ()),
        "toolMode": selected.tool_mode,
        "toolCapability": (
            "supported"
            if selected.supports_tools is True
            else "unsupported"
            if selected.supports_tools is False
            else "unknown"
        ),
        "availability": selected.availability,
        "health": selected_health.get("state") if selected_health else "unverified",
        "score": selected_score,
    }
    fallback_used = bool(preferred) and selected.name != preferred[0]
    reason_parts = ["通过文本/工具/上下文硬条件"]
    if preferred and selected.name in preferred:
        reason_parts.append(f"角色偏好第 {preferred.index(selected.name) + 1} 位")
    elif selected.name in avoid_models:
        reason_parts.append("所有未避让候选均不满足硬条件")
    if fallback_used:
        reason_parts.append("首选或更高排序候选不可用、未公布或已明确避让")
    if selected.context_window:
        reason_parts.append(f"当前窗口 {selected.context_window}")
    return {
        "role": role["id"],
        "label": role.get("label", role["id"]),
        "responsibility": role.get("responsibility", ""),
        "selected": selected_pair,
        "preferredModel": preferred[0] if preferred else None,
        "fallbackUsed": fallback_used,
        "selectionReason": "；".join(reason_parts),
        "degradation": degradation,
        "candidates": candidates,
        "warnings": sorted(set(selected_warnings)),
        "rejectedCandidateCount": len(rejected),
    }


def route_roles(
    policy: dict[str, Any],
    models: dict[str, ModelInfo],
    *,
    provider: str,
    health_state: dict[str, Any],
    requested_roles: list[str] | None = None,
    avoid_models: set[str] | None = None,
    max_candidates: int = 4,
) -> dict[str, dict[str, Any]]:
    role_map = {str(role["id"]): role for role in policy["roles"]}
    if requested_roles:
        unknown = [role for role in requested_roles if role not in role_map]
        if unknown:
            raise RouterError(f"未知角色: {', '.join(unknown)}")
        selected_roles = requested_roles
    else:
        selected_roles = [str(role["id"]) for role in policy["roles"]]

    result: dict[str, dict[str, Any]] = {}
    shared_avoid = set(avoid_models or ())
    for role_id in selected_roles:
        avoid = set(shared_avoid)
        if role_id == "coding_reviewer":
            implementer = result.get("coding_implementer")
            if implementer and implementer.get("selected"):
                avoid.add(str(implementer["selected"]["model"]))
        result[role_id] = select_role(
            role_map[role_id],
            policy,
            models,
            provider=provider,
            health_state=health_state,
            avoid_models=avoid,
            max_candidates=max_candidates,
        )
    return result


def unique_probe_candidates(
    roles: dict[str, dict[str, Any]], limit: int
) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for role in roles.values():
        selected = role.get("selected")
        names = []
        if selected:
            names.append(str(selected["model"]))
        names.extend(str(item["model"]) for item in role.get("candidates", []))
        for name in names:
            if name not in seen:
                seen.add(name)
                result.append(name)
                if len(result) >= limit:
                    return result
    return result


def probe_model(
    settings: ApiSettings, model: str, timeout: float, max_output_tokens: int
) -> None:
    payload = {
        "model": model,
        "input": "Reply with OK.",
        "max_output_tokens": max_output_tokens,
        "store": False,
    }
    request_json(settings, "responses", payload=payload, timeout=timeout)


def probe_candidates(
    settings: ApiSettings,
    policy: dict[str, Any],
    models: dict[str, ModelInfo],
    health_state: dict[str, Any],
    *,
    requested_roles: list[str] | None,
    max_candidates: int,
    probe_limit: int,
    probe_timeout: float,
    probe_max_output_tokens: int,
) -> tuple[list[dict[str, Any]], bool]:
    preliminary = route_roles(
        policy,
        models,
        provider=settings.provider,
        health_state=health_state,
        requested_roles=requested_roles,
        max_candidates=max_candidates,
    )
    records: list[dict[str, Any]] = []
    provider_auth_failed = False
    for name in unique_probe_candidates(preliminary, probe_limit):
        existing = get_model_health(health_state, settings.provider, name)
        if existing and existing.get("state") in BLOCKING_HEALTH_STATES:
            continue
        try:
            probe_model(
                settings,
                name,
                probe_timeout,
                probe_max_output_tokens,
            )
        except ApiRequestError as exc:
            entry = health_record_for_http(
                exc.status,
                retry_after=exc.retry_after,
                reason=f"health probe: {exc}",
            )
            set_model_health(health_state, settings.provider, name, entry)
            records.append({"model": name, **entry})
            if exc.status == 401:
                provider_entry = health_record_for_http(
                    exc.status,
                    reason="API provider authentication failed",
                )
                set_provider_health(
                    health_state, settings.provider, provider_entry
                )
                provider_auth_failed = True
                break
        else:
            recorded = utc_now()
            ttl = int(policy.get("defaults", {}).get("cacheTtlSeconds") or 900)
            healthy = {
                "state": "healthy",
                "httpStatus": 200,
                "recordedAt": iso_utc(recorded),
                "expiresAt": iso_utc(recorded + timedelta(seconds=ttl)),
                "reason": "minimal text probe succeeded",
            }
            set_model_health(health_state, settings.provider, name, healthy)
            records.append({"model": name, **healthy})
    return records, provider_auth_failed


def load_checkpoint_support() -> Any:
    checkpoint_path = Path(__file__).with_name("task-checkpoint.py")
    module_name = "task_model_router_checkpoint"
    existing = sys.modules.get(module_name)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(module_name, checkpoint_path)
    if spec is None or spec.loader is None:
        raise RouterError(f"无法加载检查点脚本: {checkpoint_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def checkpoint_preflight(
    checkpoint_path: Path,
    *,
    project: Path,
    task_id: str,
) -> dict[str, Any] | None:
    """Fail closed when a saved task cannot be safely continued."""
    checkpoint_path = checkpoint_path.expanduser().resolve(strict=False)
    if not checkpoint_path.exists():
        return None

    checkpoint_module = load_checkpoint_support()
    try:
        checkpoint = checkpoint_module.load_checkpoint(checkpoint_path)
    except checkpoint_module.CheckpointError as exc:
        return {
            "allowed": False,
            "reason": f"检查点无法读取或已损坏：{redact_text(str(exc))}",
            "verification": None,
            "checkpoint": None,
        }

    saved_task_id = str(checkpoint.get("taskId") or "")
    if saved_task_id != task_id:
        return {
            "allowed": False,
            "reason": (
                f"检查点属于任务 {saved_task_id or '<unknown>'}，"
                f"但本次 Task ID 是 {task_id}"
            ),
            "verification": None,
            "checkpoint": checkpoint,
        }

    saved_project = Path(str(checkpoint.get("project") or "")).resolve(
        strict=False
    )
    if saved_project != project.expanduser().resolve(strict=False):
        return {
            "allowed": False,
            "reason": "检查点记录的项目路径与本次 --project 不一致",
            "verification": None,
            "checkpoint": checkpoint,
        }

    try:
        verification = checkpoint_module.verify_checkpoint(checkpoint)
    except (checkpoint_module.CheckpointError, OSError, ValueError) as exc:
        return {
            "allowed": False,
            "reason": f"检查点核验失败：{redact_text(str(exc))}",
            "verification": None,
            "checkpoint": checkpoint,
        }

    pending = verification.get("pendingOperations") or []
    if not verification.get("projectExists"):
        reason = "检查点记录的项目目录不存在"
    elif verification.get("driftCount"):
        reason = (
            f"检查点跟踪的文件中有 {verification['driftCount']} 个已漂移；"
            "必须先核对实际改动并更新检查点"
        )
    elif pending:
        reason = (
            f"检查点记录了 {len(pending)} 个 started/pending/unknown "
            "外部操作；必须先核实真实结果"
        )
    else:
        reason = None

    return {
        "allowed": reason is None,
        "reason": reason,
        "verification": verification,
        "checkpoint": checkpoint,
    }


def checkpoint_recovery_context(
    checkpoint: dict[str, Any],
    *,
    max_chars: int = 12000,
) -> str:
    """Render a bounded, redacted task handoff without prior chat history."""
    fields = (
        "goal",
        "scope",
        "handoffSummary",
        "constraints",
        "completedSteps",
        "remainingSteps",
        "tests",
        "unresolved",
        "rejectedApproaches",
        "sourceWorker",
        "targetWorker",
    )
    selected = {
        key: checkpoint[key]
        for key in fields
        if key in checkpoint and checkpoint[key] not in (None, "", [], {})
    }
    if not selected:
        return ""
    rendered = json.dumps(
        redact_value(selected),
        ensure_ascii=False,
        indent=2,
    )
    if len(rendered) > max_chars:
        rendered = rendered[:max_chars] + "\n...[检查点恢复上下文已截断]"
    return (
        "[本地检查点恢复上下文]\n"
        "沿用同一 Task ID；不要重做已完成步骤，也不要重复未核实的外部操作。\n"
        f"{rendered}"
    )


def save_failover_checkpoint(
    checkpoint_path: Path,
    *,
    project: Path,
    task_id: str,
    role_id: str,
    prompt: str,
    source_model: ModelInfo | None,
    target_model: ModelInfo | None,
    provider: str,
    reason: str,
    modified_files: list[str] | None = None,
) -> dict[str, Any]:
    checkpoint_module = load_checkpoint_support()
    checkpoint_path = checkpoint_path.expanduser().resolve(strict=False)
    previous: dict[str, Any] = {}
    if checkpoint_path.is_file():
        previous = checkpoint_module.load_checkpoint(checkpoint_path)
        if str(previous.get("taskId") or "") != task_id:
            raise RouterError(
                "不能在切换时改写属于另一个 Task ID 的检查点"
            )
        if Path(str(previous.get("project") or "")).resolve(
            strict=False
        ) != project.expanduser().resolve(strict=False):
            raise RouterError(
                "不能在切换时改写属于另一个项目的检查点"
            )

    preserved = {
        key: value
        for key, value in previous.items()
        if key not in CHECKPOINT_GENERATED_FIELDS
    }
    source_worker = (
        {"provider": provider, "model": source_model.name}
        if source_model
        else None
    )
    target_worker = None
    if target_model:
        target_worker = {
            "provider": provider,
            "model": target_model.name,
            "contextWindow": target_model.context_window,
            "maxOutputTokens": target_model.max_output_tokens,
        }
    goal = str(previous.get("goal") or "").strip() or prompt.strip()
    if len(goal) > 20000:
        goal = goal[:20000] + "\n...[检查点目标已截断]"
    previous_files = [
        str(record.get("path"))
        for record in previous.get("modifiedFiles", [])
        if isinstance(record, dict) and record.get("path")
    ]
    merged_files: list[str] = []
    for value in [*previous_files, *(modified_files or [])]:
        if value not in merged_files:
            merged_files.append(value)
    constraints = list(preserved.get("constraints") or [])
    for value in (
        "保持同一 Task ID",
        "不得重复未核实的外部操作",
        "新模型必须使用自身上下文和输出上限",
    ):
        if value not in constraints:
            constraints.append(value)
    remaining_steps = list(preserved.get("remainingSteps") or [])
    next_step = (
        f"由 {target_model.name} 继续原任务"
        if target_model
        else "由人工选择的新执行者继续原任务"
    )
    if next_step not in remaining_steps:
        remaining_steps.append(next_step)
    unresolved = list(preserved.get("unresolved") or [])
    redacted_reason = redact_text(reason)[:500]
    if redacted_reason not in unresolved:
        unresolved.append(redacted_reason)
    handoff = str(preserved.get("handoffSummary") or "").strip()
    latest_handoff = (
        f"角色 {role_id} 在模型切换或上下文重建时保存检查点。"
        "新模型必须沿用同一 Task ID，先核对文件与未决外部操作，"
        "再从剩余步骤继续；不得假定旧原生会话可跨模型继承。"
    )
    if latest_handoff not in handoff:
        handoff = "\n".join(item for item in (handoff, latest_handoff) if item)

    spec = {
        **preserved,
        "taskId": task_id,
        "project": str(project),
        "goal": goal,
        "handoffSummary": handoff,
        "constraints": constraints,
        "modifiedFiles": merged_files,
        "operations": list(previous.get("operations") or []),
        "remainingSteps": remaining_steps,
        "unresolved": unresolved,
        "sourceWorker": source_worker,
        "targetWorker": target_worker,
    }
    saved = checkpoint_module.save_checkpoint(checkpoint_path, spec)
    return {
        "path": str(checkpoint_path.expanduser().resolve(strict=False)),
        "taskId": str(saved["taskId"]),
        "checkpointVersion": saved.get("checkpointVersion"),
    }


def validate_execution_payload(payload: dict[str, Any]) -> None:
    """Reject fields that could turn a text retry into side effects."""
    if not isinstance(payload, dict):
        raise RouterError("执行请求必须是 JSON 对象")
    unknown = sorted(set(payload) - EXECUTION_PAYLOAD_FIELDS)
    if unknown:
        raise RouterError(
            "执行请求包含不允许的字段: " + ", ".join(unknown)
        )
    if payload.get("store") is not False:
        raise RouterError("执行请求必须显式设置 store=False")
    if not isinstance(payload.get("model"), str) or not payload["model"]:
        raise RouterError("执行请求缺少有效 model")
    if not isinstance(payload.get("input"), str) or not payload["input"]:
        raise RouterError("执行请求缺少有效 input")
    reasoning = payload.get("reasoning")
    if reasoning is not None and (
        not isinstance(reasoning, dict)
        or set(reasoning) != {"effort"}
        or not isinstance(reasoning.get("effort"), str)
    ):
        raise RouterError("执行请求的 reasoning 结构无效")


def build_execution_request(
    model: ModelInfo,
    prompt: str,
    *,
    role_id: str,
    max_output_tokens_cap: int | None = None,
) -> tuple[dict[str, Any], str | None, dict[str, Any]]:
    warnings: list[str] = []
    max_output_tokens = model.max_output_tokens
    if max_output_tokens_cap is not None:
        if max_output_tokens_cap < 1:
            raise RouterError("max_output_tokens_cap 必须大于 0")
        max_output_tokens = (
            min(max_output_tokens, max_output_tokens_cap)
            if max_output_tokens
            else max_output_tokens_cap
        )
        if not model.max_output_tokens:
            warnings.append(
                f"{model.name} 未声明 maxOutputTokens；本次采用调用方显式设置的"
                f"输出上限 {max_output_tokens_cap}，供应商仍可拒绝不支持的限制"
            )
    elif not max_output_tokens:
        warnings.append(
            f"{model.name} 未声明 maxOutputTokens；本次请求省略该字段，"
            "不会沿用其他模型的值"
        )

    reasoning_effort = choose_reasoning(role_id, model)
    payload: dict[str, Any] = {
        "model": model.name,
        "input": prompt,
        "store": False,
    }
    if max_output_tokens:
        payload["max_output_tokens"] = max_output_tokens
    if reasoning_effort:
        payload["reasoning"] = {"effort": reasoning_effort}
    details = {
        "provider": None,
        "model": model.name,
        "contextWindow": model.context_window,
        "maxOutputTokens": max_output_tokens,
        "reasoningEffort": reasoning_effort,
    }
    return payload, "\n".join(warnings) if warnings else None, details


def extract_response_usage(payload: Any) -> dict[str, Any]:
    """Retain provider counters only; unknown usage is never recorded as zero."""
    usage = payload.get("usage") if isinstance(payload, dict) else None
    usage = usage if isinstance(usage, dict) else {}

    def counter(*names: str) -> int | None:
        for name in names:
            value = usage.get(name)
            if type(value) is int and value >= 0:
                return value
        return None

    input_tokens = counter("input_tokens", "prompt_tokens")
    output_tokens = counter("output_tokens", "completion_tokens")
    total = counter("total_tokens")
    total_source = "provider" if total is not None else "missing"
    normalized = {
        "inputTokens": input_tokens,
        "outputTokens": output_tokens,
        "totalTokens": total,
        "totalSource": total_source,
        "source": "provider" if usage else "unavailable",
    }
    if total is None and input_tokens is not None and output_tokens is not None:
        normalized["derivedTotalTokens"] = input_tokens + output_tokens
    for names, field, key in (
        (("input_tokens_details", "prompt_tokens_details"), "cached_tokens", "cachedInputTokens"),
        (("output_tokens_details", "completion_tokens_details"), "reasoning_tokens", "reasoningTokens"),
    ):
        for name in names:
            details = usage.get(name)
            value = details.get(field) if isinstance(details, dict) else None
            if type(value) is int and value >= 0:
                normalized[key] = value
                break
    return normalized


def extract_response_text(payload: Any) -> str | None:
    if not isinstance(payload, dict):
        return None
    direct = payload.get("output_text")
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    output = payload.get("output")
    if not isinstance(output, list):
        return None
    chunks: list[str] = []
    for item in output:
        if not isinstance(item, dict):
            continue
        content = item.get("content")
        if not isinstance(content, list):
            continue
        for part in content:
            if not isinstance(part, dict):
                continue
            text = part.get("text")
            if isinstance(text, str) and text.strip():
                chunks.append(text.strip())
    return "\n\n".join(chunks) if chunks else None


def select_execution_role(
    policy: dict[str, Any],
    models: dict[str, ModelInfo],
    *,
    provider: str,
    health_state: dict[str, Any],
    role_id: str,
    max_candidates: int,
) -> dict[str, Any]:
    if not models:
        return {
            "role": role_id,
            "selected": None,
            "candidates": [],
            "warnings": ["没有满足当前硬条件的实时候选模型"],
        }
    roles = route_roles(
        policy,
        models,
        provider=provider,
        health_state=health_state,
        requested_roles=[role_id],
        max_candidates=max_candidates,
    )
    return roles[role_id]


def execution_failure_document(
    *,
    task_id: str,
    role_id: str,
    status: str,
    attempts: list[dict[str, Any]],
    warnings: list[str],
    checkpoint: dict[str, Any] | None,
    session_action: str,
    message: str,
) -> dict[str, Any]:
    return {
        "schemaVersion": SCHEMA_VERSION,
        "status": status,
        "taskId": task_id,
        "role": role_id,
        "attempts": attempts,
        "selected": None,
        "text": None,
        "checkpoint": checkpoint,
        "sessionAction": {
            "action": session_action,
            "reason": redact_text(message)[:1000],
        },
        "warnings": sorted(set(redact_text(item) for item in warnings)),
    }


def muse_fallback(
    prompt: str,
    *,
    project: Path,
    task_id: str,
    allow_muse: bool,
    muse_non_sensitive: bool,
    approved_for_muse: bool,
    delegate: Callable[..., Any] | None,
) -> tuple[dict[str, Any] | None, str | None]:
    if not (allow_muse and muse_non_sensitive and approved_for_muse):
        return None, "Muse 降级未触发：必须同时获得显式启用、非敏感和发送授权"
    if delegate is None:
        return None, "Muse 降级未触发：当前进程没有注入已核验的文本委派回调"
    project_id = (
        "muse-"
        + hashlib.sha256(
            str(project.expanduser().resolve(strict=False)).encode("utf-8")
        ).hexdigest()[:12]
    )
    try:
        response = delegate(
            text=prompt,
            project_id=project_id,
            task_id=task_id,
        )
    except Exception as exc:
        message = redact_text(str(exc))[:300]
        return None, f"Muse 文本委派失败：{message}"
    if isinstance(response, dict) and isinstance(response.get("text"), str):
        text = response["text"].strip() or None
    elif isinstance(response, str):
        text = response.strip() or None
    else:
        text = extract_response_text(response)
    if not text:
        return None, "Muse 文本委派未返回可审查文本"
    return {
        "provider": "muse",
        "model": "muse-delegate",
        "outcome": "succeeded",
        "text": text,
    }, None


def make_muse_cli_delegate(
    script: Path,
    project: Path,
    *,
    timeout: float,
) -> Callable[..., str]:
    """Create a one-shot text-only Muse delegate with bounded I/O."""
    script_path = script.expanduser().resolve(strict=True)
    project = project.expanduser().resolve(strict=True)
    if not script_path.is_file():
        raise RouterError(f"Muse 委派脚本不是普通文件: {script_path}")
    if not project.is_dir():
        raise RouterError(f"Muse 委派项目目录不存在: {project}")
    if timeout <= 0 or timeout > 1800:
        raise RouterError("Muse 委派超时必须在 0 到 1800 秒之间")

    def delegate(*, text: str, project_id: str, task_id: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", task_id):
            raise RouterError("Muse Task ID 只能包含字母、数字、点、下划线和连字符")
        project_id = (
            "muse-"
            + hashlib.sha256(str(project).encode("utf-8")).hexdigest()[:12]
        )
        stamp = utc_now().strftime("%Y%m%dT%H%M%S%fZ")
        output_relative = Path(".task") / "muse-routing" / (
            f"{task_id}-{stamp}.txt"
        )
        output_path = project / output_relative
        if not output_path.resolve(strict=False).is_relative_to(project):
            raise RouterError("Muse 输出路径越界")
        command = [
            sys.executable,
            str(script_path),
            "--project",
            project_id,
            "--root",
            str(project),
            "--task-stdin",
            "--output",
            output_relative.as_posix(),
            "--timeout",
            str(timeout),
        ]
        try:
            completed = subprocess.run(
                command,
                cwd=project,
                input=text,
                text=True,
                encoding="utf-8",
                errors="replace",
                capture_output=True,
                timeout=timeout + 5,
                shell=False,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise RouterError(
                f"Muse 文本委派超时（{timeout:g} 秒），未自动重试"
            ) from exc
        except OSError as exc:
            message = redact_text(str(exc))[:300]
            raise RouterError(f"无法启动 Muse 文本委派: {message}") from exc

        if completed.returncode != 0:
            detail = redact_text(
                (completed.stderr or completed.stdout or "").strip()
            )[:500]
            raise RouterError(
                f"Muse 文本委派失败，退出码 {completed.returncode}"
                + (f": {detail}" if detail else "")
            )
        if not output_path.is_file():
            raise RouterError("Muse 文本委派未生成预期结果文件")
        try:
            result = output_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise RouterError("无法读取 Muse 文本委派结果") from exc
        if not result.strip():
            raise RouterError("Muse 文本委派结果为空")
        return result

    return delegate


def mcp_server_command(script: Path) -> list[str]:
    """Return an explicit interpreter command for a supported MCP entrypoint."""
    suffix = script.suffix.lower()
    if suffix == ".py":
        return [sys.executable, str(script)]
    if suffix in {".js", ".mjs"}:
        node = shutil.which("node")
        if not node:
            raise RouterError("找不到 node，无法启动 Muse MCP JavaScript 服务")
        return [node, str(script)]
    raise RouterError("Muse MCP 服务只支持 .py、.js 或 .mjs 入口")


class StdioMcpClient:
    """Small newline-delimited JSON-RPC client with bounded interactive I/O."""

    def __init__(
        self,
        command: list[str],
        *,
        cwd: Path,
        timeout: float,
    ) -> None:
        self.deadline = time.monotonic() + timeout + 5
        self.messages: queue.Queue[str | None] = queue.Queue()
        self.stderr_lines: deque[str] = deque(maxlen=20)
        self.stderr_lock = threading.Lock()
        try:
            self.process = subprocess.Popen(
                command,
                cwd=cwd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                shell=False,
            )
        except OSError as exc:
            message = redact_text(str(exc))[:300]
            raise RouterError(f"无法启动 Muse MCP: {message}") from exc
        self._stdout_thread = threading.Thread(
            target=self._read_stdout,
            name="muse-mcp-stdout",
            daemon=True,
        )
        self._stderr_thread = threading.Thread(
            target=self._read_stderr,
            name="muse-mcp-stderr",
            daemon=True,
        )
        self._stdout_thread.start()
        self._stderr_thread.start()

    def _read_stdout(self) -> None:
        assert self.process.stdout is not None
        try:
            for line in self.process.stdout:
                self.messages.put(line)
        finally:
            self.messages.put(None)

    def _read_stderr(self) -> None:
        assert self.process.stderr is not None
        for line in self.process.stderr:
            with self.stderr_lock:
                self.stderr_lines.append(line.rstrip())

    def stderr_detail(self) -> str:
        with self.stderr_lock:
            value = "\n".join(self.stderr_lines)
        return redact_text(value).replace("\n", " | ")[:500]

    def remaining(self) -> float:
        return self.deadline - time.monotonic()

    def send(self, message: dict[str, Any]) -> None:
        if self.process.stdin is None:
            raise RouterError("Muse MCP stdin 不可用")
        try:
            self.process.stdin.write(
                json.dumps(message, ensure_ascii=False) + "\n"
            )
            self.process.stdin.flush()
        except (BrokenPipeError, OSError, ValueError) as exc:
            detail = self.stderr_detail()
            message = redact_text(str(exc))[:300]
            raise RouterError(
                f"Muse MCP 写入失败：{message}"
                + (f"；{detail}" if detail else "")
            ) from exc

    def wait_for_response(self, request_id: int) -> dict[str, Any]:
        while True:
            remaining = self.remaining()
            if remaining <= 0:
                detail = self.stderr_detail()
                raise RouterError(
                    "Muse MCP 等待响应超时，未自动重试"
                    + (f"；{detail}" if detail else "")
                )
            try:
                line = self.messages.get(timeout=min(remaining, 0.25))
            except queue.Empty:
                return_code = self.process.poll()
                if return_code is not None:
                    detail = self.stderr_detail()
                    raise RouterError(
                        f"Muse MCP 进程提前退出，退出码 {return_code}"
                        + (f"；{detail}" if detail else "")
                    )
                continue

            if line is None:
                return_code = self.process.poll()
                detail = self.stderr_detail()
                raise RouterError(
                    "Muse MCP 在响应完成前关闭了 stdout"
                    + (
                        f"，退出码 {return_code}"
                        if return_code is not None
                        else ""
                    )
                    + (f"；{detail}" if detail else "")
                )
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(message, dict):
                continue
            if message.get("id") == request_id:
                return message

    def close(self) -> None:
        if self.process.stdin is not None:
            try:
                self.process.stdin.close()
            except (BrokenPipeError, OSError, ValueError):
                pass
        try:
            self.process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.process.terminate()
            try:
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.process.kill()
                try:
                    self.process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass


def make_muse_mcp_delegate(
    script: Path,
    project: Path,
    *,
    timeout: float,
) -> Callable[..., str]:
    """Create a one-shot text delegate through a staged MCP stdio session."""
    script_path = script.expanduser().resolve(strict=True)
    project = project.expanduser().resolve(strict=True)
    if not script_path.is_file():
        raise RouterError(f"Muse MCP 服务不是普通文件: {script_path}")
    if not project.is_dir():
        raise RouterError(f"Muse 委派项目目录不存在: {project}")
    if timeout <= 0 or timeout > 600:
        raise RouterError("Muse MCP 委派超时必须在 0 到 600 秒之间")
    command = mcp_server_command(script_path)
    browser_tools = ("muse_new_chat_text", "muse_chat")
    tool_priority = (*browser_tools, "muse_delegate_text")

    def mcp_id(value: str, prefix: str) -> str:
        if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", value):
            return value
        digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]
        return f"{prefix}-{digest}"

    def check_response_error(response: dict[str, Any], label: str) -> None:
        if "error" not in response:
            return
        error = response.get("error")
        code = error.get("code") if isinstance(error, dict) else None
        message = (
            error.get("message") if isinstance(error, dict) else None
        )
        safe_message = redact_text(str(message or ""))[:400]
        raise RouterError(
            f"{label}失败（code={code}）"
            + (f"：{safe_message}" if safe_message else "")
        )

    def result_text(result: dict[str, Any]) -> str:
        content = result.get("content")
        if isinstance(content, list):
            for item in content:
                if isinstance(item, dict) and isinstance(
                    item.get("text"), str
                ):
                    return item["text"]
        structured = result.get("structuredContent")
        if structured is not None:
            return json.dumps(structured, ensure_ascii=False)
        return ""

    def parse_tool_result(
        tool_name: str,
        result: dict[str, Any],
    ) -> str:
        raw_text = result_text(result)
        safe_detail = redact_text(raw_text)[:500]
        if result.get("isError") is True:
            raise RouterError(
                "Muse MCP 工具返回错误"
                + (f"：{safe_detail}" if safe_detail else "")
            )
        if not raw_text.strip():
            raise RouterError("Muse MCP 未返回可解析文本")
        try:
            value = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise RouterError("Muse MCP 工具内容不是有效 JSON") from exc
        if not isinstance(value, dict):
            raise RouterError("Muse MCP 工具内容结构无效")

        if tool_name == "muse_delegate_text":
            if value.get("status") != "delegated":
                reason = redact_text(
                    str(value.get("reason") or "delegate_error")
                )[:400]
                raise RouterError(f"Muse MCP 委派未完成：{reason}")
            output = value.get("result")
            if not isinstance(output, str) or not output.strip():
                raise RouterError("Muse MCP 文本委派结果为空")
            return output

        if value.get("timedOut") is True:
            raise RouterError("Muse 浏览器聊天超时，未返回完整回复")
        if value.get("needsApproval") is True:
            raise RouterError("Muse 浏览器聊天需要人工确认，未自动继续")
        error = value.get("error")
        if error:
            reason = redact_text(str(error))[:400]
            raise RouterError(f"Muse 浏览器聊天失败：{reason}")
        reply = value.get("reply")
        if not isinstance(reply, str) or not reply.strip():
            raise RouterError("Muse 浏览器聊天未返回可审查文本")
        return reply

    def delegate(*, text: str, project_id: str, task_id: str) -> str:
        scoped_project = (
            "muse-"
            + hashlib.sha256(str(project).encode("utf-8")).hexdigest()[:12]
        )
        scoped_task = mcp_id(task_id, "muse-task")
        client: StdioMcpClient | None = None
        try:
            client = StdioMcpClient(
                command,
                cwd=project,
                timeout=timeout,
            )
            client.send(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {
                            "name": "task-model-router",
                            "version": "1.1.0",
                        },
                    },
                }
            )
            initialized = client.wait_for_response(1)
            check_response_error(initialized, "Muse MCP 初始化")
            if not isinstance(initialized.get("result"), dict):
                raise RouterError("Muse MCP 初始化结果结构无效")

            client.send(
                {
                    "jsonrpc": "2.0",
                    "method": "notifications/initialized",
                    "params": {},
                }
            )
            client.send(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/list",
                    "params": {},
                }
            )
            listed = client.wait_for_response(2)
            check_response_error(listed, "Muse MCP 工具发现")
            listed_result = listed.get("result")
            tools = (
                listed_result.get("tools")
                if isinstance(listed_result, dict)
                else None
            )
            if not isinstance(tools, list):
                raise RouterError("Muse MCP 工具列表结构无效")
            available = {
                str(tool.get("name"))
                for tool in tools
                if isinstance(tool, dict) and tool.get("name")
            }
            tool_name = next(
                (name for name in tool_priority if name in available),
                None,
            )
            if tool_name is None:
                raise RouterError(
                    "Muse MCP 未提供受支持的文本工具"
                )

            if tool_name == "muse_delegate_text":
                if timeout > 120:
                    raise RouterError(
                        "旧 HTTP Muse MCP 的 timeout_seconds 上限为 120 秒；"
                        "浏览器 MCP 可支持到 600 秒"
                    )
                arguments: dict[str, Any] = {
                    "project_id": scoped_project,
                    "task_id": scoped_task,
                    "text": text,
                    "classification": "non_sensitive_text",
                    "approved_for_muse": True,
                    "timeout_seconds": timeout,
                }
            else:
                arguments = {
                    "prompt": text,
                    "timeout_sec": max(1, int(timeout)),
                }

            client.send(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": tool_name,
                        "arguments": arguments,
                    },
                }
            )
            called = client.wait_for_response(3)
            check_response_error(called, "Muse MCP 工具调用")
            result = called.get("result")
            if not isinstance(result, dict):
                raise RouterError("Muse MCP 工具结果结构无效")
            return parse_tool_result(tool_name, result)
        finally:
            if client is not None:
                client.close()

    return delegate


def execute_models(
    policy: dict[str, Any],
    settings: ApiSettings,
    models: dict[str, ModelInfo],
    *,
    role_id: str,
    prompt: str,
    project: Path,
    task_id: str,
    checkpoint_path: Path,
    health_state: dict[str, Any],
    health_state_path: Path | None = None,
    max_attempts: int = 4,
    timeout: float = 120,
    max_output_tokens_cap: int | None = None,
    allow_muse: bool = False,
    muse_non_sensitive: bool = False,
    approved_for_muse: bool = False,
    muse_delegate: Callable[..., Any] | None = None,
    modified_files: list[str] | None = None,
) -> dict[str, Any]:
    if max_attempts < 1:
        raise RouterError("--max-attempts 必须大于等于 1")
    if not prompt.strip():
        raise RouterError("执行提示不能为空")

    preflight = checkpoint_preflight(
        checkpoint_path,
        project=project,
        task_id=task_id,
    )
    if preflight is not None and not preflight["allowed"]:
        return execution_failure_document(
            task_id=task_id,
            role_id=role_id,
            status="checkpoint_unverified",
            attempts=[],
            warnings=[],
            checkpoint={
                "path": str(
                    checkpoint_path.expanduser().resolve(strict=False)
                ),
                "verification": preflight.get("verification"),
            },
            session_action="manualTakeover",
            message=(
                f"{preflight['reason']}；为避免覆盖或重复工作，"
                "本次未发送任何模型请求"
            ),
        )

    attempts: list[dict[str, Any]] = []
    warnings: list[str] = []
    checkpoint: dict[str, Any] | None = None
    context_rebuild_required = False
    context_floor: int | None = None
    timeout_retries: dict[str, int] = {}
    last_model: ModelInfo | None = None
    last_error = ""
    if preflight is not None:
        recovered = checkpoint_recovery_context(preflight["checkpoint"])
        if recovered:
            prompt = f"{prompt.rstrip()}\n\n{recovered}"
            warnings.append("已从同一 Task ID 的本地检查点恢复任务上下文")
        checkpoint = {
            "path": str(checkpoint_path.expanduser().resolve(strict=False)),
            "taskId": task_id,
            "checkpointVersion": preflight["checkpoint"].get(
                "checkpointVersion"
            ),
            "verification": preflight.get("verification"),
        }

    provider_health = get_provider_health(health_state, settings.provider)
    if provider_health and provider_health.get("state") in {
        "auth_error",
        "unauthorized",
    }:
        return execution_failure_document(
            task_id=task_id,
            role_id=role_id,
            status="blocked",
            attempts=attempts,
            warnings=warnings,
            checkpoint=None,
            session_action="fixProviderAuth",
            message="API provider 认证处于阻塞状态；切换模型不能修复认证",
        )

    request_count = 0
    while request_count < max_attempts:
        eligible_models = models
        if context_floor is not None:
            eligible_models = {
                name: model
                for name, model in models.items()
                if model.context_window is not None
                and model.context_window > context_floor
            }
        role_result = select_execution_role(
            policy,
            eligible_models,
            provider=settings.provider,
            health_state=health_state,
            role_id=role_id,
            max_candidates=max_attempts,
        )
        selected = role_result.get("selected")
        if not selected:
            if context_floor is not None:
                checkpoint = checkpoint or save_failover_checkpoint(
                    checkpoint_path,
                    project=project,
                    task_id=task_id,
                    role_id=role_id,
                    prompt=prompt,
                    source_model=last_model,
                    target_model=None,
                    provider=settings.provider,
                    reason=(
                        f"上下文超限后没有窗口严格大于 {context_floor} 的候选；"
                        "需要人工拆分任务或启用更大窗口模型"
                    ),
                    modified_files=modified_files,
                )
                return execution_failure_document(
                    task_id=task_id,
                    role_id=role_id,
                    status="session_rebuild",
                    attempts=attempts,
                    warnings=warnings
                    + list(role_result.get("warnings") or []),
                    checkpoint=checkpoint,
                    session_action="rebuildSession",
                    message=(
                        "上下文超限且没有严格更大窗口的候选；"
                        "已保存检查点，请重建会话或人工拆分任务"
                    ),
                )
            break

        model = eligible_models.get(str(selected["model"]))
        if model is None:
            warnings.append("路由返回了不在候选集合中的模型，已停止")
            break
        payload, model_warning, details = build_execution_request(
            model,
            prompt,
            role_id=role_id,
            max_output_tokens_cap=max_output_tokens_cap,
        )
        details["provider"] = settings.provider
        if model_warning:
            warnings.append(model_warning)
        last_model = model
        validate_execution_payload(payload)

        attempt_started = time.monotonic()
        try:
            response = request_json(
                settings,
                "responses",
                payload=payload,
                timeout=timeout,
            )
        except ApiRequestError as exc:
            request_count += 1
            last_error = str(exc)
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

            if exc.network_timeout and timeout_retries.get(model.name, 0) < 1:
                timeout_retries[model.name] = (
                    timeout_retries.get(model.name, 0) + 1
                )
                attempt["outcome"] = "timeout_retry"
                warnings.append(
                    f"{model.name} 首次超时；仅对同一模型重试一次"
                )
                continue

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
                    reason=last_error,
                    modified_files=modified_files,
                )
                warnings.append(
                    f"{model.name} 失败，已保存检查点并准备切换到 "
                    f"{target_model.name}"
                )
            elif context_rebuild_required:
                checkpoint = save_failover_checkpoint(
                    checkpoint_path,
                    project=project,
                    task_id=task_id,
                    role_id=role_id,
                    prompt=prompt,
                    source_model=model,
                    target_model=None,
                    provider=settings.provider,
                    reason=(
                        f"上下文超限且没有窗口严格大于 "
                        f"{context_floor or model.context_window} 的候选"
                    ),
                    modified_files=modified_files,
                )
            else:
                warnings.append("当前失败模型之后没有可切换的合格候选")
            continue

        details = {
            **details, "role": role_id,
            "durationMs": round((time.monotonic() - attempt_started) * 1000),
            "usage": extract_response_usage(response),
        }
        response_model = response.get("model") if isinstance(response, dict) else None
        if isinstance(response_model, str) and len(response_model) <= 200:
            details["responseModel"] = redact_text(response_model)
        request_count += 1
        text = extract_response_text(response)
        if not text:
            attempts.append({**details, "outcome": "invalid_response"})
            last_error = (
                "Responses API 未返回 output_text 或 "
                "output[].content[].text"
            )
            set_model_health(
                health_state,
                settings.provider,
                model.name,
                health_record_for_http(
                    400, reason="execution response had no text"
                ),
            )
            if health_state_path:
                save_health_state(health_state_path, health_state)
            if request_count < max_attempts:
                next_result = select_execution_role(
                    policy,
                    models,
                    provider=settings.provider,
                    health_state=health_state,
                    role_id=role_id,
                    max_candidates=max_attempts,
                )
                next_selected = next_result.get("selected")
                target_model = (
                    models.get(str(next_selected["model"]))
                    if next_selected
                    and next_selected.get("model") != model.name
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
                        reason=last_error,
                        modified_files=modified_files,
                    )
                    warnings.append(
                        f"{model.name} 返回空结果，已保存检查点并准备切换到 "
                        f"{target_model.name}"
                    )
            continue

        attempts.append({**details, "outcome": "succeeded"})
        ttl = int(
            policy.get("defaults", {}).get("cacheTtlSeconds") or 900
        )
        recorded = utc_now()
        set_model_health(
            health_state,
            settings.provider,
            model.name,
            {
                "state": "healthy",
                "httpStatus": 200,
                "recordedAt": iso_utc(recorded),
                "expiresAt": iso_utc(
                    recorded + timedelta(seconds=ttl)
                ),
                "reason": "execution response succeeded",
            },
        )
        if health_state_path:
            save_health_state(health_state_path, health_state)
        return {
            "schemaVersion": SCHEMA_VERSION,
            "status": "succeeded",
            "taskId": task_id,
            "role": role_id,
            "attempts": attempts,
            "selected": details,
            "text": text,
            "checkpoint": checkpoint,
            "sessionAction": {
                "action": (
                    "rebuildSession"
                    if context_rebuild_required
                    else "continue"
                ),
                "reason": (
                    "上下文曾超限；虽然更大窗口模型已返回结果，"
                    "仍应依据检查点重建会话"
                    if context_rebuild_required
                    else "当前模型成功返回"
                ),
            },
            "warnings": sorted(set(warnings)),
        }

    if context_rebuild_required and checkpoint is None:
        checkpoint = save_failover_checkpoint(
            checkpoint_path,
            project=project,
            task_id=task_id,
            role_id=role_id,
            prompt=prompt,
            source_model=last_model,
            target_model=None,
            provider=settings.provider,
            reason=(
                f"达到最大尝试次数；上下文超限，上一窗口 "
                f"{context_floor or 0}"
            ),
            modified_files=modified_files,
        )

    muse_result, muse_warning = muse_fallback(
        prompt,
        project=project,
        task_id=task_id,
        allow_muse=allow_muse,
        muse_non_sensitive=muse_non_sensitive,
        approved_for_muse=approved_for_muse,
        delegate=muse_delegate,
    )
    if muse_warning:
        warnings.append(muse_warning)
    if muse_result:
        attempts.append(
            {
                "provider": "muse",
                "model": "muse-delegate",
                "outcome": "succeeded",
            }
        )
        return {
            "schemaVersion": SCHEMA_VERSION,
            "status": "succeeded",
            "taskId": task_id,
            "role": role_id,
            "attempts": attempts,
            "selected": {
                "provider": "muse",
                "model": "muse-delegate",
                "contextWindow": None,
                "maxOutputTokens": None,
                "reasoningEffort": None,
            },
            "text": muse_result["text"],
            "checkpoint": checkpoint,
            "sessionAction": {
                "action": (
                    "rebuildSession"
                    if context_rebuild_required
                    else "continue"
                ),
                "reason": "API 模型均不可用后使用已授权 Muse 文本降级",
            },
            "warnings": sorted(set(warnings)),
        }

    if context_rebuild_required:
        status = "session_rebuild"
        session_action = "rebuildSession"
        message = (
            "上下文超限，已停止较小窗口切换；请用检查点重建会话，"
            "或在存在严格更大窗口时继续"
        )
    else:
        status = "failed"
        session_action = "manualTakeover"
        message = (
            f"经过 {request_count} 次受控尝试后仍无可用模型"
            + (f"；最后错误：{last_error}" if last_error else "")
        )
    return execution_failure_document(
        task_id=task_id,
        role_id=role_id,
        status=status,
        attempts=attempts,
        warnings=warnings,
        checkpoint=checkpoint,
        session_action=session_action,
        message=message,
    )


def execution_exit_code(result: dict[str, Any]) -> int:
    if result.get("status") == "succeeded":
        return 0
    if result.get("status") == "checkpoint_unverified":
        return 5
    action = (result.get("sessionAction") or {}).get("action")
    if action == "fixProviderAuth":
        return 2
    if action == "rebuildSession":
        return 3
    return 4


def execute_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description="按实时模型目录执行响应，并在额度/故障时受控切换"
    )
    parser.add_argument(
        "--policy",
        type=Path,
        default=Path(__file__).resolve().parents[1]
        / "assets"
        / "agentteams-routing.json",
    )
    parser.add_argument("--catalog", type=Path)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--base-url")
    parser.add_argument("--token-env")
    parser.add_argument("--role", required=True)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--prompt")
    source.add_argument("--input-file", type=Path)
    parser.add_argument("--project", type=Path, required=True)
    parser.add_argument("--task-id", required=True)
    parser.add_argument("--checkpoint", type=Path)
    parser.add_argument("--health-state", type=Path)
    parser.add_argument("--max-attempts", type=int, default=4)
    parser.add_argument("--timeout", type=float, default=120)
    parser.add_argument("--models-timeout", type=float, default=20)
    parser.add_argument("--max-output-tokens", type=int)
    parser.add_argument("--allow-muse", action="store_true")
    parser.add_argument("--muse-non-sensitive", action="store_true")
    parser.add_argument("--approved-for-muse", action="store_true")
    muse_transport = parser.add_mutually_exclusive_group()
    muse_transport.add_argument(
        "--muse-script",
        type=Path,
        help="显式指定的单次 Muse 文本委派脚本",
    )
    muse_transport.add_argument(
        "--muse-mcp-script",
        type=Path,
        help="通过标准 stdio MCP 调用的 Muse 文本委派服务入口",
    )
    parser.add_argument(
        "--muse-timeout",
        type=float,
        default=180,
        help=(
            "Muse 单次委派超时秒数；CLI 最大 1800，"
            "浏览器 MCP 最大 600，旧 HTTP MCP 最大 120"
        ),
    )
    parser.add_argument(
        "--modified-file",
        action="append",
        default=[],
        help="检查点需要计算 SHA-256 的项目相对路径，可重复",
    )
    parser.add_argument("--output", type=Path)
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args(argv)

    if not args.project.is_absolute():
        raise RouterError("--project 必须是绝对路径")
    project = args.project.expanduser().resolve(strict=False)
    if not project.is_dir():
        raise RouterError(f"项目目录不存在: {project}")
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", args.task_id):
        raise RouterError(
            "--task-id 只能包含字母、数字、点、下划线和连字符"
        )
    if not 1 <= args.max_attempts <= 20:
        raise RouterError("--max-attempts 必须在 1 到 20 之间")
    if args.max_output_tokens is not None and args.max_output_tokens < 1:
        raise RouterError("--max-output-tokens 必须大于 0")
    muse_delegate: Callable[..., str] | None = None
    if (
        args.allow_muse
        and args.muse_non_sensitive
        and args.approved_for_muse
    ):
        if args.muse_script:
            muse_delegate = make_muse_cli_delegate(
                args.muse_script,
                project,
                timeout=args.muse_timeout,
            )
        elif args.muse_mcp_script:
            muse_delegate = make_muse_mcp_delegate(
                args.muse_mcp_script,
                project,
                timeout=args.muse_timeout,
            )
    prompt = args.prompt
    if args.input_file:
        try:
            prompt = args.input_file.expanduser().read_text(encoding="utf-8")
        except OSError as exc:
            raise RouterError(f"无法读取输入文件: {args.input_file}") from exc
    if prompt is None or not prompt.strip():
        raise RouterError("执行提示不能为空")

    checkpoint_path = args.checkpoint or (
        project / ".task" / f"{args.task_id}-model-router.json"
    )
    policy = load_policy(args.policy)
    catalog_path = args.catalog or find_default_catalog()
    local_models = load_catalog(catalog_path)
    settings = load_api_settings(
        args.config or find_default_config(),
        base_url_override=args.base_url,
        token_env=args.token_env,
    )
    health_state = load_health_state(args.health_state)
    provider_health = get_provider_health(health_state, settings.provider)
    if provider_health and provider_health.get("state") in {
        "auth_error",
        "unauthorized",
    }:
        result = execution_failure_document(
            task_id=args.task_id,
            role_id=args.role,
            status="blocked",
            attempts=[],
            warnings=[],
            checkpoint=None,
            session_action="fixProviderAuth",
            message="API provider 认证处于阻塞状态；切换模型不能修复认证",
        )
    else:
        try:
            live_models = fetch_live_models(settings, args.models_timeout)
        except ApiRequestError as exc:
            if exc.status == 401:
                entry = health_record_for_http(
                    exc.status,
                    reason="实时模型目录认证失败",
                )
                set_provider_health(
                    health_state, settings.provider, entry
                )
                if args.health_state:
                    save_health_state(args.health_state, health_state)
                result = execution_failure_document(
                    task_id=args.task_id,
                    role_id=args.role,
                    status="blocked",
                    attempts=[],
                    warnings=[],
                    checkpoint=None,
                    session_action="fixProviderAuth",
                    message="实时模型目录返回 HTTP 401；请先修复认证",
                )
            else:
                result = execution_failure_document(
                    task_id=args.task_id,
                    role_id=args.role,
                    status="failed",
                    attempts=[],
                    warnings=[],
                    checkpoint=None,
                    session_action="manualTakeover",
                    message=f"读取实时模型目录失败：{exc}",
                )
        else:
            models = merge_model_metadata(local_models, live_models)
            result = execute_models(
                policy,
                settings,
                models,
                role_id=args.role,
                prompt=prompt,
                project=project,
                task_id=args.task_id,
                checkpoint_path=checkpoint_path,
                health_state=health_state,
                health_state_path=args.health_state,
                max_attempts=args.max_attempts,
                timeout=args.timeout,
                max_output_tokens_cap=args.max_output_tokens,
                allow_muse=args.allow_muse,
                muse_non_sensitive=args.muse_non_sensitive,
                approved_for_muse=args.approved_for_muse,
                muse_delegate=muse_delegate,
                modified_files=args.modified_file,
            )

    rendered = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        atomic_write_text(args.output, rendered)
        if not args.quiet:
            print(str(args.output))
    else:
        sys.stdout.write(rendered)
    return execution_exit_code(result)


def yaml_scalar(value: Any) -> str:
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, (int, float)):
        return str(value)
    return json.dumps(str(value), ensure_ascii=False)


def yaml_dump(value: Any, *, indent: int = 0) -> str:
    prefix = " " * indent
    lines: list[str] = []
    if isinstance(value, dict):
        if not value:
            return prefix + "{}"
        for key, item in value.items():
            rendered_key = json.dumps(str(key), ensure_ascii=False)
            if isinstance(item, (dict, list)) and item:
                lines.append(f"{prefix}{rendered_key}:")
                lines.append(yaml_dump(item, indent=indent + 2))
            elif isinstance(item, dict):
                lines.append(f"{prefix}{rendered_key}: {{}}")
            elif isinstance(item, list):
                lines.append(f"{prefix}{rendered_key}: []")
            else:
                lines.append(f"{prefix}{rendered_key}: {yaml_scalar(item)}")
        return "\n".join(lines)
    if isinstance(value, list):
        if not value:
            return prefix + "[]"
        for item in value:
            if isinstance(item, (dict, list)) and item:
                lines.append(prefix + "-")
                lines.append(yaml_dump(item, indent=indent + 2))
            elif isinstance(item, dict):
                lines.append(prefix + "- {}")
            elif isinstance(item, list):
                lines.append(prefix + "- []")
            else:
                lines.append(prefix + "- " + yaml_scalar(item))
        return "\n".join(lines)
    return prefix + yaml_scalar(value)


def render_output(document: dict[str, Any], output_format: str) -> str:
    if output_format == "json":
        return json.dumps(document, ensure_ascii=False, indent=2) + "\n"
    return "---\n" + yaml_dump(document) + "\n"


def parse_roles(value: str | None) -> list[str] | None:
    if not value:
        return None
    roles = [item.strip() for item in value.split(",") if item.strip()]
    return roles or None


def build_route_document(
    policy: dict[str, Any],
    models: dict[str, ModelInfo],
    *,
    settings: ApiSettings,
    health_state: dict[str, Any],
    live_models: dict[str, ModelInfo] | None,
    live_error: str | None,
    offline: bool,
    dry_run: bool,
    gateway_provider: str | None,
    requested_roles: list[str] | None,
    avoid_models: set[str],
    max_candidates: int,
    probe_records: list[dict[str, Any]],
) -> dict[str, Any]:
    roles = route_roles(
        policy,
        models,
        provider=settings.provider,
        health_state=health_state,
        requested_roles=requested_roles,
        avoid_models=avoid_models,
        max_candidates=max_candidates,
    )
    roles_with_provider: dict[str, Any] = {}
    for role_id, role in roles.items():
        selected = role.get("selected")
        if selected:
            selected = {
                **selected,
                "modelProvider": gateway_provider or None,
                "gatewayProviderVerified": bool(gateway_provider),
                "runtimeProvider": AGENTTEAMS_RUNTIME_PROVIDER,
            }
        roles_with_provider[role_id] = {**role, "selected": selected}

    provider_health = get_provider_health(
        health_state, settings.provider
    )
    warnings: list[str] = []
    if offline:
        warnings.append("离线模式只生成候选，不能证明模型当前可用或健康")
    elif live_error:
        warnings.append(
            "实时 /v1/models 失败，已退回 catalog 候选；这些候选当前可用性未验证"
        )
    if dry_run:
        warnings.append("dry-run 未发送文本探针，未验证模型的真实响应能力")
    if not gateway_provider:
        warnings.append(
            "未指定 AgentTeams 网关 provider 名；不要把 Codex 的 "
            "codex_local_access 直接填进 spec.modelProvider"
        )
    if provider_health:
        warnings.append(
            f"API provider 健康状态为 {provider_health.get('state')}"
        )

    advertised = len(live_models) if live_models is not None else 0
    local_only = len([model for model in models.values() if model.availability == "local-only"])
    excluded_generation = sum(
        1 for model in models.values() if model.is_image_generation_model
    )
    return {
        "schemaVersion": SCHEMA_VERSION,
        "generatedAt": iso_utc(),
        "mode": "offline" if offline else "live",
        "dryRun": dry_run,
        "source": {
            "provider": settings.provider,
            "baseUrl": settings.base_url,
            "liveModelCount": advertised,
            "localOnlyCandidateCount": local_only,
            "excludedImageGenerationCount": excluded_generation,
            "liveModelsError": live_error,
        },
        "agentTeams": {
            "gatewayProvider": gateway_provider or None,
            "runtimeProvider": AGENTTEAMS_RUNTIME_PROVIDER,
            "note": (
                "spec.modelProvider 必须填写 Higress/APIG 网关 provider 名；"
                "运行时 provider id 使用 agentteams-gateway。"
            ),
        },
        "probes": probe_records,
        "roles": roles_with_provider,
        "warnings": warnings,
        "limitations": [
            "目录、模型名和最小文本探针不等于完整工具、代码、视觉或长上下文质量验证。",
            "会话历史只是缓存；模型切换前必须把任务进度写入检查点。",
            "该方案不能提供跨模型真正无限长的共享上下文。",
        ],
    }


def route_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description="按实时模型列表、上下文和健康状态分配任务角色"
    )
    parser.add_argument(
        "--policy",
        type=Path,
        default=Path(__file__).resolve().parents[1]
        / "assets"
        / "agentteams-routing.json",
        help="角色路由 JSON 策略",
    )
    parser.add_argument("--catalog", type=Path, help="本地模型 catalog")
    parser.add_argument("--config", type=Path, help="Codex config.toml")
    parser.add_argument("--base-url", help="覆盖 API base URL")
    parser.add_argument(
        "--token-env",
        help="从该环境变量读取 API token；token 从不写入输出",
    )
    parser.add_argument("--role", help="逗号分隔的角色 id；省略表示全部")
    parser.add_argument(
        "--avoid-model",
        action="append",
        default=[],
        help="需要避免的模型，可重复；用于独立审查避让",
    )
    parser.add_argument(
        "--health-state",
        type=Path,
        help="模型失败/冷却状态 JSON，可由本脚本 probe 更新",
    )
    parser.add_argument("--offline", action="store_true", help="完全不访问网络")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="获取实时模型列表但不发送文本 health probe",
    )
    parser.add_argument(
        "--probe",
        action="store_true",
        help="对少量候选发送最小 Responses 文本探针",
    )
    parser.add_argument("--probe-limit", type=int, default=20)
    parser.add_argument("--probe-timeout", type=float, default=20)
    parser.add_argument("--probe-max-output-tokens", type=int, default=64)
    parser.add_argument(
        "--models-timeout", type=float, default=20, help="读取 /v1/models 超时秒数"
    )
    parser.add_argument(
        "--agentteams-provider",
        help="AgentTeams/Higress 网关 provider 名，例如 codex-local",
    )
    parser.add_argument("--format", choices=("json", "yaml"), default="json")
    parser.add_argument("--output", type=Path, help="原子写入输出文件")
    parser.add_argument("--quiet", action="store_true", help="写入文件时不打印内容")
    args = parser.parse_args(argv)

    if args.offline and args.probe:
        raise RouterError("--offline 与 --probe 不能同时使用")
    if args.dry_run and args.probe:
        raise RouterError("--dry-run 与 --probe 不能同时使用")

    policy = load_policy(args.policy)
    defaults = policy.get("defaults", {})
    max_candidates = int(defaults.get("maxCandidatesPerRole") or 4)
    catalog_path = args.catalog or find_default_catalog()
    local_models = load_catalog(catalog_path)
    config_path = args.config or find_default_config()
    settings = load_api_settings(
        config_path,
        base_url_override=args.base_url,
        token_env=args.token_env,
    )
    health_state = load_health_state(args.health_state)

    live_models: dict[str, ModelInfo] | None = None
    live_error: str | None = None
    provider_auth_blocked = False
    if not args.offline:
        try:
            live_models = fetch_live_models(settings, args.models_timeout)
        except ApiRequestError as exc:
            if exc.status == 401:
                provider_entry = health_record_for_http(
                    exc.status,
                    reason="模型目录请求认证失败；模型降级不能修复 provider 认证",
                )
                set_provider_health(
                    health_state, settings.provider, provider_entry
                )
                if args.health_state:
                    save_health_state(args.health_state, health_state)
                live_error = (
                    "API provider 认证阻塞（HTTP 401）；"
                    "模型降级不能修复认证，请先更新凭据"
                )
                provider_auth_blocked = True
            else:
                live_error = redact_text(str(exc))
    models = merge_model_metadata(local_models, live_models)
    requested_roles = parse_roles(args.role)
    probe_records: list[dict[str, Any]] = []

    if args.probe:
        preliminary_limit = int(
            defaults.get("maxNetworkProbes") or args.probe_limit
        )
        probe_records, provider_auth_failed = probe_candidates(
            settings,
            policy,
            models,
            health_state,
            requested_roles=requested_roles,
            max_candidates=max_candidates,
            probe_limit=min(args.probe_limit, preliminary_limit),
            probe_timeout=args.probe_timeout,
            probe_max_output_tokens=args.probe_max_output_tokens,
        )
        if args.health_state:
            save_health_state(args.health_state, health_state)
        if provider_auth_failed:
            live_error = "health probe 返回 HTTP 401；模型降级不能修复 provider 认证"

    document = build_route_document(
        policy,
        models,
        settings=settings,
        health_state=health_state,
        live_models=live_models,
        live_error=live_error,
        offline=args.offline,
        dry_run=args.dry_run or not args.probe,
        gateway_provider=args.agentteams_provider,
        requested_roles=requested_roles,
        avoid_models=set(args.avoid_model),
        max_candidates=max_candidates,
        probe_records=probe_records,
    )
    rendered = render_output(document, args.format)
    if args.output:
        atomic_write_text(args.output, rendered)
        if not args.quiet:
            print(str(args.output))
    else:
        sys.stdout.write(rendered)
    routeable = all(
        bool(role.get("selected")) for role in document["roles"].values()
    )
    return 0 if routeable and not provider_auth_blocked else 2


def record_failure_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description="记录一次模型失败，使下一次路由自动避让"
    )
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--provider", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--http-status", type=int)
    parser.add_argument("--retry-after")
    parser.add_argument("--reason", default="runtime failure")
    parser.add_argument(
        "--ttl-seconds",
        type=int,
        help="覆盖默认冷却时间；健康状态在过期后自动失效",
    )
    args = parser.parse_args(argv)
    state = load_health_state(args.state)
    entry = health_record_for_http(
        args.http_status,
        retry_after=args.retry_after,
        reason=args.reason,
    )
    if args.ttl_seconds:
        recorded = utc_now()
        entry["recordedAt"] = iso_utc(recorded)
        entry["expiresAt"] = iso_utc(
            recorded + timedelta(seconds=max(1, args.ttl_seconds))
        )
    set_model_health(state, args.provider, args.model, entry)
    if args.http_status == 401:
        set_provider_health(
            state,
            args.provider,
            health_record_for_http(
                args.http_status,
                reason="provider authentication failed",
            ),
        )
    save_health_state(args.state, state)
    print(
        json.dumps(
            {
                "provider": args.provider,
                "model": args.model,
                "state": entry["state"],
                "expiresAt": entry["expiresAt"],
            },
            ensure_ascii=False,
        )
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    actual_argv = list(sys.argv[1:] if argv is None else argv)
    try:
        if actual_argv and actual_argv[0] == "record-failure":
            return record_failure_main(actual_argv[1:])
        if actual_argv and actual_argv[0] == "execute":
            return execute_main(actual_argv[1:])
        return route_main(actual_argv)
    except RouterError as exc:
        print(f"错误: {redact_text(str(exc))}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
