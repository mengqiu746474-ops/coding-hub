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
from contextlib import nullcontext, suppress
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable


_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

hub_observer = None
with suppress(Exception):
    spec = importlib.util.spec_from_file_location(
        "hub_observer", Path(__file__).with_name("hub_observer.py")
    )
    observer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(observer)
    hub_observer = observer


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
    pool: str = "local"
    channel: str = "local-gateway"
    provider_id: str | None = None
    upstream_model: str | None = None
    execution_transport: str = "http-api"
    protocol: str = "openai-responses"
    preferred_roles: tuple[str, ...] = ()
    host_subagent_model: str | None = None
    host: str | None = None
    host_name: str | None = None
    model_source: str | None = None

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
    elif model.execution_transport == "host-subagent":
        warnings.append("宿主原生模型档位：需由当前对话宿主通过原生子代理执行，不走 team.py HTTP 接口")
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
    quota_eval: dict[str, Any] | None = None,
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
    if str(role.get("id")) in model.preferred_roles:
        score += 35
    if isinstance(quota_eval, dict):
        score += int(quota_eval.get("scoreDelta") or 0)
    return score


def load_custom_models_support() -> Any:
    import custom_models  # type: ignore

    return custom_models


def load_pool_quota_support() -> Any:
    import pool_quota  # type: ignore

    return pool_quota


def default_state_dir() -> Path:
    configured = os.environ.get("CODING_HUB_STATE_DIR")
    if configured:
        return Path(configured).expanduser().resolve()
    codex_home = os.environ.get("CODEX_HOME")
    if codex_home:
        return (Path(codex_home).expanduser() / "coding-hub").resolve()
    return (Path.home() / ".codex" / "coding-hub").resolve()


def load_custom_store_for_cli(
    explicit_path: Path | None,
    *,
    disabled: bool = False,
    auto_enabled: bool = True,
) -> tuple[dict[str, Any], str | None]:
    cm = load_custom_models_support()
    if disabled:
        return cm.default_store(), None
    if explicit_path is not None:
        target = explicit_path.expanduser().resolve(strict=False)
        if not target.is_file():
            raise RouterError(f"找不到指定的自定义模型配置: {target}")
        try:
            parsed = json.loads(target.read_text(encoding="utf-8-sig"))
            return cm.validate_store(parsed), None
        except (OSError, ValueError, UnicodeDecodeError) as exc:
            raise RouterError(f"自定义模型配置无效: {exc}") from exc
    if not auto_enabled:
        return cm.default_store(), None
    return cm.read_store(default_state_dir())


def merge_custom_and_native_models(
    base_models: dict[str, ModelInfo],
    custom_store: dict[str, Any] | None,
    *,
    include_host_native: bool = False,
    state_dir: Path | None = None,
) -> tuple[dict[str, ModelInfo], dict[str, dict[str, Any]], dict[str, str]]:
    """Merge custom providers, alias mappings, and optional host-native tiers."""
    cm = load_custom_models_support()
    merged = dict(base_models)
    alias_to_key: dict[str, str] = {k.casefold(): k for k in merged}
    providers_by_id: dict[str, dict[str, Any]] = {}

    if custom_store:
        existing_folded = {k.casefold() for k in merged}
        entries, providers_by_id, custom_aliases = cm.build_custom_catalog_entries(
            custom_store, existing_folded
        )
        alias_to_key.update(custom_aliases)
        for entry in entries:
            key = entry["key"]
            merged[key] = ModelInfo(
                name=key,
                context_window=entry.get("contextWindow"),
                max_context_window=entry.get("contextWindow"),
                auto_compact_token_limit=None,
                max_output_tokens=entry.get("maxOutputTokens"),
                input_modalities=entry.get("inputModalities"),
                output_modalities=("text",),
                tool_mode="function_calling" if entry.get("supportsTools", True) else None,
                supports_tools=entry.get("supportsTools", True),
                reasoning_levels=entry.get("reasoningLevels", ()),
                visibility="list",
                specialty="",
                metadata_known=True,
                source=entry.get("source", "custom"),
                availability="advertised",
                pool=entry.get("pool", "custom"),
                channel=entry.get("channel", "custom"),
                provider_id=entry.get("providerId"),
                upstream_model=entry.get("upstreamModel"),
                execution_transport=entry.get("executionTransport", "http-api"),
                protocol=entry.get("protocol", "openai"),
                preferred_roles=entry.get("roles", ()),
            )

    if include_host_native:
        for native in cm.build_host_native_entries(state_dir=state_dir):
            nid = native["id"]
            if nid not in merged:
                merged[nid] = ModelInfo(
                    name=nid,
                    context_window=native["contextWindow"],
                    max_context_window=native["maxContextWindow"],
                    auto_compact_token_limit=None,
                    max_output_tokens=native["maxOutputTokens"],
                    input_modalities=native["inputModalities"],
                    output_modalities=native["outputModalities"],
                    tool_mode="host_subagent",
                    supports_tools=native["supportsTools"],
                    reasoning_levels=native["reasoningLevels"],
                    visibility="list",
                    specialty=str(native.get("displayName") or ""),
                    metadata_known=True,
                    source="host-native",
                    availability="host-native",
                    pool="local",
                    channel="host-native",
                    provider_id=None,
                    upstream_model=native.get("upstreamModel") or native.get("hostSubagentModel") or nid,
                    execution_transport="host-subagent",
                    protocol="host-subagent",
                    preferred_roles=(),
                    host_subagent_model=native.get("hostSubagentModel"),
                    host=native.get("host"),
                    host_name=native.get("hostName"),
                    model_source=native.get("modelSource"),
                )
                alias_to_key[nid.casefold()] = nid

    return merged, providers_by_id, alias_to_key


def model_provider_key(model: ModelInfo, default_provider: str) -> str:
    return model.provider_id or default_provider


