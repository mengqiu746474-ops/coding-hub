#!/usr/bin/env python3
"""Cross-platform installer/sync helper for the multi-host Coding Hub plugin."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path


PLUGIN_ROOT = Path(__file__).resolve().parents[1]


def _configured_agent_dir(
    agent_id: str,
    default_dir: Path,
    *,
    env_vars: tuple[str, ...] = (),
    subpath: tuple[str, ...] = ("plugins", "coding-hub"),
) -> Path:
    for key in env_vars:
        val = os.environ.get(key)
        if val and val.strip():
            return Path(val.strip()).expanduser().joinpath(*subpath)
    state_dir = Path(os.environ.get("CODING_HUB_STATE_DIR") or (Path.home() / ".codex" / "coding-hub")).expanduser()
    cfg_path = state_dir / "agent-paths.json"
    if cfg_path.is_file():
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
            prefer_install = cfg.get("preferInstallDirForData", True)
            default_root = cfg.get("defaultInstallRoot")
            for item in cfg.get("agents") or ():
                if str(item.get("id") or "").casefold() == agent_id.casefold():
                    data_dir = item.get("dataDir")
                    install_dir = item.get("installDir")
                    chosen = data_dir or (install_dir if prefer_install else None) or default_root
                    if isinstance(chosen, str) and chosen.strip():
                        return Path(chosen.strip()).expanduser().joinpath(*subpath)
            if isinstance(default_root, str) and default_root.strip():
                return Path(default_root.strip()).expanduser().joinpath(*subpath)
        except (OSError, ValueError, TypeError):
            pass
    return default_dir.joinpath(*subpath)


TARGETS = {
    "antigravity": lambda: _configured_agent_dir("antigravity", Path.home() / ".gemini" / "config", env_vars=("ANTIGRAVITY_HOME",)),
    "claude-code": lambda: _configured_agent_dir("claude-code", Path.home() / ".claude", env_vars=("CLAUDE_CONFIG_DIR",)),
    "codex": lambda: _configured_agent_dir("codex", Path.home() / ".codex", env_vars=("CODEX_HOME",)),
    "gemini-cli": lambda: _configured_agent_dir("gemini-cli", Path.home() / ".gemini" / "extensions", subpath=("coding-hub",)),
    "workbuddy": lambda: _configured_agent_dir(
        "workbuddy",
        Path("D:/WorkBuddy") if Path("D:/WorkBuddy").exists() else (Path.home() / ".workbuddy"),
        env_vars=("WORKBUDDY_HOME", "WORKBUDDY_DATA_DIR"),
    ),
}


def resolve_hub_root(explicit: str | None) -> Path:
    if explicit:
        p = Path(explicit).expanduser().resolve()
        if (p / "skills" / "task-model-routing" / "scripts" / "model-router.py").is_file():
            return p
        raise SystemExit(f"无效的 --hub-root: {p}")
    loc = PLUGIN_ROOT / "hub-location.json"
    if loc.is_file():
        data = json.loads(loc.read_text(encoding="utf-8-sig"))
        if isinstance(data, dict) and data.get("hubRoot"):
            return Path(data["hubRoot"]).expanduser().resolve()
    raise SystemExit("未找到 hubRoot，请通过 --hub-root 指定编程综合体仓库路径。")


def install_to(target_name: str, hub_root: Path, dry_run: bool) -> None:
    dest = TARGETS[target_name]().expanduser().resolve()
    if dest == PLUGIN_ROOT.resolve():
        print(f"[{target_name}] 已就位: {dest}")
        return
    if dry_run:
        print(f"[{target_name}] 将同步 {PLUGIN_ROOT} -> {dest} (hubRoot={hub_root})")
        return
    if dest.exists():
        # Update files in place so Windows processes holding a CWD lock on `dest` do not fail rmtree(),
        # while pruning obsolete tracked files (preserving node_modules and .git).
        expected_rel = {
            p.relative_to(PLUGIN_ROOT)
            for p in PLUGIN_ROOT.rglob("*")
            if p.is_file() and not any(part in {"__pycache__", ".git", "node_modules"} for part in p.parts)
            and p.suffix != ".pyc"
        }
        shutil.copytree(
            PLUGIN_ROOT,
            dest,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".git", "node_modules"),
            dirs_exist_ok=True,
        )
        for existing in list(dest.rglob("*")):
            if not existing.is_file():
                continue
            rel = existing.relative_to(dest)
            if any(part in {"__pycache__", ".git", "node_modules"} for part in rel.parts):
                continue
            if rel.as_posix() == "hub-location.json" or rel in expected_rel:
                continue
            try:
                existing.unlink()
            except OSError:
                pass
    else:
        shutil.copytree(
            PLUGIN_ROOT,
            dest,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".git", "node_modules"),
        )
    (dest / "hub-location.json").write_text(
        json.dumps({"hubRoot": str(hub_root)}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"[{target_name}] 已安装: {dest}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", choices=("antigravity", "claude-code", "codex", "gemini-cli", "workbuddy", "all"), required=True)
    parser.add_argument("--hub-root", help="编程综合体核心仓库根目录")
    parser.add_argument("--dry-run", action="store_true", help="只预览不写入")
    args = parser.parse_args(argv)

    hub_root = resolve_hub_root(args.hub_root)
    targets = ["antigravity", "claude-code", "codex", "gemini-cli", "workbuddy"] if args.target == "all" else [args.target]
    for t in targets:
        install_to(t, hub_root, args.dry_run)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
