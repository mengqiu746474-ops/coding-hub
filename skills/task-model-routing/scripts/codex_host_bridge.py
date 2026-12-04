#!/usr/bin/env python3
"""Publish Codex Desktop status through its existing bundled app-tools MCP."""

from __future__ import annotations

import argparse
import contextlib
import errno
import hashlib
import json
import math
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path

import codex_metadata
import host_state


PIPE_ENV = "CODEX_APP_TOOLS_PIPE_PATH"
RECENT_THREADS = 50
CHILDREN_PER_PARENT = 30
CHILDREN_TOTAL = 60
DEFAULT_MAX_FAILURES = 12
MAX_RPC_LINE = 8 * 1024 * 1024
READ_TOOLS = frozenset({"list_projects", "list_threads", "read_thread"})
STATUS_MAP = {"systemError": "failed", "inProgress": "active"}


class BridgeError(RuntimeError):
    """A sanitized error safe to report without exposing an MCP reply."""


@contextlib.contextmanager
def _singleton(state_dir):
    pipe = os.environ.get(PIPE_ENV)
    if not pipe:
        raise BridgeError("Codex Desktop connection is missing. Start the bridge from a local Codex chat.")
    digest = hashlib.sha256(pipe.encode("utf-8")).hexdigest()[:24]
    state_dir.mkdir(parents=True, exist_ok=True)
    # Keep the empty marker so a later opener always locks the same file.
    with (state_dir / f".codex-bridge-{digest}.lock").open("a+b") as lock:
        lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise
            yield False
        else:
            yield True


def _wrapper_command():
    if not os.environ.get(PIPE_ENV):
        raise BridgeError("Codex Desktop connection is missing. Start the bridge from a local Codex chat.")
    caller = os.environ.get("CODEX_THREAD_ID")
    if not caller:
        raise BridgeError("Codex did not provide the calling chat ID.")
    node = os.environ.get("CODEX_MCP_NODE_PATH")
    if not node or not Path(node).is_file():
        node = shutil.which("node")
    if not node:
        raise BridgeError("The Codex app-tools Node runtime was not found.")

    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser()
    cache = home / "plugins" / "cache" / "openai-bundled" / "codex-app-tools"
    versions = [
        path for path in cache.glob("*/server.mjs")
        if re.fullmatch(r"\d+(?:\.\d+)+", path.parent.name) and path.is_file()
    ]
    if not versions:
        raise BridgeError("The installed Codex app-tools MCP wrapper was not found.")
    wrapper = max(versions, key=lambda path: tuple(map(int, path.parent.name.split("."))))
    return [node, str(wrapper)], caller, os.environ.get("CODEX_SESSION_ID") or caller


