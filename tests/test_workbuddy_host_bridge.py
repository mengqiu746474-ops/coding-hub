from __future__ import annotations

import contextlib
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock


SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "task-model-routing" / "scripts"
sys.path.insert(0, str(SCRIPTS))
import host_state
import workbuddy_host_bridge as bridge


class WorkBuddyHostBridgeTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.path = self.root / "workbuddy.db"
        with contextlib.closing(sqlite3.connect(self.path)) as db, db:
            db.executescript("""
                CREATE TABLE spaces (
                    id TEXT PRIMARY KEY, name TEXT, primary_folder_path TEXT,
                    transport TEXT, status TEXT, deleted_at INTEGER, sort_order INTEGER,
                    hidden_data TEXT
                );
                CREATE TABLE sessions (
                    id TEXT PRIMARY KEY, space_id TEXT, title TEXT, custom_title TEXT,
                    status TEXT, model TEXT, cwd TEXT, transport TEXT, deleted_at INTEGER,
                    visibility TEXT, last_activity_at INTEGER, updated_at INTEGER,
                    prompt TEXT, answer TEXT, plugin_context_json TEXT
                );
            """)
            db.executemany("INSERT INTO spaces VALUES (?,?,?,?,?,?,?,?)", [
                ("space-a", "飞牛及docker", None, "local", "active", -1, 1, "private-project-data"),
                ("space-b", "游先锋", "C:/games", "local", "active", None, 2, "private-project-data"),
                ("cloud", "unrelated-cloud-space", None, "cloud", "active", -1, 3, None),
                ("removed", "removed-space", None, "local", "active",  3, 4, None),
            ])
            db.executemany("INSERT INTO sessions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", [
                ("task-active", "space-a", "Generated Title", "已改标题", "active", "configured-model",
                 "C:/workspace", "local", None, None, 55, 60,
                 "private-prompt", "private-answer", "private-plugin-data"),
                ("task-old", "space-b", "完成的本地任务", None, "completed", None,
                 None, "local", -1, None, 35, 40, None, None, None),
                ("task-cloud", "cloud", "online-only", None, "active", None,
                 None, "cloud", None, None, 30, 30, None, None, None),
                ("task-private", "space-a", "private-task-title", None, "active", None,
                 None, "local", None, "PRIVATE", 60, 70, None, None, None),
                ("task-removed", "space-a", "removed-task-title", None, "active", None,
                 None, "local", 4, None, 45, 45, None, None, None),
            ])

    def test_offline_spaces_titles_and_configured_model(self):
        with (
            mock.patch.object(bridge, "_desktop_running", return_value=False),
            mock.patch.object(bridge, "_desktop_installed", return_value=True),
        ):
            snapshot = bridge.capture_snapshot(self.root)
        self.assertEqual(snapshot["harness"], "workbuddy")
        self.assertEqual(snapshot["availability"], "not-running")
        self.assertEqual(snapshot["reason"], "WorkBuddy 未运行")
        self.assertEqual(snapshot["projects"], [
            {"id": "space-a", "name": "飞牛及docker", "path": ""},
            {"id": "space-b", "name": "游先锋", "path": "C:/games"},
        ])
        rows = {thread["id"]: thread for thread in snapshot["threads"]}
        self.assertEqual(set(rows), {"task-active", "task-old"})
        self.assertTrue(all(thread["status"] == "unknown" for thread in rows.values()))
        self.assertEqual(rows["task-active"]["title"], "已改标题")
        self.assertEqual(rows["task-active"]["model"], "configured-model")
        self.assertEqual(rows["task-active"]["modelSource"], "persistent-metadata")
        self.assertEqual(rows["task-active"]["projectId"], "space-a")
        self.assertEqual(rows["task-old"]["title"], "完成的本地任务")
        self.assertNotIn("private-", json.dumps(snapshot))

    def test_catalog_authorizer_denies_sensitive_reads_and_writes(self):
        before = self.path.read_bytes()
        with bridge._open_metadata(self.path) as db:
            self.assertEqual(db.execute("SELECT name FROM spaces WHERE id = 'space-a'").fetchone()[0], "飞牛及docker")
            for query in (
                "SELECT prompt FROM sessions", "SELECT answer FROM sessions",
                "SELECT plugin_context_json FROM sessions", "SELECT hidden_data FROM spaces",
                "SELECT * FROM sessions", "UPDATE sessions SET title = 'changed'",
            ):
                with self.subTest(query=query), self.assertRaises(sqlite3.DatabaseError):
                    db.execute(query).fetchall()
            db.set_authorizer(None)
            self.assertEqual(db.execute("PRAGMA query_only").fetchone()[0], 1)
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("PRAGMA query_only=OFF")
                db.execute("UPDATE sessions SET title = 'changed'")
        self.assertEqual(self.path.read_bytes(), before)

    def test_internal_ipc_marker_is_not_read_or_treated_as_live_api(self):
        marker = self.root / "wbipc" / "endpoint.json"
        marker.parent.mkdir()
        marker.write_text('{"endpoint": "test-only", "ticket": "fake-secret"}', encoding="utf-8")
        with (
            mock.patch.object(bridge, "_desktop_running", return_value=True),
            mock.patch.object(Path, "read_text", side_effect=AssertionError("must not read internal discovery")),
        ):
            snapshot = bridge.capture_snapshot(self.root)
        self.assertEqual(snapshot["availability"], "unsupported")
        self.assertIn("尚未收到近期任务事件", snapshot["reason"])
        self.assertTrue(all(row["status"] == "unknown" for row in snapshot["threads"]))
        self.assertNotIn("fake-secret", json.dumps(snapshot))

    def test_online_process_without_supported_api_remains_unknown(self):
        with (
            mock.patch.object(bridge, "_desktop_running", return_value=True),
            mock.patch.object(bridge, "_desktop_installed") as installed,
        ):
            snapshot = bridge.capture_snapshot(self.root)
        self.assertEqual(snapshot["availability"], "unsupported")
        self.assertIn("尚未收到近期任务事件", snapshot["reason"])
        self.assertTrue(all(row["status"] == "unknown" for row in snapshot["threads"]))
        installed.assert_not_called()

    def test_poll_updates_software_availability_without_claiming_tasks_active(self):
        state_dir = self.root / "state"
        with (
            mock.patch.object(bridge, "_desktop_running", side_effect=(False, True)),
            mock.patch.object(bridge, "_desktop_installed", return_value=True),
            mock.patch.object(bridge.time, "sleep"),
            mock.patch.object(bridge.host_state, "write_snapshot", wraps=host_state.write_snapshot) as writer,
        ):
            self.assertEqual(bridge.run_bridge(state_dir, self.root, max_iterations=2), 0)
        transient = [call.args[1] for call in writer.call_args_list]
        self.assertEqual([value["availability"] for value in transient], ["not-running", "unsupported"])
        result = json.loads((state_dir / "host-snapshots" / "workbuddy.json").read_bytes())
        self.assertTrue(all(thread["status"] == "unknown" for thread in result["threads"]))
        self.assertEqual(result["availability"], "unsupported")

    def test_fresh_hook_state_projects_then_expires_without_a_poll_heartbeat(self):
        hook = bridge.workbuddy_hook
        state_dir = self.root / "hook-state"
        for at, data in (
            (100, {"hook_event_name": "UserPromptSubmit", "session_id": "task-active",
                   "generation_id": "g", "model": "observed-parent"}),
            (101, {"hook_event_name": "SubagentStart", "session_id": "task-active",
                   "agent_id": "observed-child", "agent_type": "investigator", "generation_id": "g"}),
        ):
            hook.record_input(state_dir, io.BytesIO(json.dumps(data).encode()), now=at)
        with mock.patch.object(bridge, "_desktop_running", return_value=True):
            with mock.patch.object(hook.time, "time", return_value=106):
                now = bridge.capture_snapshot(self.root, state_dir)
            with mock.patch.object(hook.time, "time", return_value=113):
                expired = bridge.capture_snapshot(self.root, state_dir)
        rows = {row["id"]: row for row in now["threads"]}
        self.assertEqual(now["availability"], "ready")
        self.assertEqual(rows["task-active"]["modelSource"], "runtime-event")
        self.assertEqual(rows["task-active"]["status"], "working")
        self.assertEqual(rows["observed-child"]["parentThreadId"], "task-active")
        self.assertEqual(rows["observed-child"]["projectId"], "space-a")
        self.assertNotIn("model", rows["observed-child"])
        self.assertEqual(expired["availability"], "unsupported")
        self.assertTrue(all(row["status"] == "unknown" for row in expired["threads"]))

    def test_singleton_rejects_repeat_and_releases_os_lock(self):
        state_dir = self.root / "state"
        with bridge._singleton(state_dir) as locked:
            self.assertTrue(locked)
            with mock.patch.object(bridge, "run_bridge") as start:
                self.assertEqual(bridge.main(["--state-dir", str(state_dir), "--singleton", "--once"]), 0)
                start.assert_not_called()
        with bridge._singleton(state_dir) as available:
            self.assertTrue(available)

    def test_slow_snapshot_preserves_initial_lease_or_expires(self):
        start = datetime(2026, 12, 3, 9, tzinfo=UTC)
        state_dir = self.root / "state"
        payload = {
            "harness": "workbuddy", "availability": "not-running", "reason": "WorkBuddy 未运行",
            "projects": [], "threads": [],
        }
        for elapsed in (9, 20):
            with self.subTest(elapsed=elapsed):
                host_state.write_snapshot(state_dir, payload, now=start - timedelta(seconds=12))
                path = state_dir / "host-snapshots" / "workbuddy.json"
                previous = path.read_bytes()
                with (
                    mock.patch.object(bridge, "datetime") as wall,
                    mock.patch.object(bridge.time, "monotonic", side_effect=(100.0, 100.0 + elapsed)),
                    mock.patch.object(bridge, "capture_snapshot", return_value=payload),
                    contextlib.redirect_stderr(io.StringIO()) as error,
                ):
                    wall.now.return_value = start
                    result = bridge.run_bridge(state_dir, self.root, max_iterations=1)
                if elapsed < 12:
                    self.assertEqual(result, 0)
                    written = json.loads(path.read_bytes())
                    self.assertEqual(datetime.fromisoformat(written["observedAt"]), start)
                    self.assertEqual(datetime.fromisoformat(written["expiresAt"]), start + timedelta(seconds=12))
                else:
                    self.assertEqual(result, 1)
                    self.assertEqual(path.read_bytes(), previous)
                    self.assertIn("lease expired", error.getvalue())

    def test_snapshot_cannot_survive_its_oldest_published_hook_event(self):
        started = datetime(2026, 12, 3, 9, tzinfo=UTC)
        state_dir = self.root / "state"
        payload = {
            "harness": "workbuddy", "availability": "ready", "projects": [],
            "threads": [{"id": "task", "status": "working"}],
            "_hookExpiresAt": started.timestamp() + 3,
        }
        path = state_dir / "host-snapshots" / "workbuddy.json"
        for elapsed in (2, 4):
            with (
                self.subTest(elapsed=elapsed),
                mock.patch.object(bridge, "datetime") as wall,
                mock.patch.object(bridge.time, "monotonic", side_effect=(100.0, 100.0 + elapsed)),
                mock.patch.object(bridge, "capture_snapshot", side_effect=lambda *_: dict(payload)),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                wall.now.return_value = started
                result = bridge.run_bridge(state_dir, self.root, max_iterations=1)
            self.assertEqual(result, int(elapsed > 3))
            written = json.loads(path.read_bytes())
            self.assertEqual(datetime.fromisoformat(written["expiresAt"]), started + timedelta(seconds=3))
            self.assertNotIn("_hookExpiresAt", written)


if __name__ == "__main__":
    unittest.main()

