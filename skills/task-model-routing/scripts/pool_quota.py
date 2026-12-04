"""Read-only quota sampling and gateway health summary helpers for Coding Hub."""

from __future__ import annotations

import json
import math
import os
import re
import socket
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse


MAX_QUOTA_BYTES = 1024 * 1024
MAX_GATEWAY_CACHE_BYTES = 65536
DEFAULT_GATEWAY_CACHE_TTL_SECONDS = 30.0
GATEWAY_CACHE_FILE = "gateway-health-cache.json"
QUOTA_WARNING_PCT = 25
QUOTA_CRITICAL_PCT = 10

_SAFE_GROUP_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
_WINDOW_SUFFIX_RE = re.compile(r"^(?P<group>.+?)[-_](?P<win>5h|weekly)$", re.IGNORECASE)
_SECRET_SUBSTR_RE = re.compile(
    r"((?:Bearer|Basic|Token|ApiKey)\s+|sk-|sk-ant-|AIza|ghp_|github_pat_)[A-Za-z0-9._-]{6,}",
    re.IGNORECASE,
)

HOST_NATIVE_GROUP_LABELS: dict[str, str] = {
    "gemini": "Gemini 4（Neon / Carbon / Hydrogen）",
    "3p": "Claude / 3P（Claude Opus 5.5 / Sonnet 5.5）",
    "argon": "Argon",
}

HOST_NATIVE_TIER_GROUPS: dict[str, tuple[str, ...]] = {
    "host-native/gemini-4-hydrogen": ("gemini",),
    "host-native/gemini-4-neon": ("gemini",),
    "host-native/gemini-4-carbon": ("gemini",),
    "host-native/orchestrator": ("gemini",),
    "host-native/claude-opus-5.5": ("3p",),
    "host-native/claude-sonnet-5.5": ("3p",),
    "host-native/pro": ("gemini", "3p"),
    "host-native/flash": ("gemini", "3p"),
    "host-native/flash_lite": ("gemini",),
}


def _redact(text: str) -> str:
    return _SECRET_SUBSTR_RE.sub(lambda m: m.group(1) + "<redacted>", str(text or ""))


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    if path.parent.is_symlink() or (path.exists() and path.is_symlink()):
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(payload, stream, ensure_ascii=False, separators=(",", ":"))
            stream.write("\n")
            stream.flush()
        os.replace(tmp_path, path)
    finally:
        tmp_path.unlink(missing_ok=True)


def powertools_quota_path(powertools_dir: Path | None = None) -> Path:
    """Resolve Powertools quota-samples.json path without reading account secrets."""
    if powertools_dir is not None:
        return Path(powertools_dir) / "quota-samples.json"
    configured = os.environ.get("AGY_POWERTOOLS_DATA_DIR")
    if configured:
        return Path(configured).expanduser() / "quota-samples.json"
    return (
        Path.home()
        / ".gemini"
        / "antigravity"
        / "plugin_data"
        / "agy-powertools"
        / "quota-samples.json"
    )


def _strip_account_prefix(raw_id: Any) -> tuple[str, str] | None:
    """Extract only sanitized (group, window); email prefix is immediately discarded."""
    if not isinstance(raw_id, str):
        return None
    text = raw_id.strip()
    if "::" in text:
        _, _, tail = text.partition("::")
    elif "@" in text:
        return None
    else:
        tail = text
    tail = tail.strip().lower()
    if not tail or "@" in tail:
        return None
    match = _WINDOW_SUFFIX_RE.match(tail)
    if match:
        group = match.group("group").strip("-_")
        window = match.group("win").lower()
    else:
        group, window = tail, "5h"
    if not _SAFE_GROUP_RE.fullmatch(group):
        return None
    return group, ("weekly" if window == "weekly" else "5h")


def _finite_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    val = float(value)
    return val if math.isfinite(val) else None


def _nonneg_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and math.isfinite(float(value)):
        ival = int(value)
        return ival if ival >= 0 else None
    return None


