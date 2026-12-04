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
TARGETS = {
    "antigravity": lambda: Path(os.environ.get("ANTIGRAVITY_HOME", Path.home() / ".gemini" / "config")) / "plugins" / "coding-hub",
    "claude-code": lambda: Path(os.environ.get("CLAUDE_CONFIG_DIR", Path.home() / ".claude")) / "plugins" / "coding-hub",
    "codex": lambda: Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")) / "plugins" / "coding-hub",
    "gemini-cli": lambda: Path.home() / ".gemini" / "extensions" / "coding-hub",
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
        # Update files in place so Windows processes holding a CWD lock on `dest` (e.g. live MCP/sidecar) do not fail rmtree().
        shutil.copytree(
            PLUGIN_ROOT,
            dest,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".git", "node_modules"),
            dirs_exist_ok=True,
        )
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
    parser.add_argument("--target", choices=("antigravity", "claude-code", "codex", "gemini-cli", "all"), required=True)
    parser.add_argument("--hub-root", help="编程综合体核心仓库根目录")
    parser.add_argument("--dry-run", action="store_true", help="只预览不写入")
    args = parser.parse_args(argv)

    hub_root = resolve_hub_root(args.hub_root)
    targets = list(TARGETS) if args.target == "all" else [args.target]
    for t in targets:
        install_to(t, hub_root, args.dry_run)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
