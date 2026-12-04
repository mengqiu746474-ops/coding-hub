from __future__ import annotations

import contextlib
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock


SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "task-model-routing" / "scripts"
sys.path.insert(0, str(SCRIPTS))
import claude_host_bridge as bridge
import host_state


class ClaudeHostBridgeTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.project = self.root / "项目 with spaces"
        self.project.mkdir()
        self.state = self.root / "state"
        self.state.mkdir()

    def agent(self, **overrides):
        return {
            "sessionId": "session-1", "kind": "interactive", "pid": 1024,
            "cwd": str(self.project), "name": "实际会话名", "status": "busy",
            **overrides,
        }

    def write_agent_view_fixture(self, rows):
        payload = self.root / "agent-view.json"
        payload.write_text(json.dumps(rows), encoding="utf-8")
        script = self.root / "cli fixture.py"
        script.write_text(
            "import pathlib, sys\n"
            "assert sys.argv[1:] == ['agents', '--json']\n"
            "sys.stdout.buffer.write(pathlib.Path(__file__).with_name('agent-view.json').read_bytes())\n",
            encoding="utf-8",
        )
        return [sys.executable, str(script)]

    def read_feed(self):
        [feed] = host_state.read_snapshots(self.state)
        return feed

    def test_live_cli_projection_preserves_observed_names_and_discards_private_fields(self):
        with contextlib.closing(sqlite3.connect(self.state / "runtime.sqlite3")) as connection, connection:
            connection.execute("CREATE TABLE projects (path TEXT, label TEXT, notes TEXT)")
            connection.execute("INSERT INTO projects VALUES (?, ?, ?)",
                               (str(self.project), "已登记的项目名", "secret-project-notes"))
        command = self.write_agent_view_fixture([
            self.agent(summary="secret-summary", firstPrompt="secret-prompt",
                       transcriptPath="secret-transcript", model="unsupported-model"),
            self.agent(sessionId="child", parentSessionId="session-1", status="waiting", name="助手"),
            self.agent(sessionId=None, id="job-1", kind="background", status=None, state="done", name="已完成任务"),
            self.agent(sessionId=None, id="job-2", kind="background", status=None, state="failed"),
            self.agent(sessionId=None, id="job-3", kind="background", status=None, state="stopped"),
        ])
        with mock.patch.object(bridge, "find_claude", return_value=command):
            result = bridge.poll(self.state)
        self.assertEqual(result["availability"], "ready")
        self.assertEqual(result["harness"], "claude-code")
        self.assertEqual(result["scope"], "all-loaded")
        self.assertFalse(result["complete"])
        [project] = result["projects"]
        self.assertEqual(project["path"], str(self.project))
        self.assertEqual(project["name"], "已登记的项目名")
        threads = {row["id"]: row for row in result["threads"]}
        self.assertEqual(threads["session-1"]["title"], "实际会话名")
        self.assertEqual(threads["session-1"]["projectId"], project["id"])
        self.assertIsNone(threads["session-1"]["parentThreadId"])
        self.assertEqual(threads["session-1"]["status"], "active")
        self.assertEqual(threads["child"]["parentThreadId"], "session-1")
        self.assertEqual(threads["child"]["agentName"], "助手")
        self.assertEqual(threads["child"]["status"], "waiting")
        self.assertEqual(threads["job-1"]["status"], "completed")
        self.assertEqual(threads["job-2"]["status"], "failed")
        self.assertEqual(threads["job-3"]["status"], "idle")
        self.assertNotIn("model", threads["session-1"])
        self.assertNotIn("secret-", json.dumps(result))
        self.assertNotIn("unsupported-model", json.dumps(result))
        without_registration = bridge.project_agent_view([self.agent()], {})["projects"][0]
        self.assertEqual(without_registration["id"], project["id"])
        self.assertEqual(without_registration["name"], self.project.name)

    def test_rounds_replace_active_state_and_clear_it_on_query_failure(self):
        def response(rows, *, code=0):
            return subprocess.CompletedProcess([], code, stdout=json.dumps(rows).encode("utf-8"))

        with (mock.patch.object(bridge, "find_claude", return_value=["claude"]),
              mock.patch.object(bridge.subprocess, "run", side_effect=[
                  response([self.agent()]), response([self.agent(status="idle")]), response([], code=1), response([]),
              ]) as run):
            self.assertEqual(bridge.run_bridge(self.state, max_iterations=1), 0)
            self.assertEqual(self.read_feed()["threads"][0]["status"], "active")
            self.assertEqual(bridge.run_bridge(self.state, max_iterations=1), 0)
            self.assertEqual(self.read_feed()["threads"][0]["status"], "idle")
            self.assertEqual(bridge.run_bridge(self.state, max_iterations=1), 1)
            failure = self.read_feed()
            self.assertEqual(failure["availability"], "error")
            self.assertEqual(failure["threads"], [])
            self.assertNotEqual(failure["status"], "connected")
            self.assertEqual(bridge.run_bridge(self.state, max_iterations=1), 0)
            idle_snapshot = self.read_feed()
            self.assertEqual(idle_snapshot["availability"], "ready")
            self.assertEqual(idle_snapshot["threads"], [])
        self.assertTrue(all(call.args == (["claude", "agents", "--json"],) for call in run.call_args_list))
        self.assertTrue(all(call.kwargs["timeout"] <= 5 for call in run.call_args_list))
        self.assertTrue(all(call.kwargs["shell"] is False for call in run.call_args_list))

    def test_uninstalled_cli_does_not_start_process_or_create_configuration(self):
        fake_home = self.root / "uninstalled"
        with (mock.patch.object(bridge.shutil, "which", return_value=None),
              mock.patch.object(bridge.Path, "home", return_value=fake_home),
              mock.patch.dict(bridge.os.environ, {"APPDATA": str(fake_home / "roaming")}),
              mock.patch.object(bridge.subprocess, "run") as run):
            self.assertEqual(bridge.main(["--state-dir", str(self.state), "--once"]), 1)
        self.assertFalse(fake_home.exists())
        run.assert_not_called()
        feed = self.read_feed()
        self.assertEqual(feed["availability"], "not-installed")
        self.assertNotEqual(feed["status"], "connected")
        self.assertEqual(feed["threads"], [])

    def test_bad_json_and_timeout_emit_static_diagnostics(self):
        with mock.patch.object(bridge, "find_claude", return_value=["claude"]):
            results = [
                subprocess.CompletedProcess([], 0, stdout=b"secret-invalid-json"),
                subprocess.CompletedProcess([], 0, stdout=b'{"summary":"secret-wrong-shape"}'),
                subprocess.TimeoutExpired(["claude"], 5, output=b"secret-partial-response"),
            ]
            with mock.patch.object(bridge.subprocess, "run", side_effect=results):
                for _ in results:
                    payload = bridge.poll(self.state)
                    self.assertEqual(payload["availability"], "error")
                    self.assertEqual(payload["threads"], [])
                    self.assertNotIn("secret-", payload["reason"])

    def test_slow_success_is_discarded_and_success_uses_round_start_time(self):
        ready = bridge.project_agent_view([self.agent()], {})
        observed_at = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
        for elapsed, availability in ((1.0, "ready"), (host_state.DEFAULT_LEASE_SECONDS, "error")):
            with self.subTest(elapsed=elapsed):
                with (mock.patch.object(bridge, "poll", return_value=ready),
                      mock.patch.object(bridge.time, "monotonic", side_effect=[10.0, 10.0 + elapsed]),
                      mock.patch.object(bridge, "datetime") as clock,
                      mock.patch.object(bridge.host_state, "write_snapshot") as write):
                    clock.now.return_value = observed_at
                    self.assertEqual(bridge.run_bridge(self.state, max_iterations=1), int(availability != "ready"))
                state, payload = write.call_args.args
                self.assertEqual(state, self.state)
                self.assertEqual(write.call_args.kwargs["now"], observed_at)
                self.assertEqual(payload["availability"], availability)
                self.assertEqual(len(payload["threads"]), int(availability == "ready"))

    def test_windows_npm_shim_resolves_argv_without_running_batch_file(self):
        shim = self.root / "npm & tools" / "claude.cmd"
        package = shim.parent / "node_modules" / "@anthropic-ai" / "claude-code"
        package.mkdir(parents=True)
        shim.write_text("@exit /b 1\n", encoding="utf-8")
        entry = package / "cli.js"
        entry.write_text("", encoding="utf-8")
        metadata = package / "package.json"
        metadata.write_text(json.dumps({"name": bridge.NPM_PACKAGE, "bin": {"claude": "cli.js"}}), encoding="utf-8")
        node = self.root / "Node & tools" / "node.exe"
        with mock.patch.object(bridge.shutil, "which", return_value=str(node)):
            self.assertEqual(bridge._npm_command(shim), [str(node), str(entry.resolve())])
        outsider = package.parent / "other.exe"
        outsider.write_text("", encoding="utf-8")
        metadata.write_text(json.dumps({"name": bridge.NPM_PACKAGE, "bin": "../other.exe"}), encoding="utf-8")
        self.assertIsNone(bridge._npm_command(shim))

    def test_only_one_process_can_own_the_fixed_lock(self):
        with bridge.instance_lock(self.state) as first:
            self.assertTrue(first)
            with bridge.instance_lock(self.state) as second:
                self.assertFalse(second)
        with bridge.instance_lock(self.state) as after_close:
            self.assertTrue(after_close)

    def test_bridge_cli_accepts_launcher_singleton_flag_and_honors_existing_owner(self):
        command = [sys.executable, str(SCRIPTS / "claude_host_bridge.py"),
                   "--state-dir", str(self.state), "--singleton", "--once"]
        with bridge.instance_lock(self.state) as acquired:
            self.assertTrue(acquired)
            result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.state / "host-snapshots").exists())


if __name__ == "__main__":
    unittest.main()
