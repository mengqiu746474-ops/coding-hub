#!/usr/bin/env python3
"""Vendor and update allowlisted upstream components without running them.

The updater keeps a reproducible source snapshot for every installed commit and
stores local adaptations outside that snapshot. Remote repositories can be
read only through the registry allowlist. Updates require an explicit commit,
preserve licenses, and never invoke upstream scripts or automatically create a
Git commit in this repository. Safe repository-internal symlinks and explicitly
allowlisted submodules are normalized and inventoried when a component opts in.
"""

from __future__ import annotations

import argparse
import contextlib
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import posixpath
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from typing import Any, Iterator
from urllib.parse import urlparse


SCHEMA_VERSION = 1
DEFAULT_MAX_FILES = 50_000
DEFAULT_MAX_BYTES = 1024 * 1024 * 1024
ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
COMMIT = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
LICENSE_NAMES = ("LICENSE", "LICENSE.txt", "LICENSE.md", "COPYING", "COPYING.txt")
NOTICE_NAMES = ("NOTICE", "NOTICE.txt", "NOTICE.md")
SENSITIVE_ENV = re.compile(r"token|secret|password|credential|authorization|cookie", re.I)
NO_UPDATE_MESSAGE = "当前快照与上游跟踪分支一致，没有发现可更新提交。"
NOT_CHECKED_MESSAGE = "尚未检查更新。"
STALE_CHECK_MESSAGE = "最近一次检查针对其他提交，已隐藏过期摘要；请重新检查。"