class AppToolsClient:
    def __init__(self, command, caller, *, timeout=5.0):
        self.caller = caller
        self.timeout = timeout
        self.messages = queue.SimpleQueue()
        self.request_id = 0
        self.process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self.reader = threading.Thread(target=self._read_stdout, daemon=True)
        self.reader.start()

    def _read_stdout(self):
        try:
            while row := self.process.stdout.readline(MAX_RPC_LINE + 1):
                if len(row) > MAX_RPC_LINE or not row.endswith("\n"):
                    break
                self.messages.put(row)
        except (OSError, UnicodeError):
            pass
        finally:
            self.messages.put(None)

    def _send(self, message):
        self.process.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
        self.process.stdin.flush()

    def _request(self, method, params):
        self.request_id += 1
        request_id = self.request_id
        self._send({"id": request_id, "method": method, "params": params})
        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            try:
                row = self.messages.get(timeout=max(0.001, deadline - time.monotonic()))
            except queue.Empty:
                break
            if row is None:
                raise BridgeError("Codex app-tools closed its connection.")
            try:
                message = json.loads(row)
            except ValueError:
                raise BridgeError("Codex app-tools returned invalid JSON.") from None
            if isinstance(message, dict) and message.get("id") == request_id:
                if "error" in message or not isinstance(message.get("result"), dict):
                    raise BridgeError("Codex app-tools rejected a metadata request.")
                return message["result"]
        raise BridgeError("Codex app-tools metadata request timed out.")

    def initialize(self):
        self._request("initialize", {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "coding-hub-codex-metadata", "version": "1.0"},
        })
        self._send({"method": "notifications/initialized"})

    def call(self, name, arguments):
        if name not in READ_TOOLS or (name == "read_thread" and arguments.get("includeTurns") is not False):
            raise BridgeError("The requested Codex method is outside the metadata allowlist.")
        result = self._request("tools/call", {
            "name": name,
            "arguments": arguments,
            "_meta": {"x-codex-turn-metadata": {"thread_id": self.caller}},
        })
        if result.get("isError"):
            raise BridgeError(f"Codex app-tools could not complete {name}.")
        content = result.get("content")
        if isinstance(content, list):
            for item in content:
                if not isinstance(item, dict) or item.get("type") != "text":
                    continue
                try:
                    payload = json.loads(item.get("text", ""))
                except (ValueError, TypeError):
                    continue
                if isinstance(payload, dict):
                    return payload
        raise BridgeError(f"Codex app-tools returned an invalid {name} response.")

    def close(self):
        with contextlib.suppress(OSError):
            self.process.stdin.close()
        try:
            self.process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(OSError):
                self.process.terminate()
            try:
                self.process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(OSError):
                    self.process.kill()
                with contextlib.suppress(subprocess.TimeoutExpired):
                    self.process.wait(timeout=1)
        self.reader.join(timeout=1)
        if not self.reader.is_alive():
            with contextlib.suppress(OSError):
                self.process.stdout.close()


def _text(value, limit):
    if not isinstance(value, str):
        return None
    return value.strip()[:limit] or None


def _field_list(payload, name):
    result = payload.get(name)
    if not isinstance(result, list):
        raise BridgeError(f"Codex app-tools response is missing {name}.")
    return result


def _project_rows(payload):
    projects = {}
    for row in _field_list(payload, "projects"):
        if not isinstance(row, dict):
            continue
        project_id = _text(row.get("projectId") or row.get("id"), host_state.MAX_ID_LENGTH)
        label = _text(row.get("label") or row.get("name"), host_state.MAX_NAME_LENGTH)
        path = _text(row.get("path"), host_state.MAX_PATH_LENGTH)
        if project_id and label:
            projects[project_id] = {"id": project_id, "name": label, "path": path or ""}
    if len(projects) > host_state.MAX_PROJECTS:
        print(f"Codex metadata project limit omitted {len(projects) - host_state.MAX_PROJECTS}.", file=sys.stderr)
    return list(projects.values())[:host_state.MAX_PROJECTS]


def _read_thread(client, thread_id):
    result = client.call("read_thread", {"threadId": thread_id, "includeTurns": False})
    row = result.get("thread")
    if not isinstance(row, dict) or row.get("id") != thread_id or not row.get("status"):
        raise BridgeError("Codex app-tools returned an invalid chat status.")
    return _thread_fields(row)


def _thread_fields(row):
    return {
        **{key: row[key] for key in ("id", "projectId", "title", "cwd")
           if isinstance(row.get(key), str)},
        "status": _status(row.get("status")),
    }


def _status(value):
    if isinstance(value, dict):
        value = value.get("type")
    if not isinstance(value, str):
        return "unknown"
    value = STATUS_MAP.get(value, value)
    return value if value in host_state.THREAD_STATUSES else "unknown"


def _recency(row):
    dates = (row.get(key) for key in ("recency_at_ms", "updated_at_ms", "created_at_ms"))
    return max((date for date in dates if isinstance(date, int)), default=0)


