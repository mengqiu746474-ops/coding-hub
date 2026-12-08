#!/usr/bin/env python3
"""Loopback Coding Hub control center HTTP API and static UI server."""

from __future__ import annotations

import argparse
from functools import lru_cache
import hmac
import importlib.util
import json
import os
from pathlib import Path
import secrets
import socket
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse
from host_state import write_snapshot
import agent_paths
import custom_models
import host_models
import pool_quota
import review_settings
import muse_browser

try:
    from team_runtime import register_project, snapshot, state_dir
except ImportError:  # direct execution from the scripts directory
    from .team_runtime import register_project, snapshot, state_dir  # type: ignore


WEB_ROOT = Path(__file__).resolve().parents[3] / "control-center"
REPO_ROOT = Path(__file__).resolve().parents[3]
COMPONENT_UPDATER = Path(__file__).with_name("component-updater.py")
CODING_HUB = REPO_ROOT / "plugins" / "coding-hub" / "scripts" / "coding_hub.py"
ANTIGRAVITY_HOST_BRIDGE = REPO_ROOT / "plugins" / "coding-hub" / "scripts" / "antigravity_host_bridge.py"
MAX_REQUEST_BYTES = 128 * 1024
REQUEST_TIMEOUT_SECONDS = 30
_LIVE_HOST_COOLDOWN_SECONDS = 1.0
_LIVE_HOST_FORCE_MIN_INTERVAL_SECONDS = 0.5
_QUOTA_CACHE_TTL_SECONDS = 5.0
_LIVE_HOST_LOCK = threading.Lock()
_LIVE_HOST_LAST_ATTEMPT: dict[str, float] = {}
_QUOTA_CACHE_LOCK = threading.Lock()
_QUOTA_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
UNIFIED_COMPONENT_FIELDS = (
    "currentVersion",
    "currentCommit",
    "license",
    "updatePolicy",
    "snapshotPath",
    "snapshotExists",
    "sourcePath",
    "vendored",
    "registryAllowlisted",
    "marketplacePath",
    "marketplaceSource",
    "marketplaceVisible",
    "installed",
    "installPath",
    "installedVersion",
    "hasHooks",
    "hookTrust",
    "hasMcp",
    "mcpEnabled",
    "runtimeObserved",
    "actualRun",
)