class ComponentError(Exception):
    pass


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def _json_read(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError as exc:
        raise ComponentError(f"文件不存在: {path}") from exc
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ComponentError(f"无法读取 JSON: {path}: {type(exc).__name__}") from exc


def _atomic_json_write(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    fd, temp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    temp = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _atomic_json_transaction(entries: list[tuple[Path, Any]]) -> None:
    """Write related JSON files together and restore all originals on failure."""
    paths = [path for path, _ in entries]
    if len(set(paths)) != len(paths):
        raise ComponentError("JSON 事务包含重复路径")
    originals: dict[Path, bytes | None] = {}
    written: list[Path] = []
    for path, _ in entries:
        info = _safe_file_info(path)
        originals[path] = path.read_bytes() if info is not None else None
    for path, value in entries:
        try:
            _atomic_json_write(path, value)
        except Exception as exc:
            rollback_errors = []
            for previous in reversed(written):
                try:
                    original = originals[previous]
                    if original is None:
                        previous.unlink(missing_ok=True)
                    else:
                        _atomic_bytes_write(previous, original)
                except Exception as rollback_exc:
                    rollback_errors.append(f"{previous.name}: {type(rollback_exc).__name__}")
            if rollback_errors:
                raise ComponentError(
                    "组件状态写入失败且回滚不完整: " + ", ".join(rollback_errors)
                ) from exc
            raise
        written.append(path)


def _atomic_bytes_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    temp = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _safe_file_info(path: Path) -> os.stat_result | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise ComponentError(f"不允许符号链接或重解析点: {path}")
    return info


def _assert_directory(path: Path) -> None:
    info = _safe_file_info(path)
    if info is None or not stat.S_ISDIR(info.st_mode):
        raise ComponentError(f"目录不存在或类型不正确: {path}")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _registry_path(root: Path) -> Path:
    return root / "components" / "registry.json"


def _descriptions_path(root: Path) -> Path:
    return root / "components" / "descriptions.json"


def _required_description_text(value: Any, field: str, component_id: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ComponentError(
            f"组件描述 {component_id}.{field} 必须是非空字符串"
        )
    return value.strip()


def _validate_last_check(value: Any, component_id: str) -> None:
    if value is None:
        return
    if not isinstance(value, dict):
        raise ComponentError(f"组件描述 {component_id}.lastCheck 必须是对象或 null")
    commit = value.get("commit")
    if not isinstance(commit, str) or not COMMIT.fullmatch(commit):
        raise ComponentError(f"组件描述 {component_id}.lastCheck.commit 无效")
    _required_description_text(value.get("checkedAt"), "lastCheck.checkedAt", component_id)
    summary = value.get("summary")
    if summary is not None and not isinstance(summary, str):
        raise ComponentError(f"组件描述 {component_id}.lastCheck.summary 必须是字符串")
    highlights = value.get("highlights")
    if highlights is not None and (
        not isinstance(highlights, list)
        or any(
        not isinstance(item, str) for item in highlights
        )
    ):
        raise ComponentError(
            f"组件描述 {component_id}.lastCheck.highlights 必须是字符串数组"
        )


def load_descriptions(root: Path | None = None) -> dict[str, Any] | None:
    """Load the optional user-facing component catalog."""
    root = (root or _repo_root()).resolve()
    path = _descriptions_path(root)
    info = _safe_file_info(path)
    if info is None:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise ComponentError(f"组件描述文件类型不正确: {path}")
    descriptions = _json_read(path)
    if (
        not isinstance(descriptions, dict)
        or descriptions.get("schemaVersion") != SCHEMA_VERSION
    ):
        raise ComponentError("组件 descriptions schemaVersion 必须为 1")
    components = descriptions.get("components")
    if not isinstance(components, dict):
        raise ComponentError("组件 descriptions.components 必须是对象")
    for component_id, item in components.items():
        if not isinstance(component_id, str) or not ID.fullmatch(component_id):
            raise ComponentError("组件 descriptions id 必须是小写字母、数字和连字符")
        if not isinstance(item, dict):
            raise ComponentError(f"组件描述项必须是对象: {component_id}")
        for field in ("purpose", "description", "hubUsage"):
            _required_description_text(item.get(field), field, component_id)
        features = item.get("features")
        if not isinstance(features, list) or any(
            not isinstance(feature, str) or not feature.strip()
            for feature in features
        ):
            raise ComponentError(f"组件描述 {component_id}.features 必须是字符串数组")
        _validate_last_check(item.get("lastCheck"), component_id)
    return descriptions


def load_registry(root: Path | None = None) -> dict[str, Any]:
    root = (root or _repo_root()).resolve()
    registry = _json_read(_registry_path(root))
    if not isinstance(registry, dict) or registry.get("schemaVersion") != SCHEMA_VERSION:
        raise ComponentError("组件 registry schemaVersion 必须为 1")
    components = registry.get("components")
    if not isinstance(components, list):
        raise ComponentError("组件 registry.components 必须是数组")
    seen: set[str] = set()
    for item in components:
        if not isinstance(item, dict):
            raise ComponentError("组件 registry 项必须是对象")
        component_id = item.get("id")
        if not isinstance(component_id, str) or not ID.fullmatch(component_id):
            raise ComponentError("组件 id 必须是小写字母、数字和连字符")
        if component_id in seen:
            raise ComponentError(f"组件 id 重复: {component_id}")
        seen.add(component_id)
        _source_subpath(item)
        url = item.get("upstreamUrl")
        if not isinstance(url, str):
            raise ComponentError(f"组件 upstreamUrl 无效: {component_id}")
        parsed = urlparse(url)
        if parsed.scheme not in {"https", "file"}:
            raise ComponentError(f"组件 upstreamUrl 只允许 https 或测试用 file: {component_id}")
        if not isinstance(item.get("trackRef"), str) or not item["trackRef"].startswith("refs/"):
            raise ComponentError(f"组件 trackRef 必须是完整 refs/...: {component_id}")
        policy = item.get("updatePolicy", "manual")
        if policy not in {"manual", "auto", "ignored"}:
            raise ComponentError(f"组件 updatePolicy 无效: {component_id}")
        standalone_license = item.get("standaloneLicense", True)
        if not isinstance(standalone_license, bool):
            raise ComponentError(f"组件 standaloneLicense 必须是布尔值: {component_id}")
        evidence = item.get("licenseEvidence")
        if evidence is not None:
            if not isinstance(evidence, dict):
                raise ComponentError(f"组件 licenseEvidence 必须是对象: {component_id}")
            evidence_path = evidence.get("path")
            evidence_field = evidence.get("field")
            if (
                evidence.get("kind") != "manifest"
                or not isinstance(evidence_path, str)
                or not evidence_path
                or evidence_path.startswith("/")
                or "\\" in evidence_path
                or ".." in evidence_path.split("/")
                or not isinstance(evidence_field, str)
                or not evidence_field
            ):
                raise ComponentError(f"组件 licenseEvidence 格式无效: {component_id}")
            evidence_sha = evidence.get("sha256")
            if (
                not isinstance(evidence_sha, str)
                or not re.fullmatch(r"[0-9a-f]{64}", evidence_sha)
            ):
                raise ComponentError(f"组件 licenseEvidence.sha256 无效: {component_id}")
        if standalone_license is False and evidence is None:
            raise ComponentError(
                f"没有独立许可证文件的组件必须提供 manifest 许可证证据: {component_id}"
            )
        adapters = item.get("localAdapters", [])
        if not isinstance(adapters, list):
            raise ComponentError(f"localAdapters 必须是数组: {component_id}")
        for adapter in adapters:
            if (
                not isinstance(adapter, dict)
                or not isinstance(adapter.get("path"), str)
                or not isinstance(adapter.get("upstreamPaths"), list)
                or any(not isinstance(pattern, str) for pattern in adapter["upstreamPaths"])
            ):
                raise ComponentError(f"localAdapters 项无效: {component_id}")
        snapshot_policy = item.get("snapshotPolicy", {})
        if not isinstance(snapshot_policy, dict):
            raise ComponentError(f"snapshotPolicy 必须是对象: {component_id}")
        if not isinstance(snapshot_policy.get("safeSymlinks", False), bool):
            raise ComponentError(f"snapshotPolicy.safeSymlinks 必须是布尔值: {component_id}")
        if snapshot_policy.get("submodules", "reject") not in {
            "reject",
            "explicit-recursive",
        }:
            raise ComponentError(f"snapshotPolicy.submodules 无效: {component_id}")
        submodules = item.get("submodules", [])
        if not isinstance(submodules, list):
            raise ComponentError(f"submodules 必须是数组: {component_id}")
        submodule_paths: set[str] = set()
        for submodule in submodules:
            if not isinstance(submodule, dict):
                raise ComponentError(f"submodules 项必须是对象: {component_id}")
            path = submodule.get("path")
            url = submodule.get("url")
            commit = submodule.get("commit")
            if (
                not isinstance(path, str)
                or not path
                or path.startswith("/")
                or ".." in Path(path).parts
                or "\\" in path
            ):
                raise ComponentError(f"submodule path 无效: {component_id}")
            if path.casefold() in submodule_paths:
                raise ComponentError(f"submodule path 重复: {component_id}/{path}")
            submodule_paths.add(path.casefold())
            if not isinstance(url, str) or urlparse(url).scheme not in {"https", "file"}:
                raise ComponentError(f"submodule url 无效: {component_id}/{path}")
            if not isinstance(commit, str) or not COMMIT.fullmatch(commit):
                raise ComponentError(f"submodule commit 无效: {component_id}/{path}")
        if submodules and snapshot_policy.get("submodules") != "explicit-recursive":
            raise ComponentError(
                f"组件声明子模块时必须使用 snapshotPolicy.submodules=explicit-recursive: "
                f"{component_id}"
            )
    return registry


def _save_registry(root: Path, registry: dict[str, Any]) -> None:
    _atomic_json_write(_registry_path(root), registry)


def _component_entry(registry: dict[str, Any], component_id: str) -> dict[str, Any]:
    if not isinstance(component_id, str) or not ID.fullmatch(component_id):
        raise ComponentError("组件 id 无效")
    for item in registry["components"]:
        if item["id"] == component_id:
            return item
    raise ComponentError(f"组件不在 registry allowlist: {component_id}")


def _component_root(root: Path, component_id: str) -> Path:
    if not ID.fullmatch(component_id):
        raise ComponentError("组件 id 无效")
    return root / "components" / "upstreams" / component_id


def _source_subpath(entry: dict[str, Any]) -> str:
    value = entry.get("sourceSubpath", "")
    if not isinstance(value, str):
        raise ComponentError(f"sourceSubpath 必须是字符串: {entry.get('id')}")
    if not value:
        return ""
    if value.startswith("/") or "\\" in value:
        raise ComponentError(f"sourceSubpath 必须是仓库内 POSIX 相对路径: {entry.get('id')}")
    parts = value.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise ComponentError(f"sourceSubpath 不允许空段、. 或 ..: {entry.get('id')}")
    return value


def _source_checkout_root(repo: Path, entry: dict[str, Any]) -> Path:
    subpath = _source_subpath(entry)
    source = repo
    for part in Path(subpath).parts:
        source /= part
        _assert_directory(source)
    return source


@contextlib.contextmanager
def _component_lock(root: Path) -> Iterator[None]:
    lock = root / "components" / ".update.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    _safe_file_info(lock)
    try:
        handle = lock.open("x", encoding="utf-8")
    except FileExistsError as exc:
        raise ComponentError(f"组件更新已锁定，需确认其他进程: {lock}") from exc
    try:
        handle.write(f"{os.getpid()}\n")
        handle.flush()
        os.fsync(handle.fileno())
        yield
    finally:
        handle.close()
        lock.unlink(missing_ok=True)


def _git_environment() -> dict[str, str]:
    return {
        key: value
        for key, value in os.environ.items()
        if not SENSITIVE_ENV.search(key)
    } | {"GIT_TERMINAL_PROMPT": "0"}


def _git(
    *args: str,
    cwd: Path | None = None,
    check: bool = True,
    text: bool = True,
) -> subprocess.CompletedProcess[Any]:
    result = subprocess.run(
        ["git", "-c", "i18n.logOutputEncoding=utf-8", "-c", "core.quotepath=false", *args],
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=text,
        encoding="utf-8" if text else None,
        errors="surrogateescape" if text else None,
        timeout=180,
        check=False,
        env=_git_environment(),
    )
    if check and result.returncode != 0:
        error = (
            result.stderr.decode("utf-8", errors="replace")
            if isinstance(result.stderr, bytes)
            else result.stderr
        )
        raise ComponentError(f"git {args[0]} 失败: {error.strip()[:500]}")
    return result


def _resolve_ref(entry: dict[str, Any]) -> str:
    result = _git("ls-remote", entry["upstreamUrl"], entry["trackRef"])
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    if len(lines) != 1:
        raise ComponentError(
            f"无法从 {entry['id']} 的 {entry['trackRef']} 解析唯一提交"
        )
    value = lines[0].split()[0]
    if not COMMIT.fullmatch(value):
        raise ComponentError(f"远端提交格式无效: {value}")
    return value


def _clone_repository(url: str, destination: Path) -> Path:
    repo = destination / "repo"
    result = _git(
        "clone",
        "--quiet",
        "--no-checkout",
        "--filter=blob:none",
        "--no-tags",
        url,
        str(repo),
    )
    del result
    return repo


def _ensure_commit(repo: Path, commit_or_ref: str) -> str:
    result = _git("rev-parse", "--verify", f"{commit_or_ref}^{{commit}}", cwd=repo, check=False)
    if result.returncode != 0:
        fetch = _git("fetch", "--quiet", "--no-tags", "origin", commit_or_ref, cwd=repo, check=False)
        if fetch.returncode != 0:
            raise ComponentError(f"提交不在允许的仓库中: {commit_or_ref}")
        result = _git("rev-parse", "--verify", f"{commit_or_ref}^{{commit}}", cwd=repo)
    value = result.stdout.strip()
    if not COMMIT.fullmatch(value):
        raise ComponentError(f"提交 SHA 格式无效: {value}")
    return value


def _checkout(repo: Path, commit: str) -> None:
    _git("checkout", "--quiet", "--detach", "--force", commit, cwd=repo)


def _gitmodule_config(repo: Path) -> dict[str, dict[str, str]]:
    modules: dict[str, dict[str, str]] = {}
    result = _git(
        "config",
        "--file",
        ".gitmodules",
        "--list",
        cwd=repo,
        check=False,
    )
    if result.returncode != 0:
        raise ComponentError(f"无法读取 .gitmodules: {repo}")
    for line in result.stdout.splitlines():
        key, separator, value = line.partition("=")
        if not separator or not key.startswith("submodule."):
            continue
        remainder = key[len("submodule.") :]
        name, dot, field = remainder.rpartition(".")
        if not dot or field not in {"path", "url"} or not name:
            continue
        modules.setdefault(name, {})[field] = value
    return modules


def _gitlinks(repo: Path) -> dict[str, str]:
    links: dict[str, str] = {}
    result = _git("ls-files", "--stage", cwd=repo)
    for line in result.stdout.splitlines():
        metadata, separator, path = line.partition("\t")
        if not separator:
            continue
        fields = metadata.split()
        if len(fields) != 3:
            continue
        mode, commit, stage = fields
        if mode == "160000" and stage == "0":
            links[path] = commit
    return links


def _prepare_submodules(
    repo: Path,
    entry: dict[str, Any],
) -> list[dict[str, str]]:
    specs = list(entry.get("submodules", []))
    if entry.get("snapshotPolicy", {}).get("submodules") != "explicit-recursive":
        if specs:
            raise ComponentError(
                f"上游 {entry['id']} 声明了子模块；请先在 registry 中配置 "
                "snapshotPolicy.submodules=explicit-recursive 与固定子模块清单"
            )
        return []
    source_subpath = _source_subpath(entry)
    gitmodules = repo / ".gitmodules"
    has_top_level_gitmodules = gitmodules.is_file()
    if has_top_level_gitmodules:
        info = _safe_file_info(gitmodules)
        if info is None or not stat.S_ISREG(info.st_mode):
            raise ComponentError(f".gitmodules 类型异常: {entry['id']}")
    if specs and not has_top_level_gitmodules:
        raise ComponentError(f"{entry['id']} 声明了子模块，但检出目录没有 .gitmodules")

    def local_path(path: str, prefix: str) -> str | None:
        if not prefix:
            return path if "/" not in path else None
        marker = f"{prefix}/"
        if path.startswith(marker):
            relative = path[len(marker) :]
            return relative if "/" not in relative else None
        return None

    expected = {item["path"]: item for item in specs}
    if source_subpath:
        expected = {
            path: spec
            for path, spec in expected.items()
            if path.startswith(f"{source_subpath}/")
        }
    elif not has_top_level_gitmodules and specs:
        raise ComponentError(
            f"上游 {entry['id']} 声明了子模块，但检出目录没有 .gitmodules"
        )
    seen: dict[str, dict[str, str]] = {}
    queue: list[tuple[str, Path]] = [(source_subpath, repo)]
    while queue:
        prefix, current = queue.pop(0)
        local_specs = {
            relative: spec
            for path, spec in expected.items()
            if (relative := local_path(path, prefix)) is not None
        }
        config_path = current / ".gitmodules"
        if prefix and prefix == source_subpath and not config_path.exists():
            config_path = repo / ".gitmodules"
        if config_path.exists():
            configured = _gitmodule_config(repo if config_path == repo / ".gitmodules" else current)
        else:
            configured = {}
        configured_paths = {
            relative
            for values in configured.values()
            if "path" in values
            if (relative := local_path(values["path"], prefix)) is not None
        }
        links = {
            relative: commit
            for path, commit in _gitlinks(current).items()
            if (relative := local_path(path, prefix)) is not None
        }
        if configured_paths != set(links) or configured_paths != set(local_specs):
            raise ComponentError(
                f"{entry['id']} 子模块清单与 registry 不一致: "
                f"目录={prefix or '.'}, registry={sorted(local_specs)}, "
                f"gitmodules={sorted(configured_paths)}, gitlinks={sorted(links)}"
            )
        by_path = {
            relative: values
            for values in configured.values()
            if "path" in values
            if (relative := local_path(values["path"], prefix)) is not None
        }
        for relative_path in sorted(local_specs):
            spec = local_specs[relative_path]
            values = by_path[relative_path]
            if values.get("url") != spec["url"]:
                raise ComponentError(
                    f"{entry['id']} 子模块 URL 与 registry 不一致: "
                    f"{spec['path']}: {values.get('url')} != {spec['url']}"
                )
            if links[relative_path] != spec["commit"]:
                raise ComponentError(
                    f"{entry['id']} 子模块提交与 registry 不一致: "
                    f"{spec['path']}: {links[relative_path]} != {spec['commit']}"
                )
            _git(
                "-c",
                "protocol.file.allow=always",
                "submodule",
                "update",
                "--init",
                "--",
                spec["path"],
                cwd=repo,
            )
            module = repo / spec["path"]
            _assert_directory(module)
            actual = _git("rev-parse", "HEAD", cwd=module).stdout.strip()
            if actual != spec["commit"]:
                raise ComponentError(
                    f"{entry['id']} 子模块检出提交错误: "
                    f"{spec['path']}: {actual} != {spec['commit']}"
                )
            seen[spec["path"]] = {
                "path": spec["path"],
                "url": spec["url"],
                "commit": actual,
            }
            queue.append((spec["path"], module))
    missing = sorted(set(expected) - set(seen))
    extra = sorted(set(seen) - set(expected))
    if missing or extra:
        raise ComponentError(
            f"{entry['id']} 子模块递归校验未闭合: missing={missing}, extra={extra}"
        )
    return [seen[path] for path in sorted(seen)]


def _normalize_safe_symlinks(
    repo: Path,
    submodules: list[dict[str, str]],
) -> list[dict[str, Any]]:
    repositories = [(repo, "")]
    repositories.extend(
        (repo / item["path"], item["path"])
        for item in submodules
    )
    conversions: list[dict[str, Any]] = []
    for current, prefix in repositories:
        result = _git("ls-files", "--stage", cwd=current)
        for line in result.stdout.splitlines():
            metadata, separator, relative = line.partition("\t")
            if not separator:
                continue
            fields = metadata.split()
            if len(fields) != 3 or fields[0] != "120000" or fields[2] != "0":
                continue
            path = current / relative
            entry_info = _safe_file_info(path) if not path.is_symlink() else path.lstat()
            if entry_info is None:
                raise ComponentError(f"符号链接缺少目标文件: {path}")
            if path.is_symlink():
                target = os.readlink(path)
            elif stat.S_ISREG(entry_info.st_mode):
                target = path.read_bytes().decode("utf-8", errors="strict")
            else:
                raise ComponentError(f"符号链接存储类型异常: {path}")
            if (
                not target
                or "\x00" in target
                or "\\" in target
                or target.startswith("/")
                or re.match(r"^[A-Za-z]:", target)
            ):
                raise ComponentError(f"符号链接目标不安全: {path} -> {target!r}")
            resolved = posixpath.normpath(
                posixpath.join(prefix, posixpath.dirname(relative), target)
            )
            if resolved == ".." or resolved.startswith("../") or resolved.startswith("/"):
                raise ComponentError(f"符号链接越出仓库: {path} -> {target}")
            resolved_path = repo.joinpath(*resolved.split("/"))
            resolved_info = _safe_file_info(resolved_path)
            if resolved_info is None:
                raise ComponentError(f"符号链接目标不存在: {path} -> {target}")
            target_bytes = target.encode("utf-8")
            _atomic_bytes_write(path, target_bytes)
            conversions.append(
                {
                    "path": f"{prefix}/{relative}" if prefix else relative,
                    "gitMode": "120000",
                    "target": target,
                    "resolvedPath": resolved,
                    "storage": "regular-file",
                    "sha256": hashlib.sha256(target_bytes).hexdigest(),
                }
            )
    return sorted(conversions, key=lambda item: item["path"])


def _root_license_name(names: list[str], configured: str | None) -> str | None:
    by_case = {name.casefold(): name for name in names if "/" not in name}
    if configured:
        if "/" in configured:
            raise ComponentError("许可证文件必须位于源码根目录")
        found = by_case.get(configured.casefold())
        if found is None:
            raise ComponentError(f"源码缺少声明的许可证文件: {configured}")
        return found
    for candidate in LICENSE_NAMES:
        if candidate.casefold() in by_case:
            return by_case[candidate.casefold()]
    return None


def _root_notice_name(names: list[str], configured: str | None) -> str | None:
    if configured:
        if "/" in configured:
            raise ComponentError("NOTICE 文件必须位于源码根目录")
        for name in names:
            if "/" not in name and name.casefold() == configured.casefold():
                return name
        raise ComponentError(f"源码缺少声明的 NOTICE 文件: {configured}")
    for candidate in NOTICE_NAMES:
        for name in names:
            if "/" not in name and name.casefold() == candidate.casefold():
                return name
    return None


def _source_file(source_root: Path, relative: str, description: str) -> Path:
    parts = relative.split("/")
    if Path(relative).anchor or "\\" in relative or any(p in {"", ".", ".."} for p in parts):
        raise ComponentError(f"{description}路径无效: {relative}")
    _assert_directory(source_root)
    path = source_root
    for part in parts[:-1]:
        path /= part
        _assert_directory(path)
    path /= parts[-1]
    info = _safe_file_info(path)
    if info is None or not stat.S_ISREG(info.st_mode):
        raise ComponentError(f"{description}不存在或类型不正确: {relative}")
    if info.st_nlink > 1:
        raise ComponentError(f"{description}不允许硬链接: {relative}")
    return path


def _manifest_field(manifest: dict[str, Any], field: str) -> str:
    value: Any = manifest
    for part in field.split("."):
        if not isinstance(value, dict) or part not in value:
            raise ComponentError(f"manifest 缺少许可证字段: {field}")
        value = value[part]
    if not isinstance(value, str) or not value.strip():
        raise ComponentError(f"manifest 许可证字段必须是非空字符串: {field}")
    return value


def _legal_snapshot(
    source_root: Path, entry: dict[str, Any], *, pinned: bool = True
) -> dict[str, Any]:
    _assert_directory(source_root)
    names = [item.name for item in source_root.iterdir()]
    notice_name = _root_notice_name(names, entry.get("noticeFile"))
    license_name = _root_license_name(names, entry.get("licenseFile"))
    evidence = entry.get("licenseEvidence")
    if license_name is None and entry.get("standaloneLicense", True) and (pinned or not evidence):
        raise ComponentError(f"上游 {entry['id']} 缺少独立许可证文件")
    license_bytes = (
        _source_file(source_root, license_name, "许可证文件").read_bytes()
        if license_name else None
    )
    if license_bytes is not None and not license_bytes.strip():
        raise ComponentError(f"上游 {entry['id']} 许可证正文为空")
    legal = {
        "license": entry.get("license"),
        "standaloneLicense": license_name is not None,
        "licenseFile": license_name,
        "licenseSha256": (
            hashlib.sha256(license_bytes).hexdigest() if license_bytes is not None else None
        ),
        "licenseEvidence": None,
        "licenseBytes": license_bytes,
        "noticeFile": notice_name,
        "noticeSha256": (
            _sha256_file(_source_file(source_root, notice_name, "NOTICE 文件"))
            if notice_name else None
        ),
    }
    if evidence is None and license_name:
        return legal
    if not isinstance(evidence, dict):
        raise ComponentError(f"上游 {entry['id']} 缺少 manifest 许可证证据")
    evidence_path = evidence["path"]
    evidence_file = _source_file(source_root, evidence_path, "许可证 manifest")
    evidence_bytes = evidence_file.read_bytes()
    evidence_sha = hashlib.sha256(evidence_bytes).hexdigest()
    if pinned and evidence_sha != evidence["sha256"]:
        raise ComponentError(
            f"上游 {entry['id']} manifest 许可证证据 SHA-256 不匹配: "
            f"{evidence_sha} != {evidence['sha256']}"
        )
    try:
        manifest = json.loads(evidence_bytes.decode("utf-8-sig"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ComponentError(
            f"无法读取上游 {entry['id']} 许可证 manifest: {evidence_path}"
        ) from exc
    if not isinstance(manifest, dict):
        raise ComponentError(f"上游 {entry['id']} 许可证 manifest 必须是对象")
    if evidence_path == ".codex-plugin/plugin.json" and manifest.get("name") != entry["id"]:
        raise ComponentError(f"上游 {entry['id']} 插件 manifest 名称与组件不一致")
    declared_license = _manifest_field(manifest, evidence["field"])
    if pinned and declared_license != entry.get("license"):
        raise ComponentError(
            f"上游 {entry['id']} manifest 许可证与 registry 不一致: "
            f"{declared_license} != {entry.get('license')}"
        )
    return {
        **legal,
        "license": declared_license,
        "licenseEvidence": {
            "kind": "manifest",
            "path": evidence_path,
            "field": evidence["field"],
            "value": declared_license,
            "sha256": evidence_sha,
        },
    }


def _tree_files(
    source: Path,
    *,
    max_files: int,
    max_bytes: int,
) -> tuple[list[Path], int]:
    _assert_directory(source)
    files: list[Path] = []
    folded: set[str] = set()
    total_bytes = 0
    for current, directories, names in os.walk(source, topdown=True, followlinks=False):
        current_path = Path(current)
        safe_directories = []
        for name in directories:
            path = current_path / name
            info = _safe_file_info(path)
            if info is None or not stat.S_ISDIR(info.st_mode):
                raise ComponentError(f"目录项类型异常: {path}")
            if name == ".git":
                continue
            safe_directories.append(name)
        directories[:] = safe_directories
        for name in names:
            if name == ".git":
                continue
            path = current_path / name
            info = _safe_file_info(path)
            if info is None or not stat.S_ISREG(info.st_mode):
                raise ComponentError(f"文件类型异常: {path}")
            if info.st_nlink > 1:
                raise ComponentError(f"上游快照不允许硬链接: {path}")
            relative = path.relative_to(source).as_posix()
            if relative.casefold() in folded:
                raise ComponentError(f"上游快照存在大小写冲突: {relative}")
            folded.add(relative.casefold())
            files.append(path)
            total_bytes += info.st_size
            if len(files) > max_files:
                raise ComponentError(f"上游文件数超过上限 {max_files}")
            if total_bytes > max_bytes:
                raise ComponentError(f"上游总字节数超过上限 {max_bytes}")
    return files, total_bytes


def _tree_digest(source: Path, *, max_files: int, max_bytes: int) -> tuple[str, int, int]:
    files, total_bytes = _tree_files(source, max_files=max_files, max_bytes=max_bytes)
    digest = hashlib.sha256()
    for path in sorted(files, key=lambda item: item.relative_to(source).as_posix()):
        relative = path.relative_to(source).as_posix().encode("utf-8")
        permissions = "x" if path.stat().st_mode & 0o111 else "-"
        digest.update(relative + b"\0" + permissions.encode() + b"\0")
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        digest.update(b"\0")
    return digest.hexdigest(), len(files), total_bytes


def _copy_tree(source: Path, destination: Path, *, max_files: int, max_bytes: int) -> None:
    files, _ = _tree_files(source, max_files=max_files, max_bytes=max_bytes)
    destination.mkdir(parents=True)
    for path in files:
        relative = path.relative_to(source)
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        with path.open("rb") as reader, target.open("xb") as writer:
            for chunk in iter(lambda: reader.read(1024 * 1024), b""):
                writer.write(chunk)
        if os.name != "nt" and path.stat().st_mode & 0o111:
            target.chmod(0o755)


def _relative_pattern_match(path: str, patterns: list[str]) -> bool:
    return any(fnmatch.fnmatchcase(path.casefold(), pattern.casefold()) for pattern in patterns)


def _adapter_impacts(entry: dict[str, Any], changed_paths: list[str]) -> list[dict[str, Any]]:
    impacts = []
    for adapter in entry.get("localAdapters", []):
        matches = sorted(
            path
            for path in changed_paths
            if _relative_pattern_match(path, adapter["upstreamPaths"])
        )
        if matches:
            impacts.append(
                {
                    "path": adapter["path"],
                    "reason": adapter.get("reason") or "本地适配可能受上游变化影响",
                    "upstreamMatches": matches[:30],
                    "matchCount": len(matches),
                    "truncated": len(matches) > 30,
                }
            )
    return impacts


def _classify(path: str) -> str:
    folded = path.casefold()
    name = folded.rsplit("/", 1)[-1]
    if name in {item.casefold() for item in LICENSE_NAMES + NOTICE_NAMES}:
        return "license"
    if (
        folded.startswith("tests/")
        or folded.startswith("test/")
        or "/tests/" in folded
        or name.startswith("test_")
        or name.endswith(("_test.py", ".test.js", ".spec.js"))
    ):
        return "tests"
    if folded.startswith("docs/") or name.startswith(("readme", "changelog")):
        return "docs"
    if (
        folded.startswith(".github/")
        or name
        in {
            "pyproject.toml",
            "setup.py",
            "setup.cfg",
            "requirements.txt",
            "package.json",
            "package-lock.json",
            "cargo.toml",
            "go.mod",
            "makefile",
        }
    ):
        return "config"
    return "source"


def _diff_preview(
    repo: Path,
    current: str,
    latest: str,
    *,
    source_subpath: str = "",
) -> dict[str, Any]:
    diff_args = ["diff", "--name-status", "--find-renames"]
    if source_subpath:
        diff_args.append(f"--relative={source_subpath}")
    diff_args.append(f"{current}..{latest}")
    if source_subpath:
        diff_args.extend(["--", source_subpath])
    result = _git(*diff_args, cwd=repo)
    files = []
    counts = {"source": 0, "tests": 0, "docs": 0, "config": 0, "license": 0}
    for line in result.stdout.splitlines():
        fields = line.split("\t")
        if len(fields) < 2:
            continue
        status_code = fields[0]
        path = fields[-1]
        category = _classify(path)
        counts[category] += 1
        if len(files) < 300:
            files.append(
                {
                    "status": status_code[:1],
                    "path": path,
                    "category": category,
                }
            )
    commit_args = [
        "log",
        "--no-merges",
        "--format=%H%x09%an%x09%ad%x09%s",
        "--date=short",
        f"{current}..{latest}",
    ]
    if source_subpath:
        commit_args.extend(["--", source_subpath])
    commits_result = _git(*commit_args, cwd=repo)
    commits = []
    for line in commits_result.stdout.splitlines():
        fields = line.split("\t", 3)
        if len(fields) != 4:
            continue
        commits.append(
            {
                "sha": fields[0],
                "author": fields[1],
                "date": fields[2],
                "subject": fields[3][:500],
            }
        )
        if len(commits) >= 50:
            break
    return {
        "files": files,
        "fileCount": sum(counts.values()),
        "categories": counts,
        "filesTruncated": sum(counts.values()) > len(files),
        "commits": commits,
        "commitsTruncated": len(commits_result.stdout.splitlines()) > len(commits),
    }


def _check_summary(preview: dict[str, Any], *, license_changed: bool) -> dict[str, Any]:
    """Build a bounded summary from commit subjects and file classifications."""
    commits = preview.get("commits") if isinstance(preview, dict) else []
    subjects = [
        item["subject"].strip()
        for item in commits
        if isinstance(item, dict)
        and isinstance(item.get("subject"), str)
        and item["subject"].strip()
    ]
    shown = subjects[:5]
    if shown:
        subject_text = "；".join(shown)
        if len(subjects) > len(shown) or preview.get("commitsTruncated"):
            subject_text += " 等"
        opening = f"发现 {len(subjects)} 个上游提交：{subject_text}。"
        if preview.get("commitsTruncated"):
            opening = f"发现至少 {len(subjects)} 个上游提交：{subject_text}。"
    else:
        opening = "上游跟踪提交包含文件变化。"

    categories = preview.get("categories")
    if not isinstance(categories, dict):
        categories = {}
    labels = (
        ("source", "源码"),
        ("tests", "测试"),
        ("docs", "文档"),
        ("config", "配置"),
        ("license", "许可证/NOTICE"),
    )
    counts = []
    for key, label in labels:
        count = categories.get(key, 0)
        if isinstance(count, int) and count > 0:
            counts.append(f"{label} {count} 项")
    file_text = "文件变化：" + "，".join(counts) + "。" if counts else "未发现可分类的文件变化。"

    cautions = []
    if categories.get("source", 0):
        cautions.append("源码文件发生变化，可能影响本地适配与运行行为。")
    if categories.get("tests", 0):
        cautions.append("测试文件发生变化，可帮助核对行为，但不能代替本地验收。")
    if categories.get("docs", 0):
        cautions.append("文档文件发生变化，可能影响使用说明与安装步骤。")
    if categories.get("config", 0):
        cautions.append("配置或依赖文件发生变化，可能影响运行与安装。")
    if license_changed or categories.get("license", 0):
        cautions.append("许可证或 NOTICE 文件发生变化，更新前需要人工核对并明确同意。")

    highlights = [opening]
    if counts:
        highlights.append(file_text)
    highlights.extend(cautions)
    return {
        "summary": " ".join([opening, file_text, *cautions]).strip(),
        "highlights": highlights,
    }


def _release_url(entry: dict[str, Any], current: str | None, latest: str) -> str | None:
    template = entry.get("releaseNotesUrl")
    if not isinstance(template, str) or not template:
        return None
    try:
        return template.format(fromCommit=current or "", toCommit=latest)
    except (KeyError, ValueError):
        return template


def _metadata_path(component_root: Path) -> Path:
    return component_root / "UPSTREAM.json"


def _load_metadata(component_root: Path, entry: dict[str, Any]) -> dict[str, Any]:
    defaults = {
        "schemaVersion": SCHEMA_VERSION,
        "id": entry["id"],
        "currentCommit": entry.get("currentCommit"),
        "currentVersion": entry.get("currentVersion"),
        "packageVersion": entry.get("packageVersion"),
        "sourceSubpath": _source_subpath(entry),
        "standaloneLicense": entry.get("standaloneLicense", True),
        "licenseEvidence": entry.get("licenseEvidence"),
        "executionRisks": entry.get("executionRisks", []),
        "previousVersion": None,
        "history": [],
    }
    path = _metadata_path(component_root)
    if not path.exists():
        return defaults
    metadata = _json_read(path)
    if (
        not isinstance(metadata, dict)
        or metadata.get("schemaVersion") != SCHEMA_VERSION
        or metadata.get("id") != entry["id"]
    ):
        raise ComponentError(f"UPSTREAM.json 无效: {entry['id']}")
    for key, value in defaults.items():
        metadata.setdefault(key, value)
    return metadata


def _component_license_paths(component_root: Path) -> list[Path]:
    paths = []
    if not component_root.is_dir():
        return paths
    for path in component_root.iterdir():
        if path.is_file() and (
            path.name.casefold()
            in {name.casefold() for name in LICENSE_NAMES + NOTICE_NAMES}
        ):
            paths.append(path)
    return sorted(paths)


def _license_bundle(component_root: Path) -> dict[str, str]:
    return {
        path.name: _sha256_file(path)
        for path in _component_license_paths(component_root)
    }


def _list_source_names(source: Path) -> list[str]:
    names: list[str] = []
    for current, directories, files in os.walk(source, topdown=True, followlinks=False):
        directories[:] = [name for name in directories if name != ".git"]
        current_path = Path(current)
        for name in files:
            if name == ".git":
                continue
            names.append((current_path / name).relative_to(source).as_posix())
    return sorted(names)


def _validate_checkout(
    entry: dict[str, Any],
    source: Path,
    *,
    submodules: list[dict[str, str]],
    pinned: bool,
    max_files: int,
    max_bytes: int,
) -> dict[str, Any]:
    source_root = _source_checkout_root(source, entry)
    legal = _legal_snapshot(source_root, entry, pinned=pinned)
    names = _list_source_names(source_root)
    has_gitmodules = ".gitmodules" in {name.casefold() for name in names}
    if has_gitmodules and not submodules:
        raise ComponentError("上游包含子模块；必须先补充显式递归 vendoring 规则")
    if submodules and not has_gitmodules:
        raise ComponentError(f"上游 {entry['id']} 缺少 .gitmodules")
    digest, file_count, total_bytes = _tree_digest(
        source_root, max_files=max_files, max_bytes=max_bytes
    )
    return {
        **legal,
        "treeSha256": digest,
        "fileCount": file_count,
        "totalBytes": total_bytes,
    }


def _version_key(commit: str) -> str:
    return commit[:16]


def _new_versions_dir(component_root: Path, commit: str) -> Path:
    base = component_root / "versions" / _version_key(commit)
    target = base
    index = 1
    while target.exists():
        target = base.with_name(f"{base.name}-{index}")
        index += 1
    target.mkdir(parents=True)
    return target


def _legal_filenames(metadata: dict[str, Any]) -> set[str]:
    names = {metadata[key] for key in ("licenseFile", "noticeFile") if metadata.get(key)}
    for name in names:
        if Path(name).name != name or name.casefold() in {"upstream.json", "version.json"}:
            raise ComponentError(f"许可证文件名无效: {name}")
    return names


def _read_root_legal_files(directory: Path, metadata: dict[str, Any]) -> dict[str, bytes]:
    names = {path.name for path in _component_license_paths(directory)}
    names.update(_legal_filenames(metadata))
    return {name: _source_file(directory, name, "许可证文件").read_bytes() for name in names}


def _archived_legal_files(
    version_dir: Path, metadata: dict[str, Any], source: Path
) -> dict[str, bytes]:
    legal_dir = version_dir / "legal"
    required = _legal_filenames(metadata)
    if not legal_dir.exists() and not required:
        return {}
    _assert_directory(legal_dir)
    files = _read_root_legal_files(legal_dir, metadata)
    if set(files) != {path.name for path in legal_dir.iterdir()}:
        raise ComponentError("历史版本许可证归档含未知文件")
    for name in required:
        if files[name] != _source_file(source, name, "源码许可证文件").read_bytes():
            raise ComponentError(f"历史版本许可证归档与源码不一致: {name}")
    return files


def _verify_snapshot(source: Path, metadata: dict[str, Any], registry: dict[str, Any]) -> None:
    actual = _tree_digest(
        source,
        max_files=int(registry.get("maxFiles", DEFAULT_MAX_FILES)),
        max_bytes=int(registry.get("maxBytes", DEFAULT_MAX_BYTES)),
    )
    expected = tuple(metadata.get(key) for key in ("sourceTreeSha256", "sourceFileCount", "sourceBytes"))
    if actual != expected:
        raise ComponentError("源码快照与固定的树摘要、文件数或字节数不一致")


def _switch_snapshot(
    root: Path,
    component_root: Path,
    registry: dict[str, Any],
    entry: dict[str, Any],
    old_metadata: dict[str, Any],
    new_metadata: dict[str, Any],
    source: Path,
    legal_files: dict[str, bytes],
) -> None:
    """Prepare both versions, then publish by reversible renames with the registry last."""
    current = component_root / "source"
    metadata_path = _metadata_path(component_root)
    if current.exists():
        _verify_snapshot(current, old_metadata, registry)
    old_legal = _read_root_legal_files(component_root, old_metadata if current.exists() else {})
    with tempfile.TemporaryDirectory(dir=component_root, prefix=".switch-") as temp:
        stage = Path(temp)
        next_source = stage / "source"
        _copy_tree(
            source, next_source,
            max_files=int(registry.get("maxFiles", DEFAULT_MAX_FILES)),
            max_bytes=int(registry.get("maxBytes", DEFAULT_MAX_BYTES)),
        )
        _verify_snapshot(next_source, new_metadata, registry)
        next_metadata = stage / "UPSTREAM.json"
        _atomic_json_write(next_metadata, new_metadata)
        next_legal = stage / "new-legal"
        for name, data in legal_files.items():
            _atomic_bytes_write(next_legal / name, data)
        archive = stage / "archive"
        if current.exists():
            for name, data in old_legal.items():
                _atomic_bytes_write(archive / "legal" / name, data)
            _atomic_json_write(archive / "VERSION.json", {
                "schemaVersion": SCHEMA_VERSION,
                "commit": old_metadata["currentCommit"],
                "version": old_metadata["currentVersion"],
                "archivedAt": new_metadata["lastUpdatedAt"],
                "upstreamMetadata": old_metadata,
            })

        for key in (
            "currentCommit", "currentVersion", "packageVersion", "sourceSubpath",
            "license", "standaloneLicense", "licenseEvidence", "executionRisks",
            "submodules", "lastCheckedAt", "lastRemoteCommit", "lastUpdatedAt",
        ):
            entry[key] = new_metadata.get(key)
        for key in ("licenseFile", "noticeFile"):
            if key in entry:
                entry[key] = new_metadata.get(key)

        with contextlib.ExitStack() as undo:
            def move(src: Path, dest: Path) -> None:
                os.replace(src, dest)
                undo.callback(os.replace, dest, src)

            if current.exists():
                versions = component_root / "versions"
                if not versions.exists():
                    versions.mkdir()
                    undo.callback(versions.rmdir)
                version_dir = _new_versions_dir(component_root, old_metadata["currentCommit"])
                undo.callback(version_dir.rmdir)
                move(current, version_dir / "source")
                for item in archive.iterdir():
                    move(item, version_dir / item.name)
            if metadata_path.exists():
                move(metadata_path, stage / "old-UPSTREAM.json")
            old_files = stage / "old-legal"
            old_files.mkdir()
            for name in old_legal:
                move(component_root / name, old_files / name)
            move(next_source, current)
            move(next_metadata, metadata_path)
            for name in legal_files:
                move(next_legal / name, component_root / name)
            _save_registry(root, registry)
            undo.pop_all()


def _description_state(
    description: dict[str, Any] | None,
    metadata: dict[str, Any],
    current_commit: str | None,
) -> dict[str, Any]:
    description = description or {}
    catalog_check = description.get("lastCheck")
    metadata_check = metadata.get("lastCheck")
    has_catalog_check = isinstance(catalog_check, dict)
    has_metadata_check = isinstance(metadata_check, dict)

    if not has_catalog_check and not has_metadata_check:
        status = "not_checked"
        message = NOT_CHECKED_MESSAGE
        visible_check = None
        highlights: list[str] = []
    elif (
        has_catalog_check
        and has_metadata_check
        and current_commit
        and catalog_check.get("commit") == current_commit
        and metadata_check.get("commit") == current_commit
    ):
        status = "current"
        summary = catalog_check.get("summary")
        message = (
            summary.strip()
            if isinstance(summary, str) and summary.strip()
            else NO_UPDATE_MESSAGE
        )
        raw_highlights = catalog_check.get("highlights")
        highlights = [
            item.strip()
            for item in raw_highlights
            if isinstance(item, str) and item.strip()
        ] if isinstance(raw_highlights, list) else []
        visible_check = {
            "commit": catalog_check["commit"],
            "checkedAt": catalog_check["checkedAt"],
            "summary": message,
            "highlights": highlights,
        }
    else:
        status = "stale"
        message = STALE_CHECK_MESSAGE
        visible_check = None
        highlights = []

    return {
        "purpose": description.get("purpose", ""),
        "description": description.get("description", ""),
        "features": list(description.get("features") or []),
        "hubUsage": description.get("hubUsage", ""),
        "lastCheck": visible_check,
        "lastCheckStatus": status,
        "lastCheckMessage": message,
        "updateSummary": message,
        "updateHighlights": highlights,
    }


def component_status(
    root: Path,
    component_id: str,
    *,
    include_source_digest: bool = True,
) -> dict[str, Any]:
    registry = load_registry(root)
    entry = _component_entry(registry, component_id)
    component_root = _component_root(root, component_id)
    metadata = _load_metadata(component_root, entry)
    descriptions = load_descriptions(root)
    description = (
        descriptions.get("components", {}).get(component_id)
        if descriptions is not None
        else None
    )
    description_state = _description_state(
        description,
        metadata,
        metadata.get("currentCommit") or entry.get("currentCommit"),
    )
    source = component_root / "source"
    source_info = None
    if include_source_digest and source.exists():
        digest, file_count, total_bytes = _tree_digest(
            source,
            max_files=int(registry.get("maxFiles", DEFAULT_MAX_FILES)),
            max_bytes=int(registry.get("maxBytes", DEFAULT_MAX_BYTES)),
        )
        source_info = {
            "treeSha256": digest,
            "fileCount": file_count,
            "totalBytes": total_bytes,
            "matchesMetadata": digest == metadata.get("sourceTreeSha256"),
        }
    versions = []
    versions_root = component_root / "versions"
    if versions_root.is_dir():
        for item in sorted(versions_root.iterdir()):
            version_file = item / "VERSION.json"
            if version_file.is_file():
                value = _json_read(version_file)
                versions.append(
                    {
                        "key": item.name,
                        "commit": value.get("commit"),
                        "version": value.get("version"),
                        "archivedAt": value.get("archivedAt"),
                    }
                )
    return {
        **description_state,
        "id": component_id,
        "name": entry.get("name") or component_id,
        "upstreamUrl": entry["upstreamUrl"],
        "trackRef": entry["trackRef"],
        "currentCommit": metadata.get("currentCommit"),
        "currentVersion": metadata.get("currentVersion"),
        "packageVersion": metadata.get("packageVersion", entry.get("packageVersion")),
        "sourceSubpath": metadata.get("sourceSubpath", _source_subpath(entry)),
        "updatePolicy": entry.get("updatePolicy", "manual"),
        "ignoredCommit": entry.get("ignoredCommit"),
        "license": entry.get("license"),
        "standaloneLicense": metadata.get(
            "standaloneLicense", entry.get("standaloneLicense", True)
        ),
        "licenseEvidence": metadata.get(
            "licenseEvidence", entry.get("licenseEvidence")
        ),
        "licenseFiles": _license_bundle(component_root),
        "executionRisks": metadata.get(
            "executionRisks", entry.get("executionRisks", [])
        ),
        "snapshotPolicy": {
            "safeSymlinks": bool(
                entry.get("snapshotPolicy", {}).get("safeSymlinks", False)
            ),
            "submodules": entry.get("snapshotPolicy", {}).get("submodules", "reject"),
        },
        "submodules": metadata.get("submodules", []),
        "symlinkConversions": metadata.get("symlinkConversions", []),
        "source": source_info,
        "versions": versions,
        "lastCheckedAt": metadata.get("lastCheckedAt"),
        "lastUpdatedAt": metadata.get("lastUpdatedAt"),
        "previousVersion": metadata.get("previousVersion"),
    }


def list_components(
    root: Path | None = None,
    *,
    include_source_digest: bool = True,
) -> list[dict[str, Any]]:
    root = (root or _repo_root()).resolve()
    registry = load_registry(root)
    return [
        component_status(
            root,
            item["id"],
            include_source_digest=include_source_digest,
        )
        for item in registry["components"]
    ]


def _license_impact(
    current: dict[str, Any],
    latest: dict[str, Any],
) -> dict[str, Any]:
    # Manifest digests pin revisions; compare the declared license, its text,
    # and the optional attribution file rather than unrelated manifest bytes.
    changed = any(
        current.get(key) != latest.get(key)
        for key in ("license", "licenseSha256", "noticeFile", "noticeSha256")
    )
    return {
        "changed": changed,
        "current": {
            "license": current.get("license"),
            "standaloneLicense": current.get("standaloneLicense"),
            "licenseFile": current.get("licenseFile"),
            "licenseSha256": current.get("licenseSha256"),
            "licenseEvidence": current.get("licenseEvidence"),
            "noticeFile": current.get("noticeFile"),
            "noticeSha256": current.get("noticeSha256"),
        },
        "latest": {
            "license": latest.get("license"),
            "standaloneLicense": latest.get("standaloneLicense"),
            "licenseFile": latest.get("licenseFile"),
            "licenseSha256": latest.get("licenseSha256"),
            "licenseEvidence": latest.get("licenseEvidence"),
            "noticeFile": latest.get("noticeFile"),
            "noticeSha256": latest.get("noticeSha256"),
        },
    }


def check_component(
    root: Path,
    component_id: str,
    *,
    write_state: bool = True,
) -> dict[str, Any]:
    root = root.resolve()
    with _component_lock(root) if write_state else contextlib.nullcontext():
        return _check_component(root, component_id, write_state=write_state)


def _check_component(root: Path, component_id: str, *, write_state: bool) -> dict[str, Any]:
    registry = load_registry(root)
    entry = _component_entry(registry, component_id)
    component_root = _component_root(root, component_id)
    metadata = _load_metadata(component_root, entry)
    descriptions = load_descriptions(root)
    description = (
        descriptions.get("components", {}).get(component_id)
        if descriptions is not None
        else None
    )
    current = metadata.get("currentCommit") or entry.get("currentCommit")
    local_source = component_root / "source"
    current_legal = _legal_snapshot(local_source, entry) if local_source.is_dir() else None
    latest = _resolve_ref(entry)
    now = _utc_now()
    result: dict[str, Any] = {
        "id": component_id,
        "currentCommit": current,
        "latestCommit": latest,
        "sourceSubpath": _source_subpath(entry),
        "updateAvailable": bool(current and current != latest),
        "ignored": bool(entry.get("ignoredCommit") == latest),
        "trackRef": entry["trackRef"],
        "releaseNotesUrl": _release_url(entry, current, latest),
        "checkedAt": now,
        "diff": None,
        "adaptationImpact": [],
        "licenseImpact": None,
        "executionRisks": entry.get("executionRisks", []),
    }
    if current and current != latest:
        with tempfile.TemporaryDirectory(prefix="coding-hub-component-check-") as temp:
            repo = _clone_repository(entry["upstreamUrl"], Path(temp))
            current_sha = _ensure_commit(repo, current)
            latest_sha = _ensure_commit(repo, latest)
            source_subpath = _source_subpath(entry)
            preview = _diff_preview(
                repo,
                current_sha,
                latest_sha,
                source_subpath=source_subpath,
            )
            result["diff"] = preview
            result["adaptationImpact"] = _adapter_impacts(
                entry,
                [item["path"] for item in preview["files"]],
            )
            if current_legal is None:
                _checkout(repo, current_sha)
                current_legal = _legal_snapshot(_source_checkout_root(repo, entry), entry)
            _checkout(repo, latest_sha)
            latest_legal = _legal_snapshot(_source_checkout_root(repo, entry), entry, pinned=False)
            impact = _license_impact(current_legal, latest_legal)
            result["licenseImpact"] = impact
            result["licenseChanged"] = impact["changed"]
            summary = _check_summary(preview, license_changed=impact["changed"])
    else:
        result["licenseChanged"] = False
        summary = {"summary": NO_UPDATE_MESSAGE, "highlights": []}
        if current_legal is not None:
            result["licenseImpact"] = _license_impact(current_legal, current_legal)
    result["updateSummary"] = summary["summary"]
    result["updateHighlights"] = list(summary["highlights"])
    if write_state and component_root.is_dir():
        metadata["lastCheckedAt"] = now
        metadata["lastRemoteCommit"] = latest
        entry["lastCheckedAt"] = now
        entry["lastRemoteCommit"] = latest
        updates = [
            (_metadata_path(component_root), metadata),
            (_registry_path(root), registry),
        ]
        if description is not None and isinstance(current, str) and COMMIT.fullmatch(current):
            last_check = {
                "commit": current,
                "checkedAt": now,
                "summary": summary["summary"],
                "highlights": list(summary["highlights"]),
            }
            metadata["lastCheck"] = last_check
            description["lastCheck"] = last_check
            updates.append((_descriptions_path(root), descriptions))
        _atomic_json_transaction(updates)
    return result


def _utc_now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _package_version(source_root: Path) -> str | None:
    path = source_root / "package.json"
    if not path.is_file():
        return None
    package = _json_read(path)
    if not isinstance(package, dict):
        raise ComponentError(f"上游 package.json 必须是对象: {path}")
    value = package.get("version")
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise ComponentError(f"上游 package.json version 无效: {path}")
    return value


def update_component(
    root: Path,
    component_id: str,
    commit: str,
    *,
    version: str | None = None,
    allow_license_change: bool = False,
    auto: bool = False,
) -> dict[str, Any]:
    if not isinstance(commit, str) or not COMMIT.fullmatch(commit):
        raise ComponentError("更新必须指定完整提交 SHA")
    root = root.resolve()
    with _component_lock(root):
        registry = load_registry(root)
        entry = _component_entry(registry, component_id)
        if auto and entry.get("updatePolicy", "manual") != "auto":
            raise ComponentError(f"{component_id} 未启用自动更新策略")
        component_root = _component_root(root, component_id)
        component_root.mkdir(parents=True, exist_ok=True)
        metadata = _load_metadata(component_root, entry)
        local_source = component_root / "source"
        current_legal = _legal_snapshot(local_source, entry) if local_source.is_dir() else None
        max_files = int(registry.get("maxFiles", DEFAULT_MAX_FILES))
        max_bytes = int(registry.get("maxBytes", DEFAULT_MAX_BYTES))
        with tempfile.TemporaryDirectory(prefix=f"coding-hub-{component_id}-") as temp_name:
            temp = Path(temp_name)
            repo = _clone_repository(entry["upstreamUrl"], temp)
            target_sha = _ensure_commit(repo, commit)
            if entry.get("ignoredCommit") == target_sha:
                raise ComponentError(f"该提交已被忽略: {target_sha}")
            _checkout(repo, target_sha)
            submodules = _prepare_submodules(repo, entry)
            source_root = _source_checkout_root(repo, entry)
            if entry.get("snapshotPolicy", {}).get("safeSymlinks", False):
                symlink_conversions = _normalize_safe_symlinks(source_root, submodules)
            else:
                symlink_conversions = []
            snapshot = _validate_checkout(
                entry,
                repo,
                submodules=submodules,
                pinned=current_legal is None or target_sha == metadata.get("currentCommit"),
                max_files=max_files,
                max_bytes=max_bytes,
            )
            tree_sha = snapshot["treeSha256"]
            file_count = snapshot["fileCount"]
            total_bytes = snapshot["totalBytes"]
            license_name = snapshot["licenseFile"]
            notice_name = snapshot["noticeFile"]
            impact = _license_impact(current_legal or snapshot, snapshot)
            if impact["changed"] and not allow_license_change:
                raise ComponentError("上游许可证变化或 NOTICE 文件变化；核对后使用 --allow-license-change")
            now = _utc_now()
            previous_commit = (
                metadata.get("currentCommit")
                if (component_root / "source").exists()
                else None
            )
            label = version or target_sha[:12]
            history = list(metadata.get("history") or [])
            history.append(
                {
                    "action": "update",
                    "fromCommit": previous_commit,
                    "toCommit": target_sha,
                    "toVersion": label,
                    "at": now,
                    "licenseChanged": impact["changed"],
                }
            )
            new_metadata = {
                **metadata,
                "schemaVersion": SCHEMA_VERSION,
                "id": component_id,
                "name": entry.get("name") or component_id,
                "upstreamUrl": entry["upstreamUrl"],
                "trackRef": entry["trackRef"],
                "currentCommit": target_sha,
                "currentVersion": label,
                "packageVersion": _package_version(source_root),
                "sourceSubpath": _source_subpath(entry),
                "previousVersion": previous_commit,
                "lastCheckedAt": now,
                "lastRemoteCommit": target_sha,
                "lastCheck": None,
                "lastUpdatedAt": now,
                "vendoredAt": metadata.get("vendoredAt") or now,
                "sourceTreeSha256": tree_sha,
                "sourceFileCount": file_count,
                "sourceBytes": total_bytes,
                "license": snapshot["license"],
                "standaloneLicense": snapshot["standaloneLicense"],
                "licenseFile": license_name,
                "licenseSha256": snapshot["licenseSha256"],
                "licenseEvidence": snapshot["licenseEvidence"],
                "noticeFile": notice_name,
                "noticeSha256": snapshot["noticeSha256"],
                "executionRisks": entry.get("executionRisks", []),
                "submodules": submodules,
                "symlinkConversions": symlink_conversions,
                "history": history[-100:],
            }

            legal_files = {
                name: _source_file(source_root, name, "上游许可证文件").read_bytes()
                for name in _legal_filenames(new_metadata)
            }
            _switch_snapshot(
                root, component_root, registry, entry, metadata, new_metadata,
                source_root, legal_files,
            )
        return {**component_status(root, component_id), "licenseImpact": impact}


def set_policy(root: Path, component_id: str, policy: str) -> dict[str, Any]:
    if policy not in {"manual", "auto", "ignored"}:
        raise ComponentError("策略必须是 manual、auto 或 ignored")
    root = root.resolve()
    with _component_lock(root):
        registry = load_registry(root)
        entry = _component_entry(registry, component_id)
        entry["updatePolicy"] = policy
        component_root = _component_root(root, component_id)
        updates = [(_registry_path(root), registry)]
        if component_root.is_dir():
            metadata = _load_metadata(component_root, entry)
            metadata["updatePolicy"] = policy
            updates.append((_metadata_path(component_root), metadata))
        _atomic_json_transaction(updates)
    return component_status(root, component_id)


def ignore_version(
    root: Path,
    component_id: str,
    commit: str | None,
) -> dict[str, Any]:
    root = root.resolve()
    if commit is not None and not COMMIT.fullmatch(commit):
        raise ComponentError("要忽略的提交必须是完整 SHA")
    with _component_lock(root):
        registry = load_registry(root)
        entry = _component_entry(registry, component_id)
        entry["ignoredCommit"] = commit
        component_root = _component_root(root, component_id)
        updates = [(_registry_path(root), registry)]
        if component_root.is_dir():
            metadata = _load_metadata(component_root, entry)
            metadata["ignoredCommit"] = commit
            updates.append((_metadata_path(component_root), metadata))
        _atomic_json_transaction(updates)
    return component_status(root, component_id)


def _find_version(component_root: Path, target: str) -> tuple[Path, dict[str, Any]]:
    versions = component_root / "versions"
    if not versions.is_dir():
        raise ComponentError("没有可回退的历史版本")
    matches = []
    for path in versions.iterdir():
        if not path.is_dir():
            continue
        version_file = path / "VERSION.json"
        if not version_file.is_file():
            continue
        value = _json_read(version_file)
        commit = value.get("commit")
        display = value.get("version")
        if (
            (isinstance(commit, str) and (commit == target or commit.startswith(target)))
            or (isinstance(display, str) and display == target)
        ):
            matches.append((path, value))
    if not matches:
        raise ComponentError(f"找不到历史版本: {target}")
    if len({value.get("commit") for _, value in matches}) > 1:
        raise ComponentError(f"历史版本不唯一，请使用完整提交: {target}")
    return max(matches, key=lambda match: (match[1].get("archivedAt") or "", match[0].name))


def rollback_component(
    root: Path,
    component_id: str,
    *,
    target: str | None = None,
) -> dict[str, Any]:
    root = root.resolve()
    with _component_lock(root):
        registry = load_registry(root)
        entry = _component_entry(registry, component_id)
        component_root = _component_root(root, component_id)
        metadata = _load_metadata(component_root, entry)
        if target is None:
            target = metadata.get("previousVersion")
        if not isinstance(target, str) or not target:
            raise ComponentError("没有默认回退版本；请使用 --to 明确指定")
        version_dir, version_meta = _find_version(component_root, target)
        archived_source = version_dir / "source"
        archived = version_meta.get("upstreamMetadata")
        target_commit = version_meta.get("commit")
        if (
            not isinstance(archived, dict)
            or archived.get("schemaVersion") != SCHEMA_VERSION
            or archived.get("id") != component_id
            or not isinstance(target_commit, str)
            or not COMMIT.fullmatch(target_commit)
            or archived.get("currentCommit") != target_commit
            or archived.get("currentVersion") != version_meta.get("version")
        ):
            raise ComponentError("历史版本缺少可核验的 upstreamMetadata 或版本绑定不一致")

        _verify_snapshot(archived_source, archived, registry)
        archived_legal = _legal_snapshot(archived_source, archived)
        if archived_legal["licenseSha256"] != archived.get("licenseSha256"):
            raise ComponentError("历史版本许可证摘要与源码不一致")
        legal_files = _archived_legal_files(version_dir, archived, archived_source)
        now = _utc_now()
        current_commit = metadata.get("currentCommit")
        history = list(metadata.get("history") or [])
        history.append({
            "action": "rollback",
            "fromCommit": current_commit,
            "toCommit": target_commit,
            "toVersion": archived["currentVersion"],
            "at": now,
        })
        new_metadata = {
            **archived,
            "sourceSubpath": archived.get("sourceSubpath", _source_subpath(entry)),
            "standaloneLicense": archived_legal["standaloneLicense"],
            "licenseEvidence": archived_legal["licenseEvidence"],
            "submodules": archived.get("submodules", []),
            "executionRisks": archived.get("executionRisks", entry.get("executionRisks", [])),
            "updatePolicy": entry.get("updatePolicy", "manual"),
            "ignoredCommit": entry.get("ignoredCommit"),
            "previousVersion": current_commit,
            "lastUpdatedAt": now,
            "lastCheckedAt": metadata.get("lastCheckedAt"),
            "lastRemoteCommit": metadata.get("lastRemoteCommit"),
            "lastCheck": None,
            "history": history[-100:],
        }
        _switch_snapshot(
            root, component_root, registry, entry, metadata, new_metadata,
            archived_source, legal_files,
        )
        return component_status(root, component_id)


def _emit(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2))


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=_repo_root())
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list")
    check = commands.add_parser("check")
    check.add_argument("--id", dest="component_id")
    check.add_argument("--no-write", action="store_true")
    update = commands.add_parser("update")
    update.add_argument("--id", dest="component_id", required=True)
    update.add_argument("--commit", required=True)
    update.add_argument("--version")
    update.add_argument("--allow-license-change", action="store_true")
    update.add_argument("--auto", action="store_true")
    policy = commands.add_parser("policy")
    policy.add_argument("--id", dest="component_id", required=True)
    policy.add_argument("--policy", choices=("manual", "auto", "ignored"), required=True)
    ignore = commands.add_parser("ignore")
    ignore.add_argument("--id", dest="component_id", required=True)
    ignore.add_argument("--commit")
    ignore.add_argument("--clear", action="store_true")
    rollback = commands.add_parser("rollback")
    rollback.add_argument("--id", dest="component_id", required=True)
    rollback.add_argument("--to")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    root = args.root.expanduser().resolve()
    try:
        if args.command == "list":
            _emit({"components": list_components(root)})
        elif args.command == "check":
            registry = load_registry(root)
            ids = (
                [args.component_id]
                if args.component_id
                else [item["id"] for item in registry["components"]]
            )
            _emit(
                {
                    "results": [
                        check_component(root, component_id, write_state=not args.no_write)
                        for component_id in ids
                    ]
                }
            )
        elif args.command == "update":
            _emit(
                {
                    "component": update_component(
                        root,
                        args.component_id,
                        args.commit,
                        version=args.version,
                        allow_license_change=args.allow_license_change,
                        auto=args.auto,
                    )
                }
            )
        elif args.command == "policy":
            _emit({"component": set_policy(root, args.component_id, args.policy)})
        elif args.command == "ignore":
            if args.clear and args.commit:
                raise ComponentError("--clear 与 --commit 不能同时使用")
            commit = None if args.clear else args.commit
            if not args.clear and not commit:
                raise ComponentError("ignore 需要 --commit 或 --clear")
            _emit({"component": ignore_version(root, args.component_id, commit)})
        elif args.command == "rollback":
            _emit(
                {
                    "component": rollback_component(
                        root, args.component_id, target=args.to
                    )
                }
            )
        else:
            raise ComponentError("未知命令")
        return 0
    except (ComponentError, OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
