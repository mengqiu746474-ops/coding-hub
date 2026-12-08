from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills/task-model-routing/scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
import host_state
from host_runtime import merge_host_state

spec = importlib.util.spec_from_file_location(
    "antigravity_host_bridge", ROOT / "plugins/coding-hub/scripts/antigravity_host_bridge.py"
)
bridge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bridge)


class AntigravityHostBridgeTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.cfg = self.root / "config"
        self.state = self.root / "state"
        self.state.mkdir()
        self.cfg.mkdir()
        self.now = 1796371737.053
        self.date = datetime.fromtimestamp(self.now, UTC)
        self.cwd = str(self.root / "project")
        projects = self.cfg / "projects"
        projects.mkdir()
        (projects / "p.json").write_text(json.dumps({
            "id": "P", "name": "Project", "projectResources": {
                "resources": [{"folderUri": self.cwd}]},
        }), encoding="utf-8")
        self.live = bridge._powertools_live_status_dir(self.cfg)
        self.live.mkdir(parents=True)
        env = patch.dict(os.environ, {"ANTIGRAVITY_CONFIG_DIR": str(self.cfg)})
        env.start()
        self.addCleanup(env.stop)
        running = patch.object(bridge, "_antigravity_running", return_value=(False, True))
        running.start()
        self.addCleanup(running.stop)

    def worker(self, sid="worker", parent="parent-conversation", status="running", *, wrapped=True, **extra):
        record = dict(sessionId=sid, parentConversationId=parent, role="implementer",
                      model="gpt-6.1-sol", cwd=self.cwd + os.sep + "subdir",
                      status=status, updatedAt=self.now * 1000)
        record.update(extra)
        payload = {"updatedAt": record["updatedAt"], "record": record} if wrapped else record
        fp = self.live / (sid + ".json")
        fp.write_text(json.dumps(payload), encoding="utf-8")
        os.utime(fp, (self.now, self.now))
        return fp

    def hooks(self, rows):
        with contextlib.closing(sqlite3.connect(self.state / bridge.HOOK_EVENT_DB)) as db:
            with db:
                db.execute("CREATE TABLE ag_turns (conversation_id TEXT, status TEXT, model TEXT, cwd TEXT, observed_at REAL)")
                db.executemany("INSERT INTO ag_turns VALUES (?, ?, ?, ?, ?)", rows)

    def snapshot(self):
        return bridge.build_snapshot(self.state, now_ts=self.now)

    def publish(self, payload):
        host_state.write_snapshot(self.state, payload, now=self.date)
        feeds = host_state.read_snapshots(self.state, now=self.date)
        self.assertEqual(len(feeds), 1)
        base = {"counts": dict(active=0, native=0, api=0, muse=0, waiting=0, unknown=0,
                               activeProjects=0, activeTurns=0),
                "agents": [], "activeTurnDetails": [], "projects": [], "projectTree": [],
                "components": {"native": {}}, "coverage": {}}
        return merge_host_state(base, feeds)

    def test_parent_metadata_and_workers_survive_expired_hook_lease(self):
        self.hooks([
            ("parent-conversation", "working", "parent-model", self.cwd, self.now - 120),
            ("finished-parent", "working", "finished-model", self.cwd, self.now - 120),
        ])
        self.worker("active")
        self.worker("done", status="completed", finishedAt=self.now - 10, wrapped=False)
        self.worker("failed", parent="finished-parent", status="failed", finishedAt=self.now - 20)
        payload = self.snapshot()
        threads = {t["id"]: t for t in payload["threads"]}
        for pid, model, status in [("parent-conversation", "parent-model", "working"),
                                   ("finished-parent", "finished-model", "idle")]:
            self.assertEqual(threads[pid]["model"], model)
            self.assertEqual(threads[pid]["title"], f"Antigravity {pid[:8]}")
            self.assertEqual(threads[pid]["projectId"], "P")
            self.assertEqual(threads[pid]["status"], status)
        merged = self.publish(payload)
        chats = {c["sessionId"]: c for p in merged["projectTree"] for c in p["chats"]}
        for pid, count in [("parent-conversation", 2), ("finished-parent", 1)]:
            self.assertEqual(chats[pid]["totalAgents"], count)
            self.assertEqual(len(chats[pid]["agents"]), count)
            self.assertTrue(all(a["model"] == "gpt-6.1-sol" for a in chats[pid]["agents"]))

    def test_fallback_parent_and_not_running(self):
        self.assertEqual(self.snapshot()["availability"], "not-running")
        self.worker()
        payload = self.snapshot()
        self.assertEqual(payload["availability"], "ready")
        parent = payload["threads"][0]
        self.assertEqual(parent, {"id": "parent-conversation", "projectId": "P",
                                  "title": "Antigravity parent-c", "status": "working"})
        merged = self.publish(payload)
        chat = merged["projectTree"][0]["chats"][0]
        self.assertEqual(chat["totalAgents"], 1)
        self.assertEqual(chat["agents"][0]["model"], "gpt-6.1-sol")

    def test_privacy_and_bounded_files(self):
        secret = "SENSITIVE-NEVER-PUBLISH"
        self.worker(summary=secret, error=secret, prompt=secret, messages=[secret])
        sessions = self.live.parent / "sessions"
        sessions.mkdir()
        (sessions / "secret.json").write_text(secret, encoding="utf-8")
        large = self.worker("oversized")
        large.write_text(large.read_text(encoding="utf-8") + " " * 65536, encoding="utf-8")
        target = self.root / "linked.json"
        target.write_text(json.dumps(dict(sessionId="linked", parentConversationId="parent",
                                         status="running", updatedAt=self.now)), encoding="utf-8")
        try:
            (self.live / "link.json").symlink_to(target)
        except (OSError, NotImplementedError):
            pass  # Windows may not grant symlink creation privileges.
        original_open = Path.open
        def guarded_open(path, *args, **kwargs):
            self.assertNotEqual(path.parent, sessions)
            self.assertNotEqual(path.name, "link.json")
            self.assertNotEqual(path.name, "oversized.json")
            return original_open(path, *args, **kwargs)
        with patch.object(Path, "open", guarded_open):
            payload = self.snapshot()
        self.assertEqual([t["id"] for t in payload["threads"]], ["parent-conversation", "worker"])
        self.publish(payload)
        self.assertNotIn(secret, json.dumps(payload))
        self.assertNotIn(secret, (self.state / "host-snapshots/antigravity.json").read_text(encoding="utf-8"))

    def test_time_filters_unattributed_and_duplicate_ids(self):
        self.worker("zombie", updatedAt=(self.now - 3601) * 1000)
        self.worker("old", status="completed", finishedAt=self.now - 21601)
        self.worker("unattributed", parent=None)
        self.worker("self", parent="self")
        self.worker("future", updatedAt=self.now + 31)
        self.worker("future-end", status="completed", finishedAt=self.now + 31)
        fp = self.worker("valid")
        (self.live / "duplicate.json").write_bytes(fp.read_bytes())
        self.hooks([("parent-conversation", "working", "parent", self.cwd, self.now - 100),
                    ("parent-conversation", "working", "parent", self.cwd, self.now - 200)])
        payload = self.snapshot()
        self.assertEqual([t["id"] for t in payload["threads"]], ["parent-conversation", "valid"])
        self.publish(payload)  # Real sanitizer must accept deduplicated IDs.

    def test_epoch_seconds_and_status_mapping(self):
        for invalid in (True, False, None, float("nan"), float("inf"), "NaN", {}, "bad"):
            with self.subTest(value=invalid):
                self.assertIsNone(bridge._epoch_seconds(invalid))
        self.assertEqual(bridge._epoch_seconds(1796371737053), self.now)
        self.assertEqual(bridge._epoch_seconds(str(self.now)), self.now)
        expected = {"running": "running", "working": "working", "active": "active",
                    "waiting": "waiting", "completed": "completed", "succeeded": "completed",
                    "failed": "failed", "error": "failed", "stopped": "failed",
                    "cancelled": "failed", "other": "unknown"}
        for status in expected:
            self.worker(status, status=status)
        self.worker("phase", status="other", phase="completed")
        self.worker("phase-error", status="error", phase="completed")
        threads = bridge.read_worker_threads(self.cfg, [], self.now)
        by_id = {t["id"]: t for t in threads}
        for status, mapped in expected.items():
            self.assertEqual(by_id[status]["status"], mapped)
            self.assertIn(mapped, host_state.THREAD_STATUSES)
        self.assertEqual(by_id["phase"]["status"], "completed")
        self.assertEqual(by_id["phase-error"]["status"], "failed")

    def test_limits_sort_order_and_field_lengths(self):
        for i in range(210):
            self.worker(f"w{i:03}", status="completed", finishedAt=self.now - i)
        active = self.worker("active", updatedAt=self.now - 3000, role="R" * 2000,
                             model="M" * 1000)
        os.utime(active, (self.now + 1, self.now + 1))
        threads = bridge.read_worker_threads(self.cfg, [], self.now)
        self.assertEqual(len(threads), 64)
        self.assertEqual(threads[0]["id"], "active")
        self.assertEqual(len(threads[0]["title"]), 1024)
        self.assertEqual(len(threads[0]["role"]), 256)
        self.assertEqual(len(threads[0]["model"]), 256)
        self.publish(self.snapshot())

    def test_run_bridge_retries_transient_permission_error_and_caps_failures(self):
        class FakeHostState:
            def __init__(self, outcomes):
                self.outcomes = list(outcomes)
                self.calls = 0

            def write_snapshot(self, state_dir, payload, now=None):
                self.calls += 1
                outcome = self.outcomes.pop(0)
                if isinstance(outcome, BaseException):
                    raise outcome
                return payload

        transient = FakeHostState([
            PermissionError("busy-1"),
            PermissionError("busy-2"),
            {"ok": True},
        ])
        with patch.object(bridge, "_load_host_state", return_value=transient), \
             patch.object(bridge.time, "sleep"):
            code = bridge.run_bridge(self.state, self.cfg, poll_interval=0.01, max_iterations=1, max_failures=3)
        self.assertEqual(code, 0)
        self.assertEqual(transient.calls, 3)

        persistent = FakeHostState([OSError("disk-err"), OSError("disk-err")])
        with patch.object(bridge, "_load_host_state", return_value=persistent), \
             patch.object(bridge.time, "sleep"):
            fail_code = bridge.run_bridge(self.state, self.cfg, poll_interval=0.01, max_iterations=5, max_failures=2)
        self.assertEqual(fail_code, 1)
        self.assertEqual(persistent.calls, 2)


    def test_phase_steps_elapsed_and_90s_silent_stall_warning(self):
        self.worker(
            "stalled-worker",
            phase="streaming",
            phaseDetail="waiting-chunk",
            backend="api",
            step=4,
            maxSteps=10,
            toolCount=3,
            startedAt=(self.now - 140) * 1000,
            updatedAt=(self.now - 95) * 1000,
            recentActivity=[{"label": "read_file", "status": "completed", "durationMs": 120}],
        )
        self.worker(
            "retrying-worker",
            phase="retrying",
            retryCount=2,
            startedAt=(self.now - 120) * 1000,
            updatedAt=(self.now - 95) * 1000,
        )
        payload = self.snapshot()
        by_id = {t["id"]: t for t in payload["threads"]}
        stalled = by_id["stalled-worker"]
        self.assertEqual(stalled["phase"], "streaming")
        self.assertEqual(stalled["step"], 4)
        self.assertEqual(stalled["maxSteps"], 10)
        self.assertGreaterEqual(stalled["elapsedSeconds"], 139)
        self.assertGreaterEqual(stalled["silentSeconds"], 94)
        self.assertTrue(stalled["stallSuspected"])
        self.assertEqual(stalled["recentActivity"][0]["label"], "read_file")

        retrying = by_id["retrying-worker"]
        self.assertEqual(retrying["phase"], "retrying")
        self.assertFalse(retrying["stallSuspected"])

        merged = self.publish(payload)
        agent_doc = next(a for a in merged["agents"] if a["agentId"] == "stalled-worker")
        self.assertTrue(agent_doc["stallSuspected"])
        self.assertEqual(agent_doc["step"], 4)
        self.assertEqual(agent_doc["maxSteps"], 10)

    def test_write_once_resolves_repo_scripts_without_env_or_hub_location(self):
        env_clean = {k: v for k, v in os.environ.items() if k != "CODING_HUB_ROOT"}
        with patch.dict(os.environ, env_clean, clear=True):
            record = bridge.write_once(self.state, self.cfg)
        self.assertIsNotNone(record)
        self.assertEqual(record["harness"], "antigravity")
        self.assertTrue((self.state / "host-snapshots" / "antigravity.json").is_file())

    def test_conversation_summaries_provide_titles_long_running_models_and_native_subagents(self):
        ag_dir = self.root / "antigravity"
        ag_dir.mkdir(exist_ok=True)
        now_iso = datetime.fromtimestamp(self.now - 25, UTC).isoformat()
        with contextlib.closing(sqlite3.connect(ag_dir / "conversation_summaries.db")) as db:
            with db:
                db.execute(
                    """CREATE TABLE conversation_summaries (
                        conversation_id TEXT PRIMARY KEY, title TEXT, preview TEXT,
                        workspace_uris TEXT, status TEXT, project_id TEXT,
                        agent_name TEXT, parent_conversation_id TEXT,
                        not_fully_idle INTEGER, killed INTEGER, last_modified_time TEXT
                    )"""
                )
                db.execute(
                    "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    ("main-conv", "游先锋压缩工作台", "SECRET-PREVIEW-NEVER-LEAK", "[]",
                     "CASCADE_RUN_STATUS_RUNNING", "P", "", "", 1, 0, now_iso),
                )
                db.execute(
                    "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    ("sub-conv", "", "SECRET-SUB-PREVIEW", "[]",
                     "CASCADE_RUN_STATUS_RUNNING", "P", "coding_reviewer", "main-conv", 1, 0, now_iso),
                )
        # Hook fired >12s ago (30s ago) when tool started; conversation_summaries keeps both live.
        self.hooks([
            ("main-conv", "working", "gemini-4-hydrogen-high", self.cwd, self.now - 30),
            ("sub-conv", "working", "claude-sonnet-5.5", self.cwd, self.now - 28),
        ])
        with patch.object(bridge, "_antigravity_running", return_value=(True, True)):
            payload = self.snapshot()
        self.assertNotIn("SECRET-PREVIEW-NEVER-LEAK", json.dumps(payload))
        by_id = {t["id"]: t for t in payload["threads"]}
        self.assertEqual(by_id["main-conv"]["title"], "游先锋压缩工作台")
        self.assertEqual(by_id["main-conv"]["status"], "working")
        self.assertEqual(by_id["main-conv"]["model"], "gemini-4-hydrogen-high")
        self.assertEqual(by_id["sub-conv"]["parentThreadId"], "main-conv")
        self.assertEqual(by_id["sub-conv"]["role"], "coding_reviewer")
        self.assertEqual(by_id["sub-conv"]["model"], "claude-sonnet-5.5")

        merged = self.publish(payload)
        chat = next(c for p in merged["projectTree"] for c in p["chats"] if c["sessionId"] == "main-conv")
        self.assertEqual(chat["title"], "游先锋压缩工作台")
        self.assertEqual(chat["agents"][0]["agentId"], "sub-conv")
        self.assertEqual(chat["agents"][0]["model"], "claude-sonnet-5.5")


if __name__ == "__main__":
    unittest.main()