def pool_matches(
    model: ModelInfo,
    pool_filter: str | None,
    *,
    allow_host_subagent: bool = False,
) -> bool:
    if not allow_host_subagent and model.execution_transport == "host-subagent":
        return False
    norm = (pool_filter or "auto").strip().lower()
    if norm == "auto":
        return True
    if norm == "custom":
        return model.pool == "custom"
    if norm == "local":
        return model.pool == "local"
    if norm == "local-gateway":
        return model.pool == "local" and model.channel == "local-gateway"
    if norm == "host-native":
        return model.channel == "host-native"
    return True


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
    pool_filter: str | None = None,
    prefer_pool: str | None = None,
    allow_host_subagent: bool = False,
    quota_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    preferred = [str(item) for item in role.get("preferredModels", [])]
    provider_health = get_provider_health(health_state, provider) or {}
    provider_blocked = provider_health.get("state") in ("auth_error", "unauthorized")
    pq = load_pool_quota_support() if quota_context is not None else None
    scored: list[
        tuple[
            int,
            int,
            int,
            ModelInfo,
            dict[str, Any] | None,
            list[str],
            int,
            int,
            int,
            dict[str, Any],
        ]
    ] = []
    rejected: list[dict[str, Any]] = []
    for model in models.values():
        if not pool_matches(model, pool_filter, allow_host_subagent=allow_host_subagent):
            continue
        p_key = model_provider_key(model, provider)
        p_health = get_provider_health(health_state, p_key) or {}
        p_blocked = p_health.get("state") in ("auth_error", "unauthorized")
        model_health = p_health if p_blocked else get_model_health(health_state, p_key, model.name)
        accepted, reason, _, warnings = role_acceptance(
            role, model, model_health
        )
        if not accepted:
            rejected.append({"model": model.name, "reason": reason})
            continue
        q_eval = (
            pq.evaluate_model_quota(
                model_name=model.name,
                pool=model.pool,
                channel=model.channel,
                quota_context=quota_context,
            )
            if pq is not None
            else {"scoreDelta": 0, "avoid": False, "tone": "unknown", "reason": None, "warning": None}
        )
        if q_eval.get("warning"):
            warnings = [*warnings, str(q_eval["warning"])]
        score = apply_negative_patterns(
            preference_score(role, model, model_health, quota_eval=q_eval),
            model,
            policy,
        )
        if model.name in preferred:
            preferred_rank = preferred.index(model.name)
        elif model.upstream_model and model.upstream_model in preferred:
            preferred_rank = preferred.index(model.upstream_model)
        else:
            preferred_rank = len(preferred)
        is_preferred = preferred_rank < len(preferred)
        is_avoided = (model.name in avoid_models) or bool(
            model.upstream_model and model.upstream_model in avoid_models
        )
        if is_preferred and not is_avoided:
            priority = 3
        elif not is_avoided:
            priority = 2
        elif is_preferred:
            priority = 1
        else:
            priority = 0
        is_avoided_int = 1 if is_avoided else 0
        quota_avoid_int = 1 if q_eval.get("avoid") else 0
        pool_miss = (
            0
            if (not prefer_pool or model.pool == prefer_pool)
            else 1
        )
        scored.append(
            (
                priority,
                preferred_rank,
                score,
                model,
                model_health,
                warnings,
                is_avoided_int,
                pool_miss,
                quota_avoid_int,
                q_eval,
            )
        )
    scored.sort(
        key=lambda item: (
            item[6],
            item[8],
            item[7],
            -item[0],
            item[1],
            -item[2],
            1 if item[3].source.endswith("+mapping") else 0,
            item[3].name,
        )
    )

    degradation: list[dict[str, Any]] = []
    if not scored:
        for name in preferred:
            degradation.append(
                {
                    "model": name,
                    "status": "provider 认证阻塞" if provider_blocked else preferred_failure_reason(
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
            "warnings": ["provider 认证阻塞" if provider_blocked else "没有通过当前硬条件与健康检查的候选模型"],
            "rejectedCandidateCount": len(rejected),
        }

    (
        _selected_priority,
        _selected_rank,
        selected_score,
        selected,
        selected_health,
        selected_warnings,
        _selected_avoided,
        _selected_pool_miss,
        _selected_quota_avoid,
        selected_q_eval,
    ) = scored[0]
    avoided_quota_notes = [
        item[9]["reason"]
        for item in scored
        if item[8] == 1 and item[9].get("reason")
    ]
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
        _cand_avoided,
        _cand_pool_miss,
        _cand_quota_avoid,
        cand_q_eval,
    ) in scored[:max_candidates]:
        cand_row = {
            "model": model.name,
            "pool": model.pool,
            "channel": model.channel,
            "providerId": model.provider_id,
            "upstreamModel": model.upstream_model or model.name,
            "protocol": model.protocol,
            "executionTransport": model.execution_transport,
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
            "quotaTone": cand_q_eval.get("tone", "unknown"),
            "warnings": sorted(set(warnings)),
        }
        if cand_q_eval.get("reason"):
            cand_row["quotaReason"] = cand_q_eval["reason"]
        if model.host_subagent_model:
            cand_row["hostSubagentModel"] = model.host_subagent_model
        candidates.append(cand_row)

    selected_pair = {
        "model": selected.name,
        "pool": selected.pool,
        "channel": selected.channel,
        "providerId": selected.provider_id,
        "upstreamModel": selected.upstream_model or selected.name,
        "protocol": selected.protocol,
        "executionTransport": selected.execution_transport,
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
        "quotaTone": selected_q_eval.get("tone", "unknown"),
        "score": selected_score,
    }
    if selected_q_eval.get("reason"):
        selected_pair["quotaReason"] = selected_q_eval["reason"]
    if selected.host_subagent_model:
        selected_pair["hostSubagentModel"] = selected.host_subagent_model
    fallback_used = bool(preferred) and selected.name != preferred[0] and (selected.upstream_model or selected.name) != preferred[0]
    reason_parts = ["通过文本/工具/上下文硬条件"]
    if pool_filter and pool_filter != "auto":
        reason_parts.append(f"按池筛选={pool_filter}")
    if preferred and (selected.name in preferred or (selected.upstream_model and selected.upstream_model in preferred)):
        matched_pref = selected.name if selected.name in preferred else selected.upstream_model
        reason_parts.append(f"角色偏好第 {preferred.index(matched_pref) + 1} 位")
    elif selected.name in avoid_models:
        reason_parts.append("所有未避让候选均不满足硬条件")
    if fallback_used:
        reason_parts.append("首选或更高排序候选不可用、未公布或已明确避让")
    if selected_q_eval.get("reason"):
        reason_parts.append(str(selected_q_eval["reason"]))
    elif avoided_quota_notes and _selected_quota_avoid == 0:
        reason_parts.append("已因额度/限流避让：" + avoided_quota_notes[0])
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
    split_policy: dict[str, Any] | None = None,
    pool_override: str | None = None,
    prefer_pool: str | None = None,
    allow_host_subagent: bool = False,
    quota_context: dict[str, Any] | None = None,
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
    role_pools = (split_policy or {}).get("rolePools") or {}
    default_pool = (split_policy or {}).get("defaultPool") or "auto"
    has_custom_pool = any(
        pool_matches(m, "custom", allow_host_subagent=allow_host_subagent)
        for m in models.values()
    )
    has_local_pool = any(
        pool_matches(m, "local", allow_host_subagent=allow_host_subagent)
        for m in models.values()
    )
    auto_pool_counts = {"local": 0, "custom": 0}
    implementer_pool: str | None = None
    for role_id in selected_roles:
        avoid = set(shared_avoid)
        if role_id == "coding_reviewer":
            implementer = result.get("coding_implementer")
            if implementer and implementer.get("selected"):
                avoid.add(str(implementer["selected"]["model"]))
                up_model = implementer["selected"].get("upstreamModel")
                if isinstance(up_model, str) and up_model:
                    avoid.add(up_model)
        raw_pool = str(
            pool_override or role_pools.get(role_id) or default_pool or "auto"
        ).strip().lower()
        fallback_note: str | None = None
        role_prefer_pool = prefer_pool
        if not has_custom_pool:
            if raw_pool == "custom":
                effective_pool = "local"
                fallback_note = "路由中未配置可用自定义 API，已默认分配本地模型"
            elif raw_pool == "auto":
                effective_pool = "local"
            else:
                effective_pool = raw_pool
            role_prefer_pool = None
        elif not has_local_pool:
            if raw_pool in {"local", "local-gateway", "host-native"}:
                effective_pool = raw_pool
            else:
                effective_pool = "custom"
            role_prefer_pool = None
        elif raw_pool != "auto":
            effective_pool = raw_pool
            role_prefer_pool = None
        else:
            effective_pool = "auto"
            if role_prefer_pool is None:
                custom_sel = select_role(
                    role_map[role_id],
                    policy,
                    models,
                    provider=provider,
                    health_state=health_state,
                    avoid_models=avoid,
                    max_candidates=1,
                    pool_filter="custom",
                    allow_host_subagent=allow_host_subagent,
                    quota_context=quota_context,
                ).get("selected")
                local_sel = select_role(
                    role_map[role_id],
                    policy,
                    models,
                    provider=provider,
                    health_state=health_state,
                    avoid_models=avoid,
                    max_candidates=1,
                    pool_filter="local",
                    allow_host_subagent=allow_host_subagent,
                    quota_context=quota_context,
                ).get("selected")
                custom_ok = custom_sel is not None
                local_ok = local_sel is not None
                if custom_ok and local_ok:
                    local_critical = (local_sel or {}).get("quotaTone") == "critical"
                    custom_critical = (custom_sel or {}).get("quotaTone") == "critical"
                    if local_critical and not custom_critical:
                        role_prefer_pool = "custom"
                    elif custom_critical and not local_critical:
                        role_prefer_pool = "local"
                    elif role_id == "coding_reviewer" and implementer_pool in {"custom", "local"}:
                        role_prefer_pool = "local" if implementer_pool == "custom" else "custom"
                    elif auto_pool_counts["custom"] < auto_pool_counts["local"]:
                        role_prefer_pool = "custom"
                    elif auto_pool_counts["local"] < auto_pool_counts["custom"]:
                        role_prefer_pool = "local"
        role_result = select_role(
            role_map[role_id],
            policy,
            models,
            provider=provider,
            health_state=health_state,
            avoid_models=avoid,
            max_candidates=max_candidates,
            pool_filter=effective_pool,
            prefer_pool=role_prefer_pool,
            allow_host_subagent=allow_host_subagent,
            quota_context=quota_context,
        )
        if fallback_note:
            role_result["warnings"] = list(role_result.get("warnings") or []) + [fallback_note]
        sel = role_result.get("selected")
        if sel:
            sel_pool = "custom" if sel.get("pool") == "custom" else "local"
            if role_id == "coding_implementer":
                implementer_pool = sel_pool
            if raw_pool == "auto":
                auto_pool_counts[sel_pool] += 1
        result[role_id] = role_result
    return result


def unique_probe_candidates(
    roles: dict[str, dict[str, Any]], limit: int
) -> list[str]:
    if limit <= 0:
        return []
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
) -> str | None:
    payload = {
        "model": model,
        "input": "Reply with OK.",
        "max_output_tokens": max_output_tokens,
        "store": False,
    }
    activity = hub_observer.activity(
        source="api", agent_id=f"probe:{model}", model=model, role="health_probe"
    ) if hub_observer else nullcontext()
    with activity as lease:
        response = request_json(settings, "responses", payload=payload, timeout=timeout)
        _, issue = completed_response_text(response)
        if issue and lease is not None:
            hub_observer.set_outcome(lease, "invalid_response")
        return issue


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
            issue = probe_model(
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
            if issue:
                entry = health_record_for_http(200, reason=f"health probe: {issue}")
                if issue == "max_output_tokens":
                    # A deliberately small probe budget can be spent entirely on reasoning.
                    entry["state"] = "unknown"
                else:
                    set_model_health(health_state, settings.provider, name, entry)
                records.append({"model": name, **entry})
                continue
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
    target_model_name = model.upstream_model or model.name
    payload: dict[str, Any] = {
        "model": target_model_name,
        "input": prompt,
        "store": False,
    }
    if max_output_tokens:
        payload["max_output_tokens"] = max_output_tokens
    if reasoning_effort:
        payload["reasoning"] = {"effort": reasoning_effort}
    details = {
        "provider": model.provider_id,
        "model": model.name,
        "upstreamModel": target_model_name,
        "pool": model.pool,
        "channel": model.channel,
        "protocol": model.protocol,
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


def completed_response_text(payload: Any) -> tuple[str | None, str | None]:
    """Only assistant text from a completed synchronous Responses call is usable."""
    if not isinstance(payload, dict):
        return None, "empty_output"
    if payload.get("error") is not None:
        return None, "response_error"
    status = payload.get("status", "completed")
    if status != "completed":
        details = payload.get("incomplete_details")
        if status == "incomplete" and isinstance(details, dict) and details.get("reason") == "max_output_tokens":
            return None, "max_output_tokens"
        if status in ("incomplete", "failed", "cancelled", "queued", "in_progress"):
            return None, status
        return None, "invalid_status"
    direct = payload.get("output_text")
    output = payload.get("output")
    chunks: list[str] = []
    for item in output if isinstance(output, list) else ():
        if not isinstance(item, dict) or item.get("type", "message") != "message":
            continue
        if item.get("role", "assistant") != "assistant":
            continue
        if item.get("status", "completed") != "completed":
            return None, "incomplete_message"
        content = item.get("content")
        if not isinstance(content, list):
            continue
        for part in content:
            if not isinstance(part, dict) or part.get("type", "output_text") != "output_text":
                continue
            text = part.get("text")
            if isinstance(text, str) and text.strip():
                chunks.append(text.strip())
    if isinstance(direct, str) and direct.strip():
        return direct.strip(), None
    if chunks:
        return "\n\n".join(chunks), None
    return None, "empty_output"


def select_execution_role(
    policy: dict[str, Any],
    models: dict[str, ModelInfo],
    *,
    provider: str,
    health_state: dict[str, Any],
    role_id: str,
    max_candidates: int,
    avoid_models: set[str] | None = None,
    pool_filter: str | None = None,
    prefer_pool: str | None = None,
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
        avoid_models=avoid_models,
        pool_override=pool_filter,
        prefer_pool=prefer_pool,
        allow_host_subagent=False,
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
        text, _ = completed_response_text(response)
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
        env: dict[str, str] | None = None,
    ) -> None:
        self.deadline = time.monotonic() + timeout + 5
        self.messages: queue.Queue[str | None] = queue.Queue()
        self.stderr_lines: deque[str] = deque(maxlen=20)
        self.stderr_lock = threading.Lock()
        try:
            self.process = subprocess.Popen(
                command,
                cwd=cwd,
                env=env,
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
    script: Path | None,
    project: Path,
    *,
    timeout: float,
) -> Callable[..., str]:
    """Create a one-shot text delegate through a staged MCP stdio session."""
    project = project.expanduser().resolve(strict=True)
    if not project.is_dir():
        raise RouterError(f"Muse 委派项目目录不存在: {project}")
    if timeout <= 0 or timeout > 600:
        raise RouterError("Muse MCP 委派超时必须在 0 到 600 秒之间")
    browser_route = script is None
    if script is None:
        from muse_browser import bridge_command, configured_bridge
        configured_script, node, _ = configured_bridge()
        command = bridge_command(configured_script, node)
        if command is None:
            raise RouterError("Muse 浏览器安全桥未就绪，请恢复仓库中的桥依赖或检查本机配置。")
    else:
        script_path = script.expanduser().resolve(strict=True)
        if not script_path.is_file():
            raise RouterError(f"Muse MCP 服务不是普通文件: {script_path}")
        command = mcp_server_command(script_path)
        browser_route = script_path.name.casefold() == "workbuddy-muse-safe.mjs"
    browser_tools = ("muse_new_chat_text", "muse_chat")
    tool_priority = ("muse_new_chat_text",) if browser_route else (*browser_tools, "muse_delegate_text")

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
            options = {}
            if browser_route:
                from muse_browser import routed_environment
                options["env"] = routed_environment()
            client = StdioMcpClient(
                command,
                cwd=project,
                timeout=timeout,
                **options,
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


def _resolve_requested_model_name(
    requested: str,
    models: dict[str, ModelInfo],
    *,
    alias_to_key: dict[str, str] | None = None,
) -> str | None:
    """Resolve a user-requested model id or alias against the live catalog."""
    if requested in models:
        return requested
    if alias_to_key:
        mapped = alias_to_key.get(requested.casefold())
        if mapped and mapped in models:
            return mapped
    for name in models:
        if name.casefold() == requested.casefold():
            return name
    return None


def _role_definition(
    policy: dict[str, Any], role_id: str
) -> dict[str, Any] | None:
    for role in policy.get("roles", []):
        if str(role.get("id")) == role_id:
            return role
    return None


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
    member_id: str | None = None,
    requested_model: str | None = None,
    avoid_models: set[str] | None = None,
    pool: str | None = None,
    prefer_pool: str | None = None,
    custom_providers: dict[str, dict[str, Any]] | None = None,
    alias_to_key: dict[str, str] | None = None,
    strict_requested: bool = False,
    state_dir: Path | None = None,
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
    has_other_providers = bool(custom_providers)
    if provider_health and provider_health.get("state") in {
        "auth_error",
        "unauthorized",
    } and not has_other_providers:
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

    requested_name: str | None = None
    fallback_reason: str | None = None
    if requested_model:
        resolved = _resolve_requested_model_name(requested_model, models, alias_to_key=alias_to_key)
        role_definition = _role_definition(policy, role_id)
        if resolved is not None and role_definition is not None:
            resolved_model = models[resolved]
            if resolved_model.execution_transport == "host-subagent":
                fallback_reason = "指定模型为宿主原生档位，需由宿主子代理执行"
                warnings.append(
                    f"指定模型 {requested_model} 属于宿主原生子代理，已降级为自动 HTTP 候选（指定·降级）"
                )
            else:
                p_key = model_provider_key(resolved_model, settings.provider)
                p_health = get_provider_health(health_state, p_key) or {}
                p_blocked = p_health.get("state") in ("auth_error", "unauthorized")
                health = p_health if p_blocked else get_model_health(health_state, p_key, resolved)
                accepted, reason, _, _ = role_acceptance(
                    role_definition, resolved_model, health
                )
                if accepted:
                    requested_name = resolved
                else:
                    fallback_reason = reason
                    warnings.append(
                        f"指定模型 {requested_model} 不满足角色硬条件"
                        f"（{reason}）；已降级为自动候选选择（指定·降级）"
                    )
        elif resolved is None:
            fallback_reason = "指定模型不在当前实时目录中"
            warnings.append(
                f"指定模型 {requested_model} 不在当前候选集合中；"
                "已降级为自动候选选择（指定·降级）"
            )

    request_count = 0
    models = models.copy()  # Request-specific output limits must not remove shared candidates.
    specified_pending = requested_name is not None
    pending_retry: tuple[ModelInfo, str, str] | None = None
    while request_count < max_attempts:
        eligible_models = models
        if context_floor is not None:
            eligible_models = {
                name: model
                for name, model in models.items()
                if model.context_window is not None
                and model.context_window > context_floor
            }

        route_source = "automatic"
        selection_label = "自动"
        selected = None
        model = None
        if pending_retry is not None:
            model, route_source, selection_label = pending_retry
            pending_retry = None
        elif specified_pending:
            specified_pending = False
            candidate = eligible_models.get(requested_name)
            if candidate is not None:
                selected = {"model": requested_name}
                model = candidate
                route_source = "user-specified"
                selection_label = "指定"
            else:
                fallback_reason = "指定模型的上下文窗口不足以恢复此次请求"
                warnings.append(fallback_reason)

        if model is None:
            if requested_model and strict_requested:
                return execution_failure_document(
                    task_id=task_id,
                    role_id=role_id,
                    status="model_unavailable",
                    attempts=attempts,
                    warnings=warnings,
                    checkpoint=checkpoint,
                    session_action="substituteSeat",
                    message=fallback_reason or f"指定模型 {requested_model} 当前不可用或处于冷却中",
                )
            role_result = select_execution_role(
                policy,
                eligible_models,
                provider=settings.provider,
                health_state=health_state,
                role_id=role_id,
                max_candidates=max_attempts,
                avoid_models=avoid_models,
                pool_filter=pool,
                prefer_pool=prefer_pool,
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
            if requested_model:
                route_source = "fallback"
                selection_label = "指定·降级"

        payload, model_warning, details = build_execution_request(
            model,
            prompt,
            role_id=role_id,
            max_output_tokens_cap=max_output_tokens_cap,
        )
        active_provider = model_provider_key(model, settings.provider)
        custom_provider = (custom_providers or {}).get(model.provider_id or "")
        details["provider"] = active_provider
        details["requestedModel"] = requested_model
        details["actualModel"] = model.upstream_model or model.name
        details["routeSource"] = route_source
        details["selectionLabel"] = selection_label
        if route_source == "fallback" and fallback_reason:
            details["fallbackReason"] = fallback_reason
        if model_warning:
            warnings.append(model_warning)
        if custom_provider is None and model.protocol == "openai-responses":
            validate_execution_payload(payload)

        activity = nullcontext()
        if hub_observer:
            fields = {
                "agent_id": member_id or task_id, "model": model.name,
                "project": project, "task_id": task_id,
            }
            if last_model is not None and last_model.name != model.name:
                hub_observer.record_event("api", "model_switch", **fields)
            activity = hub_observer.activity(
                source="api", role=role_id, **fields,
                requestedModel=requested_model, actualModel=details["actualModel"],
                routeSource=route_source, selectionLabel=selection_label,
            )
        last_model = model

        attempt_started = time.monotonic()
        custom_usage: dict[str, Any] | None = None
        response: Any = None
        try:
            with activity as lease:
                if custom_provider is not None or model.protocol != "openai-responses":
                    if custom_provider is None:
                        raise RouterError(f"找不到自定义模型 {model.name} 对应的供应商配置")
                    text, issue, response_model, custom_usage = load_custom_models_support().execute_custom_provider_call(
                        custom_provider,
                        upstream_model=model.upstream_model or model.name,
                        prompt=prompt,
                        max_output_tokens=payload.get("max_output_tokens"),
                        reasoning_effort=(payload.get("reasoning") or {}).get("effort"),
                        timeout=timeout,
                        router_module=sys.modules[__name__],
                        state_dir=state_dir or default_state_dir(),
                    )
                else:
                    response = request_json(
                        settings,
                        "responses",
                        payload=payload,
                        timeout=timeout,
                    )
                    response_model = response.get("model") if isinstance(response, dict) else None
                    text, issue = completed_response_text(response)
                if isinstance(response_model, str) and len(response_model) <= 200:
                    details["responseModel"] = redact_text(response_model)
                    details["actualModel"] = redact_text(response_model)
                    if lease is not None:
                        hub_observer.update_route(lease, actualModel=details["actualModel"])
                if issue and lease is not None:
                    hub_observer.set_outcome(lease, "invalid_response")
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
                set_provider_health(health_state, active_provider, entry)
                set_model_health(
                    health_state, active_provider, model.name, entry
                )
                if health_state_path:
                    save_health_state(health_state_path, health_state)
                if not custom_providers:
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
                warnings.append(f"provider {active_provider} 返回 HTTP 401，已停止向该 provider 发送后续请求")
                # Check if any unblocked candidates remain on other providers
                next_check = select_execution_role(
                    policy,
                    {name: cand for name, cand in eligible_models.items() if model_provider_key(cand, settings.provider) != active_provider},
                    provider=settings.provider,
                    health_state=health_state,
                    role_id=role_id,
                    max_candidates=max_attempts,
                    avoid_models=avoid_models,
                    pool_filter=pool,
                    prefer_pool=prefer_pool,
                ).get("selected")
                if not next_check or request_count >= max_attempts:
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
                continue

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
                        avoid_models=avoid_models,
                        pool_filter=pool,
                        prefer_pool=prefer_pool,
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
                    health_state, active_provider, model.name, entry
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
                    health_state, active_provider, model.name, entry
                )
                if health_state_path:
                    save_health_state(health_state_path, health_state)

            if request_count >= max_attempts:
                break
            if strict_requested and requested_model:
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
                avoid_models=avoid_models,
                pool_filter=pool,
                prefer_pool=prefer_pool,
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
                    provider=active_provider,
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
                    provider=active_provider,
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
            "usage": custom_usage if custom_usage is not None else extract_response_usage(response),
        }
        request_count += 1
        if issue:
            attempts.append({**details, "outcome": "invalid_response", "responseIssue": issue})
            last_error = ("返回空响应" if issue == "empty_output" else f"未返回完整文本（{issue}）")
            if route_source == "user-specified":
                fallback_reason = f"指定模型{last_error}"
            if issue == "max_output_tokens":
                models.pop(model.name)
            else:
                set_model_health(
                    health_state, active_provider, model.name,
                    health_record_for_http(200, reason=f"execution response: {issue}"),
                )
                if health_state_path:
                    save_health_state(health_state_path, health_state)
            if request_count < max_attempts:
                next_result = select_execution_role(
                    policy,
                    {name: candidate for name, candidate in eligible_models.items() if name != model.name},
                    provider=settings.provider,
                    health_state=health_state,
                    role_id=role_id,
                    max_candidates=max_attempts,
                    avoid_models=avoid_models,
                    pool_filter=pool,
                    prefer_pool=prefer_pool,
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
                        provider=active_provider,
                        reason=last_error,
                        modified_files=modified_files,
                    )
                    warnings.append(
                        f"{model.name} {last_error}，已保存检查点并准备切换到 "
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
            active_provider,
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
    muse_transport.add_argument(
        "--muse-browser",
        action="store_true",
        help="通过已配置的 Muse 浏览器安全桥与控制台保存的调试端口委派",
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
    parser.add_argument("--custom-models", type=Path, help="自定义模型与分流策略 JSON 路径")
    parser.add_argument("--no-custom-models", action="store_true", help="忽略本地 custom-models.json")
    parser.add_argument("--pool", choices=("auto", "custom", "local", "local-gateway"), help="指定模型池")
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
        elif args.muse_mcp_script or args.muse_browser:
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
    custom_auto = (args.config is None and args.catalog is None) or bool(os.environ.get("CODING_HUB_STATE_DIR"))
    custom_store, _ = load_custom_store_for_cli(
        args.custom_models,
        disabled=args.no_custom_models,
        auto_enabled=custom_auto,
    )
    has_custom_providers = bool(
        [p for p in custom_store.get("providers", []) if p.get("enabled", True)]
        or [m for m in custom_store.get("customModels", []) if m.get("enabled", True)]
    )
    try:
        local_models = load_catalog(catalog_path)
    except RouterError:
        if not has_custom_providers:
            raise
        local_models = {}
    try:
        settings = load_api_settings(
            args.config or find_default_config(),
            base_url_override=args.base_url,
            token_env=args.token_env,
        )
    except RouterError:
        if not has_custom_providers:
            raise
        settings = ApiSettings(
            provider="custom-only",
            base_url="http://127.0.0.1:1/v1",
            wire_api="responses",
        )
    custom_state_dir = (
        args.custom_models.expanduser().resolve(strict=False).parent
        if args.custom_models is not None
        else default_state_dir()
    )
    effective_health_path = args.health_state or (custom_state_dir / "router-health.json")
    health_state = load_health_state(effective_health_path)
    provider_health = get_provider_health(health_state, settings.provider)
    if provider_health and provider_health.get("state") in {
        "auth_error",
        "unauthorized",
    } and not has_custom_providers:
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
        live_models: dict[str, ModelInfo] | None = None
        live_error_result: dict[str, Any] | None = None
        if settings.provider != "custom-only":
            try:
                live_models = fetch_live_models(settings, args.models_timeout)
            except ApiRequestError as exc:
                if not has_custom_providers:
                    if exc.status == 401:
                        entry = health_record_for_http(
                            exc.status,
                            reason="实时模型目录认证失败",
                        )
                        set_provider_health(
                            health_state, settings.provider, entry
                        )
                        if effective_health_path:
                            save_health_state(effective_health_path, health_state)
                        live_error_result = execution_failure_document(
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
                        live_error_result = execution_failure_document(
                            task_id=args.task_id,
                            role_id=args.role,
                            status="failed",
                            attempts=[],
                            warnings=[],
                            checkpoint=None,
                            session_action="manualTakeover",
                            message=f"读取实时模型目录失败：{exc}",
                        )
        if live_error_result is not None:
            result = live_error_result
        else:
            effective_local = {} if settings.provider == "custom-only" and has_custom_providers else local_models
            models = merge_model_metadata(effective_local, live_models)
            models, custom_providers, alias_to_key = merge_custom_and_native_models(
                models, custom_store, include_host_native=False
            )
            has_custom_http = any(m.pool == "custom" for m in models.values())
            split_cfg = custom_store.get("splitPolicy") or {}
            eff_pool = args.pool or (split_cfg.get("rolePools") or {}).get(args.role) or split_cfg.get("defaultPool") or "auto"
            if eff_pool == "host-native" or (not has_custom_http and eff_pool in {"auto", "custom"}):
                eff_pool = "local"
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
                health_state_path=effective_health_path,
                max_attempts=args.max_attempts,
                timeout=args.timeout,
                max_output_tokens_cap=args.max_output_tokens,
                allow_muse=args.allow_muse,
                muse_non_sensitive=args.muse_non_sensitive,
                approved_for_muse=args.approved_for_muse,
                muse_delegate=muse_delegate,
                modified_files=args.modified_file,
                pool=eff_pool,
                custom_providers=custom_providers,
                alias_to_key=alias_to_key,
                state_dir=custom_state_dir,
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
    custom_store: dict[str, Any] | None = None,
    pool_override: str | None = None,
    include_host_native: bool = False,
    quota_context: dict[str, Any] | None = None,
    catalog_source: str | None = None,
) -> dict[str, Any]:
    split_policy = (custom_store or {}).get("splitPolicy") if custom_store else None
    has_enabled_custom = bool(
        custom_store
        and (
            any(p.get("enabled", True) for p in custom_store.get("providers", []))
            or any(m.get("enabled", True) for m in custom_store.get("customModels", []))
        )
    )
    allow_host_subagent = (
        include_host_native
        or (has_enabled_custom and bool(split_policy and split_policy.get("includeHostNative")))
        or pool_override == "host-native"
    )
    roles = route_roles(
        policy,
        models,
        provider=settings.provider,
        health_state=health_state,
        requested_roles=requested_roles,
        avoid_models=avoid_models,
        max_candidates=max_candidates,
        split_policy=split_policy,
        pool_override=pool_override,
        allow_host_subagent=allow_host_subagent,
        quota_context=quota_context,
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
    elif not probe_records:
        warnings.append("本次未执行文本探针，模型响应能力未得到新的验证")
    if not gateway_provider:
        warnings.append(
            "未指定 AgentTeams 网关 provider 名；不要把 Codex 的 "
            "codex_local_access 直接填进 spec.modelProvider"
        )
    if provider_health:
        warnings.append(
            f"API provider 健康状态为 {provider_health.get('state')}"
        )
    if isinstance(quota_context, dict):
        hn_q = quota_context.get("hostNative") or {}
        if hn_q.get("anyCritical") or hn_q.get("anyWarning"):
            tight = hn_q.get("weeklyTightGroups") or []
            note = f"宿主原生额度预警（最低 {hn_q.get('minPct')}%）"
            if tight:
                note += f"；周限吃紧组别: {', '.join(tight)}"
            warnings.append(note)
        gw_q = quota_context.get("localGateway") or {}
        if gw_q.get("available") and gw_q.get("tone") in ("warning", "critical") and gw_q.get("reason"):
            warnings.append(str(gw_q["reason"]))

    advertised = len(live_models) if live_models is not None else 0
    local_only = len([model for model in models.values() if model.availability == "local-only"])
    excluded_generation = sum(
        1 for model in models.values() if model.is_image_generation_model
    )
    cm = load_custom_models_support()
    effective_store = custom_store or cm.default_store()
    pools_info = cm.pools_summary(models, effective_store)
    source_doc: dict[str, Any] = {
        "provider": settings.provider,
        "baseUrl": settings.base_url,
        "liveModelCount": advertised,
        "localOnlyCandidateCount": local_only,
        "excludedImageGenerationCount": excluded_generation,
        "liveModelsError": live_error,
    }
    if catalog_source:
        source_doc["catalogSource"] = catalog_source
    route_doc: dict[str, Any] = {
        "schemaVersion": SCHEMA_VERSION,
        "generatedAt": iso_utc(),
        "mode": "offline" if offline else "live",
        "dryRun": dry_run,
        "source": source_doc,
        "pools": pools_info["counts"],
        "splitPolicy": pools_info["splitPolicy"],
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
    if quota_context is not None:
        route_doc["quota"] = quota_context
    return route_doc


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
    parser.add_argument("--custom-models", type=Path, help="自定义模型与分流策略 JSON 路径")
    parser.add_argument("--no-custom-models", action="store_true", help="忽略本地 custom-models.json")
    parser.add_argument("--pool", choices=("auto", "custom", "local", "local-gateway", "host-native"), help="覆盖全部角色的目标模型池")
    parser.add_argument("--include-host-native", action="store_true", help="将宿主原生模型档位（如 Antigravity Pro/Flash）纳入候选")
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
    custom_auto = (args.config is None and args.catalog is None) or bool(os.environ.get("CODING_HUB_STATE_DIR"))
    custom_store, custom_warn = load_custom_store_for_cli(
        args.custom_models,
        disabled=args.no_custom_models,
        auto_enabled=custom_auto,
    )
    split_cfg = custom_store.get("splitPolicy") or {}
    has_enabled_custom = any(
        p.get("enabled", True) for p in custom_store.get("providers", [])
    ) or any(
        m.get("enabled", True) for m in custom_store.get("customModels", [])
    )
    include_native = bool(
        args.include_host_native
        or args.pool == "host-native"
        or (has_enabled_custom and split_cfg.get("includeHostNative"))
        or any(v == "host-native" for v in (split_cfg.get("rolePools") or {}).values())
    )
    catalog_path = args.catalog or find_default_catalog()
    try:
        local_models = load_catalog(catalog_path)
    except RouterError:
        if not has_enabled_custom and not include_native:
            raise
        local_models = {}
    config_path = args.config or find_default_config()
    try:
        settings = load_api_settings(
            config_path,
            base_url_override=args.base_url,
            token_env=args.token_env,
        )
    except RouterError:
        if not has_enabled_custom and not (args.offline and (local_models or include_native)):
            raise
        settings = ApiSettings(
            provider="custom-only",
            base_url="http://127.0.0.1:1/v1",
            wire_api="responses",
        )
    route_state_dir = (
        args.custom_models.expanduser().resolve(strict=False).parent
        if args.custom_models is not None
        else default_state_dir()
    )
    route_health_path = args.health_state or (None if args.offline else (route_state_dir / "router-health.json"))
    health_state = load_health_state(route_health_path)

    live_models: dict[str, ModelInfo] | None = None
    live_error: str | None = None
    provider_auth_blocked = False
    if not args.offline and settings.provider != "custom-only":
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
    unconfigured_live_gateway = (
        not args.offline
        and settings.provider == "custom-only"
        and (has_enabled_custom or include_native)
    )
    models = merge_model_metadata({} if unconfigured_live_gateway else local_models, live_models)
    models, _, _ = merge_custom_and_native_models(
        models,
        custom_store,
        include_host_native=include_native,
        state_dir=default_state_dir(),
    )
    requested_roles = parse_roles(args.role)
    probe_records: list[dict[str, Any]] = []

    if args.probe and live_models is not None:
        preliminary_limit = int(
            defaults.get("maxNetworkProbes", args.probe_limit)
        )
        probe_records, provider_auth_failed = probe_candidates(
            settings,
            policy,
            {k: v for k, v in models.items() if v.pool == "local" and v.execution_transport == "http-api"},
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
            provider_auth_blocked = True
            live_error = "health probe 返回 HTTP 401；模型降级不能修复 provider 认证"

    pq = load_pool_quota_support()
    quota_context = pq.collect_quota_summary(
        gateway_base_url=None if settings.provider == "custom-only" else settings.base_url,
        gateway_headers=settings.headers,
        gateway_token=settings.token,
        offline=args.offline,
        state_dir=default_state_dir() if custom_auto else None,
        custom_store=custom_store,
        health_state=health_state,
    )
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
        custom_store=custom_store,
        pool_override=args.pool,
        include_host_native=include_native,
        quota_context=quota_context,
        catalog_source=catalog_path.name if catalog_path else None,
    )
    if custom_warn:
        document["warnings"].append(custom_warn)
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
    if args.probe and live_models is None:
        return 2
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


def custom_models_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="管理自定义模型、Powertools 同步与任务分流策略")
    parser.add_argument("--state-dir", type=Path, help="覆盖状态目录")
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("status", help="查看当前自定义模型与 Powertools 检测状态")
    sub.add_parser("sync-powertools", help="从 Powertools 导入自定义供应商元数据")
    add_p = sub.add_parser("add-provider", help="新增或更新一个自定义供应商与模型列表")
    add_p.add_argument("--id", required=True)
    add_p.add_argument("--name", required=True)
    add_p.add_argument("--protocol", choices=("openai", "openai-responses", "anthropic", "gemini"), default="openai")
    add_p.add_argument("--base-url", required=True)
    add_p.add_argument("--token-env")
    add_p.add_argument("--models", default="", help="逗号分隔模型 ID")
    add_p.add_argument("--mapping", action="append", default=[], help="alias=targetModel，可重复")
    add_p.add_argument("--context-window", type=int, default=128000)
    add_p.add_argument("--disabled", action="store_true", help="写入但先保持停用状态")
    tog_p = sub.add_parser("toggle-provider", help="启用或停用指定自定义供应商")
    tog_p.add_argument("--id", required=True)
    tog_p.add_argument("--enabled", choices=("true", "false"), required=True)
    rem_p = sub.add_parser("remove-provider", help="删除指定自定义供应商")
    rem_p.add_argument("--id", required=True)
    split_p = sub.add_parser("set-split", help="设置角色对应的模型池拆分规则")
    split_p.add_argument("--include-host-native", choices=("true", "false"))
    split_p.add_argument("--force-routing", choices=("true", "false"))
    split_p.add_argument("--force-routing-mode", choices=("off", "light", "strict"))
    split_p.add_argument("--default-pool", choices=("auto", "custom", "local", "local-gateway", "host-native"))
    split_p.add_argument("--role-pool", action="append", default=[], help="role=pool，可重复")
    fetch_p = sub.add_parser("fetch-models", help="拉取自定义供应商上游模型列表")
    fetch_p.add_argument("--id", help="已保存的供应商 ID")
    fetch_p.add_argument("--protocol", choices=("openai", "openai-responses", "anthropic", "gemini"))
    fetch_p.add_argument("--base-url")
    fetch_p.add_argument("--token-env")
    test_p = sub.add_parser("test-provider", help="测试自定义供应商连接与最小对话探针")
    test_p.add_argument("--id", help="已保存的供应商 ID")
    test_p.add_argument("--protocol", choices=("openai", "openai-responses", "anthropic", "gemini"))
    test_p.add_argument("--base-url")
    test_p.add_argument("--token-env")
    test_p.add_argument("--model", help="指定测试模型 ID")
    test_p.add_argument("--no-probe", action="store_true", help="只检查 /models 连通性，不发对话探针")
    args = parser.parse_args(argv)

    cm = load_custom_models_support()
    root = (args.state_dir.expanduser().resolve() if args.state_dir else default_state_dir())
    if args.action == "status":
        store, read_err = cm.read_store(root)
        try:
            local_models = load_catalog(find_default_catalog())
        except RouterError:
            local_models = {}
        split_cfg = store.get("splitPolicy") or {}
        has_enabled_custom = any(
            p.get("enabled", True) for p in store.get("providers", [])
        ) or any(
            m.get("enabled", True) for m in store.get("customModels", [])
        )
        include_native = bool(
            (has_enabled_custom and split_cfg.get("includeHostNative"))
            or any(v == "host-native" for v in (split_cfg.get("rolePools") or {}).values())
        )
        models_map, _, _ = merge_custom_and_native_models(
            local_models, store, include_host_native=include_native, state_dir=root
        )
        print(json.dumps(cm.document(root, store=store, error=read_err, models_map=models_map), ensure_ascii=False, indent=2))
        return 0
    if args.action == "sync-powertools":
        saved, stats = cm.sync_powertools(root)
        print(json.dumps({"store": saved, **stats}, ensure_ascii=False, indent=2))
        return 0
    store, _ = cm.read_store(root)
    if args.action == "add-provider":
        mapping: dict[str, str] = {}
        for item in args.mapping:
            alias, sep, target = item.partition("=")
            if not sep:
                raise RouterError(f"无效的 --mapping 格式（应为 alias=target）: {item}")
            mapping[alias.strip()] = target.strip()
        model_list = [m.strip() for m in str(args.models or "").split(",") if m.strip()]
        if not model_list and not mapping:
            raise RouterError("至少需要一个模型 ID（--models）或一条映射（--mapping）")
        new_prov = {
            "id": args.id,
            "name": args.name,
            "source": "manual",
            "protocol": args.protocol,
            "baseUrl": args.base_url,
            "tokenEnv": args.token_env,
            "enabled": not args.disabled,
            "models": model_list,
            "modelMapping": mapping,
            "defaultContextWindow": args.context_window,
            "defaultSupportsTools": True,
        }
        providers = [p for p in store["providers"] if p["id"].casefold() != args.id.casefold()]
        providers.append(new_prov)
        saved = cm.save_store(root, {**store, "providers": providers})
        print(json.dumps(saved, ensure_ascii=False, indent=2))
        return 0
    if args.action == "toggle-provider":
        target_enabled = args.enabled == "true"
        found = False
        providers = []
        for p in store["providers"]:
            if p["id"].casefold() == args.id.casefold():
                found = True
                providers.append({**p, "enabled": target_enabled})
            else:
                providers.append(p)
        if not found:
            raise RouterError(f"未找到自定义供应商: {args.id}")
        saved = cm.save_store(root, {**store, "providers": providers})
        print(json.dumps(saved, ensure_ascii=False, indent=2))
        return 0
    if args.action == "remove-provider":
        providers = [p for p in store["providers"] if p["id"].casefold() != args.id.casefold()]
        models = [m for m in store["customModels"] if m["providerId"].casefold() != args.id.casefold()]
        saved = cm.save_store(root, {**store, "providers": providers, "customModels": models})
        print(json.dumps(saved, ensure_ascii=False, indent=2))
        return 0
    if args.action == "set-split":
        split_policy = dict(store.get("splitPolicy") or cm.default_split_policy())
        if args.include_host_native is not None:
            split_policy["includeHostNative"] = args.include_host_native == "true"
        if args.force_routing is not None:
            split_policy["forceRouting"] = args.force_routing == "true"
            split_policy["forceRoutingMode"] = "light" if split_policy["forceRouting"] else "off"
        if args.force_routing_mode is not None:
            split_policy["forceRoutingMode"] = args.force_routing_mode
            split_policy["forceRouting"] = args.force_routing_mode != "off"
        if args.default_pool is not None:
            split_policy["defaultPool"] = args.default_pool
        role_pools = dict(split_policy.get("rolePools") or {})
        for item in args.role_pool:
            role_key, sep, pool_val = item.partition("=")
            if not sep:
                raise RouterError(f"无效的 --role-pool 格式（应为 role=pool）: {item}")
            role_pools[role_key.strip()] = pool_val.strip()
        split_policy["rolePools"] = role_pools
        saved = cm.save_store(root, {**store, "splitPolicy": split_policy})
        print(json.dumps(saved, ensure_ascii=False, indent=2))
        return 0
    if args.action == "fetch-models":
        res = cm.fetch_provider_models(
            root,
            {
                "id": args.id,
                "protocol": args.protocol,
                "baseUrl": args.base_url,
                "tokenEnv": args.token_env,
            },
            router_module=sys.modules[__name__],
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1
    if args.action == "test-provider":
        res = cm.test_provider_connection(
            root,
            {
                "id": args.id,
                "protocol": args.protocol,
                "baseUrl": args.base_url,
                "tokenEnv": args.token_env,
                "model": args.model,
                "probe": not args.no_probe,
            },
            router_module=sys.modules[__name__],
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1
    return 1


def main(argv: list[str] | None = None) -> int:
    actual_argv = list(sys.argv[1:] if argv is None else argv)
    try:
        if actual_argv and actual_argv[0] == "custom-models":
            return custom_models_main(actual_argv[1:])
        if actual_argv and actual_argv[0] == "record-failure":
            return record_failure_main(actual_argv[1:])
        if actual_argv and actual_argv[0] == "execute":
            return execute_main(actual_argv[1:])
        if actual_argv and actual_argv[0] == "route":
            return route_main(actual_argv[1:])
        return route_main(actual_argv)
    except (RouterError, ValueError) as exc:
        print(f"错误: {redact_text(str(exc))}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
