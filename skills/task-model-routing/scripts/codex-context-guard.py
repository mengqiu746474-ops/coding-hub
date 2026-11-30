#!/usr/bin/env python3
"""Preview/apply early compaction without changing model windows or credentials.

Local files only; no prompts, history, or credentials are printed or uploaded.
The running desktop process may need to reload config before this takes effect.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import tomllib
from datetime import datetime, timezone


def positive(value):
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def root_settings(text, values):
    """Change only root scalars; TOML roundtrip validates all preserved values."""
    original = tomllib.loads(text)
    lines = text.splitlines(keepends=True)
    newline = "\r\n" if "\r\n" in text else "\n"
    boundary = next((i for i, line in enumerate(lines)
                     if re.match(r"\s*\[", line)), len(lines))
    head = "".join(lines[:boundary])
    for key, value in values.items():
        assignment = f"{key} = {json.dumps(value)}"
        pattern = re.compile(r"(?m)^" + re.escape(key) + r"\s*=[^\r\n]*")
        head, count = pattern.subn(assignment, head)
        if count == 0:
            if head and not head.endswith(("\r", "\n")):
                head += newline
            head += assignment + newline
    updated = head + "".join(lines[boundary:])
    expected = {**original, **values}
    if tomllib.loads(updated) != expected:
        raise ValueError("Root edit would change unrelated TOML values; refusing")
    return updated


def prepare(home, percent=70, ceiling=None):
    if not 10 <= percent <= 75 or (ceiling is not None and not positive(ceiling)):
        raise ValueError("percent must be 10..75 and an optional ceiling must be positive")
    config_path = home / "config.toml"
    config_bytes = config_path.read_bytes()
    config_text = config_bytes.decode("utf-8-sig")
    cfg = tomllib.loads(config_text)
    name = cfg.get("model_catalog_json")
    if not isinstance(name, str) or not name:
        raise ValueError("An explicit model_catalog_json is required; no guessed windows")
    catalog_path = (home / name).resolve()
    if catalog_path == config_path.resolve():
        raise ValueError("Catalog and config must be different files")
    catalog_bytes = catalog_path.read_bytes()
    catalog = json.loads(catalog_bytes.decode("utf-8-sig"))
    models = catalog.get("models")
    if not isinstance(models, list) or not models:
        raise ValueError("Catalog must contain a nonempty models list")
    changed_catalog = copy.deepcopy(catalog)
    budgets = []
    changes = []
    for model in changed_catalog["models"]:
        window = model.get("context_window")
        effective = model.get("effective_context_window_percent", 95)
        if not positive(window) or not positive(effective) or effective > 100:
            raise ValueError("Every catalog model needs a positive, explicit context window")
        budget = window * effective * percent // 10000
        if ceiling is not None:
            budget = min(ceiling, budget)
        if budget < 1:
            raise ValueError("Context budget is too small")
        previous = model.get("auto_compact_token_limit")
        if previous is not None and not positive(previous):
            raise ValueError("Existing compaction thresholds must be positive integers")
        limit = min(budget, previous) if previous is not None else budget
        model["auto_compact_token_limit"] = limit
        budgets.append(limit)
        if previous != limit:
            changes.append({"model": model.get("slug"), "window": window,
                            "before": previous, "after": limit})
    override = cfg.get("model_context_window")
    if override is not None:
        if not positive(override):
            raise ValueError("Invalid explicit model_context_window")
        override_budget = override * 95 * percent // 10000
        if override_budget < 1:
            raise ValueError("Explicit context window is too small")
        budgets.append(override_budget)
    # Default: retain each model's useful context. A shared cap is opt-in;
    # it trades more summaries for headroom when switching to smaller models.
    # Existing explicit root limits/windows are checked rather than ignored.
    existing = cfg.get("model_auto_compact_token_limit")
    if existing is not None:
        if not positive(existing):
            raise ValueError("Invalid root compaction threshold")
        budgets.append(existing)
    post = cfg.get("model_post_turn_compact_threshold_percent", 0)
    if not isinstance(post, int) or isinstance(post, bool) or not 0 <= post <= 100:
        raise ValueError("Invalid post-turn threshold")
    settings = {"model_auto_compact_token_limit_scope": "total",
                "model_post_turn_compact_threshold_percent": min(post or percent, percent)}
    if ceiling is not None or existing is not None or override is not None:
        settings["model_auto_compact_token_limit"] = min(budgets)
    updated_config = root_settings(config_text, settings).encode("utf-8")
    if config_bytes.startswith(b"\xef\xbb\xbf"):
        updated_config = b"\xef\xbb\xbf" + updated_config
    updated_catalog = (json.dumps(changed_catalog, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    if not changes:
        updated_catalog = catalog_bytes
    updates = [(config_path, config_bytes, updated_config),
               (catalog_path, catalog_bytes, updated_catalog)]
    updates = [item for item in updates if item[1] != item[2]]
    return updates, {"settings": settings, "mode": "shared-cap" if ceiling is not None else "per-model",
                     "modelsChecked": len(models),
                     "catalogChanges": changes,
                     "restartPerformed": False, "liveCompactionVerified": False,
                     "limitations": ["Applies after configuration/catalog reload",
                         "Does not repair an already oversized native session",
                         "Unknown provider limits and newly added models require rechecking",
                         "Profiles or desktop turn overrides may take precedence"]}


def apply(home, updates):
    if not updates:
        return None
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    backup = home / "backups" / ("context-guard-" + stamp)
    backup.mkdir(parents=True, exist_ok=False)
    manifest = []
    for i, (path, before, after) in enumerate(updates):
        if path.read_bytes() != before:
            raise ValueError("File changed after preview; refusing to overwrite")
        saved = backup / f"{i}-{path.name}"
        saved.write_bytes(before)
        manifest.append({"path": str(path), "backup": saved.name,
                         "beforeSha256": hashlib.sha256(before).hexdigest(),
                         "afterSha256": hashlib.sha256(after).hexdigest()})
    (backup / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    # Keep partial failure recoverable. No automatic rollback can overwrite
    # concurrent edits; backups and hashes identify exactly what was changed.
    for path, before, after in updates:
        if path.read_bytes() != before:
            raise ValueError("Concurrent edit detected; inspect backup manifest")
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="wb", prefix=".context-guard-",
                                             dir=path.parent, delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(after)
                stream.flush()
                os.fsync(stream.fileno())
            shutil.copymode(path, temporary)
            if path.read_bytes() != before:
                raise ValueError("Concurrent edit detected before replace")
            os.replace(temporary, path)
        finally:
            if temporary is not None and temporary.exists():
                temporary.unlink()
    return str(backup)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex-home", type=Path,
                        default=Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))))
    parser.add_argument("--percent", type=int, default=70)
    parser.add_argument("--ceiling", type=int,
                        help="Opt-in shared token cap; increases compaction frequency on large models")
    parser.add_argument("--apply", action="store_true", help="Default is a read-only preview")
    args = parser.parse_args()
    try:
        home = args.codex_home.resolve()
        updates, report = prepare(home, args.percent, args.ceiling)
        report["filesToChange"] = len(updates)
        report["applied"] = args.apply
        if args.apply:
            report["backupDirectory"] = apply(home, updates)
        print(json.dumps(report, ensure_ascii=True, indent=2))
        return 0
    except (ValueError, OSError, TypeError, AttributeError):
        # Do not echo parser exceptions: malformed configuration may contain secrets.
        print("Context guard refused the input or encountered an I/O failure; no secret values logged.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
