from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from textwrap import dedent
from unittest import mock


SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "task-model-routing" / "scripts"
sys.path.insert(0, str(SCRIPTS))
import codex_host_bridge as bridge
import host_state


class FakeTransport:
    def __init__(self, *, fail=False):
        self.calls = []
        self.root_status = "active"
        self.child_status = "active"
        self.fail = fail
        self.closed = False

    def initialize(self):
        pass

    def close(self):
        self.closed = True

    def call(self, tool, arguments):
        self.calls.append((tool, arguments))
        if tool == "list_projects":
            return {"projects": [{
                "projectId": "project", "label": "工作区显示名", "path": "C:/work",
                "name": "non-authoritative name", "metadata": "secret-project-metadata",
            }]}
        if tool == "list_threads":
            if self.fail:
                raise bridge.BridgeError("Codex app-tools metadata request timed out.")
            root = {
                "id": "root", "projectId": "project", "status": self.root_status,
                "title": "桌面标题", "model": "do-not-trust-host-model",
                "preview": "secret-thread-preview", "summary": "secret-thread-summary",
            }
            return {
                "pinnedThreads": [{**root, "status": "notLoaded"}],
                "threads": [root, {"id": "unloaded", "status": "notLoaded"}],
            }
        thread_id = arguments["threadId"]
        if thread_id == "root":
            return {"thread": {"id": "root", "status": {"type": self.root_status}},
                    "turns": [{"id": "secret-root-turn"}]}
        if thread_id == "child":
            return {"thread": {"id": "child", "status": {"type": self.child_status},
                               "preview": "secret-child-preview",
                               "model": "do-not-trust-host-model"}}
        raise AssertionError(f"Unexpected fake read: {thread_id}")


METADATA = {
    "threads": [
        {"id": "root", "model": "root-configured-model"},
        {"id": "child", "model": "child-configured-model",
         "agent_nickname": "子代理", "agent_role": "coding_investigator"},
        {"id": "archived-other", "model": "unrelated"},
        {"id": "attached-chat", "attached_thread_parent_id": "root"},
    ],
    "spawn": [
        {"child_thread_id": "child", "parent_thread_id": "root", "status": "open"},
        {"child_thread_id": "archived-other", "parent_thread_id": "unloaded", "status": "open"},
    ],
}


