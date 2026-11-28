#!/usr/bin/env python3
"""Locate the installed coding hub without duplicating its routing runtime."""

import json
import os
from pathlib import Path
import runpy
import sys


def find_hub() -> Path:
    override = os.environ.get("CODING_HUB_ROOT")
    if override:
        return Path(override).expanduser().resolve()
    location = Path(__file__).resolve().parents[1] / "hub-location.json"
    if location.is_file():
        data = json.loads(location.read_text(encoding="utf-8-sig"))
        return Path(data["hubRoot"]).resolve()
    for parent in Path(__file__).resolve().parents:
        if (parent / "skills/task-model-routing/scripts/team-runner.py").is_file():
            return parent
    raise ValueError("找不到团队执行器；请重新运行编程综合体的 Install-TeamSkill.ps1")


def main() -> int:
    try:
        hub = find_hub()
        target = hub / "skills/task-model-routing/scripts/team-runner.py"
        if not target.is_file():
            raise ValueError("编程综合体路径已变更，请重新安装团队技能")
    except (OSError, ValueError, KeyError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    sys.argv[0] = str(target)
    runpy.run_path(str(target), run_name="__main__")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
