"""Manage custom providers, model mappings, Powertools sync, and pool split routing."""

from __future__ import annotations

import base64
import json
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import host_models
import pool_quota
import review_settings


STORE_FILE = "custom-models.json"
SECRETS_FILE = "custom-provider-secrets.json"
SUPPORTED_PROTOCOLS = ("openai", "openai-responses", "anthropic", "gemini")
POOL_CHOICES = ("auto", "custom", "local", "local-gateway", "host-native")
FORCE_ROUTING_MODES = ("off", "light", "strict")
KNOWN_ROLES = (
    "manager",
    "team_leader",
    "coding_implementer",
    "coding_investigator",
    "coding_reviewer",
    "fast_worker",
    "visual_planner",
)
PROVIDER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
MAX_STORE_BYTES = 1024 * 1024
MAX_SECRETS_BYTES = 256 * 1024
MAX_SECRET_LEN = 4096
MAX_PROVIDERS = 50
MAX_MODELS_PER_PROVIDER = 500
MAX_CUSTOM_MODELS = 200
MAX_MAPPINGS_PER_PROVIDER = 200

DEFAULT_BASE_URLS = {
    "openai": "https://api.openai.com/v1",
    "openai-responses": "https://api.openai.com/v1",
    "anthropic": "https://api.anthropic.com/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta",
}

HOST_NATIVE_MODELS: tuple[dict[str, Any], ...] = host_models.ANTIGRAVITY_MODELS


def default_split_policy() -> dict[str, Any]:
    return {
        "includeHostNative": True,
        "forceRouting": True,
        "forceRoutingMode": "light",
        "defaultPool": "auto",
        "rolePools": {role: "auto" for role in KNOWN_ROLES},
    }


def default_store() -> dict[str, Any]:
    return {
        "schemaVersion": 1,
        "splitPolicy": default_split_policy(),
        "providers": [],
        "customModels": [],
    }


def powertools_providers_path() -> Path:
    custom_dir = os.environ.get("AGY_POWERTOOLS_DATA_DIR")
    if custom_dir:
        return Path(custom_dir).expanduser() / "ai-providers.json"
    return (
        Path.home()
        / ".gemini"
        / "antigravity"
        / "plugin_data"
        / "agy-powertools"
        / "ai-providers.json"
    )


def _clean_text(value: Any, label: str, *, max_len: int = 120) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{label} 必须是字符串")
    cleaned = value.strip()
    if not cleaned or len(cleaned) > max_len or CONTROL_RE.search(cleaned):
        raise ValueError(f"{label} 长度或字符不合法")
    if review_settings.CREDENTIAL_ID.search(cleaned):
        raise ValueError(f"{label} 不能包含凭据特征字符串")
    return cleaned


