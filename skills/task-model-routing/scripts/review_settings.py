"""Persist review preferences and expose a credential-free model catalog."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import re
import sys
from threading import Lock


_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)


SETTINGS_FILE = "review-settings.json"
CATALOG_FILE = "review-models.json"
AUTO = {"mode": "auto", "model": None}
DEFAULT_COUNCIL = {
    "enabled": False,
    "selectionMode": "auto",
    "seatCount": 3,
    "trigger": "immediate",
    "passRule": "majority",
    "seats": [],
}
COUNCIL_KEYS = frozenset(DEFAULT_COUNCIL)
COUNCIL_ALLOWED_SEAT_MODES = ("auto", "manual")
COUNCIL_ALLOWED_COUNTS = (3, 5)
COUNCIL_ALLOWED_TRIGGERS = ("immediate", "after_rework")
COUNCIL_ALLOWED_PASS_RULES = ("majority", "unanimous")
MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@-]{0,199}")
CREDENTIAL_ID = re.compile(r"(?<![A-Za-z0-9])(?:sk-(?:proj-|svcacct-)?|ghp_|gho_|eyJ)[A-Za-z0-9_.-]{12,}", re.I)
POLICY = Path(__file__).parents[1] / "assets" / "agentteams-routing.json"
READ_ERRORS = (OSError, ValueError, RecursionError, OverflowError)
SETTINGS_ERROR = "审查设置文件无效或不可读，已使用自动选择。"
CATALOG_ERROR = "审查模型缓存无效或不可读，已使用本地目录。"
ROUTER_LOCK = Lock()


def safe_model_id(value):
    return (isinstance(value, str) and MODEL_ID.fullmatch(value) is not None
            and "://" not in value
            and CREDENTIAL_ID.search(value) is None)


def validate_council(payload):
    if not isinstance(payload, dict) or payload.keys() - COUNCIL_KEYS:
        raise ValueError("议会设置包含不支持的字段。")
    enabled = payload.get("enabled", DEFAULT_COUNCIL["enabled"])
    if type(enabled) is not bool:
        raise ValueError("议会开关 enabled 必须是布尔值。")
    selection_mode = payload.get("selectionMode", DEFAULT_COUNCIL["selectionMode"])
    if selection_mode not in COUNCIL_ALLOWED_SEAT_MODES:
        raise ValueError("议员选拔模式须为 auto 或 manual。")
    seat_count = payload.get("seatCount", DEFAULT_COUNCIL["seatCount"])
    if type(seat_count) is not int or seat_count not in COUNCIL_ALLOWED_COUNTS:
        raise ValueError("自动预选议员人数须为 3 或 5。")
    trigger = payload.get("trigger", DEFAULT_COUNCIL["trigger"])
    if trigger not in COUNCIL_ALLOWED_TRIGGERS:
        raise ValueError("议会触发时机须为 immediate 或 after_rework。")
    pass_rule = payload.get("passRule", DEFAULT_COUNCIL["passRule"])
    if pass_rule not in COUNCIL_ALLOWED_PASS_RULES:
        raise ValueError("议会放行门槛须为 majority 或 unanimous。")
    raw_seats = payload.get("seats", [])
    if not isinstance(raw_seats, list):
        raise ValueError("固定议员列表 seats 必须是数组。")
    seats = []
    seen = set()
    for item in raw_seats:
        if not safe_model_id(item):
            raise ValueError("固定议员列表中包含无效或不安全的模型 ID。")
        if item not in seen:
            seen.add(item)
            seats.append(item)
    if len(seats) > 5:
        raise ValueError("固定议员数量最多 5 个。")
    if enabled and selection_mode == "manual" and not seats:
        raise ValueError("手动选定议员模式下启用议会至少需要 1 个模型。")
    return {
        "enabled": enabled,
        "selectionMode": selection_mode,
        "seatCount": seat_count,
        "trigger": trigger,
        "passRule": pass_rule,
        "seats": seats,
    }


def council_config(settings):
    if isinstance(settings, dict) and "council" in settings:
        try:
            return validate_council(settings["council"])
        except ValueError:
            pass
    return {**DEFAULT_COUNCIL, "seats": []}


def validate(payload):
    if not isinstance(payload, dict) or payload.keys() - {"mode", "model", "council"}:
        raise ValueError("审查设置须包含 mode 和可选的 model。")
    mode = payload.get("mode")
    model = payload.get("model")
    if mode == "auto" and model is None:
        result = AUTO.copy()
    elif mode == "manual" and safe_model_id(model):
        result = {"mode": "manual", "model": model}
    elif mode == "manual":
        raise ValueError("手动选择须提供最多 200 个安全字符的模型 ID。")
    else:
        raise ValueError("审查模式须为 auto（model 为空）或 manual。")
    if "council" in payload:
        result["council"] = validate_council(payload["council"])
    return result


def _read(path, limit):
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError("文件超过大小限制")
    return json.loads(data)


def read(root):
    try:
        return validate(_read(root / SETTINGS_FILE, 4096)), None
    except FileNotFoundError:
        return AUTO.copy(), None
    except READ_ERRORS:
        return AUTO.copy(), SETTINGS_ERROR


def load_router():
    name = "team_model_router"
    with ROUTER_LOCK:
        if name not in sys.modules:
            spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name("model-router.py"))
            module = importlib.util.module_from_spec(spec)
            sys.modules[name] = module
            try:
                spec.loader.exec_module(module)
            except Exception:
                sys.modules.pop(name, None)
                raise
        return sys.modules[name]


def _write(path, payload):
    load_router().atomic_write_text(path, json.dumps(payload, ensure_ascii=False) + "\n")


def save(root, payload):
    settings = validate(payload)
    _write(root / SETTINGS_FILE, settings)
    return settings


def _model_row(model_id, eligible, *, model=None):
    row = {"id": model_id, "eligible": eligible}
    if model is not None:
        channel = getattr(model, "channel", None)
        pool = getattr(model, "pool", None)
        if channel == "host-native":
            import custom_models  # type: ignore
            import host_models  # type: ignore

            inferred_host = getattr(model, "host", None)
            if not inferred_host:
                for candidate_host in host_models.SUPPORTED_HOSTS:
                    if model_id.startswith(f"host-native/{candidate_host}/"):
                        inferred_host = candidate_host
                        break
            inferred_host = inferred_host or "antigravity"
            meta = next((item for item in custom_models.HOST_NATIVE_MODELS if item["id"] == model_id), None)
            row["channel"] = "host-native"
            row["pool"] = "local"
            row["host"] = inferred_host
            row["hostName"] = getattr(model, "host_name", None) or host_models.HOST_LABELS.get(inferred_host, inferred_host)
            if meta:
                row["displayName"] = meta["displayName"]
            elif getattr(model, "specialty", None):
                row["displayName"] = model.specialty
            if getattr(model, "model_source", None):
                row["modelSource"] = model.model_source
        elif pool == "custom":
            row["pool"] = "custom"
            if channel:
                row["channel"] = channel
    if not eligible:
        row["reason"] = "不满足审查角色的上下文、文本或工具能力条件。"
    return row


def _catalog_rows(router, models):
    import host_models  # type: ignore

    roles = router.load_policy(POLICY)["roles"]
    role = next(role for role in roles if role["id"] == "coding_reviewer")
    native_order = {
        "host-native/gemini-4-hydrogen": 0,
        "host-native/gemini-4-neon": 1,
        "host-native/gemini-4-carbon": 2,
        "host-native/orchestrator": 3,
        "host-native/claude-opus-5.5": 4,
        "host-native/claude-sonnet-5.5": 5,
        "host-native/pro": 6,
        "host-native/flash": 7,
        "host-native/flash_lite": 8,
    }

    def sort_key(n: str):
        model = models[n]
        ch = getattr(model, "channel", None)
        host_rank = host_models.HOST_ORDER.get(getattr(model, "host", None) or "antigravity", 99) if ch == "host-native" else 99
        return (
            0 if ch == "host-native" else 1,
            host_rank,
            native_order.get(n, 99),
            n.casefold(),
        )

    ordered_names = sorted(models, key=sort_key)
    rows = []
    for name in ordered_names:
        if not safe_model_id(name):
            continue
        model = models[name]
        rows.append(_model_row(name, router.role_acceptance(role, model, None)[0], model=model))
    return rows


def _model_family_key(name):
    raw = str(name or "").strip().casefold()
    if "::" in raw:
        _, raw = raw.split("::", 1)
    if "@" in raw:
        raw, _ = raw.split("@", 1)
    return raw


def _council_row(model, *, eligible, reason=None):
    row = {
        "id": model.name,
        "pool": "custom" if getattr(model, "pool", "local") == "custom" else "local",
        "channel": getattr(model, "channel", "local-gateway"),
        "eligible": bool(eligible),
    }
    if getattr(model, "provider_id", None):
        row["providerId"] = model.provider_id
    if getattr(model, "upstream_model", None):
        row["upstreamModel"] = model.upstream_model
    if not eligible and reason:
        row["reason"] = reason
    return row


def preselect_council(
    models,
    policy,
    *,
    health_state=None,
    default_provider="local",
    seat_count=3,
    avoid_models=None,
):
    router = load_router()
    roles = policy.get("roles", [])
    review_role = next(role for role in roles if role["id"] == "coding_reviewer")
    avoid = {str(item) for item in (avoid_models or ()) if item}
    health = health_state if isinstance(health_state, dict) else router.empty_health_state()

    def _is_avoided(model):
        if model.name in avoid:
            return True
        up = getattr(model, "upstream_model", None)
        return bool(up and up in avoid)

    candidates = []
    for name in sorted(models, key=str.casefold):
        if not safe_model_id(name):
            continue
        model = models[name]
        if getattr(model, "is_image_generation_model", False):
            continue
        if getattr(model, "execution_transport", "http-api") == "host-subagent":
            row = _council_row(model, eligible=False, reason="宿主原生模型由 Antigravity 子代理调度，不经 HTTP 议会脚本调用。")
            candidates.append(row)
            continue
        p_key = router.model_provider_key(model, default_provider)
        p_health = router.get_provider_health(health, p_key) or {}
        p_blocked = p_health.get("state") in ("auth_error", "unauthorized")
        model_health = p_health if p_blocked else router.get_model_health(health, p_key, model.name)
        accepted, reason, _, _ = router.role_acceptance(review_role, model, model_health)
        if accepted and _is_avoided(model):
            accepted = False
            reason = "与当前实现或原否决审查模型相同，已自动避让。"
        candidates.append(_council_row(model, eligible=accepted, reason=None if accepted else reason))

    def _ranked_pool(pool_name):
        selection = router.select_role(
            review_role,
            policy,
            models,
            provider=default_provider,
            health_state=health,
            avoid_models=avoid,
            max_candidates=max(len(models), 1),
            pool_filter=pool_name,
            allow_host_subagent=False,
        )
        rows = []
        seen_names = set()
        for item in selection.get("candidates") or []:
            mid = str(item.get("model") or "")
            if not mid or mid in seen_names or mid not in models:
                continue
            model = models[mid]
            if not safe_model_id(mid) or _is_avoided(model):
                continue
            seen_names.add(mid)
            rows.append(_council_row(model, eligible=True))
        return rows

    custom_ranked = _ranked_pool("custom")
    local_ranked = _ranked_pool("local")

    def _interleave(primary_list, secondary_list):
        ordered = []
        used = set()
        # Prefer alternating custom API + local picks while prioritizing distinct model families.
        for prefer_distinct in (True, False):
            used_families = {_model_family_key(item["id"]) for item in ordered}
            p_i = s_i = 0
            while p_i < len(primary_list) or s_i < len(secondary_list):
                progressed = False
                for lst, is_primary in ((primary_list, True), (secondary_list, False)):
                    idx = p_i if is_primary else s_i
                    while idx < len(lst):
                        cand = lst[idx]
                        idx += 1
                        if is_primary:
                            p_i = idx
                        else:
                            s_i = idx
                        fam = _model_family_key(cand["id"])
                        if cand["id"] in used or (prefer_distinct and fam in used_families):
                            continue
                        used.add(cand["id"])
                        used_families.add(fam)
                        ordered.append(cand)
                        progressed = True
                        break
                if not progressed:
                    break
        return ordered

    has_custom = len(custom_ranked) > 0
    ordered_pool = _interleave(custom_ranked, local_ranked) if has_custom else _interleave(local_ranked, [])
    selected = ordered_pool[:seat_count]
    backups = ordered_pool[seat_count:]
    fallback_applied = not has_custom
    fallback_reason = (
        None if has_custom
        else "当前无可用自定义 API 模型池，默认从本地模型池预选议员。"
    )
    return {
        "selected": selected,
        "backups": backups,
        "candidates": candidates,
        "pools": {
            "hasCustomPool": has_custom,
            "customEligible": len(custom_ranked),
            "localEligible": len(local_ranked),
        },
        "fallbackApplied": fallback_applied,
        "fallbackReason": fallback_reason,
    }


def _has_custom_store(root):
    import custom_models  # type: ignore

    return (root / custom_models.STORE_FILE).is_file()


def _should_include_host_native(root, store, *, has_live_gateway=False):
    split_cfg = store.get("splitPolicy") if isinstance(store, dict) else {}
    include_cfg = bool((split_cfg or {}).get("includeHostNative", True))
    if not include_cfg:
        return False
    # Preserve minimal live-gateway-only output when no custom-models.json exists yet and a live gateway is active.
    if has_live_gateway and not _has_custom_store(root):
        return False
    return True


def _council_models_map(root, router, *, has_live_gateway=None):
    import custom_models  # type: ignore

    store, _ = custom_models.read_store(root)
    if has_live_gateway is None:
        try:
            router.load_api_settings(router.find_default_config())
            has_live_gateway = True
        except router.RouterError:
            has_live_gateway = False
    include_native = _should_include_host_native(root, store, has_live_gateway=has_live_gateway)
    try:
        cached = _read(root / CATALOG_FILE, 1024 * 1024)
        stub = (
            {
                row["id"]: router.ModelInfo(
                    name=row["id"], context_window=200000 if row.get("eligible") else None,
                    max_context_window=None, auto_compact_token_limit=None, max_output_tokens=None,
                    input_modalities=("text",) if row.get("eligible") else None,
                    output_modalities=None, tool_mode=None,
                    supports_tools=True if row.get("eligible") else None,
                    reasoning_levels=(), visibility="list", specialty="",
                    metadata_known=bool(row.get("eligible")), source="cached",
                )
                for row in (cached.get("models") or [])
                if isinstance(row, dict) and safe_model_id(row.get("id"))
                and row.get("channel") != "host-native"
                and row.get("pool") != "custom"
            }
            if has_live_gateway
            else {}
        )
        return _merge_custom_into_models(root, router, stub, include_host_native=include_native)
    except (FileNotFoundError, *READ_ERRORS):
        return _merge_custom_into_models(root, router, {}, include_host_native=include_native)


def _cached_catalog(root, router):
    value = _read(root / CATALOG_FILE, 1024 * 1024)
    if not isinstance(value, dict) or not isinstance(value.get("models"), list):
        raise ValueError("模型缓存格式无效")
    updated = router.parse_iso_datetime(value.get("updatedAt"))
    if updated is None:
        raise ValueError("模型缓存时间无效")
    rows = []
    for row in value["models"]:
        if (not isinstance(row, dict) or not safe_model_id(row.get("id"))
                or type(row.get("eligible")) is not bool):
            raise ValueError("模型缓存条目无效")
        item = _model_row(row["id"], row["eligible"])
        for extra_key in ("displayName", "pool", "channel", "reason", "host", "hostName", "modelSource"):
            if isinstance(row.get(extra_key), str) and row.get(extra_key):
                item[extra_key] = row[extra_key]
        rows.append(item)
    return rows, {"source": "cached", "updatedAt": router.iso_utc(updated)}


def _merge_custom_into_models(root, router, models, *, include_host_native=False):
    import custom_models  # type: ignore

    store, _ = custom_models.read_store(root)
    if not include_host_native and not (store.get("providers") or store.get("customModels")):
        return models
    merged, _, _ = router.merge_custom_and_native_models(
        models, store, include_host_native=include_host_native, state_dir=root
    )
    return merged


def _local_or_cached_catalog(root):
    import custom_models  # type: ignore

    router = load_router()
    store, _ = custom_models.read_store(root)
    try:
        router.load_api_settings(router.find_default_config())
        has_gw = True
    except router.RouterError:
        has_gw = False
    include_native = _should_include_host_native(root, store, has_live_gateway=has_gw)
    cache_error = None
    try:
        rows, catalog = _cached_catalog(root, router)
        # Discard stale host-native and custom entries from cache and re-derive them live from current store/host.
        live_gw_rows = (
            [
                row for row in rows
                if row.get("channel") != "host-native" and row.get("pool") != "custom"
            ]
            if has_gw
            else []
        )
        stub = (
            {
                row["id"]: router.ModelInfo(
                    name=row["id"], context_window=None, max_context_window=None,
                    auto_compact_token_limit=None, max_output_tokens=None,
                    input_modalities=None, output_modalities=None, tool_mode=None,
                    supports_tools=None, reasoning_levels=(), visibility="list",
                    specialty="", metadata_known=False, source="cached",
                )
                for row in live_gw_rows
            }
            if has_gw
            else {}
        )
        merged = _merge_custom_into_models(root, router, stub, include_host_native=include_native)
        fresh_rows = _catalog_rows(router, {k: v for k, v in merged.items() if k not in stub})
        row_by_id = {r["id"].casefold(): r for r in fresh_rows}
        combined: list[dict[str, Any]] = [r for r in fresh_rows if r.get("channel") == "host-native"]
        non_native = [
            row_by_id[name.casefold()] if name.casefold() in row_by_id else row
            for row in live_gw_rows
            for name in (row["id"],)
        ]
        non_native.extend(
            r for r in fresh_rows
            if r.get("channel") != "host-native" and r["id"].casefold() not in {x["id"].casefold() for x in non_native}
        )
        non_native.sort(key=lambda r: r["id"].casefold())
        combined.extend(non_native)
        return combined, catalog
    except FileNotFoundError:
        pass
    except READ_ERRORS:
        cache_error = CATALOG_ERROR

    merged = _merge_custom_into_models(root, router, {}, include_host_native=include_native)
    rows = _catalog_rows(router, merged)
    source = "custom" if (store.get("providers") or store.get("customModels")) else ("host-native" if rows else "unavailable")
    catalog = {"source": source}
    if cache_error:
        catalog["error"] = cache_error
    return rows, catalog


def _council_document(root, settings, *, models_map=None, catalog_models=None):
    council_cfg = council_config(settings)
    router = load_router()
    try:
        if models_map is None:
            models_map = _council_models_map(root, router)
        policy = router.load_policy(POLICY)
        pre = preselect_council(models_map, policy, seat_count=council_cfg["seatCount"])
    except (router.RouterError, StopIteration, *READ_ERRORS):
        fallback_rows = [
            {"id": row["id"], "pool": "local", "channel": "local-gateway", "eligible": bool(row.get("eligible"))}
            for row in (catalog_models or [])
            if isinstance(row, dict) and safe_model_id(row.get("id"))
        ]
        eligible_rows = [row for row in fallback_rows if row["eligible"]]
        pre = {
            "selected": eligible_rows[:council_cfg["seatCount"]],
            "backups": eligible_rows[council_cfg["seatCount"]:],
            "candidates": fallback_rows,
            "pools": {"hasCustomPool": False, "customEligible": 0, "localEligible": len(eligible_rows)},
            "fallbackApplied": True,
            "fallbackReason": "当前无可用自定义 API 模型池，默认从本地模型池预选议员。",
        }
    effective = (
        list(council_cfg["seats"])
        if council_cfg["selectionMode"] == "manual" and council_cfg["seats"]
        else [item["id"] for item in pre["selected"]]
    )
    return {
        "settings": council_cfg,
        "preselected": pre["selected"],
        "backups": pre["backups"],
        "effectiveSeats": effective,
        "candidates": pre["candidates"],
        "pools": pre["pools"],
        "fallbackApplied": pre["fallbackApplied"],
        "fallbackReason": pre["fallbackReason"],
    }


def document(root, *, settings=None, models=None, catalog=None, _models_map=None):
    error = None
    if settings is None:
        settings, error = read(root)
    if models is None or catalog is None:
        models, catalog = _local_or_cached_catalog(root)
    if error:
        catalog = dict(catalog)
        catalog["error"] = " ".join(filter(None, (catalog.get("error"), error)))
    return {
        "settings": settings,
        "models": models,
        "catalog": catalog,
        "fallback": {"enabled": True},
        "council": _council_document(root, settings, models_map=_models_map, catalog_models=models),
    }


def refresh(root, *, timeout=8):
    import custom_models  # type: ignore

    router = load_router()
    store, _ = custom_models.read_store(root)
    try:
        try:
            settings = router.load_api_settings(router.find_default_config())
        except router.RouterError:
            settings = None
        if settings is not None:
            live = router.fetch_live_models(settings, timeout)
            try:
                local = router.load_catalog(router.find_default_catalog())
            except (router.RouterError, StopIteration, *READ_ERRORS):
                local = {}
            models = router.merge_model_metadata(local, live)
            # Only the ID and computed capability go into the public cache. Protect
            # against a misconfigured provider echoing a credential as an ID.
            sensitive = {settings.token, *settings.headers.values()}
            for value in settings.headers.values():
                scheme, _, credential = value.partition(" ")
                if scheme.casefold() in {"bearer", "basic", "token", "apikey"}:
                    sensitive.add(credential.strip())
            models = {name: model for name, model in models.items()
                      if not any(value and (value == name or len(value) >= 8 and value in name)
                                 for value in sensitive)}
        else:
            models = {}
        include_native = _should_include_host_native(root, store, has_live_gateway=(settings is not None))
        models = _merge_custom_into_models(root, router, models, include_host_native=include_native)
        if not models and settings is None:
            raise router.RouterError("找不到实时、自定义或宿主原生模型目录")
        rows = _catalog_rows(router, models)
        updated = router.iso_utc()
        _write(root / CATALOG_FILE, {"updatedAt": updated, "models": rows})
        source = "live" if settings is not None else ("custom" if (store.get("providers") or store.get("customModels")) else "host-native")
        return document(root, models=rows, catalog={"source": source, "updatedAt": updated}, _models_map=models)
    except router.ApiRequestError as exc:
        if exc.status is not None:
            reason = f"HTTP {exc.status}"
        else:
            reason = "网络超时" if exc.network_timeout else "模型目录请求失败"
        error = f"无法刷新实时模型目录（{reason}）。"
    except (router.RouterError, StopIteration, *READ_ERRORS):
        error = "无法读取模型目录、路由配置或写入缓存。"
    models, catalog = _local_or_cached_catalog(root)
    catalog["error"] = " ".join(filter(None, (catalog.get("error"), error)))
    return document(root, models=models, catalog=catalog)