def _tone_for_pct(pct: int | None) -> str:
    if pct is None:
        return "unknown"
    if pct < QUOTA_CRITICAL_PCT:
        return "critical"
    if pct < QUOTA_WARNING_PCT:
        return "warning"
    return "ok"


def _iso_from_ms(ms: float | None) -> str | None:
    if ms is None or not math.isfinite(ms) or ms <= 0:
        return None
    try:
        return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    except (OSError, OverflowError, ValueError):
        return None


def _extract_latest_fraction(entry: dict[str, Any]) -> float | None:
    checkpoints = entry.get("checkpoints")
    if isinstance(checkpoints, list) and checkpoints:
        for cp in reversed(checkpoints):
            if not isinstance(cp, dict):
                continue
            frac = _finite_number(cp.get("fraction"))
            if frac is not None:
                return max(0.0, min(1.0, frac))
    direct = _finite_number(entry.get("fraction"))
    if direct is not None:
        return max(0.0, min(1.0, direct))
    pending = entry.get("pendingCheckpoint")
    if isinstance(pending, dict):
        frac = _finite_number(pending.get("fraction"))
        if frac is not None:
            return max(0.0, min(1.0, frac))
    return None


def read_host_native_quota(
    *,
    quota_path: Path | None = None,
    now_ms: float | None = None,
) -> dict[str, Any]:
    """Read and aggregate Powertools quota-samples.json without keeping emails or credentials."""
    target = quota_path or powertools_quota_path()
    current_ms = float(now_ms) if now_ms is not None else time.time() * 1000.0
    base: dict[str, Any] = {
        "available": False,
        "status": "missing",
        "source": "powertools-quota-cache",
        "groups": {},
        "overallTone": "unknown",
        "minPct": None,
        "weeklyTightGroups": [],
        "anyCritical": False,
        "anyWarning": False,
        "avoidRecommended": False,
        "checkedAt": _iso_from_ms(current_ms),
    }
    try:
        if target.is_symlink() or not target.is_file():
            return base
        with target.open("rb") as stream:
            raw = stream.read(MAX_QUOTA_BYTES + 1)
        if len(raw) > MAX_QUOTA_BYTES:
            return {**base, "status": "too_large"}
        parsed = json.loads(raw.decode("utf-8-sig"))
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        return {**base, "status": "error"}

    records = parsed if isinstance(parsed, list) else parsed.get("samples") if isinstance(parsed, dict) else None
    if not isinstance(records, list):
        return {**base, "status": "invalid"}

    grouped_candidates: dict[tuple[str, str], list[tuple[bool, float, bool, float | None, float | None]]] = {}
    for entry in records[:256]:
        if not isinstance(entry, dict):
            continue
        parsed_key = _strip_account_prefix(entry.get("id"))
        if parsed_key is None:
            continue
        frac = _extract_latest_fraction(entry)
        if frac is None:
            continue
        reset_ms = _finite_number(entry.get("resetTimeMs"))
        expired = reset_ms is not None and reset_ms <= current_ms
        active = entry.get("active") is True
        last_at = _finite_number(entry.get("lastAt")) or 0.0
        grouped_candidates.setdefault(parsed_key, []).append((not expired, last_at, active, frac, reset_ms))

    if not grouped_candidates:
        return {**base, "status": "empty"}

    groups: dict[str, dict[str, Any]] = {}
    for (group, window), items in sorted(grouped_candidates.items()):
        live_items = [item for item in items if item[0]]
        if live_items:
            # Prefer active and most recently sampled non-expired record.
            live_items.sort(key=lambda item: (item[2], item[1]), reverse=True)
            _, last_at, active, frac, reset_ms = live_items[0]
            pct = round(frac * 100)
            bucket = {
                "window": window,
                "pct": pct,
                "fraction": round(frac, 4),
                "tone": _tone_for_pct(pct),
                "isReset": False,
                "resetAt": _iso_from_ms(reset_ms),
                "sampleCount": len(live_items),
            }
        else:
            items.sort(key=lambda item: item[1], reverse=True)
            _, last_at, _, _, reset_ms = items[0]
            bucket = {
                "window": window,
                "pct": None,
                "fraction": None,
                "tone": "unknown",
                "isReset": True,
                "resetAt": _iso_from_ms(reset_ms),
                "sampleCount": len(items),
            }
        group_doc = groups.setdefault(
            group,
            {
                "group": group,
                "label": HOST_NATIVE_GROUP_LABELS.get(group, group),
                "fiveHour": None,
                "weekly": None,
                "displayTone": "unknown",
                "effectivePct": None,
                "weeklyTight": False,
                "avoidRecommended": False,
            },
        )
        group_doc["fiveHour" if window == "5h" else "weekly"] = bucket

    weekly_tight_groups: list[str] = []
    pcts: list[int] = []
    any_critical = False
    any_warning = False
    for group, gdoc in groups.items():
        b5 = gdoc.get("fiveHour")
        bw = gdoc.get("weekly")
        weekly_tight = bool(
            bw
            and not bw.get("isReset")
            and bw.get("tone") in ("warning", "critical")
            and (
                b5 is None
                or b5.get("isReset")
                or (bw.get("fraction") is not None and (b5.get("fraction") is None or bw["fraction"] < b5["fraction"]))
            )
        )
        if weekly_tight:
            display_tone = bw["tone"]
            eff_pct = bw.get("pct")
            weekly_tight_groups.append(group)
        elif b5 and not b5.get("isReset"):
            display_tone = b5["tone"]
            eff_pct = b5.get("pct")
        elif bw and not bw.get("isReset"):
            display_tone = bw["tone"]
            eff_pct = bw.get("pct")
        else:
            display_tone = "unknown"
            eff_pct = None

        gdoc["weeklyTight"] = weekly_tight
        gdoc["displayTone"] = display_tone
        gdoc["effectivePct"] = eff_pct
        gdoc["avoidRecommended"] = display_tone == "critical" or weekly_tight
        if eff_pct is not None:
            pcts.append(eff_pct)
        if display_tone == "critical":
            any_critical = True
        elif display_tone == "warning":
            any_warning = True

    overall = "critical" if any_critical else ("warning" if any_warning else ("ok" if pcts else "unknown"))
    return {
        "available": True,
        "status": "ready" if pcts else "reset_pending",
        "source": "powertools-quota-cache",
        "groups": groups,
        "overallTone": overall,
        "minPct": min(pcts) if pcts else None,
        "weeklyTightGroups": sorted(weekly_tight_groups),
        "anyCritical": any_critical,
        "anyWarning": any_warning,
        "avoidRecommended": bool(groups) and all(g["avoidRecommended"] for g in groups.values()),
        "checkedAt": _iso_from_ms(current_ms),
    }