def validate_provider_id(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("供应商 ID 必须是字符串")
    cleaned = value.strip()
    if not PROVIDER_ID_RE.fullmatch(cleaned):
        raise ValueError("供应商 ID 仅允许字母、数字、下划线和连字符（1–64 字符）")
    if review_settings.CREDENTIAL_ID.search(cleaned):
        raise ValueError("供应商 ID 不能包含凭据特征")
    return cleaned


def validate_base_url(value: Any, protocol: str) -> str:
    if value is None or (isinstance(value, str) and not value.strip()):
        return DEFAULT_BASE_URLS[protocol]
    if not isinstance(value, str):
        raise ValueError("接口地址 baseUrl 必须是字符串")
    raw = value.strip()
    if len(raw) > 512 or CONTROL_RE.search(raw) or any(ch.isspace() for ch in raw):
        raise ValueError("接口地址包含非法字符或超长")
    if "?" in raw or "#" in raw:
        raise ValueError("接口地址不能包含 query 参数或片段")
    parsed = urlparse(raw)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("接口地址必须是有效的 http/https URL")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("接口地址不能内嵌用户名或密码")
    return raw.rstrip("/")


def validate_token_env(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("tokenEnv 必须是字符串或 null")
    cleaned = value.strip()
    if not cleaned:
        return None
    if not ENV_NAME_RE.fullmatch(cleaned) or review_settings.CREDENTIAL_ID.search(cleaned):
        raise ValueError("tokenEnv 必须是合法环境变量名（不可填写原始密钥）")
    return cleaned


def _validate_positive_int(value: Any, label: str, *, minimum: int = 1, maximum: int = 10_000_000) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not (minimum <= value <= maximum):
        raise ValueError(f"{label} 必须是 {minimum}..{maximum} 的整数")
    return value


def _validate_modalities(value: Any) -> list[str]:
    if value is None:
        return ["text"]
    if isinstance(value, str):
        items = [part.strip().lower() for part in re.split(r"[,+\s]+", value) if part.strip()]
    elif isinstance(value, list):
        items = [str(item).strip().lower() for item in value if isinstance(item, str) and item.strip()]
    else:
        raise ValueError("inputModalities 必须是字符串数组")
    allowed = {"text", "image", "audio", "video"}
    cleaned = []
    for item in items:
        if item not in allowed:
            raise ValueError(f"不支持的输入模态: {item}")
        if item not in cleaned:
            cleaned.append(item)
    return cleaned or ["text"]


def _validate_models_list(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        items = re.split(r"[\r\n,]+", raw)
    elif isinstance(raw, list):
        items = raw
    else:
        raise ValueError("models 必须是模型 ID 数组或逗号/换行分隔字符串")
    models: list[str] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, str):
            raise ValueError("模型列表元素必须是字符串")
        cleaned = item.strip()
        if not cleaned:
            continue
        if not review_settings.safe_model_id(cleaned):
            raise ValueError(f"模型 ID 不合法或包含敏感特征: {cleaned[:40]}")
        key = cleaned.casefold()
        if key in seen:
            continue
        seen.add(key)
        models.append(cleaned)
        if len(models) >= MAX_MODELS_PER_PROVIDER:
            break
    return models


def validate_model_mapping(raw: Any) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("modelMapping 必须是键值对象")
    mapping: dict[str, str] = {}
    seen_aliases: set[str] = set()
    for alias, target in raw.items():
        if not isinstance(alias, str) or not isinstance(target, str):
            raise ValueError("modelMapping 的键值都必须是字符串")
        clean_alias = alias.strip()
        clean_target = target.strip()
        if not clean_alias or not clean_target:
            continue
        if not review_settings.safe_model_id(clean_alias) or not review_settings.safe_model_id(clean_target):
            raise ValueError("modelMapping 中的模型名不合法或包含敏感特征")
        folded = clean_alias.casefold()
        if folded in seen_aliases:
            raise ValueError(f"modelMapping 存在大小写重复的别名: {clean_alias}")
        seen_aliases.add(folded)
        mapping[clean_alias] = clean_target
        if len(mapping) >= MAX_MAPPINGS_PER_PROVIDER:
            break
    return mapping


def validate_model_meta(raw: Any, models: list[str]) -> dict[str, dict[str, Any]]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("modelMeta 必须是对象")
    allowed_models = {m.casefold(): m for m in models}
    result: dict[str, dict[str, Any]] = {}
    for model_key, entry in raw.items():
        if not isinstance(model_key, str) or not isinstance(entry, dict):
            continue
        canonical = allowed_models.get(model_key.strip().casefold())
        if canonical is None:
            continue
        meta: dict[str, Any] = {}
        cw = _validate_positive_int(entry.get("contextWindow"), "contextWindow", minimum=1024, maximum=10_000_000)
        if cw is not None:
            meta["contextWindow"] = cw
        mo = _validate_positive_int(entry.get("maxOutputTokens"), "maxOutputTokens", minimum=64, maximum=1_000_000)
        if mo is not None:
            meta["maxOutputTokens"] = mo
        if "inputModalities" in entry:
            meta["inputModalities"] = _validate_modalities(entry.get("inputModalities"))
        if "supportsTools" in entry and entry.get("supportsTools") is not None:
            if type(entry.get("supportsTools")) is not bool:
                raise ValueError("supportsTools 必须是布尔值")
            meta["supportsTools"] = entry["supportsTools"]
        if "reasoningLevels" in entry and isinstance(entry["reasoningLevels"], list):
            meta["reasoningLevels"] = [
                str(lvl).strip().lower()
                for lvl in entry["reasoningLevels"]
                if isinstance(lvl, str) and lvl.strip()
            ]
        if meta:
            result[canonical] = meta
    return result


def validate_provider(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("自定义供应商必须是对象")
    forbidden_keys = {"apiKey", "api_key", "token", "secret", "password"}
    present_forbidden = [k for k in forbidden_keys if k in raw and raw[k]]
    if present_forbidden:
        raise ValueError("自定义供应商配置禁止传入或持久化明文密钥，请改用 tokenEnv 或 Powertools 引用")

    pid = validate_provider_id(raw.get("id"))
    name = _clean_text(raw.get("name") or pid, "供应商名称", max_len=80)
    protocol = str(raw.get("protocol") or "openai").strip().lower()
    if protocol not in SUPPORTED_PROTOCOLS:
        raise ValueError(f"不支持的协议: {protocol}")
    base_url = validate_base_url(raw.get("baseUrl"), protocol)
    source = str(raw.get("source") or "manual").strip().lower()
    if source not in {"manual", "powertools"}:
        raise ValueError("供应商 source 必须是 manual 或 powertools")
    pt_id = None
    if source == "powertools" or raw.get("powertoolsProviderId"):
        pt_id = validate_provider_id(raw.get("powertoolsProviderId") or pid)
    token_env = validate_token_env(raw.get("tokenEnv"))
    has_api_key = bool(raw.get("hasApiKey")) if source == "powertools" else bool(token_env)
    raw_enabled = raw.get("enabled")
    if raw_enabled is not None and type(raw_enabled) is not bool:
        raise ValueError("enabled 必须是布尔值")
    enabled = True if raw_enabled is None else raw_enabled
    models = _validate_models_list(raw.get("models"))
    mapping = validate_model_mapping(raw.get("modelMapping"))
    # Include mapped aliases and targets safely in meta lookup
    meta = validate_model_meta(raw.get("modelMeta"), list(dict.fromkeys([*models, *mapping.keys()])))
    default_ctx = _validate_positive_int(raw.get("defaultContextWindow"), "defaultContextWindow", minimum=1024, maximum=10_000_000)
    default_tools = raw.get("defaultSupportsTools")
    if default_tools is not None and type(default_tools) is not bool:
        raise ValueError("defaultSupportsTools 必须是布尔值")

    return {
        "id": pid,
        "name": name,
        "source": source,
        "powertoolsProviderId": pt_id,
        "protocol": protocol,
        "baseUrl": base_url,
        "tokenEnv": token_env,
        "hasApiKey": has_api_key,
        "enabled": enabled,
        "models": models,
        "modelMapping": mapping,
        "modelMeta": meta,
        "defaultContextWindow": default_ctx,
        "defaultSupportsTools": default_tools,
    }


def validate_custom_model(raw: Any, valid_provider_ids: set[str]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("自定义模型条目必须是对象")
    model_id = raw.get("id")
    if not review_settings.safe_model_id(model_id):
        raise ValueError("自定义模型 ID 不合法或包含敏感特征")
    provider_id = validate_provider_id(raw.get("providerId"))
    if provider_id not in valid_provider_ids:
        raise ValueError(f"自定义模型引用的供应商不存在: {provider_id}")
    target_model = raw.get("targetModel")
    if target_model is not None and str(target_model).strip():
        clean_target = str(target_model).strip()
        if not review_settings.safe_model_id(clean_target):
            raise ValueError("targetModel 不合法或包含敏感特征")
    else:
        clean_target = model_id
    display_name = raw.get("displayName")
    clean_display = _clean_text(display_name, "显示名称", max_len=80) if isinstance(display_name, str) and display_name.strip() else model_id
    pool = str(raw.get("pool") or "custom").strip().lower()
    if pool not in {"custom", "local"}:
        raise ValueError("自定义模型 pool 必须是 custom 或 local")
    context_window = _validate_positive_int(raw.get("contextWindow"), "contextWindow", minimum=1024, maximum=10_000_000) or 128000
    max_output = _validate_positive_int(raw.get("maxOutputTokens"), "maxOutputTokens", minimum=64, maximum=1_000_000)
    modalities = _validate_modalities(raw.get("inputModalities"))
    supports_tools = True if raw.get("supportsTools") is None else raw.get("supportsTools")
    if type(supports_tools) is not bool:
        raise ValueError("supportsTools 必须是布尔值")
    enabled = True if raw.get("enabled") is None else raw.get("enabled")
    if type(enabled) is not bool:
        raise ValueError("enabled 必须是布尔值")
    roles_raw = raw.get("roles") or []
    if not isinstance(roles_raw, list):
        raise ValueError("roles 必须是字符串数组")
    roles = []
    for r in roles_raw:
        if not isinstance(r, str) or r.strip() not in KNOWN_ROLES:
            raise ValueError(f"未知角色: {r}")
        if r.strip() not in roles:
            roles.append(r.strip())

    return {
        "id": model_id,
        "targetModel": clean_target,
        "providerId": provider_id,
        "displayName": clean_display,
        "pool": pool,
        "contextWindow": context_window,
        "maxOutputTokens": max_output,
        "inputModalities": modalities,
        "supportsTools": supports_tools,
        "roles": roles,
        "enabled": enabled,
    }


def validate_split_policy(raw: Any) -> dict[str, Any]:
    defaults = default_split_policy()
    if raw is None:
        return defaults
    if not isinstance(raw, dict):
        raise ValueError("splitPolicy 必须是对象")
    include_host = defaults["includeHostNative"] if raw.get("includeHostNative") is None else raw.get("includeHostNative")
    if type(include_host) is not bool:
        raise ValueError("includeHostNative 必须是布尔值")
    raw_mode = raw.get("forceRoutingMode")
    raw_force = raw.get("forceRouting")
    if raw_force is not None and type(raw_force) is not bool:
        raise ValueError("forceRouting 必须是布尔值")
    if raw_mode is not None:
        if not isinstance(raw_mode, str) or raw_mode.strip().lower() not in FORCE_ROUTING_MODES:
            raise ValueError(f"forceRoutingMode 必须是 {', '.join(FORCE_ROUTING_MODES)} 之一")
        force_routing_mode = raw_mode.strip().lower()
        force_routing = force_routing_mode != "off"
    elif raw_force is not None:
        force_routing = raw_force
        force_routing_mode = "light" if force_routing else "off"
    else:
        force_routing = defaults["forceRouting"]
        force_routing_mode = defaults["forceRoutingMode"]
    default_pool = str(raw.get("defaultPool") or "auto").strip().lower()
    if default_pool not in POOL_CHOICES:
        raise ValueError(f"defaultPool 必须是 {', '.join(POOL_CHOICES)} 之一")
    role_pools = dict(defaults["rolePools"])
    raw_role_pools = raw.get("rolePools") or {}
    if not isinstance(raw_role_pools, dict):
        raise ValueError("rolePools 必须是对象")
    for role_id, pool_val in raw_role_pools.items():
        if role_id not in KNOWN_ROLES:
            raise ValueError(f"rolePools 包含未知角色: {role_id}")
        norm = str(pool_val or "auto").strip().lower()
        if norm not in POOL_CHOICES:
            raise ValueError(f"角色 {role_id} 的池配置无效: {pool_val}")
        role_pools[role_id] = norm
    return {
        "includeHostNative": include_host,
        "forceRouting": force_routing,
        "forceRoutingMode": force_routing_mode,
        "defaultPool": default_pool,
        "rolePools": role_pools,
    }


def validate_store(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("自定义模型配置必须是 JSON 对象")
    unknown = set(payload) - {"schemaVersion", "splitPolicy", "providers", "customModels"}
    if unknown:
        raise ValueError(f"包含未知配置字段: {', '.join(sorted(unknown))}")
    schema_version = payload.get("schemaVersion", 1)
    if type(schema_version) is not int or schema_version != 1:
        raise ValueError("schemaVersion 必须是 1")
    split_policy = validate_split_policy(payload.get("splitPolicy"))
    raw_providers = payload.get("providers", [])
    if not isinstance(raw_providers, list):
        raise ValueError("providers 必须是数组")
    providers: list[dict[str, Any]] = []
    seen_pids: set[str] = set()
    for item in raw_providers[:MAX_PROVIDERS]:
        prov = validate_provider(item)
        key = prov["id"].casefold()
        if key in seen_pids:
            raise ValueError(f"供应商 ID 重复: {prov['id']}")
        seen_pids.add(key)
        providers.append(prov)
    valid_pid_set = {p["id"] for p in providers}

    raw_models = payload.get("customModels", [])
    if not isinstance(raw_models, list):
        raise ValueError("customModels 必须是数组")
    custom_models: list[dict[str, Any]] = []
    seen_mids: set[str] = set()
    for item in raw_models[:MAX_CUSTOM_MODELS]:
        entry = validate_custom_model(item, valid_pid_set)
        key = entry["id"].casefold()
        if key in seen_mids:
            raise ValueError(f"自定义模型 ID 重复: {entry['id']}")
        seen_mids.add(key)
        custom_models.append(entry)

    return {
        "schemaVersion": 1,
        "splitPolicy": split_policy,
        "providers": providers,
        "customModels": custom_models,
    }


def _atomic_write(path: Path, text: str) -> None:
    review_settings.load_router().atomic_write_text(path, text)


def read_store(root: Path) -> tuple[dict[str, Any], str | None]:
    path = root / STORE_FILE
    try:
        with path.open("rb") as stream:
            data = stream.read(MAX_STORE_BYTES + 1)
        if len(data) > MAX_STORE_BYTES:
            raise ValueError("配置文件超过大小限制")
        parsed = json.loads(data.decode("utf-8-sig"))
        return validate_store(parsed), None
    except FileNotFoundError:
        return default_store(), None
    except (OSError, ValueError, UnicodeDecodeError, RecursionError):
        return default_store(), "自定义模型配置无效或不可读，已回退默认配置。"


def _win_dpapi_transform(data: bytes, *, protect: bool) -> bytes:
    """Encrypt or decrypt bytes via Windows user-scoped DPAPI without external deps."""
    import ctypes
    from ctypes import wintypes

    class _DataBlob(ctypes.Structure):
        _fields_ = [
            ("cbData", wintypes.DWORD),
            ("pbData", ctypes.POINTER(ctypes.c_ubyte)),
        ]

    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    fn = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    if protect:
        fn.argtypes = [
            ctypes.POINTER(_DataBlob),
            wintypes.LPCWSTR,
            ctypes.POINTER(_DataBlob),
            ctypes.c_void_p,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(_DataBlob),
        ]
    else:
        fn.argtypes = [
            ctypes.POINTER(_DataBlob),
            ctypes.c_void_p,
            ctypes.POINTER(_DataBlob),
            ctypes.c_void_p,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(_DataBlob),
        ]
    fn.restype = wintypes.BOOL

    raw_len = len(data)
    in_buf = (ctypes.c_ubyte * max(1, raw_len))()
    if raw_len:
        ctypes.memmove(in_buf, data, raw_len)
    in_blob = _DataBlob(cbData=raw_len, pbData=in_buf)
    out_blob = _DataBlob()
    flags = wintypes.DWORD(0x1)  # CRYPTPROTECT_UI_FORBIDDEN

    if protect:
        ok = fn(ctypes.byref(in_blob), "coding-hub-custom-provider", None, None, None, flags, ctypes.byref(out_blob))
    else:
        ok = fn(ctypes.byref(in_blob), None, None, None, None, flags, ctypes.byref(out_blob))
    if not ok:
        raise ValueError("Windows DPAPI 加解密失败")
    try:
        if not out_blob.pbData or out_blob.cbData <= 0:
            return b""
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            kernel32.LocalFree(ctypes.cast(out_blob.pbData, ctypes.c_void_p))


def _protect_secret(secret: str) -> str:
    raw = secret.encode("utf-8")
    if os.name == "nt":
        protected = _win_dpapi_transform(raw, protect=True)
        return "dpapi:" + base64.b64encode(protected).decode("ascii")
    return "posix0600:" + base64.b64encode(raw).decode("ascii")


def _unprotect_secret(encoded: str) -> str | None:
    if not isinstance(encoded, str) or not encoded:
        return None
    try:
        if encoded.startswith("dpapi:"):
            if os.name != "nt":
                return None
            blob = base64.b64decode(encoded.removeprefix("dpapi:"), validate=True)
            plain = _win_dpapi_transform(blob, protect=False).decode("utf-8")
            return plain.strip() or None
        if encoded.startswith("posix0600:"):
            blob = base64.b64decode(encoded.removeprefix("posix0600:"), validate=True)
            plain = blob.decode("utf-8")
            return plain.strip() or None
    except (ValueError, UnicodeDecodeError, OSError):
        return None
    return None


def _secret_storage_info() -> dict[str, str]:
    if os.name == "nt":
        return {
            "backend": "windows-dpapi",
            "label": "Windows DPAPI 当前用户加密（独立凭据文件，不入仓库与 custom-models.json）",
        }
    return {
        "backend": "posix-0600",
        "label": "独立 0600 仅当前用户可读凭据文件（不入仓库与 custom-models.json）",
    }


def _read_secrets_map(root: Path | None) -> dict[str, str]:
    if root is None:
        return {}
    path = root / SECRETS_FILE
    try:
        if path.is_symlink():
            return {}
        with path.open("rb") as stream:
            data = stream.read(MAX_SECRETS_BYTES + 1)
        if len(data) > MAX_SECRETS_BYTES:
            return {}
        parsed = json.loads(data.decode("utf-8-sig"))
    except (OSError, ValueError, UnicodeDecodeError, RecursionError):
        return {}
    raw_secrets = parsed.get("secrets") if isinstance(parsed, dict) else None
    if not isinstance(raw_secrets, dict):
        return {}
    clean: dict[str, str] = {}
    for key, val in raw_secrets.items():
        if isinstance(key, str) and PROVIDER_ID_RE.fullmatch(key.strip()) and isinstance(val, str) and val:
            clean[key.strip()] = val
    return clean


def _write_secrets_map(root: Path, secrets_map: dict[str, str]) -> None:
    target = root / SECRETS_FILE
    if target.is_symlink():
        raise ValueError("凭据文件不允许为符号链接")
    if not secrets_map:
        if target.exists():
            target.unlink(missing_ok=True)
        return
    root.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"schemaVersion": 1, "secrets": secrets_map}, ensure_ascii=False, indent=2) + "\n"
    raw = payload.encode("utf-8")
    if len(raw) > MAX_SECRETS_BYTES:
        raise ValueError("加密凭据文件超过大小限制")
    tmp = root / f".{SECRETS_FILE}.{os.getpid()}.{time.time_ns()}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    try:
        fd = os.open(str(tmp), flags, 0o600)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(raw)
                stream.flush()
                try:
                    os.fsync(stream.fileno())
                except OSError:
                    pass
        except Exception:
            raise
        if os.name != "nt":
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
        os.replace(tmp, target)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _resolve_vault_secret(root: Path | None, provider_id: str | None) -> str | None:
    if root is None or not isinstance(provider_id, str) or not provider_id.strip():
        return None
    secrets_map = _read_secrets_map(root)
    if not secrets_map:
        return None
    target_folded = provider_id.strip().casefold()
    for pid, encoded in secrets_map.items():
        if pid.casefold() == target_folded:
            return _unprotect_secret(encoded)
    return None


def saved_secret_ids(root: Path | None) -> set[str]:
    secrets_map = _read_secrets_map(root)
    out: set[str] = set()
    for pid, encoded in secrets_map.items():
        if _unprotect_secret(encoded):
            out.add(pid)
    return out


def has_saved_secret(root: Path | None, provider_id: str | None) -> bool:
    return _resolve_vault_secret(root, provider_id) is not None


def save_provider_secret(root: Path, provider_id: str, api_key: str) -> bool:
    """Encrypt and store a custom provider API key outside custom-models.json."""
    pid = validate_provider_id(provider_id)
    if not isinstance(api_key, str):
        raise ValueError("API 密钥必须是字符串")
    secret = api_key.strip()
    if not secret:
        delete_provider_secret(root, pid)
        return False
    if len(secret) > MAX_SECRET_LEN or CONTROL_RE.search(secret):
        raise ValueError("API 密钥长度或字符不合法")
    secrets_map = _read_secrets_map(root)
    folded = pid.casefold()
    next_map = {k: v for k, v in secrets_map.items() if k.casefold() != folded}
    next_map[pid] = _protect_secret(secret)
    _write_secrets_map(root, next_map)
    return True


def delete_provider_secret(root: Path, provider_id: str) -> bool:
    pid = validate_provider_id(provider_id)
    secrets_map = _read_secrets_map(root)
    if not secrets_map:
        return False
    folded = pid.casefold()
    next_map = {k: v for k, v in secrets_map.items() if k.casefold() != folded}
    if len(next_map) == len(secrets_map):
        return False
    _write_secrets_map(root, next_map)
    return True


def prune_provider_secrets(root: Path, valid_provider_ids: set[str]) -> bool:
    target = root / SECRETS_FILE
    if not target.exists() or target.is_symlink():
        return False
    secrets_map = _read_secrets_map(root)
    if not secrets_map:
        return False
    valid_folded = {pid.casefold() for pid in valid_provider_ids if isinstance(pid, str) and pid}
    next_map = {k: v for k, v in secrets_map.items() if k.casefold() in valid_folded}
    if len(next_map) == len(secrets_map):
        return False
    _write_secrets_map(root, next_map)
    return True


def save_store(root: Path, payload: Any) -> dict[str, Any]:
    validated = validate_store(payload)
    _atomic_write(root / STORE_FILE, json.dumps(validated, ensure_ascii=False, indent=2) + "\n")
    prune_provider_secrets(root, {p["id"] for p in validated.get("providers", [])})
    return validated


def _sanitize_powertools_entry(raw: Any) -> tuple[dict[str, Any], str] | None:
    if not isinstance(raw, dict):
        return None
    raw_id = raw.get("id")
    if not isinstance(raw_id, str) or not PROVIDER_ID_RE.fullmatch(raw_id.strip()):
        return None
    pid = raw_id.strip()
    protocol = str(raw.get("protocol") or "openai").strip().lower()
    if protocol not in SUPPORTED_PROTOCOLS:
        return None
    try:
        base_url = validate_base_url(raw.get("baseUrl"), protocol)
    except ValueError:
        return None
    name = str(raw.get("name") or pid).strip()[:80] or pid
    if CONTROL_RE.search(name) or review_settings.CREDENTIAL_ID.search(name):
        name = pid
    raw_models = raw.get("models") if isinstance(raw.get("models"), list) else []
    models = []
    seen = set()
    for item in raw_models:
        if not isinstance(item, str):
            continue
        cleaned = item.strip()
        if not cleaned or not review_settings.safe_model_id(cleaned):
            continue
        if cleaned.casefold() in seen:
            continue
        seen.add(cleaned.casefold())
        models.append(cleaned)
        if len(models) >= MAX_MODELS_PER_PROVIDER:
            break
    raw_meta = raw.get("modelMeta") if isinstance(raw.get("modelMeta"), dict) else {}
    safe_meta: dict[str, dict[str, Any]] = {}
    for m in models:
        meta_entry = raw_meta.get(m)
        if not isinstance(meta_entry, dict):
            continue
        parsed_meta: dict[str, Any] = {}
        cw = meta_entry.get("contextWindow") or meta_entry.get("maxContextTokens")
        if isinstance(cw, int) and not isinstance(cw, bool) and 1024 <= cw <= 10_000_000:
            parsed_meta["contextWindow"] = cw
        mo = meta_entry.get("maxOutputTokens")
        if isinstance(mo, int) and not isinstance(mo, bool) and 64 <= mo <= 1_000_000:
            parsed_meta["maxOutputTokens"] = mo
        if parsed_meta:
            safe_meta[m] = parsed_meta
    api_key = raw.get("apiKey")
    secret = api_key.strip() if isinstance(api_key, str) else ""
    provider_doc = {
        "id": pid,
        "name": name,
        "source": "powertools",
        "powertoolsProviderId": pid,
        "protocol": protocol,
        "baseUrl": base_url,
        "tokenEnv": None,
        "hasApiKey": bool(secret),
        "enabled": True,
        "models": models,
        "modelMapping": {},
        "modelMeta": safe_meta,
        "defaultContextWindow": None,
        "defaultSupportsTools": True,
    }
    return provider_doc, secret


def _read_powertools_raw(path: Path | None = None) -> tuple[list[tuple[dict[str, Any], str]], Path, str | None]:
    target = path or powertools_providers_path()
    if not target.is_file():
        return [], target, None
    try:
        with target.open("rb") as stream:
            data = stream.read(MAX_STORE_BYTES + 1)
        if len(data) > MAX_STORE_BYTES:
            return [], target, "Powertools 配置文件过大"
        parsed = json.loads(data.decode("utf-8-sig"))
        raw_list = parsed if isinstance(parsed, list) else parsed.get("providers") if isinstance(parsed, dict) else []
        if not isinstance(raw_list, list):
            return [], target, "Powertools 供应商格式无效"
        entries = []
        for item in raw_list:
            clean = _sanitize_powertools_entry(item)
            if clean is not None:
                entries.append(clean)
        return entries, target, None
    except (OSError, ValueError, UnicodeDecodeError):
        return [], target, "Powertools 供应商配置读取失败"


def inspect_powertools(path: Path | None = None) -> dict[str, Any]:
    entries, target, error = _read_powertools_raw(path)
    return {
        "available": target.is_file() and error is None,
        "path": str(target),
        "error": error,
        "providers": [doc for doc, _ in entries],
    }


def sync_powertools(root: Path, *, powertools_path: Path | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    current, _ = read_store(root)
    pt_info = inspect_powertools(powertools_path)
    if pt_info.get("error"):
        raise ValueError(pt_info["error"])
    existing_by_pt = {
        p.get("powertoolsProviderId") or p["id"]: p
        for p in current["providers"]
        if p.get("source") == "powertools"
    }
    incoming_folded = {
        str(p.get("id") or "").casefold(): p.get("powertoolsProviderId") or p.get("id")
        for p in pt_info["providers"]
    }
    manual: list[dict[str, Any]] = []
    manual_collided: dict[str, dict[str, Any]] = {}
    for p in current["providers"]:
        if p.get("source") == "powertools":
            continue
        folded = str(p.get("id") or "").casefold()
        if folded in incoming_folded:
            manual_collided[incoming_folded[folded]] = p
        else:
            manual.append(p)
    synced: list[dict[str, Any]] = []
    for incoming in pt_info["providers"]:
        prev = existing_by_pt.get(incoming["powertoolsProviderId"]) or manual_collided.get(incoming["powertoolsProviderId"])
        merged = dict(incoming)
        if prev is not None:
            merged["enabled"] = prev.get("enabled", True)
            merged["modelMapping"] = prev.get("modelMapping", {})
            merged["tokenEnv"] = prev.get("tokenEnv")
            merged["defaultContextWindow"] = prev.get("defaultContextWindow")
            merged["defaultSupportsTools"] = prev.get("defaultSupportsTools", True)
            # Preserve per-model user overrides while accepting fresh Powertools meta.
            merged_meta = dict(incoming.get("modelMeta") or {})
            for mk, mv in (prev.get("modelMeta") or {}).items():
                if mk in merged_meta:
                    merged_meta[mk] = {**merged_meta[mk], **mv}
                elif mk in merged["models"] or mk in merged["modelMapping"]:
                    merged_meta[mk] = mv
            merged["modelMeta"] = merged_meta
        synced.append(merged)

    renamed_pids = {
        str(prev.get("id")).casefold(): next_id
        for next_id, prev in manual_collided.items()
        if prev.get("id")
    }
    next_custom_models = [
        {**cm, "providerId": renamed_pids[str(cm.get("providerId") or "").casefold()]}
        if isinstance(cm, dict) and str(cm.get("providerId") or "").casefold() in renamed_pids
        else cm
        for cm in (current.get("customModels") or [])
    ]
    next_payload = {
        **current,
        "providers": [*manual, *synced][:MAX_PROVIDERS],
        "customModels": next_custom_models,
    }
    saved = save_store(root, next_payload)
    return saved, {
        "syncedProviders": len(synced),
        "syncedModels": sum(len(p["models"]) for p in synced),
        "powertools": pt_info,
    }


def resolve_provider_secret(
    provider: dict[str, Any],
    *,
    state_dir: Path | None = None,
    powertools_path: Path | None = None,
) -> str | None:
    """Resolve an execution token in memory without persisting or echoing secrets."""
    token_env = provider.get("tokenEnv")
    if isinstance(token_env, str) and token_env:
        val = os.environ.get(token_env)
        if val and val.strip():
            return val.strip()
    vault_secret = _resolve_vault_secret(state_dir, provider.get("id"))
    if vault_secret:
        return vault_secret
    if provider.get("source") == "powertools" and provider.get("powertoolsProviderId"):
        entries, _, _ = _read_powertools_raw(powertools_path)
        target_id = provider["powertoolsProviderId"]
        for doc, secret in entries:
            if doc["powertoolsProviderId"] == target_id and secret:
                return secret
    return None


def build_host_native_entries(
    *,
    state_dir: Path | None = None,
    include_external_hosts: bool | None = None,
) -> list[dict[str, Any]]:
    use_external = (state_dir is not None) if include_external_hosts is None else include_external_hosts
    if use_external:
        return [dict(item) for item in host_models.discover_active(state_dir=state_dir)["models"]]
    return [dict(item) for item in HOST_NATIVE_MODELS]


def build_custom_catalog_entries(
    store: dict[str, Any],
    existing_folded_names: set[str],
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]], dict[str, str]]:
    """Build candidate descriptors and alias map for custom providers and standalone models."""
    entries: list[dict[str, Any]] = []
    providers_by_id: dict[str, dict[str, Any]] = {}
    alias_to_key: dict[str, str] = {}
    claimed_folded = set(existing_folded_names)

    for prov in store.get("providers", []):
        if not prov.get("enabled", True):
            continue
        pid = prov["id"]
        providers_by_id[pid] = prov
        default_ctx = prov.get("defaultContextWindow") or 200000
        default_tools = True if prov.get("defaultSupportsTools") is None else bool(prov["defaultSupportsTools"])
        meta_map = prov.get("modelMeta") or {}
        mapping = prov.get("modelMapping") or {}

        def add_entry(public_name: str, upstream_model: str, *, mapped: bool) -> None:
            folded = public_name.casefold()
            qual = f"{pid}::{public_name}"
            if folded not in claimed_folded:
                key = public_name
                claimed_folded.add(folded)
            else:
                key = qual
            alias_to_key[qual.casefold()] = key
            alias_to_key.setdefault(folded, key)

            meta = meta_map.get(public_name) or meta_map.get(upstream_model) or {}
            ctx = meta.get("contextWindow") or default_ctx
            max_out = meta.get("maxOutputTokens")
            inputs = tuple(meta.get("inputModalities") or ("text", "image"))
            supports_tools = meta.get("supportsTools") if "supportsTools" in meta else default_tools
            reasoning = tuple(meta.get("reasoningLevels") or ())
            entries.append(
                {
                    "key": key,
                    "qualifiedId": qual,
                    "displayName": public_name,
                    "upstreamModel": upstream_model,
                    "providerId": pid,
                    "providerName": prov.get("name", pid),
                    "protocol": prov.get("protocol", "openai"),
                    "pool": "custom",
                    "channel": f"custom:{pid}",
                    "executionTransport": "http-api",
                    "contextWindow": ctx,
                    "maxOutputTokens": max_out,
                    "inputModalities": inputs,
                    "supportsTools": supports_tools,
                    "reasoningLevels": reasoning,
                    "source": f"custom:{prov.get('source', 'manual')}" + ("+mapping" if mapped else ""),
                    "roles": (),
                }
            )

        for model_name in prov.get("models", []):
            mapped_target = mapping.get(model_name, model_name)
            add_entry(model_name, mapped_target, mapped=(mapped_target != model_name))
        for alias_name, target_name in mapping.items():
            if any(m.casefold() == alias_name.casefold() for m in prov.get("models", [])):
                continue
            add_entry(alias_name, target_name, mapped=True)

    for item in store.get("customModels", []):
        if not item.get("enabled", True):
            continue
        pid = item["providerId"]
        prov = providers_by_id.get(pid)
        if prov is None:
            continue
        key = item["id"]
        if key.casefold() in claimed_folded:
            key = f"{pid}::{item['id']}"
        claimed_folded.add(key.casefold())
        alias_to_key[item["id"].casefold()] = key
        alias_to_key[f"{pid}::{item['id']}".casefold()] = key
        entries.append(
            {
                "key": key,
                "qualifiedId": f"{pid}::{item['id']}",
                "displayName": item.get("displayName") or item["id"],
                "upstreamModel": item.get("targetModel") or item["id"],
                "providerId": pid,
                "providerName": prov.get("name", pid),
                "protocol": prov.get("protocol", "openai"),
                "pool": item.get("pool", "custom"),
                "channel": f"custom:{pid}" if item.get("pool", "custom") == "custom" else f"local-custom:{pid}",
                "executionTransport": "http-api",
                "contextWindow": item.get("contextWindow") or 128000,
                "maxOutputTokens": item.get("maxOutputTokens"),
                "inputModalities": tuple(item.get("inputModalities") or ("text",)),
                "supportsTools": item.get("supportsTools", True),
                "reasoningLevels": (),
                "source": "custom:entry",
                "roles": tuple(item.get("roles") or ()),
            }
        )

    return entries, providers_by_id, alias_to_key


def pools_summary(models_map: dict[str, Any], store: dict[str, Any]) -> dict[str, Any]:
    custom_items: list[dict[str, Any]] = []
    local_gateway_items: list[dict[str, Any]] = []
    host_native_items: list[dict[str, Any]] = []
    for name, model in models_map.items():
        if getattr(model, "is_image_generation_model", False):
            continue
        pool = getattr(model, "pool", "local")
        channel = getattr(model, "channel", "local-gateway")
        transport = getattr(model, "execution_transport", "http-api")
        row = {
            "id": name,
            "pool": pool,
            "channel": channel,
            "protocol": getattr(model, "protocol", "openai-responses"),
            "upstreamModel": getattr(model, "upstream_model", None) or name,
            "providerId": getattr(model, "provider_id", None),
            "contextWindow": getattr(model, "context_window", None),
            "executionTransport": transport,
            "availability": getattr(model, "availability", "unknown"),
        }
        display_name = getattr(model, "specialty", None) or None
        if channel == "host-native":
            inferred_host = getattr(model, "host", None)
            if not inferred_host:
                for candidate_host in host_models.SUPPORTED_HOSTS:
                    if name.startswith(f"host-native/{candidate_host}/"):
                        inferred_host = candidate_host
                        break
            inferred_host = inferred_host or "antigravity"
            row["host"] = inferred_host
            row["hostName"] = getattr(model, "host_name", None) or host_models.HOST_LABELS.get(inferred_host, inferred_host)
            row["hostShortLabel"] = host_models.HOST_SHORT_LABELS.get(inferred_host, row["hostName"])
            if getattr(model, "model_source", None):
                row["modelSource"] = model.model_source
            meta = next((item for item in HOST_NATIVE_MODELS if item["id"] == name), None)
            if meta:
                row["displayName"] = meta["displayName"]
                row["hostQuotaGroups"] = list(meta.get("hostQuotaGroups") or ())
                row["clientModels"] = list(meta.get("clientModels") or ())
            elif display_name:
                row["displayName"] = display_name
        elif display_name:
            row["displayName"] = display_name
        if channel == "host-native" or transport == "host-subagent":
            host_native_items.append(row)
        elif pool == "custom":
            custom_items.append(row)
        else:
            local_gateway_items.append(row)
    return {
        "custom": custom_items,
        "localGateway": local_gateway_items,
        "hostNative": host_native_items,
        "counts": {
            "custom": len(custom_items),
            "localGateway": len(local_gateway_items),
            "hostNative": len(host_native_items),
            "localTotal": len(local_gateway_items) + len(host_native_items),
        },
        "splitPolicy": store.get("splitPolicy") or default_split_policy(),
    }


def _enrich_store_credential_status(root: Path, store: dict[str, Any]) -> dict[str, Any]:
    """Attach read-only secret availability metadata without exposing secret values."""
    vault_folded = {pid.casefold() for pid in saved_secret_ids(root)}
    enriched_providers: list[dict[str, Any]] = []
    for prov in store.get("providers") or []:
        if not isinstance(prov, dict):
            continue
        item = dict(prov)
        pid = str(item.get("id") or "")
        has_local = pid.casefold() in vault_folded
        token_env = item.get("tokenEnv")
        has_env = bool(isinstance(token_env, str) and token_env and os.environ.get(token_env, "").strip())
        has_pt = item.get("source") == "powertools" and bool(item.get("hasApiKey"))
        if has_local:
            cred_src = "local-vault"
        elif has_pt:
            cred_src = "powertools"
        elif has_env:
            cred_src = "env"
        elif token_env:
            cred_src = "env-missing"
        else:
            cred_src = "none"
        item["hasLocalSecret"] = has_local
        item["hasEnvSecret"] = has_env
        item["hasApiKey"] = bool(item.get("hasApiKey") or has_local)
        item["credentialSource"] = cred_src
        enriched_providers.append(item)
    return {
        **store,
        "providers": enriched_providers,
    }


def document(
    root: Path,
    *,
    store: dict[str, Any] | None = None,
    error: str | None = None,
    models_map: dict[str, Any] | None = None,
    powertools_path: Path | None = None,
    quota_summary: dict[str, Any] | None = None,
    catalog_info: dict[str, Any] | None = None,
    host_models_doc: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if store is None:
        store, read_err = read_store(root)
        error = error or read_err
    enriched_store = _enrich_store_credential_status(root, store)
    pt = inspect_powertools(powertools_path)
    if models_map is None:
        models_map = {}
    summary = pools_summary(models_map, enriched_store)
    if host_models_doc is None:
        host_models_doc = host_models.discover_active(state_dir=root)
    doc: dict[str, Any] = {
        "store": enriched_store,
        "powertools": pt,
        "secretStorage": _secret_storage_info(),
        "pools": summary,
        "hostModels": host_models_doc,
        "roles": list(KNOWN_ROLES),
        "protocols": list(SUPPORTED_PROTOCOLS),
        "poolChoices": list(POOL_CHOICES),
        "error": error,
    }
    if quota_summary is not None:
        doc["quotaSummary"] = quota_summary
    if catalog_info is not None:
        doc["catalogInfo"] = catalog_info
    return doc


def _extract_openai_chat_text(payload: Any) -> tuple[str | None, str | None]:
    if not isinstance(payload, dict):
        return None, "empty_output"
    if payload.get("error") is not None:
        return None, "response_error"
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        return None, "empty_output"
    first = choices[0] if isinstance(choices[0], dict) else {}
    finish_reason = first.get("finish_reason")
    if finish_reason == "length":
        return None, "max_output_tokens"
    if finish_reason == "content_filter":
        return None, "content_filter"
    message = first.get("message") if isinstance(first.get("message"), dict) else {}
    content = message.get("content")
    if isinstance(content, str) and content.strip():
        return content.strip(), None
    if isinstance(content, list):
        parts = [
            str(part.get("text", "")).strip()
            for part in content
            if isinstance(part, dict) and part.get("type") in (None, "text", "output_text")
        ]
        joined = "\n\n".join(p for p in parts if p)
        if joined:
            return joined, None
    return None, "empty_output"


def _extract_anthropic_text(payload: Any) -> tuple[str | None, str | None]:
    if not isinstance(payload, dict):
        return None, "empty_output"
    if payload.get("type") == "error" or payload.get("error") is not None:
        return None, "response_error"
    if payload.get("stop_reason") == "max_tokens":
        return None, "max_output_tokens"
    blocks = payload.get("content")
    if not isinstance(blocks, list):
        return None, "empty_output"
    chunks = [
        str(block.get("text", "")).strip()
        for block in blocks
        if isinstance(block, dict) and block.get("type") == "text"
    ]
    joined = "\n\n".join(c for c in chunks if c)
    return (joined, None) if joined else (None, "empty_output")


def _extract_gemini_text(payload: Any) -> tuple[str | None, str | None]:
    if not isinstance(payload, dict):
        return None, "empty_output"
    if payload.get("error") is not None:
        return None, "response_error"
    candidates = payload.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        return None, "empty_output"
    first = candidates[0] if isinstance(candidates[0], dict) else {}
    if first.get("finishReason") == "MAX_TOKENS":
        return None, "max_output_tokens"
    parts = ((first.get("content") or {}).get("parts")) if isinstance(first.get("content"), dict) else None
    if not isinstance(parts, list):
        return None, "empty_output"
    chunks = [str(p.get("text", "")).strip() for p in parts if isinstance(p, dict) and isinstance(p.get("text"), str)]
    joined = "\n\n".join(c for c in chunks if c)
    return (joined, None) if joined else (None, "empty_output")


def _mask_secret_text(text: str, secret: str | None, router_module: Any) -> str:
    redacted = router_module.redact_text(str(text or ""))
    redacted = re.sub(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", "<email>", redacted)
    if isinstance(secret, str) and len(secret) >= 4 and secret in redacted:
        redacted = redacted.replace(secret, "<redacted>")
    return redacted


def _extract_safe_error_detail(err_text: str, secret: str | None, router_module: Any) -> str | None:
    """Extract a bounded, sanitized upstream error message from a JSON error body."""
    if not err_text:
        return None
    raw_detail = ""
    try:
        parsed = json.loads(err_text)
    except json.JSONDecodeError:
        parsed = None
    if isinstance(parsed, dict):
        err_obj = parsed.get("error")
        if isinstance(err_obj, dict):
            raw_detail = str(err_obj.get("message") or err_obj.get("detail") or "").strip()
        elif isinstance(err_obj, str):
            raw_detail = err_obj.strip()
        if not raw_detail:
            raw_detail = str(parsed.get("message") or parsed.get("detail") or "").strip()
    if not raw_detail:
        return None
    cleaned = CONTROL_RE.sub(" ", raw_detail)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    cleaned = _mask_secret_text(cleaned, secret, router_module)
    if len(cleaned) > 180:
        cleaned = cleaned[:177].rstrip() + "..."
    return cleaned or None


def _pick_probe_candidates(models: list[str], *, limit: int = 4) -> list[str]:
    """Choose prioritized text/chat probe candidates, skipping non-chat/preview models first."""
    if not models:
        return []
    skip_tokens = ("image", "embedding", "whisper", "tts", "moderation", "rerank", "audio", "codex-auto-review")
    preferred_prefixes = ("gpt-", "codex", "claude-", "gemini-", "deepseek-", "kimi-", "glm-", "qwen-")

    def family_bucket(mid: str) -> int:
        low = mid.lower()
        for idx, prefix in enumerate(preferred_prefixes):
            if low.startswith(prefix) or (prefix == "codex" and "codex" in low):
                return idx
        return len(preferred_prefixes)

    eligible = [m for m in models if not any(tok in m.lower() for tok in skip_tokens)]
    if not eligible:
        eligible = list(models)

    scored = sorted(
        enumerate(eligible),
        key=lambda item: (
            1 if ("preview" in item[1].lower() or "-free" in item[1].lower()) else 0,
            family_bucket(item[1]),
            item[0],
        ),
    )
    selected: list[str] = []
    seen_families: set[int] = set()
    # First pick one candidate per model family so one broken alias doesn't stall the probe.
    for _, mid in scored:
        fam = family_bucket(mid)
        if fam not in seen_families:
            seen_families.add(fam)
            selected.append(mid)
            if len(selected) >= limit:
                return selected
    for _, mid in scored:
        if mid not in selected:
            selected.append(mid)
            if len(selected) >= limit:
                break
    return selected


def _pick_probe_model(models: list[str]) -> str | None:
    candidates = _pick_probe_candidates(models, limit=1)
    return candidates[0] if candidates else None


def _protocol_endpoint_suffix(protocol: str) -> str:
    return {
        "openai": "/chat/completions",
        "openai-responses": "/responses",
        "anthropic": "/messages",
        "gemini": ":generateContent",
    }.get(str(protocol or "openai").lower(), "/chat/completions")


def _build_auth_headers(protocol: str, token: str | None) -> dict[str, str]:
    headers: dict[str, str] = {"User-Agent": "coding-hub-custom-router/1"}
    if not token:
        return headers
    proto = str(protocol or "openai").lower()
    if proto in {"openai", "openai-responses"}:
        headers["Authorization"] = f"Bearer {token}"
    elif proto == "anthropic":
        headers["x-api-key"] = token
        headers["anthropic-version"] = "2023-06-01"
    elif proto == "gemini":
        headers["x-goog-api-key"] = token
    return headers


def _request_json(
    method: str,
    url: str,
    payload: dict[str, Any] | None,
    headers: dict[str, str],
    *,
    timeout: float,
    router_module: Any,
    secret: str | None = None,
) -> Any:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req_headers = {"Accept": "application/json", **headers}
    if payload is not None:
        req_headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(2 * 1024 * 1024)
    except urllib.error.HTTPError as exc:
        retry_after = exc.headers.get("Retry-After") if exc.headers else None
        error_code = None
        error_detail = None
        context_exceeded = False
        try:
            err_body = exc.read(65536)
        except (OSError, ValueError):
            err_body = b""
        if err_body:
            err_text = err_body.decode("utf-8", errors="ignore")
            context_exceeded = bool(router_module.CONTEXT_ERROR_PATTERN.search(err_text))
            match = re.search(r'"(?:code|type|error_code)"\s*:\s*"([^"]{1,80})"', err_text)
            if match and router_module.SAFE_ERROR_CODE_PATTERN.fullmatch(match.group(1).strip()):
                error_code = match.group(1).strip()
            error_detail = _extract_safe_error_detail(err_text, secret, router_module)
        msg = f"HTTP {exc.code}" + (f" ({error_code})" if error_code else "") + (f": {error_detail}" if error_detail else "")
        raise router_module.ApiRequestError(
            msg,
            status=exc.code,
            retry_after=retry_after,
            error_code=error_code,
            context_exceeded=context_exceeded,
        ) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        reason_value = getattr(exc, "reason", exc)
        network_timeout = isinstance(reason_value, (TimeoutError, socket.timeout)) or "timed out" in str(reason_value).lower()
        reason = _mask_secret_text(str(reason_value), secret, router_module)[:240]
        raise router_module.ApiRequestError(
            "网络超时" if network_timeout else f"网络错误: {reason}",
            network_timeout=network_timeout,
        ) from exc
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise router_module.ApiRequestError("API 返回了非 JSON 响应") from exc


def _resolve_transient_provider_input(
    root: Path,
    raw_input: Any,
    *,
    powertools_path: Path | None = None,
) -> tuple[dict[str, Any], str | None, str, str | None, bool]:
    """Validate ephemeral form/provider params and resolve credential in memory only."""
    if not isinstance(raw_input, dict):
        raise ValueError("请求参数必须是 JSON 对象")

    store, _ = read_store(root)
    saved_map = {p["id"].casefold(): p for p in store.get("providers", [])}
    ref_id_raw = raw_input.get("providerId") or raw_input.get("id")
    saved_provider = None
    if isinstance(ref_id_raw, str) and ref_id_raw.strip():
        ref_id = validate_provider_id(ref_id_raw)
        saved_provider = saved_map.get(ref_id.casefold())

    raw_protocol = raw_input.get("protocol") or (saved_provider or {}).get("protocol") or "openai"
    protocol = str(raw_protocol).strip().lower()
    if protocol not in SUPPORTED_PROTOCOLS:
        raise ValueError(f"不支持的协议: {protocol}")

    raw_base_url = raw_input.get("baseUrl")
    if (raw_base_url is None or (isinstance(raw_base_url, str) and not raw_base_url.strip())) and saved_provider is not None:
        raw_base_url = saved_provider.get("baseUrl")
    base_url = validate_base_url(raw_base_url, protocol)

    token_env = validate_token_env(raw_input.get("tokenEnv")) if "tokenEnv" in raw_input else (
        saved_provider.get("tokenEnv") if saved_provider else None
    )
    transient_raw = raw_input.get("apiKey")
    if transient_raw is not None and not isinstance(transient_raw, str):
        raise ValueError("临时测试密钥必须是字符串")
    transient_key = transient_raw.strip() if isinstance(transient_raw, str) and transient_raw.strip() else None
    if transient_key is not None and (len(transient_key) > 512 or CONTROL_RE.search(transient_key)):
        raise ValueError("临时测试密钥格式不合法")

    candidate_model = raw_input.get("model")
    if candidate_model is not None and not isinstance(candidate_model, str):
        raise ValueError("测试模型 ID 必须是字符串")
    chosen_model = candidate_model.strip() if isinstance(candidate_model, str) and candidate_model.strip() else None
    if chosen_model and not review_settings.safe_model_id(chosen_model):
        raise ValueError("测试模型 ID 格式不合法或包含敏感特征")

    raw_models = raw_input.get("models")
    form_models: list[str] = []
    if isinstance(raw_models, list):
        form_models = _validate_models_list(raw_models)
    elif isinstance(raw_models, str) and raw_models.strip():
        form_models = _validate_models_list([item.strip() for item in re.split(r"[\r\n,]+", raw_models) if item.strip()])
    elif saved_provider is not None:
        form_models = list(saved_provider.get("models") or [])

    if not chosen_model and len(form_models) == 1:
        chosen_model = form_models[0]

    temp_provider = {
        "id": saved_provider["id"] if saved_provider else (ref_id_raw.strip() if isinstance(ref_id_raw, str) and ref_id_raw.strip() else "ephemeral"),
        "name": (saved_provider or {}).get("name") or "ephemeral",
        "source": (saved_provider or {}).get("source") or "manual",
        "powertoolsProviderId": (saved_provider or {}).get("powertoolsProviderId"),
        "protocol": protocol,
        "baseUrl": base_url,
        "tokenEnv": token_env,
        "models": form_models,
        "modelMapping": (saved_provider or {}).get("modelMapping") or {},
    }

    secret: str | None = None
    cred_source = "none"
    if transient_key:
        secret = transient_key
        cred_source = "inline"
    elif token_env and os.environ.get(token_env, "").strip():
        secret = os.environ.get(token_env, "").strip()
        cred_source = f"env:{token_env}"
    elif saved_provider is not None:
        resolved = resolve_provider_secret(saved_provider, state_dir=root, powertools_path=powertools_path)
        if resolved:
            secret = resolved
            if has_saved_secret(root, saved_provider.get("id")):
                cred_source = "local-vault"
            elif saved_provider.get("source") == "powertools":
                cred_source = "powertools"
            else:
                cred_source = "saved"
        elif token_env:
            cred_source = f"env:{token_env}:missing"
    elif token_env:
        cred_source = f"env:{token_env}:missing"

    probe_flag = True if raw_input.get("probe") is None else bool(raw_input.get("probe"))
    return temp_provider, secret, cred_source, chosen_model, probe_flag


def fetch_provider_models(
    root: Path,
    raw_input: Any,
    *,
    timeout: float = 8.0,
    powertools_path: Path | None = None,
    router_module: Any = None,
) -> dict[str, Any]:
    """Fetch and sanitize upstream model list for a manual or saved custom provider."""
    router = router_module or review_settings.load_router()
    provider, secret, cred_source, _, _ = _resolve_transient_provider_input(
        root, raw_input, powertools_path=powertools_path
    )
    protocol = provider["protocol"]
    base_url = provider["baseUrl"].rstrip("/")
    if cred_source.endswith(":missing"):
        env_name = provider.get("tokenEnv")
        return {
            "ok": False,
            "protocol": protocol,
            "baseUrl": base_url,
            "credentialSource": cred_source,
            "httpStatus": 401,
            "latencyMs": 0,
            "count": 0,
            "models": [],
            "modelMeta": {},
            "error": f"环境变量 {env_name} 未设置；请在「API 密钥」框填入并勾选保存，或设置系统环境变量后重试。",
        }

    headers = _build_auth_headers(protocol, secret)
    models_url = f"{base_url}/models"
    started = time.monotonic()
    try:
        payload = _request_json(
            "GET", models_url, None, headers, timeout=timeout, router_module=router, secret=secret
        )
        latency_ms = max(0, int(round((time.monotonic() - started) * 1000)))
        raw_items = router.extract_model_items(payload)
    except (router.ApiRequestError, router.RouterError) as exc:
        latency_ms = max(0, int(round((time.monotonic() - started) * 1000)))
        status_val = getattr(exc, "status", None)
        return {
            "ok": False,
            "protocol": protocol,
            "baseUrl": base_url,
            "credentialSource": cred_source,
            "httpStatus": status_val,
            "latencyMs": latency_ms,
            "count": 0,
            "models": [],
            "modelMeta": {},
            "error": _mask_secret_text(str(exc), secret, router),
        }

    models: list[str] = []
    seen: set[str] = set()
    model_meta: dict[str, dict[str, Any]] = {}
    for item in raw_items:
        mid = router.model_id(item)
        if not mid:
            continue
        if protocol == "gemini" and mid.startswith("models/"):
            mid = mid.removeprefix("models/")
        if not review_settings.safe_model_id(mid) or review_settings.CREDENTIAL_ID.search(mid):
            continue
        folded = mid.casefold()
        if folded in seen:
            continue
        seen.add(folded)
        models.append(mid)
        if isinstance(item, dict):
            meta_entry: dict[str, Any] = {}
            cw = router.first_int(item, "context_window", "max_context_window", "context_length", "max_input_tokens", "inputTokenLimit")
            if cw and 1024 <= cw <= 10_000_000:
                meta_entry["contextWindow"] = cw
            mo = router.first_int(item, "max_output_tokens", "outputTokenLimit", "max_tokens")
            if mo and 64 <= mo <= 1_000_000:
                meta_entry["maxOutputTokens"] = mo
            if meta_entry:
                model_meta[mid] = meta_entry
        if len(models) >= MAX_MODELS_PER_PROVIDER:
            break

    return {
        "ok": True,
        "protocol": protocol,
        "baseUrl": base_url,
        "credentialSource": cred_source,
        "httpStatus": 200,
        "latencyMs": latency_ms,
        "count": len(models),
        "models": models,
        "modelMeta": model_meta,
        "message": f"已从上游拉取 {len(models)} 个模型（耗时 {latency_ms} ms）。" if models else "连接成功，但上游 /models 未返回可用模型 ID。",
    }


def test_provider_connection(
    root: Path,
    raw_input: Any,
    *,
    timeout: float = 8.0,
    probe_timeout: float = 10.0,
    powertools_path: Path | None = None,
    router_module: Any = None,
) -> dict[str, Any]:
    """Verify upstream reachability, auth, /models discovery, and optional minimal inference."""
    router = router_module or review_settings.load_router()
    provider, secret, cred_source, chosen_model, probe_flag = _resolve_transient_provider_input(
        root, raw_input, powertools_path=powertools_path
    )
    protocol = provider["protocol"]
    base_url = provider["baseUrl"].rstrip("/")
    if cred_source.endswith(":missing"):
        env_name = provider.get("tokenEnv")
        return {
            "ok": False,
            "protocol": protocol,
            "baseUrl": base_url,
            "credentialSource": cred_source,
            "httpStatus": 401,
            "latencyMs": 0,
            "modelsCount": 0,
            "modelsPreview": [],
            "testedModel": chosen_model,
            "inferenceOk": None,
            "error": f"环境变量 {env_name} 未设置；请在「API 密钥」框填入并勾选保存，或设置系统环境变量后重试。",
        }

    models_res = fetch_provider_models(
        root, raw_input, timeout=timeout, powertools_path=powertools_path, router_module=router
    )
    models_ok = bool(models_res.get("ok"))
    discovered = list(models_res.get("models") or [])
    candidate_pool = discovered or list(provider.get("models") or [])
    probe_candidates = [chosen_model] if chosen_model else _pick_probe_candidates(candidate_pool, limit=4)
    test_model = probe_candidates[0] if probe_candidates else None
    endpoint = _protocol_endpoint_suffix(protocol)

    # Return early if /models failed cleanly unless gateway lacks /models (404/405) and user named a model to probe.
    models_status = models_res.get("httpStatus")
    if not models_ok and not (probe_flag and test_model and models_status in (404, 405)):
        return {
            "ok": False,
            "protocol": protocol,
            "baseUrl": base_url,
            "credentialSource": cred_source,
            "httpStatus": models_status,
            "latencyMs": models_res.get("latencyMs", 0),
            "modelsOk": False,
            "modelsCount": 0,
            "modelsPreview": [],
            "testedModel": test_model,
            "endpoint": "/models",
            "inferenceOk": None,
            "error": models_res.get("error") or "连接测试失败",
        }

    inference_ok: bool | None = None
    inference_error: str | None = None
    probe_status: int | None = None
    probe_latency_ms = 0
    tried_models: list[str] = []
    total_budget = max(float(timeout) + float(probe_timeout), 18.0)
    deadline = time.monotonic() + total_budget
    if probe_flag and probe_candidates:
        for cand_model in probe_candidates:
            remaining_budget = deadline - time.monotonic()
            if remaining_budget <= 1.0 and tried_models:
                break
            test_model = cand_model
            tried_models.append(cand_model)
            upstream_target = (provider.get("modelMapping") or {}).get(cand_model, cand_model)
            started = time.monotonic()
            call_timeout = min(float(probe_timeout), max(2.5, remaining_budget))
            try:
                text, issue, _, _ = execute_custom_provider_call(
                    provider,
                    upstream_model=upstream_target,
                    prompt="Reply with OK.",
                    max_output_tokens=16,
                    reasoning_effort=None,
                    timeout=call_timeout,
                    router_module=router,
                    state_dir=root,
                    powertools_path=powertools_path,
                    resolved_token=secret,
                )
                probe_latency_ms = max(0, int(round((time.monotonic() - started) * 1000)))
                if issue and issue != "max_output_tokens":
                    inference_ok = False
                    inference_error = f"探针返回异常: {issue}"
                elif text or issue == "max_output_tokens":
                    inference_ok = True
                    inference_error = None
                    probe_status = 200
                    break
                else:
                    inference_ok = False
                    inference_error = "探针返回空输出"
            except router.ApiRequestError as exc:
                probe_latency_ms = max(0, int(round((time.monotonic() - started) * 1000)))
                inference_ok = False
                probe_status = getattr(exc, "status", None)
                inference_error = _mask_secret_text(str(exc), secret, router)
                # Auth/permission failures or transport failures apply to the whole provider; stop immediately.
                if probe_status in (401, 403) or probe_status is None:
                    break

    total_latency = probe_latency_ms or int(models_res.get("latencyMs") or 0)
    ok = (models_ok and inference_ok is not False) or bool(inference_ok)
    if not ok:
        if models_ok and inference_error:
            hint = ""
            if protocol == "openai":
                hint = "（若为 Cockpit / Codex 原生 Responses 服务，请改选 OpenAI Responses (/responses)）"
            tried_note = f"（已依次尝试 {', '.join(tried_models)}）" if len(tried_models) > 1 else ""
            message = f"目录 /models 已连通（{len(discovered)} 个模型），但 {test_model} 发往 {endpoint} 探针失败{tried_note}：{inference_error}{hint}"
        else:
            message = inference_error or models_res.get("error") or "连接测试失败"
    elif inference_ok:
        message = f"连接与对话探针通过（模型 {test_model}，发现 {len(discovered)} 个上游模型，耗时 {total_latency} ms）。"
    else:
        message = f"目录接口连通正常（发现 {len(discovered)} 个上游模型，耗时 {total_latency} ms）。"

    return {
        "ok": ok,
        "protocol": protocol,
        "baseUrl": base_url,
        "credentialSource": cred_source,
        "httpStatus": 200 if ok else (probe_status or models_status or None),
        "latencyMs": total_latency,
        "modelsOk": models_ok,
        "modelsCount": len(discovered),
        "modelsPreview": discovered[:20],
        "testedModel": test_model,
        "triedModels": tried_models,
        "endpoint": endpoint if (probe_flag and tried_models) else "/models",
        "inferenceOk": inference_ok,
        "message": message if ok else None,
        "error": None if ok else message,
    }


def _post_json(
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    *,
    timeout: float,
    router_module: Any,
    secret: str | None = None,
) -> Any:
    return _request_json(
        "POST", url, payload, headers, timeout=timeout, router_module=router_module, secret=secret
    )


def execute_custom_provider_call(
    provider: dict[str, Any],
    *,
    upstream_model: str,
    prompt: str,
    max_output_tokens: int | None,
    reasoning_effort: str | None,
    timeout: float,
    router_module: Any,
    state_dir: Path | None = None,
    powertools_path: Path | None = None,
    resolved_token: str | None = None,
) -> tuple[str | None, str | None, str | None, dict[str, Any]]:
    """Execute one non-streaming prompt call against a configured custom provider."""
    protocol = str(provider.get("protocol") or "openai").lower()
    base_url = str(provider["baseUrl"]).rstrip("/")
    token = (
        resolved_token
        if resolved_token is not None
        else resolve_provider_secret(provider, state_dir=state_dir, powertools_path=powertools_path)
    )
    token_env = provider.get("tokenEnv")
    if isinstance(token_env, str) and token_env and not token:
        raise router_module.ApiRequestError(
            f"自定义供应商环境变量 {token_env} 未设置",
            status=401,
        )
    headers = _build_auth_headers(protocol, token)

    if protocol == "openai-responses":
        payload: dict[str, Any] = {"model": upstream_model, "input": prompt, "store": False}
        if max_output_tokens:
            payload["max_output_tokens"] = max_output_tokens
        if reasoning_effort:
            payload["reasoning"] = {"effort": reasoning_effort}
        response = _post_json(f"{base_url}/responses", payload, headers, timeout=timeout, router_module=router_module, secret=token)
        text, issue = router_module.completed_response_text(response)
        resp_model = response.get("model") if isinstance(response, dict) else None
        return text, issue, resp_model, router_module.extract_response_usage(response)

    if protocol == "openai":
        payload = {
            "model": upstream_model,
            "messages": [{"role": "user", "content": prompt}],
            "stream": False,
        }
        if max_output_tokens:
            payload["max_tokens"] = max_output_tokens
        if reasoning_effort:
            payload["reasoning_effort"] = reasoning_effort
        response = _post_json(f"{base_url}/chat/completions", payload, headers, timeout=timeout, router_module=router_module, secret=token)
        text, issue = _extract_openai_chat_text(response)
        resp_model = response.get("model") if isinstance(response, dict) else None
        return text, issue, resp_model, router_module.extract_response_usage(response)

    if protocol == "anthropic":
        payload = {
            "model": upstream_model,
            "max_tokens": max_output_tokens or 1600,
            "messages": [{"role": "user", "content": prompt}],
        }
        response = _post_json(f"{base_url}/messages", payload, headers, timeout=timeout, router_module=router_module, secret=token)
        text, issue = _extract_anthropic_text(response)
        resp_model = response.get("model") if isinstance(response, dict) else None
        return text, issue, resp_model, router_module.extract_response_usage(response)

    if protocol == "gemini":
        payload = {"contents": [{"role": "user", "parts": [{"text": prompt}]}]}
        if max_output_tokens:
            payload["generationConfig"] = {"maxOutputTokens": max_output_tokens}
        url = f"{base_url}/models/{quote(upstream_model, safe='')}:generateContent"
        response = _post_json(url, payload, headers, timeout=timeout, router_module=router_module, secret=token)
        text, issue = _extract_gemini_text(response)
        usage_raw = response.get("usageMetadata") if isinstance(response, dict) else None
        usage = router_module.extract_response_usage(
            {
                "usage": {
                    "input_tokens": usage_raw.get("promptTokenCount") if isinstance(usage_raw, dict) else None,
                    "output_tokens": usage_raw.get("candidatesTokenCount") if isinstance(usage_raw, dict) else None,
                    "total_tokens": usage_raw.get("totalTokenCount") if isinstance(usage_raw, dict) else None,
                }
                if isinstance(usage_raw, dict)
                else {}
            }
        )
        resp_model = response.get("modelVersion") if isinstance(response, dict) else None
        return text, issue, resp_model, usage

    raise router_module.RouterError(f"不支持的自定义协议: {protocol}")