class CodexHostBridgeTest(unittest.TestCase):
    def test_stdio_subprocess_success_timeout_and_eof(self):
        wrapper_source = dedent('''
            import json
            import sys

            mode = sys.argv[1]
            for line in sys.stdin:
                message = json.loads(line)
                method = message['method']
                if method == 'initialize':
                    result = {'protocolVersion': '2025-03-26'}
                elif method == 'notifications/initialized':
                    continue
                else:
                    assert method == 'tools/call'
                    assert message['params'] == {
                        'name': 'read_thread',
                        'arguments': {'threadId': 'root', 'includeTurns': False},
                        '_meta': {'x-codex-turn-metadata': {'thread_id': 'test-caller'}},
                    }
                    if mode == 'timeout':
                        continue
                    if mode == 'eof':
                        break
                    record = {'thread': {'id': 'root', 'status': {'type': 'active'}}}
                    result = {'content': [{'type': 'text', 'text': json.dumps(record)}]}
                print(json.dumps({'jsonrpc': '2.0', 'id': message['id'], 'result': result}), flush=True)
        ''')
        with tempfile.TemporaryDirectory() as folder:
            script = Path(folder) / "metadata_wrapper.py"
            script.write_text(wrapper_source, encoding="utf-8")
            for mode, error in (("success", None), ("timeout", "timed out"), ("eof", "closed")):
                with self.subTest(mode=mode):
                    client = bridge.AppToolsClient([sys.executable, str(script), mode], "test-caller")
                    try:
                        client.initialize()
                        if error:
                            if mode == "timeout":
                                client.timeout = 0.15
                            with self.assertRaisesRegex(bridge.BridgeError, error):
                                bridge._read_thread(client, "root")
                        else:
                            self.assertEqual(bridge._read_thread(client, "root"), {"id": "root", "status": "active"})
                    finally:
                        client.close()
                        self.assertIsNotNone(client.process.poll())

    def test_live_projection_filters_confidential_payload_and_keeps_desktop_labels(self):
        transport = FakeTransport()
        result = bridge.SnapshotBridge("root", 4).poll(transport, METADATA)
        threads = {entry["id"]: entry for entry in result["threads"]}
        self.assertEqual(result["scope"], "recent")
        self.assertIs(result["complete"], False)
        self.assertEqual(result["omittedAgents"], 0)
        self.assertEqual(
            result["projects"], [{"id": "project", "name": "工作区显示名", "path": "C:/work"}],
        )
        self.assertEqual(set(threads), {"root", "child", "unloaded"})
        self.assertEqual(threads["root"]["title"], "桌面标题")
        self.assertEqual(threads["root"]["status"], "active")
        self.assertEqual(threads["unloaded"]["status"], "notLoaded")
        self.assertEqual(threads["child"]["status"], "active")
        self.assertEqual(threads["child"]["model"], "child-configured-model")
        self.assertEqual(threads["child"]["modelSource"], "persistent-metadata")
        self.assertEqual(threads["child"]["projectId"], "project")
        self.assertEqual(threads["child"]["parentThreadId"], "root")
        self.assertEqual(threads["child"]["role"], "coding_investigator")
        self.assertEqual(threads["child"]["agentName"], "子代理")
        serialized = json.dumps(result)
        self.assertNotIn("secret-", serialized)
        self.assertNotIn("do-not-trust-host-model", serialized)
        self.assertEqual(
            [args for tool, args in transport.calls if tool == "read_thread"],
            [{"threadId": "root", "includeTurns": False},
             {"threadId": "child", "includeTurns": False}],
        )

    def test_last_active_child_is_rechecked_after_parent_idle(self):
        transport = FakeTransport()
        observer = bridge.SnapshotBridge("root", 4)
        observer.poll(transport, METADATA)
        transport.root_status = "idle"
        result = observer.poll(transport, METADATA)
        self.assertEqual({row["id"]: row["status"] for row in result["threads"]}["child"], "active")
        transport.child_status = "idle"
        result = observer.poll(transport, METADATA)
        states = {row["id"]: row["status"] for row in result["threads"]}
        self.assertEqual(states["root"], "idle")
        self.assertEqual(states["child"], "idle")
        self.assertNotIn("child", {row["id"] for row in observer.poll(transport, METADATA)["threads"]})
        self.assertEqual(sum(tool == "list_projects" for tool, _ in transport.calls), 1)

    def test_snapshot_reports_agents_omitted_at_candidate_limit(self):
        metadata = {
            "threads": METADATA["threads"],
            "spawn": [*METADATA["spawn"], {"child_thread_id": "omitted", "parent_thread_id": "root"}],
        }
        transport = FakeTransport()
        with mock.patch.object(bridge, "CHILDREN_PER_PARENT", 1):
            result = bridge.SnapshotBridge("root", 4).poll(transport, metadata)
        self.assertEqual(result["scope"], "recent")
        self.assertIs(result["complete"], False)
        self.assertEqual(result["omittedAgents"], 1)
        self.assertNotIn("omitted", {row["id"] for row in result["threads"]})

    def test_no_pipe_fails_before_launching_subprocess(self):
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(bridge.AppToolsClient, "__init__") as launch:
            with contextlib.redirect_stderr(io.StringIO()) as output:
                result = bridge.main(["--state-dir", "unused", "--once"])
        self.assertEqual(result, 1)
        self.assertIn("Codex Desktop connection is missing", output.getvalue())
        launch.assert_not_called()

    def test_singleton_rejects_duplicates_and_releases_lock(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.dict(
            os.environ, {bridge.PIPE_ENV: "synthetic-desktop-a"},
        ):
            state_dir = Path(folder)
            with bridge._singleton(state_dir) as first:
                self.assertTrue(first)
                with mock.patch.object(bridge, "_wrapper_command") as wrapper:
                    result = bridge.main(["--state-dir", folder, "--singleton", "--once"])
                    self.assertEqual(result, 0)
                    wrapper.assert_not_called()
                with mock.patch.dict(os.environ, {bridge.PIPE_ENV: "synthetic-desktop-b"}):
                    with bridge._singleton(state_dir) as other_desktop:
                        self.assertTrue(other_desktop)
            with bridge._singleton(state_dir) as acquired_after_exit:
                self.assertTrue(acquired_after_exit)
            markers = list(state_dir.glob(".codex-bridge-*.lock"))
            self.assertEqual(len(markers), 2)
            for marker in markers:
                self.assertNotIn("synthetic-desktop", marker.name)
                self.assertEqual(marker.read_bytes(), b"")

    def test_consecutive_failures_stop_bridge_and_reap_wrappers(self):
        clients = [FakeTransport(fail=True), FakeTransport(fail=True)]
        factory = mock.Mock(side_effect=clients)
        with (
            tempfile.TemporaryDirectory() as folder,
            mock.patch.object(bridge.codex_metadata, "read_codex_metadata", return_value={}),
            mock.patch.object(bridge.time, "sleep") as sleep,
            contextlib.redirect_stderr(io.StringIO()) as error,
        ):
            observer = bridge.SnapshotBridge("root", 4)
            self.assertEqual(bridge.run_bridge(Path(folder), observer, factory, max_failures=2), 1)
            self.assertFalse((Path(folder) / "host-snapshots" / "codex.json").exists())
        self.assertEqual(factory.call_count, 2)
        self.assertTrue(all(client.closed for client in clients))
        self.assertIn("2 consecutive refresh failures", error.getvalue())
        sleep.assert_called_once_with(2.0)

    def test_timeout_does_not_renew_snapshot_and_closes_wrapper(self):
        good, timed_out = FakeTransport(), FakeTransport(fail=True)
        observer = bridge.SnapshotBridge("root", 4)
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(
            bridge.codex_metadata, "read_codex_metadata", return_value=METADATA,
        ):
            state_dir = Path(folder)
            output_path = state_dir / "host-snapshots" / "codex.json"
            self.assertEqual(bridge.run_bridge(state_dir, observer, lambda: good, max_iterations=1), 0)
            original = output_path.read_bytes()
            with contextlib.redirect_stderr(io.StringIO()) as error:
                result = bridge.run_bridge(state_dir, observer, lambda: timed_out, max_iterations=1)
            self.assertEqual(result, 1)
            self.assertIn("timed out", error.getvalue())
            self.assertEqual(output_path.read_bytes(), original)
            self.assertTrue(good.closed and timed_out.closed)
            record = json.loads(original)
            self.assertEqual(record["harness"], "codex")
            observed = host_state._parse_timestamp(record["observedAt"])
            expires = host_state._parse_timestamp(record["expiresAt"])
            self.assertEqual((expires - observed).total_seconds(), 12)

    def test_missing_unlisted_root_is_added_from_live_read(self):
        class EmptyListsTransport(FakeTransport):
            def call(self, tool, arguments):
                if tool == "list_threads":
                    return {"threads": [], "pinnedThreads": []}
                return super().call(tool, arguments)

        result = bridge.SnapshotBridge("root", 4).poll(EmptyListsTransport(), {})
        self.assertEqual([(row["id"], row["status"]) for row in result["threads"]], [("root", "active")])

    def test_migrated_project_id_resolves_to_the_live_host_project(self):
        class MigratedProjectsTransport(FakeTransport):
            def call(self, tool, arguments):
                if tool == "list_projects":
                    return {"projects": [
                        {"projectId": "A-new", "label": "Migrated", "path": "C:/new"},
                        {"projectId": "project", "label": "Other", "path": "C:/other"},
                    ]}
                if tool == "list_threads" and self.unlisted:
                    return {"threads": [], "pinnedThreads": []}
                return super().call(tool, arguments)

        for aliases in ({"A-new": "B-new"}, {"B-new": "A-new"}):
            with self.subTest(aliases=aliases):
                transport = MigratedProjectsTransport()
                transport.unlisted = True
                metadata = {
                    "threads": [{"id": "root", "project_id": "B-new", "cwd": "C:/old"}],
                    "bridge_app_to_legacy": aliases,
                }
                observer = bridge.SnapshotBridge("root", 4)
                result = observer.poll(transport, metadata)
                self.assertEqual(result["threads"][0]["projectId"], "A-new")

                transport.unlisted = False
                result = observer.poll(transport, metadata)
                root = next(thread for thread in result["threads"] if thread["id"] == "root")
                self.assertEqual(root["projectId"], "project")

                metadata["assignments"] = {"root": "B-new"}
                result = observer.poll(transport, metadata)
                root = next(thread for thread in result["threads"] if thread["id"] == "root")
                self.assertEqual(root["projectId"], "A-new")

    def test_slow_success_cannot_extend_or_revive_snapshot_lease(self):
        observed_at = datetime(2026, 12, 3, 7, tzinfo=UTC)
        for seconds in (9, 20):
            with self.subTest(seconds=seconds), tempfile.TemporaryDirectory() as folder:
                state_dir = Path(folder)
                output_path = state_dir / "host-snapshots" / "codex.json"
                payload = {"harness": "codex", "projects": [], "threads": []}
                host_state.write_snapshot(state_dir, payload, now=observed_at - timedelta(seconds=2))
                original = output_path.read_bytes()
                transport = FakeTransport()
                observer = bridge.SnapshotBridge("root", 4)
                with (
                    mock.patch.object(bridge.codex_metadata, "read_codex_metadata", return_value={}),
                    mock.patch.object(bridge, "datetime") as wall_clock,
                    mock.patch.object(bridge.time, "monotonic", return_value=100.0) as clock,
                    contextlib.redirect_stderr(io.StringIO()) as error,
                ):
                    wall_clock.now.return_value = observed_at

                    def successful_slow_poll(*_):
                        clock.return_value += seconds
                        return payload

                    observer.poll = successful_slow_poll
                    result = bridge.run_bridge(state_dir, observer, lambda: transport, max_iterations=1)

                self.assertTrue(transport.closed)
                if seconds == 20:
                    self.assertEqual(result, 1)
                    self.assertIn("lease expired", error.getvalue())
                    self.assertEqual(output_path.read_bytes(), original)
                else:
                    self.assertEqual(result, 0)
                    record = json.loads(output_path.read_bytes())
                    self.assertEqual(host_state._parse_timestamp(record["observedAt"]), observed_at)
                    self.assertEqual(
                        host_state._parse_timestamp(record["expiresAt"]), observed_at + timedelta(seconds=12),
                    )


if __name__ == "__main__":
    unittest.main()