class SnapshotBridge:
    def __init__(self, root_id, projects_interval):
        self.root_id = root_id
        self.projects_interval = projects_interval
        self.projects = []
        self.projects_at = float("-inf")
        self.active_children = {}

    def poll(self, client, metadata):
        now = time.monotonic()
        if now - self.projects_at >= self.projects_interval:
            self.projects = _project_rows(client.call("list_projects", {}))
            self.projects_at = now

        listed = client.call("list_threads", {"limit": RECENT_THREADS})
        recent = _field_list(listed, "pinnedThreads") + _field_list(listed, "threads")
        recent = {
            row["id"]: _thread_fields(row) for row in recent
            if isinstance(row, dict) and isinstance(row.get("id"), str) and row["id"]
            and row.get("kind") != "chatgpt"
        }

        # Use the exact status of the launching chat even if it ages out of recent.
        root = _read_thread(client, self.root_id)
        recent[self.root_id] = {**recent.get(self.root_id, {}), **root}
        room_for_chats = host_state.MAX_THREADS - CHILDREN_TOTAL
        if len(recent) > room_for_chats:
            others = [key for key in recent if key != self.root_id]
            print(f"Codex metadata chat limit omitted {len(recent) - room_for_chats}.", file=sys.stderr)
            recent = {key: recent[key] for key in [self.root_id, *others[:room_for_chats - 1]]}

        rows = {row["id"]: row for row in metadata.get("threads", []) if row.get("id")}
        spawn = {
            edge["child_thread_id"]: edge["parent_thread_id"]
            for edge in metadata.get("spawn", [])
            if edge.get("child_thread_id") and edge.get("parent_thread_id")
        }
        parents = dict(spawn)
        for thread_id, row in rows.items():
            parent = codex_metadata._parse_parent_thread(row.get("source"))
            if parent:
                parents[thread_id] = parent
        children, omitted_agents = self._poll_children(client, recent, rows, parents)
        recent.update(children)

        project_ids = {project["id"] for project in self.projects}
        paths = {
            path: project["id"] for project in self.projects
            if (path := codex_metadata.normalize_path(project["path"])) is not None
        }
        assignments = metadata.get("assignments", {})
        alias_targets = defaultdict(set)
        for left, right in metadata.get("bridge_app_to_legacy", {}).items():
            if left in project_ids and right not in project_ids:
                alias_targets[right].add(left)
            elif right in project_ids and left not in project_ids:
                alias_targets[left].add(right)
        aliases = {
            alias: next(iter(targets)) for alias, targets in alias_targets.items() if len(targets) == 1
        }
        threads = {}

        def project_id_for(thread_id, row, stored):
            candidates = (assignments.get(thread_id), row.get("projectId"), stored.get("project_id"))
            for candidate in candidates:
                if not isinstance(candidate, str):
                    continue
                if candidate in project_ids:
                    return candidate
                if candidate in aliases:
                    return aliases[candidate]
            return paths.get(codex_metadata.normalize_path(row.get("cwd") or stored.get("cwd")))

        # Resolve associations independently of the display order, including nested subagents.
        associations = {
            thread_id: project_id_for(thread_id, row, rows.get(thread_id, {}))
            for thread_id, row in recent.items()
        }
        for thread_id, row in recent.items():
            stored = rows.get(thread_id, {})
            parent = parents.get(thread_id)
            project_id = associations[thread_id]
            ancestor = parent
            visited = {thread_id}
            while not project_id and ancestor and ancestor not in visited:
                visited.add(ancestor)
                project_id = associations.get(ancestor)
                ancestor = parents.get(ancestor)
            model = _text(stored.get("model"), host_state.MAX_MODEL_LENGTH)
            threads[thread_id] = {
                "id": _text(thread_id, host_state.MAX_ID_LENGTH),
                "projectId": project_id,
                "title": _text(row.get("title"), host_state.MAX_TITLE_LENGTH),
                "model": model,
                "modelSource": "persistent-metadata" if model else None,
                "status": _status(row.get("status")),
                "parentThreadId": _text(parent, host_state.MAX_ID_LENGTH),
                "agentName": _text(stored.get("agent_nickname"), host_state.MAX_AGENT_NAME_LENGTH),
                "role": _text(stored.get("agent_role"), host_state.MAX_ROLE_LENGTH),
            }
        return {
            "harness": "codex",
            "scope": "recent",
            "complete": False,
            "omittedAgents": omitted_agents,
            "projects": self.projects,
            "threads": list(threads.values()),
        }

    def _poll_children(self, client, recent, rows, parents):
        groups = defaultdict(list)
        for child, parent in parents.items():
            if child != parent:
                groups[parent].append(child)
        for children in groups.values():
            children.sort(key=lambda child: _recency(rows.get(child, {})), reverse=True)

        observed = {}
        active = {}
        active_parents = {
            thread_id for thread_id, row in recent.items() if _status(row.get("status")) == "active"
        }
        queue_parents = sorted(active_parents)
        excluded = set()
        count_by_parent = defaultdict(int)

        def read_child(child, parent):
            row = _read_thread(client, child)
            observed[child] = {**recent.get(child, {}), **row}
            count_by_parent[parent] += 1
            if _status(row["status"]) == "active":
                active[child] = parent
                if child not in active_parents:
                    queue_parents.append(child)
                    active_parents.add(child)

        # Recheck previously active children before admitting any new candidates.
        for child, parent in self.active_children.items():
            read_child(child, parents.get(child, parent))
            parents.setdefault(child, parent)
        for parent in queue_parents:
            for child in groups.get(parent, []):
                if child in observed:
                    continue
                if len(observed) >= CHILDREN_TOTAL or count_by_parent[parent] >= CHILDREN_PER_PARENT:
                    excluded.add(child)
                    continue
                read_child(child, parent)
        self.active_children = active
        return observed, len(excluded)