def _gateway_endpoints(base_url: str) -> tuple[str, str, str]:
    parsed = urlparse(base_url.strip())
    origin = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else base_url.strip().rstrip("/")
    clean_base = base_url.strip().rstrip("/")
    v1_base = clean_base if clean_base.endswith("/v1") else f"{origin}/v1"
    return origin, clean_base, v1_base


def _http_get_json(url: str, headers: dict[str, str], *, timeout: float) -> tuple[int | None, Any, str | None]:
    req = urllib.request.Request(url, headers={"Accept": "application/json", **headers}, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(256 * 1024)
        return getattr(resp, "status", 200), json.loads(raw.decode("utf-8")), None
    except urllib.error.HTTPError as exc:
        return exc.code, None, f"HTTP {exc.code}"
    except (urllib.error.URLError, TimeoutError, socket.timeout, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        is_to = isinstance(reason, (TimeoutError, socket.timeout)) or "timed out" in str(reason).lower()
        return None, None, "请求超时" if is_to else _redact(str(reason))[:160]
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, None, "返回非 JSON"


def _extract_gateway_health(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {}
    metrics = payload.get("metrics") if isinstance(payload.get("metrics"), dict) else {}
    pool = payload.get("pool") if isinstance(payload.get("pool"), dict) else {}
    merged = {**payload, **metrics, **pool}
    ready = _nonneg_int(merged.get("accounts_ready", merged.get("accountsReady", merged.get("readyAccounts"))))
    expiring = _nonneg_int(merged.get("expiring_priority", merged.get("expiringPriority")))
    rate_10m = _nonneg_int(merged.get("rate_limited_10m", merged.get("rateLimited10m")))
    ver = merged.get("version") or merged.get("gatewayVersion")
    ok = merged.get("ok")
    status_val = merged.get("status")
    return {
        "ok": ok if isinstance(ok, bool) else (status_val in ("ok", "healthy", "ready") if isinstance(status_val, str) else None),
        "accountsReady": ready,
        "expiringPriority": expiring,
        "rateLimited10m": rate_10m,
        "version": str(ver)[:40] if isinstance(ver, str) and ver.strip() else None,
    }


def _extract_balance_summary(payload: Any) -> dict[str, Any] | None:
    if not isinstance(payload, dict):
        return None
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    if not isinstance(data, dict):
        return None
    out: dict[str, Any] = {}
    for src_keys, dst_key in (
        (("remaining_pct", "remainingPct", "quota_remaining_pct"), "remainingPct"),
        (("remaining", "remaining_balance", "remainingBalance", "available"), "remaining"),
        (("total", "limit", "quota_total"), "total"),
        (("accounts_total", "accountsTotal", "account_count"), "accountsTotal"),
    ):
        for k in src_keys:
            num = _finite_number(data.get(k))
            if num is not None:
                out[dst_key] = round(num, 4)
                break
    currency = data.get("currency") or data.get("unit")
    if isinstance(currency, str) and 0 < len(currency.strip()) <= 16:
        out["currency"] = currency.strip()
    return out or None


def _is_loopback_gateway(url: str) -> tuple[bool, bool]:
    """Return (is_placeholder, is_loopback_http)."""
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return True, False
    is_placeholder = bool(parsed.hostname == "127.0.0.1" and parsed.port == 1)
    host = (parsed.hostname or "").strip("[]").lower()
    is_loopback = parsed.scheme.lower() in {"http", "https"} and host in {"127.0.0.1", "localhost", "::1"}
    return is_placeholder, is_loopback


def read_local_gateway_health(
    *,
    base_url: str | None,
    headers: dict[str, str] | None = None,
    token: str | None = None,
    offline: bool = False,
    state_dir: Path | None = None,
    timeout: float = 1.5,
    cache_ttl: float = DEFAULT_GATEWAY_CACHE_TTL_SECONDS,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """Read loopback WorkBuddy2API-Hub /health & optional /v1/balance-summary."""
    clean_url = str(base_url or "").strip()
    is_placeholder, is_loopback = _is_loopback_gateway(clean_url) if clean_url else (True, False)
    if not clean_url or is_placeholder:
        return {
            "configured": False,
            "available": False,
            "status": "unconfigured",
            "tone": "unknown",
            "source": "none",
            "accountsReady": None,
            "expiringPriority": None,
            "rateLimited10m": None,
            "balance": None,
            "avoidRecommended": False,
            "reason": "未配置本地网关地址",
        }
    if not is_loopback:
        return {
            "configured": True,
            "available": False,
            "status": "non-loopback-skipped",
            "tone": "unknown",
            "source": "skipped",
            "accountsReady": None,
            "expiringPriority": None,
            "rateLimited10m": None,
            "balance": None,
            "avoidRecommended": False,
            "reason": "仅探测本机回环地址网关，已跳过远程地址且未发送鉴权头",
        }

    origin, clean_base, v1_base = _gateway_endpoints(clean_url)
    if offline:
        return {
            "configured": True,
            "available": False,
            "status": "offline-skipped",
            "tone": "unknown",
            "source": "offline",
            "accountsReady": None,
            "expiringPriority": None,
            "rateLimited10m": None,
            "balance": None,
            "avoidRecommended": False,
            "reason": "离线模式未请求本地网关 /health",
        }

    cache_path = (Path(state_dir) / GATEWAY_CACHE_FILE) if state_dir is not None else None
    now_s = time.time()
    if cache_path is not None and not force_refresh:
        try:
            if not cache_path.is_symlink() and cache_path.is_file():
                with cache_path.open("rb") as stream:
                    raw = stream.read(MAX_GATEWAY_CACHE_BYTES + 1)
                if len(raw) <= MAX_GATEWAY_CACHE_BYTES:
                    cached = json.loads(raw.decode("utf-8"))
                    entry_ttl = float(cached.get("ttl") or cache_ttl) if isinstance(cached, dict) else cache_ttl
                    if (
                        isinstance(cached, dict)
                        and cached.get("origin") == origin
                        and isinstance(cached.get("ts"), (int, float))
                        and 0 <= (now_s - float(cached["ts"])) <= min(float(cache_ttl), entry_ttl)
                        and isinstance(cached.get("doc"), dict)
                    ):
                        return {**cached["doc"], "source": "gateway-cache"}
        except (OSError, UnicodeDecodeError, ValueError, TypeError):
            pass

    req_headers = {"User-Agent": "coding-hub-quota/1", **(headers or {})}
    if token and "Authorization" not in req_headers and "authorization" not in req_headers:
        req_headers["Authorization"] = f"Bearer {token}"

    status_code, health_json, err = _http_get_json(f"{origin}/health", req_headers, timeout=timeout)
    if status_code == 404 and clean_base != origin:
        status_code, health_json, err = _http_get_json(f"{clean_base}/health", req_headers, timeout=timeout)

    if status_code is None or status_code >= 400 or not isinstance(health_json, dict):
        doc = {
            "configured": True,
            "available": False,
            "status": "unreachable",
            "tone": "warning",
            "source": "gateway-live",
            "accountsReady": None,
            "expiringPriority": None,
            "rateLimited10m": None,
            "balance": None,
            "avoidRecommended": False,
            "reason": err or f"网关 /health 返回 HTTP {status_code}",
            "checkedAt": _iso_from_ms(now_s * 1000.0),
        }
        if cache_path is not None:
            try:
                _atomic_write_json(cache_path, {"origin": origin, "ts": now_s, "ttl": min(float(cache_ttl), 20.0), "doc": doc})
            except OSError:
                pass
        return doc

    metrics = _extract_gateway_health(health_json)
    bal_code, bal_json, _ = _http_get_json(f"{v1_base}/balance-summary", req_headers, timeout=min(timeout, 1.0))
    balance = _extract_balance_summary(bal_json) if (bal_code == 200 and bal_json is not None) else None

    ready = metrics.get("accountsReady")
    expiring = metrics.get("expiringPriority")
    rate_10m = metrics.get("rateLimited10m")

    avoid = ready == 0
    if ready == 0:
        tone = "critical"
        reason = "本地网关就绪账号为 0（accounts_ready=0）"
    elif (rate_10m or 0) > 0:
        tone = "warning"
        reason = f"本地网关 10 分钟内限流 {rate_10m} 次"
    elif expiring and ready is not None and ready <= expiring:
        tone = "warning"
        reason = f"本地网关 {expiring} 个优先账号即将到期"
    else:
        tone = "ok"
        reason = f"本地网关可用（就绪账号 {ready}）" if ready is not None else "本地网关健康"

    doc = {
        "configured": True,
        "available": True,
        "status": "healthy" if tone == "ok" else ("exhausted" if avoid else "degraded"),
        "tone": tone,
        "source": "gateway-live",
        "accountsReady": ready,
        "expiringPriority": expiring,
        "rateLimited10m": rate_10m,
        "version": metrics.get("version"),
        "balance": balance,
        "avoidRecommended": avoid,
        "reason": reason,
        "checkedAt": _iso_from_ms(now_s * 1000.0),
    }
    if cache_path is not None:
        try:
            _atomic_write_json(cache_path, {"origin": origin, "ts": now_s, "doc": doc})
        except OSError:
            pass
    return doc


def host_native_groups_for_model(model_name: str, channel: str | None = None) -> tuple[str, ...]:
    low = str(model_name or "").lower()
    # Non-Antigravity host models must never inherit Antigravity 5h/weekly quota penalties.
    if any(low.startswith(f"host-native/{h}/") for h in ("workbuddy", "codex", "pi", "claude-code")):
        return ()
    if low in HOST_NATIVE_TIER_GROUPS:
        return HOST_NATIVE_TIER_GROUPS[low]
    if any(tok in low for tok in ("claude", "opus", "sonnet", "3p", "gpt")):
        return ("3p",)
    if "gemini" in low or "lite" in low:
        return ("gemini",)
    if channel == "host-native":
        return ("gemini", "3p")
    return ()


def evaluate_model_quota(
    *,
    model_name: str,
    pool: str,
    channel: str,
    quota_context: dict[str, Any] | None,
) -> dict[str, Any]:
    """Compute pre-flight quota penalty, avoidance flag, and human-readable hint for one candidate."""
    if not isinstance(quota_context, dict):
        return {"scoreDelta": 0, "avoid": False, "tone": "unknown", "reason": None, "warning": None}

    if channel == "host-native":
        hn = quota_context.get("hostNative")
        if not isinstance(hn, dict) or not hn.get("available"):
            return {"scoreDelta": 0, "avoid": False, "tone": "unknown", "reason": None, "warning": None}
        groups_map = hn.get("groups") or {}
        target_keys = host_native_groups_for_model(model_name, channel)
        relevant = [groups_map[k] for k in target_keys if k in groups_map]
        if not relevant:
            return {"scoreDelta": 0, "avoid": False, "tone": "unknown", "reason": None, "warning": None}

        ok_groups = [g for g in relevant if g.get("displayTone") == "ok"]
        crit_groups = [g for g in relevant if g.get("displayTone") == "critical" or g.get("weeklyTight")]
        warn_groups = [g for g in relevant if g.get("displayTone") == "warning" and g not in crit_groups]

        def _fmt_group(g: dict[str, Any]) -> str:
            pct = g.get("effectivePct")
            suffix = f"周限紧 {pct}%" if g.get("weeklyTight") and pct is not None else (f"{pct}%" if pct is not None else g.get("displayTone", ""))
            return f"{g.get('group')} {suffix}".strip()

        if len(crit_groups) == len(relevant):
            summary = "、".join(_fmt_group(g) for g in crit_groups)
            return {
                "scoreDelta": -95,
                "avoid": True,
                "tone": "critical",
                "reason": f"宿主原生额度危急或周限吃紧（{summary}），优先分流至其他可用池",
                "warning": f"宿主原生额度受限（{summary}）",
            }
        if crit_groups or warn_groups:
            affected = crit_groups + warn_groups
            summary = "、".join(_fmt_group(g) for g in affected)
            all_constrained = not ok_groups
            delta = -45 if all_constrained else -25
            return {
                "scoreDelta": delta,
                "avoid": False,
                "tone": "warning",
                "reason": f"宿主原生部分组别剩余额度偏低（{summary}），已适当降权",
                "warning": f"宿主原生额度预警（{summary}）",
            }
        return {"scoreDelta": 6, "avoid": False, "tone": "ok", "reason": None, "warning": None}

    if channel == "local-gateway" and pool == "local":
        gw = quota_context.get("localGateway")
        if not isinstance(gw, dict) or not gw.get("available"):
            return {"scoreDelta": 0, "avoid": False, "tone": "unknown", "reason": None, "warning": None}
        ready = gw.get("accountsReady")
        rate_10m = gw.get("rateLimited10m") or 0
        expiring = gw.get("expiringPriority") or 0
        if ready == 0:
            return {
                "scoreDelta": -120,
                "avoid": True,
                "tone": "critical",
                "reason": "本地网关当前无就绪账号（accounts_ready=0），提前避让",
                "warning": "本地网关无可用就绪账号（accounts_ready=0）",
            }
        if rate_10m > 0:
            heavy = ready is not None and rate_10m >= max(1, ready)
            delta = -45 if heavy else -25
            return {
                "scoreDelta": delta,
                "avoid": False,
                "tone": "warning",
                "reason": f"本地网关近 10 分钟存在限流（rate_limited_10m={rate_10m}），已降权",
                "warning": f"本地网关近期限流 {rate_10m} 次",
            }
        if expiring > 0 and ready is not None and ready <= expiring:
            return {
                "scoreDelta": -12,
                "avoid": False,
                "tone": "warning",
                "reason": f"本地网关优先账号即将到期（expiring_priority={expiring}）",
                "warning": f"本地网关优先账号即将到期（{expiring}）",
            }
        return {"scoreDelta": 4, "avoid": False, "tone": "ok", "reason": None, "warning": None}

    return {"scoreDelta": 0, "avoid": False, "tone": "unknown", "reason": None, "warning": None}


def build_custom_pool_health_summary(
    custom_store: dict[str, Any] | None,
    health_state: dict[str, Any] | None,
) -> dict[str, Any]:
    """Summarize enabled custom providers and active cooldown/auth issues without secrets."""
    store = custom_store or {}
    providers = [p for p in store.get("providers", []) if isinstance(p, dict)]
    enabled = [p for p in providers if p.get("enabled", True)]
    enabled_pids = {p.get("id") for p in enabled if p.get("id")}
    model_count = 0
    for p in enabled:
        unique_names = {
            str(m).strip().casefold()
            for m in [*(p.get("models") or []), *((p.get("modelMapping") or {}).keys())]
            if isinstance(m, str) and m.strip()
        }
        model_count += len(unique_names)
    model_count += sum(
        1
        for item in store.get("customModels", [])
        if isinstance(item, dict) and item.get("enabled", True) and item.get("providerId") in enabled_pids
    )
    p_health_map = (health_state or {}).get("providers") if isinstance(health_state, dict) else {}
    blocked = 0
    degraded = 0
    for prov in enabled:
        pid = prov.get("id")
        entry = (p_health_map or {}).get(pid) if isinstance(p_health_map, dict) else None
        if isinstance(entry, dict):
            p_status = (entry.get("providerStatus") or {}).get("state")
            if p_status in ("auth_error", "unauthorized"):
                blocked += 1
            elif p_status and p_status != "healthy":
                degraded += 1
    if not enabled:
        status, tone = "empty", "unknown"
    elif blocked == len(enabled):
        status, tone = "auth_blocked", "critical"
    elif blocked or degraded:
        status, tone = "degraded", "warning"
    else:
        status, tone = "ready", "ok"
    return {
        "configuredProviders": len(providers),
        "enabledProviders": len(enabled),
        "enabledModels": model_count,
        "blockedProviders": blocked,
        "degradedProviders": degraded,
        "status": status,
        "tone": tone,
    }


def collect_quota_summary(
    *,
    quota_path: Path | None = None,
    gateway_base_url: str | None = None,
    gateway_headers: dict[str, str] | None = None,
    gateway_token: str | None = None,
    offline: bool = False,
    state_dir: Path | None = None,
    custom_store: dict[str, Any] | None = None,
    health_state: dict[str, Any] | None = None,
    gateway_timeout: float = 1.5,
    current_host: str | None = None,
    current_host_name: str | None = None,
) -> dict[str, Any]:
    """Collect unified, sanitized multi-pool quota & health summary."""
    host_native = read_host_native_quota(quota_path=quota_path)
    if current_host:
        host_native["currentHost"] = current_host
    if current_host_name:
        host_native["currentHostName"] = current_host_name
    local_gateway = read_local_gateway_health(
        base_url=gateway_base_url,
        headers=gateway_headers,
        token=gateway_token,
        offline=offline,
        state_dir=state_dir,
        timeout=gateway_timeout,
    )
    custom_pool = build_custom_pool_health_summary(custom_store, health_state)
    return {
        "hostNative": host_native,
        "localGateway": local_gateway,
        "customPool": custom_pool,
    }
