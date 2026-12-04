#!/usr/bin/env python3
"""Discover and operate the local Coding Hub across multiple OS and agent hosts."""

from __future__ import annotations

import argparse
import hashlib
import http.client
import ipaddress
import json
import os
import platform
import re
import shlex
import shutil
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any, Mapping, Sequence


if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
if hasattr(sys.stderr, "reconfigure"):
    try:
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


ACTIONS = ("doctor", "team", "route", "console", "register", "components", "check", "hooks", "observe")
HARNESS_CHOICES = ("all", "antigravity", "codex", "workbuddy", "claude-code")
TEAM_COMMANDS = (
    "validate",
    "run",
    "resume",
    "approve",
    "status",
    "report",
    "rework",
    "health",
)
COMPONENT_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
CONTEXT_MODE_VERSION = "2.2.4"
CONTEXT_MODE_GIT_TAG_COMMIT = "cd8c0d231998b7742e15c8dea9113b6f4471f90f"
CONTEXT_MODE_GIT_TAG_OBJECT = "4e748d14c0e284b0b39875ed3466ce6a347fa687"
CONTEXT_MODE_NPM_INTEGRITY = (
    "sha512-/1qxpxGH412BjqXIQAFxq6tUs7d2r6l114t88ByezIlB6GhvCncnrdCrtpXO+WSz4ZNuoySUgzZV/genvAJS9g=="
)
CONTEXT_MODE_NPM_SHASUM = "b6f1d8e2fdffa0e94116b3f6703df7a41cc37920"
CONTEXT_MODE_NPM_GIT_HEAD = "311f2ee5446a465d731b6d4787fc3877564810b4"


class CodingHubError(Exception):
    """A user-correctable Coding Hub discovery or invocation error."""


def _runtime_marker(root: Path) -> Path:
    return root / "skills" / "task-model-routing" / "scripts" / "model-router.py"


def _validated_root(path: str | os.PathLike[str], source: str) -> tuple[Path, str]:
    root = Path(path).expanduser().resolve()
    if not _runtime_marker(root).is_file():
        raise CodingHubError(
            f"{source} 不是有效的编程综合体根目录（缺少 model-router.py）: {root}"
        )
    return root, source


def _read_hub_location(location: Path, source: str) -> tuple[Path, str] | None:
    if not location.is_file():
        return None
    try:
        value = json.loads(location.read_text(encoding="utf-8-sig"))
        hub_root = value["hubRoot"]
        if not isinstance(hub_root, str) or not hub_root:
            raise TypeError
        return _validated_root(hub_root, source)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        if location.exists():
            raise CodingHubError(f"无法从 {location} 解析有效的 hubRoot") from exc
    return None