def _json_bytes(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


def _loopback(address: str) -> bool:
    return address in {"127.0.0.1", "::1", "localhost"}


def _local_url(value: str, *, origin: bool = False) -> bool:
    value = value.strip(" \t")
    if not value.isascii() or any(char.isspace() for char in value) or value.endswith(":"):
        return False
    try:
        parsed = urlparse(value if origin else "//" + value)
        port = parsed.port  # Validate even when only the hostname is needed.
        return (
            parsed.scheme == ("http" if origin else "")
            and _loopback(parsed.hostname or "")
            and parsed.username is None and parsed.password is None
            and not (parsed.path or parsed.params or parsed.query or parsed.fragment)
            and (port is None or 0 < port <= 65535)
        )
    except ValueError:
        return False


@lru_cache(maxsize=1)
def _components() -> Any:
    spec = importlib.util.spec_from_file_location("coding_hub_component_updater", COMPONENT_UPDATER)
    if spec is None or spec.loader is None:
        raise RuntimeError("无法加载组件更新器")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@lru_cache(maxsize=1)
def _coding_hub() -> Any:
    spec = importlib.util.spec_from_file_location("coding_hub_component_inspector", CODING_HUB)
    if spec is None or spec.loader is None:
        raise RuntimeError("无法加载组件状态检查器")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _unified_component_statuses() -> dict[str, dict[str, Any]]:
    payload = _coding_hub().components(REPO_ROOT)
    entries = payload.get("components", [])
    if not isinstance(entries, list):
        raise ValueError("统一组件状态格式无效")
    return {
        item["id"]: item
        for item in entries
        if isinstance(item, dict) and isinstance(item.get("id"), str)
    }


def _merge_component_states(
    components: list[dict[str, Any]],
    unified_statuses: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    merged_components = []
    for component in components:
        merged = dict(component)
        component_id = component.get("id")
        unified = unified_statuses.get(component_id) if isinstance(component_id, str) else None
        if unified is not None:
            for field in UNIFIED_COMPONENT_FIELDS:
                if field in unified:
                    merged[field] = unified[field]
        merged_components.append(merged)
    return merged_components


def _with_unified_component_states(
    components: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    try:
        unified_statuses = _unified_component_statuses()
    except Exception:
        return components
    return _merge_component_states(components, unified_statuses)


def _component_payload(payload: Any) -> tuple[str, dict[str, Any]] | None:
    if not isinstance(payload, dict):
        return None
    component_id = payload.get("id")
    if not isinstance(component_id, str) or not component_id:
        return None
    return component_id, payload


def _component_status(component_id: str) -> dict[str, Any]:
    status = _components().component_status(REPO_ROOT, component_id)
    return _with_unified_component_states([status])[0]


def _is_component_error(exc: Exception) -> bool:
    try:
        return isinstance(exc, _components().ComponentError)
    except (OSError, RuntimeError):
        return False


def _custom_models_context(root: Path, store: dict[str, Any] | None = None, *, try_live: bool = False) -> dict[str, Any]:
    router = review_settings.load_router()
    if store is None:
        store, read_err = custom_models.read_store(root)
    else:
        read_err = None
    settings = None
    live = None
    live_error = None
    try:
        settings = router.load_api_settings(router.find_default_config())
    except Exception:
        settings = router.ApiSettings(provider="custom-only", base_url="http://127.0.0.1:1/v1", wire_api="responses")
    if settings.provider != "custom-only":
        try:
            live = router.fetch_live_models(settings, 4 if try_live else 1.5)
        except Exception as exc:
            live_error = router.redact_text(str(exc))
    if live is not None:
        try:
            local = router.load_catalog(router.find_default_catalog())
        except Exception:
            local = {}
        base = router.merge_model_metadata(local, live)
        catalog_source = "live"
    else:
        # Never expose stale historical model-catalog-snapshot rows as real-time candidates in Control Center.
        base = {}
        catalog_source = "live-error" if live_error else "live-only"
    split_cfg = store.get("splitPolicy") or {}
    include_native = bool(split_cfg.get("includeHostNative", True)) or any(
        v == "host-native" for v in (split_cfg.get("rolePools") or {}).values()
    )
    models_map, _, _ = router.merge_custom_and_native_models(
        base, store, include_host_native=include_native, state_dir=root
    )
    host_models_doc = host_models.discover_active(state_dir=root)
    active_host_doc = host_models_doc.get("activeHost") or {}
    try:
        health_state = router.load_health_state(root / "health.json")
    except Exception:
        health_state = None
    quota_summary = pool_quota.collect_quota_summary(
        gateway_base_url=None if settings.provider == "custom-only" else settings.base_url,
        gateway_headers=settings.headers,
        gateway_token=settings.token,
        offline=not try_live,
        state_dir=root,
        custom_store=store,
        health_state=health_state,
        gateway_timeout=1.0,
        current_host=host_models_doc.get("currentHost"),
        current_host_name=active_host_doc.get("hostName"),
    )
    return {
        "router": router,
        "store": store,
        "readError": read_err,
        "settings": settings,
        "live": live,
        "liveError": live_error,
        "modelsMap": models_map,
        "hostModels": host_models_doc,
        "includeNative": include_native,
        "catalogSource": catalog_source,
        "quotaSummary": quota_summary,
    }


@lru_cache(maxsize=1)
def _antigravity_bridge() -> Any | None:
    if not ANTIGRAVITY_HOST_BRIDGE.is_file():
        return None
    spec = importlib.util.spec_from_file_location("coding_hub_antigravity_bridge", ANTIGRAVITY_HOST_BRIDGE)
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _maybe_refresh_live_hosts(root: Path, *, force: bool = False) -> None:
    bridge = _antigravity_bridge()
    if bridge is None:
        return
    key = str(root)
    now_m = time.monotonic()
    if not force:
        snap_path = root / "host-snapshots" / "antigravity.json"
        try:
            st = snap_path.stat()
            if (time.time() - st.st_mtime) < 0.9:
                return
        except OSError:
            pass
    min_interval = _LIVE_HOST_FORCE_MIN_INTERVAL_SECONDS if force else _LIVE_HOST_COOLDOWN_SECONDS
    with _LIVE_HOST_LOCK:
        last = _LIVE_HOST_LAST_ATTEMPT.get(key, 0.0)
        if (now_m - last) < min_interval:
            return
        _LIVE_HOST_LAST_ATTEMPT[key] = now_m
    try:
        bridge.write_once(root)
    except Exception:
        pass


def _invalidate_snapshot_quota_cache() -> None:
    with _QUOTA_CACHE_LOCK:
        _QUOTA_CACHE.clear()


def _snapshot_quota_summary(*, force: bool = False) -> dict[str, Any] | None:
    try:
        root = state_dir()
        cache_key = str(root)
        now_m = time.monotonic()
        if not force:
            with _QUOTA_CACHE_LOCK:
                cached = _QUOTA_CACHE.get(cache_key)
                if cached is not None and (now_m - cached[0]) < _QUOTA_CACHE_TTL_SECONDS:
                    return cached[1]
        router = review_settings.load_router()
        store, _ = custom_models.read_store(root)
        gw_url = None
        gw_headers: dict[str, str] = {}
        gw_token: str | None = None
        try:
            settings = router.load_api_settings(router.find_default_config())
            gw_url = settings.base_url
            gw_headers = settings.headers
            gw_token = settings.token
        except Exception:
            pass
        try:
            health_state = router.load_health_state(root / "health.json")
        except Exception:
            health_state = None
        active_host_id = host_models.detect_current_host(root)
        active_host_name = host_models.HOST_LABELS.get(active_host_id, active_host_id)
        doc = pool_quota.collect_quota_summary(
            gateway_base_url=gw_url,
            gateway_headers=gw_headers,
            gateway_token=gw_token,
            offline=False,
            state_dir=root,
            custom_store=store,
            health_state=health_state,
            gateway_timeout=0.8,
            current_host=active_host_id,
            current_host_name=active_host_name,
        )
        if doc is not None:
            with _QUOTA_CACHE_LOCK:
                _QUOTA_CACHE[cache_key] = (time.monotonic(), doc)
        return doc
    except Exception:
        return None


class HubHandler(BaseHTTPRequestHandler):
    server_version = "CodingHub/1"

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(REQUEST_TIMEOUT_SECONDS)

    def log_message(self, format: str, *args: Any) -> None:
        return

    @property
    def hub_server(self) -> "HubServer":
        return self.server  # type: ignore[return-value]

    def _authorized(self, write: bool = False) -> bool:
        if not _loopback(self.client_address[0]):
            return False
        origins = self.headers.get_all("Origin", [])
        if len(origins) > 1 or (origins and not _local_url(origins[0], origin=True)):
            return False
        hosts = self.headers.get_all("Host", [])
        if len(hosts) > 1 or (not hosts and self.request_version == "HTTP/1.1"):
            return False
        if hosts and not _local_url(hosts[0]):
            return False
        if not write:
            return True
        expected = self.hub_server.token
        if not expected:
            return False
        provided = self.headers.get("X-Coding-Hub-Token") or self.headers.get("Authorization", "").removeprefix("Bearer ")
        return bool(provided and hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")))

    def _send(self, status: int, body: bytes, content_type: str = "application/json; charset=utf-8") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _error(self, status: int, message: str) -> None:
        self._send(status, _json_bytes({"error": message}))

    def _request_path(self) -> str | None:
        try:
            path = urlparse(self.path).path
            if "\x00" in path:
                raise ValueError("NUL in request path")
            return path
        except ValueError:
            self._error(400, "invalid_path")
            return None

    def do_GET(self) -> None:
        if not self._authorized(False):
            self._error(403, "forbidden")
            return
        path = self._request_path()
        if path is None:
            return
        if path == "/healthz":
            self._send(200, _json_bytes({"ok": True, "stateDir": str(state_dir())}))
            return
        if path == "/api/version":
            self._send(200, _json_bytes({"protocolVersion": 3, "version": "0.7.0"}))
            return
        if path == "/api/bootstrap":
            self._send(200, _json_bytes({"token": self.hub_server.token or ""}))
            return
        if path == "/api/snapshot":
            query = parse_qs(urlparse(self.path).query)
            fresh = query.get("fresh", [""])[0] in {"1", "true", "yes"}
            if self.hub_server.live_host_refresh:
                _maybe_refresh_live_hosts(state_dir(), force=fresh)
            snap = snapshot()
            quota_doc = _snapshot_quota_summary(force=fresh)
            if quota_doc is not None:
                snap["quotaSummary"] = quota_doc
            self._send(200, _json_bytes(snap))
            return
        if path == "/api/review-settings":
            self._send(200, _json_bytes(review_settings.document(state_dir())))
            return
        if path == "/api/custom-models":
            root = state_dir()
            ctx = _custom_models_context(root, try_live=False)
            self._send(
                200,
                _json_bytes(
                    custom_models.document(
                        root,
                        store=ctx["store"],
                        error=ctx["readError"],
                        models_map=ctx["modelsMap"],
                        quota_summary=ctx.get("quotaSummary"),
                        catalog_info={"source": ctx.get("catalogSource"), "liveError": ctx.get("liveError")},
                        host_models_doc=ctx.get("hostModels"),
                    )
                ),
            )
            return
        if path == "/api/host-models":
            self._send(200, _json_bytes(host_models.discover_all(state_dir=state_dir())))
            return
        if path == "/api/muse-browser":
            console_port = self.hub_server.server_address[1]
            self._send(200, _json_bytes(muse_browser.document(state_dir(), console_port=console_port)))
            return
        if path == "/api/agent-paths":
            self._send(200, _json_bytes(agent_paths.document(state_dir())))
            return
        if path == "/api/components":
            try:
                components = _with_unified_component_states(
                    _components().list_components(
                        REPO_ROOT,
                        include_source_digest=False,
                    )
                )
            except Exception as exc:
                if _is_component_error(exc):
                    self._error(400, str(exc))
                    return
                self._error(500, str(exc))
                return
            self._send(200, _json_bytes({"components": components}))
            return
        if path == "/" or path == "/index.html":
            self._static("index.html")
            return
        if path.startswith("/assets/"):
            self._static(path.removeprefix("/assets/"))
            return
        self._error(404, "not_found")

    def _static(self, relative: str) -> None:
        candidate = (WEB_ROOT / relative).resolve()
        try:
            candidate.relative_to(WEB_ROOT.resolve())
        except ValueError:
            self._error(403, "forbidden")
            return
        if not candidate.is_file():
            self._error(404, "not_found")
            return
        content_type = {
            ".html": "text/html; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
            ".json": "application/json; charset=utf-8",
        }.get(candidate.suffix.lower(), "application/octet-stream")
        self._send(200, candidate.read_bytes(), content_type)

    def do_POST(self) -> None:
        if not self._authorized(True):
            self._error(403, "forbidden")
            return
        path = self._request_path()
        if path is None:
            return
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) > 1 or self.headers.get_all("Transfer-Encoding"):
            self._error(400, "invalid_content_length")
            return
        raw_length = (lengths[0] if lengths else "0").strip(" \t")
        if not raw_length.isascii() or not raw_length.isdecimal():
            self._error(400, "invalid_content_length")
            return
        normalized_length = raw_length.lstrip("0") or "0"
        if len(normalized_length) > len(str(MAX_REQUEST_BYTES)):
            self._error(413, "payload_too_large")
            return
        length = int(normalized_length)
        if length > MAX_REQUEST_BYTES:
            self._error(413, "payload_too_large")
            return
        try:
            body = self.rfile.read(length)
            if len(body) != length:
                self._error(400, "incomplete_body")
                return
            payload = json.loads(body.decode("utf-8")) if length else {}
        except TimeoutError:
            self._error(408, "request_timeout")
            return
        except (UnicodeDecodeError, ValueError, RecursionError):
            self._error(400, "invalid_json")
            return
        try:
            if path == "/api/muse-browser/settings":
                root = state_dir()
                console_port = self.hub_server.server_address[1]
                settings = muse_browser.save(root, payload, console_port=console_port)
                self._send(200, _json_bytes(muse_browser.document(root, console_port=console_port, settings=settings)))
                return
            if path == "/api/muse-browser/wake":
                if payload != {}:
                    raise ValueError("唤醒请求使用已保存的浏览器与端口。")
                console_port = self.hub_server.server_address[1]
                self._send(200, _json_bytes(muse_browser.wake(state_dir(), console_port=console_port)))
                return
            if path == "/api/review-settings":
                root = state_dir()
                settings = review_settings.save(root, payload)
                self._send(200, _json_bytes(review_settings.document(root, settings=settings)))
                return
            if path == "/api/review-models/refresh":
                self._send(200, _json_bytes(review_settings.refresh(state_dir())))
                return
            if path == "/api/custom-models":
                root = state_dir()
                saved = custom_models.save_store(root, payload)
                _invalidate_snapshot_quota_cache()
                ctx = _custom_models_context(root, store=saved, try_live=False)
                self._send(200, _json_bytes(custom_models.document(
                    root,
                    store=saved,
                    models_map=ctx["modelsMap"],
                    quota_summary=ctx.get("quotaSummary"),
                    catalog_info={"source": ctx.get("catalogSource"), "liveError": ctx.get("liveError")},
                    host_models_doc=ctx.get("hostModels"),
                )))
                return
            if path == "/api/custom-models/provider-secret":
                if not isinstance(payload, dict):
                    raise ValueError("凭据保存请求必须是 JSON 对象。")
                root = state_dir()
                provider_id = payload.get("providerId")
                api_key = "" if payload.get("action") == "delete" else payload.get("apiKey")
                if not isinstance(provider_id, str) or not isinstance(api_key, str):
                    raise ValueError("providerId 与 apiKey 必须是字符串。")
                stored_secret = custom_models.save_provider_secret(root, provider_id, api_key)
                _invalidate_snapshot_quota_cache()
                ctx = _custom_models_context(root, try_live=False)
                doc = custom_models.document(
                    root,
                    store=ctx["store"],
                    error=ctx["readError"],
                    models_map=ctx["modelsMap"],
                    quota_summary=ctx.get("quotaSummary"),
                    catalog_info={"source": ctx.get("catalogSource"), "liveError": ctx.get("liveError")},
                    host_models_doc=ctx.get("hostModels"),
                )
                doc["secretAction"] = "saved" if stored_secret else "deleted"
                self._send(200, _json_bytes(doc))
                return
            if path == "/api/custom-models/fetch-models":
                root = state_dir()
                self._send(200, _json_bytes(custom_models.fetch_provider_models(root, payload)))
                return
            if path == "/api/custom-models/test-provider":
                root = state_dir()
                self._send(200, _json_bytes(custom_models.test_provider_connection(root, payload)))
                return
            if path == "/api/custom-models/sync-powertools":
                if payload != {}:
                    raise ValueError("同步 Powertools 供应商使用空 JSON 对象即可。")
                root = state_dir()
                saved, sync_stats = custom_models.sync_powertools(root)
                _invalidate_snapshot_quota_cache()
                ctx = _custom_models_context(root, store=saved, try_live=False)
                doc = custom_models.document(
                    root,
                    store=saved,
                    models_map=ctx["modelsMap"],
                    quota_summary=ctx.get("quotaSummary"),
                    catalog_info={"source": ctx.get("catalogSource"), "liveError": ctx.get("liveError")},
                    host_models_doc=ctx.get("hostModels"),
                )
                doc["sync"] = sync_stats
                self._send(200, _json_bytes(doc))
                return
            if path == "/api/custom-models/preview-route":
                root = state_dir()
                ctx = _custom_models_context(root, try_live=True)
                router = ctx["router"]
                policy = router.load_policy(Path(__file__).parents[1] / "assets" / "agentteams-routing.json")
                route_doc = router.build_route_document(
                    policy,
                    ctx["modelsMap"],
                    settings=ctx["settings"],
                    health_state=router.empty_health_state(),
                    live_models=ctx["live"],
                    live_error=ctx["liveError"],
                    offline=ctx["live"] is None,
                    dry_run=True,
                    gateway_provider=None,
                    requested_roles=None,
                    avoid_models=set(),
                    max_candidates=int((policy.get("defaults") or {}).get("maxCandidatesPerRole") or 4),
                    probe_records=[],
                    custom_store=ctx["store"],
                    include_host_native=ctx["includeNative"],
                    quota_context=ctx.get("quotaSummary"),
                    catalog_source=ctx.get("catalogSource"),
                )
                doc = custom_models.document(
                    root,
                    store=ctx["store"],
                    error=ctx["readError"],
                    models_map=ctx["modelsMap"],
                    quota_summary=ctx.get("quotaSummary"),
                    catalog_info={"source": ctx.get("catalogSource"), "liveError": ctx.get("liveError")},
                    host_models_doc=ctx.get("hostModels"),
                )
                self._send(200, _json_bytes({"route": route_doc, "document": doc}))
                return
            if path == "/api/host-snapshots":
                result = write_snapshot(state_dir(), payload)
                self._send(200, _json_bytes({"harness": result["harness"], "status": result["status"],
                                            "observedAt": result["observedAt"], "expiresAt": result["expiresAt"]}))
                return
            if path == "/api/agent-paths":
                root = state_dir()
                saved = agent_paths.save_store(root, payload)
                self._send(200, _json_bytes(agent_paths.document(root, store=saved)))
                return
            if path == "/api/agent-paths/diagnose":
                self._send(200, _json_bytes(agent_paths.diagnose(state_dir(), payload)))
                return
            if path == "/api/projects":
                project = payload.get("path") if isinstance(payload, dict) else None
                label = payload.get("label") if isinstance(payload, dict) else None
                if not isinstance(project, str):
                    raise ValueError("path must be a string")
                self._send(201, _json_bytes(register_project(project, label=label if isinstance(label, str) else None)))
                return
            if path == "/api/sync":
                self._send(200, _json_bytes(snapshot()))
                return
            if path.startswith("/api/components/"):
                request = _component_payload(payload)
                if request is None:
                    raise ValueError("id must be a non-empty string")
                component_id, values = request
                updater = _components()
                if path == "/api/components/check":
                    checked = updater.check_component(REPO_ROOT, component_id)
                    component = _component_status(component_id)
                    component.update({
                        "latestCommit": checked.get("latestCommit"),
                        "updateAvailable": checked.get("updateAvailable"),
                        "ignored": checked.get("ignored"),
                        "releaseNotesUrl": checked.get("releaseNotesUrl"),
                        "checkedAt": checked.get("checkedAt"),
                        "diff": checked.get("diff"),
                        "adaptationImpact": checked.get("adaptationImpact", []),
                        "licenseChanged": checked.get("licenseChanged", False),
                        "licenseImpact": checked.get("licenseImpact"),
                        "updateSummary": checked.get("updateSummary"),
                        "updateHighlights": checked.get("updateHighlights", []),
                    })
                    self._send(200, _json_bytes({
                        "message": "更新检查完成。",
                        "component": component,
                        "check": checked,
                    }))
                    return
                if path == "/api/components/update":
                    commit = values.get("commit")
                    version = values.get("version")
                    if not isinstance(commit, str) or not commit:
                        raise ValueError("commit must be a string")
                    if version is not None and not isinstance(version, str):
                        raise ValueError("version must be a string")
                    component = updater.update_component(
                        REPO_ROOT,
                        component_id,
                        commit,
                        version=version or None,
                        allow_license_change=values.get("allowLicenseChange") is True,
                    )
                    self._send(200, _json_bytes({
                        "message": "组件更新已完成。",
                        "component": component,
                    }))
                    return
                if path == "/api/components/ignore":
                    commit = values.get("commit")
                    if commit is not None and not isinstance(commit, str):
                        raise ValueError("commit must be a string or null")
                    component = updater.ignore_version(REPO_ROOT, component_id, commit or None)
                    self._send(200, _json_bytes({
                        "message": "已忽略指定版本。" if commit else "已清除忽略版本。",
                        "component": component,
                    }))
                    return
                if path == "/api/components/rollback":
                    target = values.get("target")
                    if target is not None and not isinstance(target, str):
                        raise ValueError("target must be a string or null")
                    component = updater.rollback_component(REPO_ROOT, component_id, target=target or None)
                    self._send(200, _json_bytes({
                        "message": "组件已回退。",
                        "component": component,
                    }))
                    return
                if path == "/api/components/policy":
                    policy = values.get("policy")
                    if not isinstance(policy, str):
                        raise ValueError("policy must be a string")
                    component = updater.set_policy(REPO_ROOT, component_id, policy)
                    self._send(200, _json_bytes({
                        "message": "更新策略已保存。",
                        "component": component,
                    }))
                    return
        except Exception as exc:
            if isinstance(exc, ValueError) or _is_component_error(exc):
                self._error(400, str(exc))
            else:
                self._error(500, "internal_error")
            return
        self._error(404, "not_found")


class HubServer(ThreadingHTTPServer):
    daemon_threads = False
    block_on_close = True
    allow_reuse_address = True

    def __init__(
        self,
        address: tuple[str, int],
        token: str | None = None,
        *,
        live_host_refresh: bool = False,
    ):
        self.token = token or os.environ.get("CODING_HUB_TOKEN")
        self.live_host_refresh = bool(
            live_host_refresh or os.environ.get("CODING_HUB_LIVE_HOST_REFRESH") == "1"
        )
        self.address_family = socket.AF_INET6 if ":" in address[0] else socket.AF_INET
        super().__init__(address, HubHandler)

    def handle_error(self, request: Any, client_address: Any) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionAbortedError, ConnectionResetError, BrokenPipeError, TimeoutError, socket.timeout)):
            return
        super().handle_error(request, client_address)


def publish_runtime_location(url: str) -> None:
    """Publish only a local navigation target, never management credentials."""
    descriptor, temporary = tempfile.mkstemp(dir=WEB_ROOT, prefix=".runtime-location-", suffix=".tmp")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump({"schemaVersion": 1, "url": url, "protocolVersion": 3,
                       "startedAt": datetime.now(timezone.utc).isoformat()}, stream)
        os.replace(temporary, WEB_ROOT / "runtime-location.json")
    finally:
        Path(temporary).unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="启动 Coding Hub 本地控制台")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--token")
    parser.add_argument("--no-publish-location", action="store_true")
    args = parser.parse_args(argv)
    if not _loopback(args.host):
        parser.error("控制台只允许绑定 loopback 地址")
    token = args.token or os.environ.get("CODING_HUB_TOKEN")
    if not token:
        token = secrets.token_urlsafe(24)
        print(f"CODING_HUB_TOKEN={token}")
    server = HubServer((args.host, args.port), token, live_host_refresh=True)
    url_host = f"[{args.host}]" if ":" in args.host else args.host
    if not args.no_publish_location:
        publish_runtime_location(f"http://{url_host}:{server.server_port}/")
    threading.Thread(
        target=_maybe_refresh_live_hosts,
        args=(state_dir(),),
        kwargs={"force": True},
        daemon=True,
    ).start()
    print(f"Coding Hub listening on http://{url_host}:{args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        return 0
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