def run_bridge(
    state_dir, bridge, client_factory, *, poll_interval=2.0, max_iterations=None,
    max_failures=DEFAULT_MAX_FAILURES,
):
    client = None
    attempts = failures = 0
    try:
        while max_iterations is None or attempts < max_iterations:
            attempts += 1
            started = time.monotonic()
            observed_at = datetime.now(UTC)
            try:
                if client is None:
                    client = client_factory()
                    client.initialize()
                    bridge.projects_at = float("-inf")
                snapshot = bridge.poll(client, codex_metadata.read_codex_metadata())
                if time.monotonic() - started >= host_state.DEFAULT_LEASE_SECONDS:
                    raise BridgeError("Codex metadata arrived after the snapshot lease expired.")
                host_state.write_snapshot(state_dir, snapshot, now=observed_at)
            except (BridgeError, OSError, ValueError) as exc:
                message = str(exc) if isinstance(exc, BridgeError) else "Codex bridge could not refresh the snapshot."
                print(message, file=sys.stderr)
                if client is not None:
                    client.close()
                    client = None
                failures += 1
                if failures >= max_failures:
                    print(f"Codex bridge stopped after {failures} consecutive refresh failures.", file=sys.stderr)
                    return 1
                delay = min(10.0, poll_interval * 2 ** min(failures - 1, 4))
            else:
                failures = 0
                delay = max(0.0, poll_interval - (time.monotonic() - started))
            if max_iterations is None or attempts < max_iterations:
                time.sleep(delay)
    except KeyboardInterrupt:
        return 0
    finally:
        if client is not None:
            client.close()
    return int(failures > 0)


def _positive_interval(value):
    seconds = float(value)
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError("the interval must be positive and finite")
    return seconds


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", required=True, type=Path)
    parser.add_argument("--poll-interval", default=2.0, type=_positive_interval)
    parser.add_argument("--projects-interval", default=4.0, type=_positive_interval)
    parser.add_argument("--singleton", action="store_true")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--max-iterations", type=int)
    parser.add_argument("--max-failures", type=int, default=DEFAULT_MAX_FAILURES)
    args = parser.parse_args(argv)
    if args.max_iterations is not None and args.max_iterations < 1:
        parser.error("--max-iterations must be positive")
    if args.max_failures < 1:
        parser.error("--max-failures must be positive")
    ownership = _singleton(args.state_dir) if args.singleton else contextlib.nullcontext(True)
    try:
        with ownership as acquired:
            if not acquired:
                return 0
            command, caller, root_id = _wrapper_command()
            return run_bridge(
                args.state_dir, SnapshotBridge(root_id, args.projects_interval),
                lambda: AppToolsClient(command, caller), poll_interval=args.poll_interval,
                max_iterations=1 if args.once else args.max_iterations,
                max_failures=args.max_failures,
            )
    except BridgeError as exc:
        print(exc, file=sys.stderr)
        return 1
    except OSError:
        print("Codex bridge could not acquire its instance lock.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