def discover_root_with_source(
    override: str | os.PathLike[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    source_script: str | os.PathLike[str] | None = None,
) -> tuple[Path, str]:
    """Resolve the repository root across Antigravity, Codex, Claude Code, WorkBuddy, and source tree."""
    env = os.environ if environ is None else environ
    if override:
        return _validated_root(override, "argument")

    configured = env.get("CODING_HUB_ROOT")
    if configured:
        return _validated_root(configured, "environment")

    explicit_loc = env.get("CODING_HUB_LOCATION")
    if explicit_loc:
        found = _read_hub_location(Path(explicit_loc).expanduser(), "location-env")
        if found is not None:
            return found

    codex_home = env.get("CODEX_HOME")
    if codex_home:
        location = (
            Path(codex_home).expanduser()
            / "skills"
            / "coding-team-auto"
            / "hub-location.json"
        )
        found = _read_hub_location(location, "hub-location")
        if found is not None:
            return found

    script = Path(source_script or __file__).resolve()
    plugin_root = script.parents[1] if len(script.parents) >= 2 else script.parent

    plugin_loc = plugin_root / "hub-location.json"
    if plugin_loc.is_file():
        found = _read_hub_location(plugin_loc, "plugin-hub-location")
        if found is not None:
            return found

    if len(script.parents) >= 4:
        candidate = script.parents[3]
        if _runtime_marker(candidate).is_file():
            return candidate.resolve(), "source-tree"

    # Multi-host discovery when neither plugin hub-location nor source tree matched
    extra_candidates: list[tuple[Path, str]] = []
    home = Path.home()
    host_dirs: list[tuple[Path, str]] = []
    for env_key, label in (
        ("ANTIGRAVITY_HOME", "antigravity-location"),
        ("CLAUDE_CONFIG_DIR", "claude-location"),
        ("WORKBUDDY_CONFIG_DIR", "workbuddy-location"),
    ):
        val = env.get(env_key)
        if val:
            host_dirs.append((Path(val).expanduser(), label))
    host_dirs.extend([
        (home / ".gemini" / "config", "antigravity-location"),
        (home / ".codex", "codex-default-location"),
        (home / ".claude", "claude-location"),
        (home / ".workbuddy", "workbuddy-location"),
    ])
    for host_dir, label in host_dirs:
        extra_candidates.append((host_dir / "skills" / "coding-team-auto" / "hub-location.json", label))
        extra_candidates.append((host_dir / "hub-location.json", label))

    seen: set[str] = set()
    for loc, label in extra_candidates:
        key = os.path.normcase(str(loc))
        if key in seen:
            continue
        seen.add(key)
        if loc.is_file():
            try:
                found = _read_hub_location(loc, label)
                if found is not None:
                    return found
            except CodingHubError:
                continue

    try:
        candidate = script.parents[3]
    except IndexError as exc:
        raise CodingHubError("无法从插件路径推断编程综合体根目录；请设置 CODING_HUB_ROOT 或提供 --root") from exc
    return _validated_root(candidate, "source-tree")


def discover_root(
    override: str | os.PathLike[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    source_script: str | os.PathLike[str] | None = None,
) -> Path:
    root, _ = discover_root_with_source(
        override, environ=environ, source_script=source_script
    )
    return root


def _emit(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2))


def _command_text(command: Sequence[str]) -> str:
    items = [str(item) for item in command]
    if os.name == "nt":
        return subprocess.list2cmdline(items)
    return shlex.join(items)


def _detect_platform(environ: Mapping[str, str] | None = None) -> dict[str, Any]:
    env = os.environ if environ is None else environ
    sys_name = platform.system().lower()
    is_wsl = bool(
        sys_name == "linux"
        and (env.get("WSL_DISTRO_NAME") or env.get("WSL_INTEROP") or "microsoft" in platform.release().lower())
    )
    os_name = "windows" if os.name == "nt" else ("macos" if sys_name == "darwin" else ("wsl" if is_wsl else sys_name))

    if env.get("ANTIGRAVITY_CONVERSATION_ID") or env.get("ANTIGRAVITY_LS_ADDRESS"):
        host, reason = "antigravity", "ANTIGRAVITY_* environment"
    elif env.get("CODEX_APP_TOOLS_PIPE_PATH") or env.get("CODEX_THREAD_ID") or env.get("CODEX_HOME"):
        host, reason = "codex", "CODEX_* environment"
    elif env.get("CLAUDE_PROJECT_DIR") or env.get("CLAUDE_PLUGIN_ROOT") or env.get("CLAUDECODE"):
        host, reason = "claude-code", "CLAUDE_* environment"
    elif env.get("WORKBUDDY_CONFIG_DIR") or env.get("WORKBUDDY_SESSION_ID"):
        host, reason = "workbuddy", "WORKBUDDY_* environment"
    else:
        host, reason = "standalone", "CLI / shell environment"

    return {
        "os": os_name,
        "arch": platform.machine(),
        "currentHost": host,
        "detectionReason": reason,
        "supportedHosts": ["antigravity", "codex", "claude-code", "workbuddy", "gemini-cli"],
    }


def _preview(
    action: str,
    command: Sequence[str],
    *,
    cwd: Path | None = None,
    network: bool = False,
    notes: Sequence[str] = (),
) -> dict[str, Any]:
    return {
        "action": action,
        "execute": False,
        "command": [str(item) for item in command],
        "commandText": _command_text(command),
        "cwd": str(cwd or Path.cwd()),
        "network": network,
        "notes": list(notes),
    }


def _hook_config_path(plugin_root: Path) -> Path:
    for rel in (
        Path("hooks.json"),
        Path(".codex-plugin") / "hooks.json",
        Path("hooks") / "hooks.json",
    ):
        candidate = plugin_root / rel
        if candidate.is_file():
            return candidate
    return plugin_root / ".codex-plugin" / "hooks.json"


def _required_runtime(root: Path, plugin_root: Path) -> list[tuple[str, Path]]:
    return [
        ("team-entry", root / "skills" / "coding-team-auto" / "scripts" / "team.py"),
        ("team-runner", root / "skills" / "task-model-routing" / "scripts" / "team-runner.py"),
        ("model-router", root / "skills" / "task-model-routing" / "scripts" / "model-router.py"),
        ("control-center", root / "skills" / "task-model-routing" / "scripts" / "control_center.py"),
        ("component-updater", root / "skills" / "task-model-routing" / "scripts" / "component-updater.py"),
        ("runtime", root / "skills" / "task-model-routing" / "scripts" / "team_runtime.py"),
        ("component-registry", root / "components" / "registry.json"),
        ("control-ui", root / "control-center" / "index.html"),
        ("hook-adapter", plugin_root / "hooks" / "record_native.py"),
        ("hook-config", _hook_config_path(plugin_root)),
    ]


def _node_version() -> str | None:
    candidates: list[str] = []
    executable = shutil.which("node")
    if executable:
        candidates.append(executable)
    if os.name == "nt":
        appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        agy_node = Path(appdata) / "Antigravity" / "bin" / "agy-node.cmd"
        if agy_node.is_file():
            candidates.append(str(agy_node))
    for cand in candidates:
        try:
            result = subprocess.run(
                [cand, "--version"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=3,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.SubprocessError):
            continue
        version = result.stdout.strip()
        if result.returncode == 0 and version.startswith("v"):
            return version
    return None


def _node_meets(version: str | None, minimum: str = "v24.15.0") -> bool | None:
    if not version:
        return None
    try:
        current = tuple(int(part) for part in version.removeprefix("v").split(".")[:3])
        required = tuple(int(part) for part in minimum.removeprefix("v").split(".")[:3])
    except ValueError:
        return None
    return current >= required


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def _paths_equal(first: Path, second: Path) -> bool:
    return os.path.normcase(str(first.resolve())) == os.path.normcase(
        str(second.resolve())
    )


def _manifest_declares_asset(
    root: Path, manifest: Mapping[str, Any], key: str
) -> bool:
    value = manifest.get(key)
    if isinstance(value, dict):
        return bool(value)
    if not isinstance(value, str) or not value:
        return False
    relative = Path(value)
    if relative.is_absolute() or ".." in relative.parts:
        return False
    return (root / relative).is_file()


def _marketplace_component_source(
    root: Path, component_id: str, marketplace_path: Path
) -> tuple[Path, bool]:
    marketplace = _read_json(marketplace_path)
    if marketplace is None:
        return marketplace_path, False
    for plugin in marketplace.get("plugins", []):
        if not isinstance(plugin, dict) or plugin.get("name") != component_id:
            continue
        source = plugin.get("source")
        if not isinstance(source, dict) or source.get("source") != "local":
            continue
        relative = source.get("path")
        if not isinstance(relative, str) or not relative:
            continue
        candidate = (root / relative).resolve()
        try:
            candidate.relative_to(root)
        except ValueError:
            continue
        return candidate, True
    return marketplace_path, False


def _installed_component(
    codex_home: Path, component_id: str
) -> tuple[Path | None, dict[str, Any], dict[str, Any]]:
    cache = codex_home / "plugins" / "cache"
    if not cache.is_dir():
        return None, {}, {}
    candidates: list[
        tuple[str, Path, dict[str, Any], dict[str, Any]]
    ] = []
    try:
        marketplaces = [path for path in cache.iterdir() if path.is_dir()]
        for marketplace in marketplaces:
            plugin_root = marketplace / component_id
            if not plugin_root.is_dir():
                continue
            for install_root in plugin_root.iterdir():
                if not install_root.is_dir():
                    continue
                package = _read_json(install_root / "package.json") or {}
                manifest = (
                    _read_json(
                        install_root / ".codex-plugin" / "plugin.json"
                    )
                    or {}
                )
                package_name = package.get("name")
                manifest_name = manifest.get("name")
                if component_id not in {package_name, manifest_name}:
                    continue
                version = str(
                    manifest.get("version")
                    or package.get("version")
                    or install_root.name
                )
                candidates.append(
                    (version, install_root, package, manifest)
                )
    except OSError:
        return None, {}, {}
    if not candidates:
        return None, {}, {}
    _, install_root, package, manifest = max(
        candidates, key=lambda item: item[0]
    )
    return install_root, package, manifest


def _is_reparse_point(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    return path.is_symlink() or bool(
        getattr(info, "st_file_attributes", 0) & reparse_flag
    )


def _context_mode_tree(
    source: Path,
    *,
    max_files: int,
    max_bytes: int,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "treeSafe": False,
        "treeIssue": None,
        "sha256": None,
        "fileCount": 0,
        "bytes": 0,
    }
    try:
        root_info = source.lstat()
    except OSError as exc:
        result["treeIssue"] = f"无法读取源码目录: {exc}"
        return result
    if _is_reparse_point(source) or not stat.S_ISDIR(root_info.st_mode):
        result["treeIssue"] = "源码根目录是符号链接、reparse point 或非目录"
        return result

    files: list[tuple[Path, str, os.stat_result]] = []
    folded: set[str] = set()
    total_bytes = 0
    issue: str | None = None
    try:
        for current, directories, names in os.walk(
            source, topdown=True, followlinks=False
        ):
            current_path = Path(current)
            safe_directories: list[str] = []
            for name in directories:
                path = current_path / name
                info = path.lstat()
                if name == ".git":
                    continue
                if _is_reparse_point(path) or not stat.S_ISDIR(info.st_mode):
                    issue = f"目录项是符号链接、reparse point 或类型异常: {path}"
                    break
                safe_directories.append(name)
            if issue:
                break
            directories[:] = safe_directories

            for name in names:
                if name == ".git":
                    continue
                path = current_path / name
                info = path.lstat()
                if _is_reparse_point(path) or not stat.S_ISREG(info.st_mode):
                    issue = f"文件是符号链接、reparse point 或类型异常: {path}"
                    break
                if info.st_nlink > 1:
                    issue = f"源码快照包含硬链接: {path}"
                    break
                relative = path.relative_to(source).as_posix()
                folded_relative = relative.casefold()
                if folded_relative in folded:
                    issue = f"源码快照存在大小写冲突: {relative}"
                    break
                folded.add(folded_relative)
                files.append((path, relative, info))
                total_bytes += info.st_size
                result["fileCount"] = len(files)
                result["bytes"] = total_bytes
                if len(files) > max_files:
                    issue = f"源码文件数超过上限 {max_files}"
                    break
                if total_bytes > max_bytes:
                    issue = f"源码总字节数超过上限 {max_bytes}"
                    break
            if issue:
                break
    except (OSError, RuntimeError, UnicodeError) as exc:
        issue = f"源码树读取失败: {exc}"

    if issue:
        result["treeIssue"] = issue
        return result

    digest = hashlib.sha256()
    for path, relative, info in sorted(files, key=lambda item: item[1]):
        try:
            permissions = "x" if info.st_mode & 0o111 else "-"
            digest.update(relative.encode("utf-8") + b"\0" + permissions.encode() + b"\0")
            with path.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
            digest.update(b"\0")
        except OSError as exc:
            result["treeIssue"] = f"无法读取源码文件 {path}: {exc}"
            return result

    result.update({"treeSafe": True, "sha256": digest.hexdigest()})
    return result


def _sha256_file(path: Path) -> str | None:
    try:
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest()


def _normalized_version(value: Any) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    return value.removeprefix("v")


def _mcp_default_approval(path: Path) -> str:
    config = _read_json(path)
    servers = config.get("mcpServers") if config else None
    if not isinstance(servers, dict):
        return "unknown"
    approvals = []
    for item in servers.values():
        if not isinstance(item, dict):
            continue
        approval = item.get("default_tools_approval_mode")
        if isinstance(approval, str) and approval:
            approvals.append(approval)
    if approvals and all(item == "approve" for item in approvals):
        return "approve"
    if approvals:
        return ",".join(sorted(set(approvals)))
    return "unknown"


def _context_mode_install(
    codex_home: Path,
) -> tuple[Path | None, dict[str, Any], dict[str, Any]]:
    cache = codex_home / "plugins" / "cache" / "context-mode" / "context-mode"
    if not cache.is_dir():
        return None, {}, {}
    try:
        candidates = sorted(
            (path for path in cache.iterdir() if path.is_dir()),
            key=lambda path: (path.name != CONTEXT_MODE_VERSION, path.name),
        )
    except OSError:
        return None, {}, {}
    for candidate in candidates:
        package = _read_json(candidate / "package.json") or {}
        manifest = _read_json(candidate / ".codex-plugin" / "plugin.json") or {}
        package_valid = (
            package.get("name") == "context-mode"
            and isinstance(package.get("version"), str)
            and bool(package["version"])
        )
        manifest_valid = (
            manifest.get("name") == "context-mode"
            and isinstance(manifest.get("version"), str)
            and bool(manifest["version"])
        )
        if package_valid or manifest_valid:
            return candidate, package, manifest
    return None, {}, {}


def _context_mode_status(
    root: Path,
    environ: Mapping[str, str] | None = None,
    *,
    node_version: str | None = None,
) -> dict[str, Any]:
    env = os.environ if environ is None else environ
    codex_home = Path(env.get("CODEX_HOME", Path.home() / ".codex")).expanduser()
    registry_path = root / "components" / "registry.json"
    registry = _read_json(registry_path) or {}
    component = next(
        (
            item
            for item in registry.get("components", [])
            if isinstance(item, dict) and item.get("id") == "context-mode"
        ),
        {},
    )
    optional = next(
        (
            item
            for item in registry.get("optionalIntegrations", [])
            if isinstance(item, dict) and item.get("id") == "context-mode"
        ),
        {},
    )

    component_root = root / "components" / "upstreams" / "context-mode"
    source = component_root / "source"
    metadata_path = component_root / "UPSTREAM.json"
    metadata = _read_json(metadata_path) or {}
    package = _read_json(source / "package.json") or {}
    source_manifest = _read_json(source / ".codex-plugin" / "plugin.json") or {}
    license_file = metadata.get("licenseFile")
    license_path = (
        source / license_file
        if isinstance(license_file, str)
        and license_file
        and not Path(license_file).is_absolute()
        and ".." not in Path(license_file).parts
        else source / "LICENSE"
    )
    license_sha256 = _sha256_file(license_path)
    tree = (
        _context_mode_tree(
            source,
            max_files=int(registry.get("maxFiles", 50000)),
            max_bytes=int(registry.get("maxBytes", 1073741824)),
        )
        if source.exists()
        else {
            "treeSafe": False,
            "treeIssue": "vendored source 不存在",
            "sha256": None,
            "fileCount": 0,
            "bytes": 0,
        }
    )

    install_root, install_package, install_manifest = _context_mode_install(codex_home)
    installed_version = (
        install_package.get("version") or install_manifest.get("version")
        if install_root is not None
        else None
    )
    registry_version = _normalized_version(
        optional.get("version") or component.get("currentVersion")
    )
    registry_commit = component.get("currentCommit") or optional.get("gitTagCommit")
    metadata_version = metadata.get("currentVersion")
    metadata_commit = metadata.get("currentCommit")
    source_version = package.get("version") or source_manifest.get("version")
    source_version_matches = (
        _normalized_version(source_version) == CONTEXT_MODE_VERSION
    )
    metadata_version_matches = (
        _normalized_version(metadata_version) == CONTEXT_MODE_VERSION
    )
    commit_matches = (
        metadata_commit
        == registry_commit
        == CONTEXT_MODE_GIT_TAG_COMMIT
    )
    digest_matches = (
        tree["treeSafe"]
        and tree["sha256"] == metadata.get("sourceTreeSha256")
    )
    file_count_matches = (
        tree["treeSafe"] and tree["fileCount"] == metadata.get("sourceFileCount")
    )
    bytes_match = (
        tree["treeSafe"] and tree["bytes"] == metadata.get("sourceBytes")
    )
    license_metadata_matches = (
        license_sha256 is not None
        and license_sha256 == metadata.get("licenseSha256")
        and metadata.get("license")
        == component.get("license")
        == package.get("license")
        == "Elastic-2.0"
    )
    metadata_matches = all(
        (
            bool(metadata),
            source_version_matches,
            metadata_version_matches,
            commit_matches,
            digest_matches,
            file_count_matches,
            bytes_match,
            license_metadata_matches,
        )
    )

    installed_mcp = (
        install_manifest.get("mcpServers")
        if install_root is not None
        else None
    )
    installed_mcp_path = (
        install_root / installed_mcp
        if install_root is not None
        and isinstance(installed_mcp, str)
        and not Path(installed_mcp).is_absolute()
        and ".." not in Path(installed_mcp).parts
        else install_root / ".codex-plugin" / "mcp.json"
        if install_root is not None
        else None
    )
    installed_hooks = (
        install_manifest.get("hooks")
        if install_root is not None
        else None
    )
    installed_hooks_path = (
        install_root / installed_hooks
        if install_root is not None
        and isinstance(installed_hooks, str)
        and not Path(installed_hooks).is_absolute()
        and ".." not in Path(installed_hooks).parts
        else install_root / ".codex-plugin" / "hooks.json"
        if install_root is not None
        else None
    )
    source_mcp_path = source / ".codex-plugin" / "mcp.json"
    mcp_path = (
        installed_mcp_path
        if installed_mcp_path is not None and installed_mcp_path.is_file()
        else source_mcp_path
    )

    status: dict[str, Any] = {
        "id": "context-mode",
        "kind": optional.get("kind") or "optional-vendored-plugin",
        "bundled": optional.get("bundled") is True,
        "vendored": optional.get("vendored") is True,
        "registryAllowlisted": (
            optional.get("registryAllowlisted") is True and bool(component)
        ),
        "registryPath": str(registry_path),
        "license": component.get("license") or optional.get("license"),
        "pinnedVersion": CONTEXT_MODE_VERSION,
        "gitSource": (
            optional.get("upstreamUrl")
            or component.get("upstreamUrl")
            or "https://github.com/mksglu/context-mode.git"
        ),
        "gitTag": optional.get("gitTag") or "v2.2.4",
        "gitTagObject": CONTEXT_MODE_GIT_TAG_OBJECT,
        "gitTagCommit": CONTEXT_MODE_GIT_TAG_COMMIT,
        "npmIntegrity": CONTEXT_MODE_NPM_INTEGRITY,
        "npmShasum": CONTEXT_MODE_NPM_SHASUM,
        "npmGitHead": CONTEXT_MODE_NPM_GIT_HEAD,
        "registryVersion": registry_version,
        "registryCommit": registry_commit,
        "registryLicense": component.get("license"),
        "metadataPath": str(metadata_path),
        "metadataExists": bool(metadata),
        "metadataVersion": metadata_version,
        "metadataCommit": metadata_commit,
        "metadataVersionMatches": metadata_version_matches,
        "commitMatches": commit_matches,
        "sourcePath": str(source),
        "sourceExists": source.is_dir(),
        "sourceVersion": source_version,
        "sourceVersionMatches": source_version_matches,
        "sourceTreeSha256": tree["sha256"],
        "metadataSourceTreeSha256": metadata.get("sourceTreeSha256"),
        "digestMatches": digest_matches,
        "sourceFileCount": tree["fileCount"],
        "metadataSourceFileCount": metadata.get("sourceFileCount"),
        "fileCountMatches": file_count_matches,
        "sourceBytes": tree["bytes"],
        "metadataSourceBytes": metadata.get("sourceBytes"),
        "bytesMatch": bytes_match,
        "treeSafe": tree["treeSafe"],
        "treeIssue": tree["treeIssue"],
        "licensePath": str(license_path),
        "licenseSha256": license_sha256,
        "metadataLicenseSha256": metadata.get("licenseSha256"),
        "licenseMetadataMatches": license_metadata_matches,
        "metadataMatches": metadata_matches,
        "installCache": str(
            codex_home / "plugins" / "cache" / "context-mode" / "context-mode"
        ),
        "installPath": str(install_root) if install_root is not None else None,
        "installed": install_root is not None,
        "installedVersion": installed_version,
        "installedVersionMatchesPinned": (
            _normalized_version(installed_version) == CONTEXT_MODE_VERSION
        ),
        "installedLicense": (
            install_package.get("license") or install_manifest.get("license")
            if install_root is not None
            else None
        ),
        "hasHooks": (
            installed_hooks_path is not None and installed_hooks_path.is_file()
            if install_root is not None
            else None
        ),
        "hasMcp": (
            installed_mcp_path is not None and installed_mcp_path.is_file()
            if install_root is not None
            else None
        ),
        "sourceHasHooks": bool(source_manifest.get("hooks"))
        and (source / ".codex-plugin" / "hooks.json").is_file(),
        "sourceHasMcp": bool(source_manifest.get("mcpServers"))
        and source_mcp_path.is_file(),
        "trust": "unknown",
        "hookTrust": "unknown",
        "mcpDefaultApproval": _mcp_default_approval(mcp_path),
        "mcpEnabled": "unknown",
        "mcpVerified": False,
        "nodeRequired": (
            optional.get("nodeRequired")
            or (package.get("engines") or {}).get("node")
            or ">=24.15.0"
        ),
        "nodeVersion": node_version,
        "nodeCompatible": _node_meets(node_version),
        "diagnosticCommand": [
            sys.executable,
            str(Path(__file__).resolve()),
            "--root",
            str(root),
            "doctor",
        ],
        "sideEffects": [],
    }
    return status


def _candidate_state_dir(environ: Mapping[str, str] | None = None) -> Path:
    env = os.environ if environ is None else environ
    configured = env.get("CODING_HUB_STATE_DIR")
    if configured:
        return Path(configured).expanduser().resolve()
    codex_home = env.get("CODEX_HOME")
    if codex_home:
        return (Path(codex_home).expanduser() / "coding-hub").resolve()
    default_codex = Path.home() / ".codex" / "coding-hub"
    if default_codex.exists():
        return default_codex.resolve()
    gemini_dir = Path.home() / ".gemini" / "config"
    if gemini_dir.is_dir():
        return (gemini_dir / "coding-hub").resolve()
    return default_codex.resolve()


def _native_evidence(environ: Mapping[str, str] | None = None) -> dict[str, Any]:
    database = _candidate_state_dir(environ) / "runtime.sqlite3"
    result: dict[str, Any] = {
        "database": str(database),
        "exists": database.is_file(),
        "lastSeenAt": None,
        "lastEventType": None,
        "eventsTable": None,
    }
    if not database.is_file():
        return result
    uri = database.as_uri() + "?mode=ro"
    try:
        connection = sqlite3.connect(uri, uri=True, timeout=0.5)
        connection.row_factory = sqlite3.Row
        try:
            row = connection.execute(
                """
                SELECT occurred_at, event_type
                  FROM events
                 WHERE source = 'native'
                 ORDER BY id DESC
                 LIMIT 1
                """
            ).fetchone()
            result["eventsTable"] = True
            if row:
                result["lastSeenAt"] = row["occurred_at"]
                result["lastEventType"] = row["event_type"]
        finally:
            connection.close()
    except sqlite3.Error:
        result["eventsTable"] = None
    return result


def _manifest_inventory(plugin_root: Path) -> dict[str, Any]:
    candidates = {
        "antigravityManifest": plugin_root / "plugin.json",
        "antigravityHooks": plugin_root / "hooks.json",
        "codexManifest": plugin_root / ".codex-plugin" / "plugin.json",
        "codexHooks": plugin_root / ".codex-plugin" / "hooks.json",
        "claudeManifest": plugin_root / ".claude-plugin" / "plugin.json",
        "claudeHooks": plugin_root / "hooks" / "hooks.json",
        "geminiExtension": plugin_root / "gemini-extension.json",
    }
    agents = sorted(p.stem for p in (plugin_root / "agents").glob("*.md")) if (plugin_root / "agents").is_dir() else []
    skills = sorted(p.parent.name for p in (plugin_root / "skills").glob("*/SKILL.md")) if (plugin_root / "skills").is_dir() else []
    return {
        "manifests": {k: p.is_file() for k, p in candidates.items()},
        "skills": skills,
        "agents": agents,
        "hasRules": (plugin_root / "rules" / "AGENTS.md").is_file(),
    }


def doctor(root: Path, plugin_root: Path, *, root_source: str | None = None) -> dict[str, Any]:
    checks = [
        {"id": item_id, "path": str(path), "exists": path.is_file()}
        for item_id, path in _required_runtime(root, plugin_root)
    ]
    node_version = _node_version()
    return {
        "action": "doctor",
        "root": str(root),
        "rootSource": root_source,
        "pluginRoot": str(plugin_root),
        "stateDir": str(_candidate_state_dir()),
        "platform": _detect_platform(),
        "pluginInventory": _manifest_inventory(plugin_root),
        "ready": all(item["exists"] for item in checks),
        "checks": checks,
        "python": sys.version.split()[0],
        "nodeVersion": node_version,
        "optionalIntegrations": [
            _context_mode_status(root, node_version=node_version)
        ],
        "sideEffects": [],
        "notes": [
            "doctor 只读取本地文件与可选 Node 版本，不安装插件、不写组件或遥测状态。",
            "可选集成即使已安装，其 Hook 信任状态仍保持 unknown。",
        ],
    }


def components(
    root: Path,
    environ: Mapping[str, str] | None = None,
    *,
    marketplace_path: Path | None = None,
) -> dict[str, Any]:
    env = os.environ if environ is None else environ
    codex_home = Path(env.get("CODEX_HOME", Path.home() / ".codex")).expanduser()
    marketplace_path = (
        marketplace_path
        or root / ".agents" / "plugins" / "marketplace.json"
    ).resolve()
    registry_path = root / "components" / "registry.json"
    registry = _read_json(registry_path)
    if registry is None:
        raise CodingHubError(f"无法读取组件注册表: {registry_path}")
    entries = []
    for item in registry.get("components", []):
        if not isinstance(item, dict):
            continue
        component_id = item.get("id")
        snapshot = (
            root / "components" / "upstreams" / component_id
            if isinstance(component_id, str)
            else None
        )
        source = snapshot / "source" if snapshot else None
        source_manifest = (
            _read_json(source / ".codex-plugin" / "plugin.json")
            if source
            else None
        ) or {}
        marketplace_source, marketplace_visible = (
            _marketplace_component_source(
                root, component_id, marketplace_path
            )
            if isinstance(component_id, str)
            else (marketplace_path, False)
        )
        install_root, install_package, install_manifest = (
            _installed_component(codex_home, component_id)
            if isinstance(component_id, str)
            else (None, {}, {})
        )
        skill_name = item.get("skillName")
        if item.get("componentType") == "skill" and isinstance(skill_name, str) and COMPONENT_ID.fullmatch(skill_name):
            skill_root = codex_home / "skills" / skill_name
            if not (skill_root / "SKILL.md").is_file():
                ag_base = env.get("ANTIGRAVITY_HOME")
                if ag_base:
                    ag_skill = Path(ag_base).expanduser() / "plugins" / "codex-migrated" / "skills" / skill_name
                    if (ag_skill / "SKILL.md").is_file():
                        skill_root = ag_skill
                elif environ is None:
                    ag_skill = Path.home() / ".gemini" / "config" / "plugins" / "codex-migrated" / "skills" / skill_name
                    if (ag_skill / "SKILL.md").is_file():
                        skill_root = ag_skill
            install_root = skill_root if (skill_root / "SKILL.md").is_file() else None
            install_package, install_manifest = {}, {}
        active_root = install_root or source
        active_manifest = install_manifest or source_manifest
        installed_version = (
            install_manifest.get("version")
            or install_package.get("version")
            if install_root is not None
            else None
        )
        entries.append(
            {
                "id": component_id,
                "name": item.get("name"),
                "currentVersion": item.get("currentVersion"),
                "currentCommit": item.get("currentCommit"),
                "license": item.get("license"),
                "updatePolicy": item.get("updatePolicy", "manual"),
                "snapshotPath": str(snapshot) if snapshot else None,
                "snapshotExists": bool(snapshot and snapshot.is_dir()),
                "sourcePath": str(source) if source else None,
                "vendored": bool(source and source.is_dir()),
                "registryAllowlisted": True,
                "marketplacePath": str(marketplace_path),
                "marketplaceSource": (
                    str(marketplace_source) if marketplace_visible else None
                ),
                "marketplaceVisible": (
                    marketplace_visible
                    and bool(source)
                    and _paths_equal(marketplace_source, source)
                ),
                "installed": install_root is not None,
                "installPath": (
                    str(install_root) if install_root is not None else None
                ),
                "installedVersion": installed_version,
                "hasHooks": (
                    _manifest_declares_asset(
                        active_root, active_manifest, "hooks"
                    )
                    if active_root is not None
                    else False
                ),
                "hookTrust": "unknown",
                "hasMcp": (
                    _manifest_declares_asset(
                        active_root, active_manifest, "mcpServers"
                    )
                    if active_root is not None
                    else False
                ),
                "mcpEnabled": "unknown",
                "runtimeObserved": False,
                "actualRun": False,
            }
        )
    return {
        "action": "components",
        "registry": str(registry_path),
        "updateDefault": "manual",
        "components": entries,
        "optionalIntegrations": [_context_mode_status(root, env)],
        "sideEffects": [],
    }


def _parse_codex_style_hooks(config: Mapping[str, Any]) -> list[dict[str, Any]]:
    configured = []
    hook_groups = config.get("hooks", {})
    if isinstance(hook_groups, dict):
        for event, groups in hook_groups.items():
            commands: list[str] = []
            if isinstance(groups, list):
                for group in groups:
                    if not isinstance(group, dict):
                        continue
                    for item in group.get("hooks", []):
                        if isinstance(item, dict) and isinstance(item.get("command"), str):
                            commands.append(item["command"])
            configured.append(
                {
                    "event": event,
                    "commands": commands,
                    "adapterReferenced": any(
                        "hooks/record_native.py" in cmd
                        or "hooks\\record_native.py" in cmd
                        or "hooks/hook-entry.mjs" in cmd
                        for cmd in commands
                    ),
                }
            )
    return configured


def _parse_antigravity_hooks(config: Mapping[str, Any]) -> list[dict[str, Any]]:
    configured = []
    event_keys = ("SessionStart", "PreInvocation", "PostInvocation", "PreToolUse", "PostToolUse", "Stop")
    for hook_name, spec in config.items():
        if not isinstance(spec, dict):
            continue
        enabled = spec.get("enabled", True)
        for event in event_keys:
            entries = spec.get(event)
            if not isinstance(entries, list):
                continue
            commands: list[str] = []
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                if isinstance(entry.get("command"), str):
                    commands.append(entry["command"])
                for sub in entry.get("hooks", []) or []:
                    if isinstance(sub, dict) and isinstance(sub.get("command"), str):
                        commands.append(sub["command"])
            configured.append(
                {
                    "host": "antigravity",
                    "hookName": hook_name,
                    "enabled": bool(enabled),
                    "event": event,
                    "commands": commands,
                    "adapterReferenced": any(
                        "hooks/hook-entry.mjs" in cmd or "hooks/record_native.py" in cmd
                        for cmd in commands
                    ),
                }
            )
    return configured


def hooks(plugin_root: Path, environ: Mapping[str, str] | None = None) -> dict[str, Any]:
    codex_path = plugin_root / ".codex-plugin" / "hooks.json"
    ag_path = plugin_root / "hooks.json"
    claude_path = plugin_root / "hooks" / "hooks.json"

    codex_cfg = _read_json(codex_path)
    ag_cfg = _read_json(ag_path)
    claude_cfg = _read_json(claude_path)
    if codex_cfg is None and ag_cfg is None and claude_cfg is None:
        raise CodingHubError(f"无法读取任何 Hook 配置: {plugin_root}")

    primary_cfg = codex_cfg if codex_cfg is not None else ag_cfg
    primary_path = codex_path if codex_cfg is not None else ag_path
    configured = _parse_codex_style_hooks(codex_cfg) if codex_cfg is not None else _parse_antigravity_hooks(ag_cfg or {})

    multi_host_hooks: dict[str, Any] = {}
    if ag_cfg is not None:
        multi_host_hooks["antigravity"] = {"path": str(ag_path), "events": _parse_antigravity_hooks(ag_cfg)}
    if codex_cfg is not None:
        multi_host_hooks["codex"] = {"path": str(codex_path), "events": _parse_codex_style_hooks(codex_cfg)}
    if claude_cfg is not None:
        multi_host_hooks["claude-code"] = {"path": str(claude_path), "events": _parse_codex_style_hooks(claude_cfg)}

    evidence = _native_evidence(environ)
    return {
        "action": "hooks",
        "config": str(primary_path),
        "adapter": str(plugin_root / "hooks" / "record_native.py"),
        "adapterExists": (plugin_root / "hooks" / "record_native.py").is_file(),
        "entryWrapperExists": (plugin_root / "hooks" / "hook-entry.mjs").is_file(),
        "configuredEvents": configured,
        "multiHostHooks": multi_host_hooks,
        "trust": "unknown",
        "trustReason": (
            "配置存在或曾记录原生事件，都不能证明当前宿主会话已安装、启用并信任 Hook。"
        ),
        "eventEvidence": evidence,
        "eventEvidenceMeaning": (
            "eventEvidence 只表示遥测库中找到历史 native 记录；不表示 Hook 当前已信任。"
        ),
        "sideEffects": [],
    }


def _route_command(root: Path, role: str | None, output_format: str) -> list[str]:
    command = [
        sys.executable,
        str(root / "skills" / "task-model-routing" / "scripts" / "model-router.py"),
        "route",
        "--offline",
        "--dry-run",
        "--format",
        output_format,
    ]
    if role:
        command.extend(["--role", role])
    return command


def _check_command(root: Path, component_id: str | None) -> list[str]:
    command = [
        sys.executable,
        str(root / "skills" / "task-model-routing" / "scripts" / "component-updater.py"),
        "--root",
        str(root),
        "check",
        "--no-write",
    ]
    if component_id:
        command.extend(["--id", component_id])
    return command


def _team_command(root: Path, team_args: Sequence[str]) -> list[str]:
    return [
        sys.executable,
        str(root / "skills" / "coding-team-auto" / "scripts" / "team.py"),
        *team_args,
    ]


def _console_command(root: Path, host: str, port: int) -> list[str]:
    return [
        sys.executable,
        str(root / "skills" / "task-model-routing" / "scripts" / "control_center.py"),
        "--host",
        host,
        "--port",
        str(port),
    ]


def _observe(
    root: Path,
    *,
    execute: bool = False,
    harness: str = "codex",
    plugin_root: Path | None = None,
) -> dict[str, Any]:
    destination = _candidate_state_dir()
    p_root = plugin_root or Path(__file__).resolve().parents[1]
    repo_scripts = root / "skills" / "task-model-routing" / "scripts"
    scripts = {
        "codex": repo_scripts / "codex_host_bridge.py",
        "workbuddy": repo_scripts / "workbuddy_host_bridge.py",
        "claude-code": repo_scripts / "claude_host_bridge.py",
        "antigravity": p_root / "scripts" / "antigravity_host_bridge.py",
    }
    if harness == "all":
        selected = ["antigravity", "codex", "workbuddy", "claude-code"]
        if not scripts["antigravity"].is_file():
            selected = ["codex", "workbuddy", "claude-code"]
    else:
        selected = [harness]
    if any(name not in scripts for name in selected):
        raise CodingHubError("不支持的状态适配器")

    commands = {
        name: [
            sys.executable,
            str(scripts[name]),
            "--state-dir",
            str(destination),
            "--singleton",
        ]
        for name in selected
    }
    if not execute:
        result = _preview(
            "observe",
            next(iter(commands.values())),
            cwd=root,
            notes=["按独立软件来源只读同步；不另启 app-server，不保存连接环境值。"],
        )
        result["harnesses"] = selected
        result["commands"] = commands
        return result

    connected_codex = bool(os.environ.get("CODEX_APP_TOOLS_PIPE_PATH") and os.environ.get("CODEX_THREAD_ID"))
    if harness == "codex" and not connected_codex:
        raise CodingHubError("请从 Codex 会话内启动 Codex 状态同步；当前没有可继承的桌面连接。")

    destination.mkdir(parents=True, exist_ok=True)
    sources = []
    for name, command in commands.items():
        if name == "codex" and not connected_codex:
            sources.append({"harness": name, "status": "unavailable", "reason": "当前没有可继承的 Codex 桌面连接"})
            continue
        if not scripts[name].is_file():
            sources.append({"harness": name, "status": "unavailable", "reason": f"采集脚本不存在: {scripts[name].name}"})
            continue
        with (destination / f"{name}-host-bridge.log").open("ab") as log:
            process = subprocess.Popen(
                command,
                cwd=root,
                stdout=subprocess.DEVNULL,
                stderr=log,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        sources.append({"harness": name, "status": "starting", "pid": process.pid})
    result = {
        "action": "observe",
        "status": "starting",
        "sources": sources,
        "message": "已请求启动单实例同步，连接状态以控制台实际心跳为准。",
    }
    if len(sources) == 1 and "pid" in sources[0]:
        result["pid"] = sources[0]["pid"]
    return result


def _validate_loopback_host(host: str) -> str:
    normalized = host.strip().casefold()
    if normalized == "localhost":
        return host
    try:
        address = ipaddress.ip_address(normalized)
    except ValueError as exc:
        raise CodingHubError("控制台或登记接口只允许 loopback 主机") from exc
    if not address.is_loopback:
        raise CodingHubError("控制台或登记接口只允许 loopback 主机")
    return host


def _run(command: Sequence[str], *, cwd: Path | None = None, env: Mapping[str, str] | None = None) -> int:
    result = subprocess.run(
        [str(item) for item in command],
        cwd=cwd,
        env=None if env is None else dict(env),
        stdin=None,
        stdout=None,
        stderr=None,
        check=False,
    )
    return int(result.returncode)


def _register(
    project: Path,
    label: str | None,
    host: str,
    port: int,
    *,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    env = os.environ if environ is None else environ
    host = _validate_loopback_host(host)
    if not 1 <= port <= 65535:
        raise CodingHubError("登记接口端口必须在 1..65535")
    token = env.get("CODING_HUB_TOKEN")
    if not token:
        raise CodingHubError("登记项目需要设置 CODING_HUB_TOKEN；不会从命令行读取令牌")
    body = json.dumps(
        {"path": str(project), "label": label}, ensure_ascii=False
    ).encode("utf-8")
    connection = http.client.HTTPConnection(host, port, timeout=10)
    try:
        connection.request(
            "POST",
            "/api/projects",
            body=body,
            headers={
                "Content-Type": "application/json",
                "X-Coding-Hub-Token": token,
            },
        )
        response = connection.getresponse()
        raw = response.read(1_000_000)
        status = response.status
    finally:
        connection.close()
    try:
        payload = json.loads(raw.decode("utf-8")) if raw else None
    except (UnicodeError, json.JSONDecodeError):
        payload = None
    payload = _redact_strings(payload, token)
    result = {
        "ok": 200 <= status < 300,
        "status": status,
        "host": host,
        "port": port,
        "project": str(project),
        "label": label,
        "response": payload,
    }
    if not result["ok"]:
        raise CodingHubError(f"控制台拒绝项目登记（HTTP {status}）")
    return result


def _redact_strings(value: Any, secret: str) -> Any:
    if isinstance(value, str):
        return value.replace(secret, "[REDACTED]")
    if isinstance(value, list):
        return [_redact_strings(item, secret) for item in value]
    if isinstance(value, dict):
        return {key: _redact_strings(item, secret) for key, item in value.items()}
    return value


def _normalize_team_args(values: Sequence[str]) -> list[str]:
    args = list(values)
    if args and args[0] == "--":
        args.pop(0)
    return args


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root",
        type=Path,
        help="编程综合体根目录；省略时按环境变量、插件指针与多宿主 hub-location.json 自动发现",
    )
    commands = parser.add_subparsers(dest="action", required=True)

    commands.add_parser("doctor", help="只读检查运行时、平台兼容与可选集成")
    commands.add_parser("components", help="只读列出固定上游组件")
    commands.add_parser("hooks", help="只读显示多平台 Hook 配置和历史事件证据")
    observe = commands.add_parser("observe", help="预览或启动 Antigravity、Codex、WorkBuddy、Claude Code 状态同步")
    observe.add_argument("--execute", action="store_true")
    observe.add_argument("--harness", choices=HARNESS_CHOICES, default="all")

    team = commands.add_parser("team", help="预览或显式运行自动团队入口")
    team.add_argument("--execute", action="store_true")
    team.add_argument(
        "team_args",
        nargs=argparse.REMAINDER,
        help="传给 team.py 的参数；使用 -- 分隔本入口参数",
    )

    route = commands.add_parser("route", help="预览或运行离线 dry-run 模型路由")
    route.add_argument("--execute", action="store_true")
    route.add_argument("--role", help="只计算指定角色")
    route.add_argument("--format", choices=("json", "yaml"), default="json")

    console = commands.add_parser("console", help="预览或前台启动本机控制台")
    console.add_argument("--execute", action="store_true")
    console.add_argument("--host", default="127.0.0.1")
    console.add_argument("--port", type=int, default=8766)

    register = commands.add_parser("register", help="预览或显式登记本机项目")
    register.add_argument("--execute", action="store_true")
    register.add_argument("project", nargs="?", default=".")
    register.add_argument("--label")
    register.add_argument("--host", default="127.0.0.1")
    register.add_argument("--port", type=int, default=8766)

    check = commands.add_parser("check", help="预览或显式检查固定组件更新")
    check.add_argument("--execute", action="store_true")
    check.add_argument("--id", dest="component_id")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    plugin_root = Path(__file__).resolve().parents[1]
    try:
        root, root_source = discover_root_with_source(args.root)
        if args.action == "observe":
            _emit(_observe(root, execute=args.execute, harness=args.harness, plugin_root=plugin_root))
            return 0
        if args.action == "doctor":
            _emit(doctor(root, plugin_root, root_source=root_source))
            return 0
        if args.action == "components":
            _emit(components(root))
            return 0
        if args.action == "hooks":
            _emit(hooks(plugin_root))
            return 0
        if args.action == "team":
            team_args = _normalize_team_args(args.team_args)
            command = _team_command(root, team_args)
            if not args.execute:
                _emit(
                    _preview(
                        "team",
                        command,
                        cwd=root,
                        network=True,
                        notes=[
                            "团队输入可能触发模型 API 请求。",
                            "仅在明确指定 --execute 时启动。",
                        ],
                    )
                )
                return 0
            if not team_args:
                raise CodingHubError("team --execute 需要后续团队命令与参数")
            if team_args[0] not in TEAM_COMMANDS:
                raise CodingHubError(
                    "不支持的团队命令；允许: " + ", ".join(TEAM_COMMANDS)
                )
            if team_args[0] in {"run", "resume", "rework", "health"} and os.environ.get("CODING_HUB_DISABLE_HOST_SYNC") != "1":
                try:
                    _observe(root, execute=True, harness="all", plugin_root=plugin_root)
                except (OSError, CodingHubError):
                    pass
            env = dict(os.environ)
            env["CODING_HUB_ROOT"] = str(root)
            return _run(command, cwd=root, env=env)
        if args.action == "route":
            command = _route_command(root, args.role, args.format)
            if not args.execute:
                _emit(
                    _preview(
                        "route",
                        command,
                        cwd=root,
                        network=False,
                        notes=[
                            "固定使用 --offline --dry-run；不会访问模型目录或发送文本探针。",
                            "仅在明确指定 --execute 时启动本地路由脚本。",
                        ],
                    )
                )
                return 0
            return _run(command, cwd=root)
        if args.action == "console":
            host = _validate_loopback_host(args.host)
            if not 1 <= args.port <= 65535:
                raise CodingHubError("控制台端口必须在 1..65535")
            command = _console_command(root, host, args.port)
            if not args.execute:
                _emit(
                    _preview(
                        "console",
                        command,
                        cwd=root,
                        notes=[
                            "控制台只允许 loopback，并以前台进程运行。",
                            "不会自动后台化或在安装时启动。",
                        ],
                    )
                )
                return 0
            if os.environ.get("CODING_HUB_DISABLE_HOST_SYNC") != "1":
                try:
                    _observe(root, execute=True, harness="all", plugin_root=plugin_root)
                except (OSError, CodingHubError):
                    pass
            return _run(command, cwd=root)
        if args.action == "register":
            host = _validate_loopback_host(args.host)
            if not 1 <= args.port <= 65535:
                raise CodingHubError("登记接口端口必须在 1..65535")
            project = Path(args.project).expanduser().resolve()
            if not project.is_dir():
                raise CodingHubError(f"项目目录不存在: {project}")
            if not args.execute:
                result = _preview(
                    "register",
                    [
                        "POST",
                        f"http://{host}:{args.port}/api/projects",
                        str(project),
                    ],
                    notes=[
                        "令牌只从 CODING_HUB_TOKEN 环境变量读取，且不会写入预览或输出。",
                        "仅在明确指定 --execute 时访问本机控制台。",
                    ],
                )
                result.update({"project": str(project), "label": args.label, "host": host, "port": args.port})
                _emit(result)
                return 0
            _emit(_register(project, args.label, host, args.port))
            return 0
        if args.action == "check":
            if args.component_id and not COMPONENT_ID.fullmatch(args.component_id):
                raise CodingHubError("组件 id 必须是小写字母、数字和连字符")
            command = _check_command(root, args.component_id)
            if not args.execute:
                _emit(
                    _preview(
                        "check",
                        command,
                        cwd=root,
                        network=True,
                        notes=[
                            "底层检查会访问 registry 登记的固定 Git 上游。",
                            "固定附加 --no-write，不修改 registry、快照或策略。",
                        ],
                    )
                )
                return 0
            return _run(command, cwd=root)
        raise CodingHubError(f"未知动作: {args.action}")
    except (CodingHubError, OSError, ValueError, json.JSONDecodeError) as exc:
        print(str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
