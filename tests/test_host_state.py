from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock


SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "task-model-routing" / "scripts"


def load_host_state():
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    spec = importlib.util.spec_from_file_location(
        "_coding_hub_host_state_test", SCRIPTS / "host_state.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class HostStateTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state_dir = Path(directory.name).resolve()
        self.host_state = load_host_state()
        self.now = datetime(2026, 12, 3, 1, 2, 3, tzinfo=UTC)

    def payload(self, harness: str = "codex"):
        return {
            "harness": harness,
            "projects": [
                {
                    "id": "project-1",
                    "name": "Demo",
                    "path": "C:\\work\\demo",
                    "prompt": "PROJECT-SECRET",
                }
            ],
            "threads": [
                {
                    "id": "thread-1",
                    "projectId": "project-1",
                    "title": "Host state",
                    "model": "test-model",
                    "modelSource": "runtime-event",
                    "status": "working",
                    "parentThreadId": None,
                    "agentName": "worker",
                    "role": "coding_implementer",
                    "prompt": "THREAD-SECRET",
                    "response": "RESPONSE-SECRET",
                    "token": "TOKEN-SECRET",
                    "headers": {"Authorization": "HEADER-SECRET"},
                }
            ],
            "complete": True,
            "omittedAgents": 0,
            "scope": "all-loaded",
            "prompt": "TOP-LEVEL-SECRET",
            "response": "RESPONSE-SECRET",
            "token": "TOKEN-SECRET",
            "headers": {"Authorization": "HEADER-SECRET"},
            "rawPayload": {"anything": "RAW-SECRET"},
        }

    def test_write_keeps_only_the_strict_whitelist(self):
        record = self.host_state.write_snapshot(self.state_dir, self.payload(), now=self.now)

        self.assertEqual(
            set(record),
            {
                "harness",
                "availability",
                "reason",
                "projects",
                "threads",
                "complete",
                "omittedAgents",
                "scope",
                "observedAt",
                "expiresAt",
                "schemaVersion",
                "status",
            },
        )
        self.assertEqual(record["availability"], "ready")
        self.assertIsNone(record["reason"])
        self.assertIs(record["complete"], True)
        self.assertEqual(record["omittedAgents"], 0)
        self.assertEqual(record["scope"], "all-loaded")
        self.assertEqual(set(record["projects"][0]), {"id", "name", "path"})
        self.assertEqual(
            set(record["threads"][0]),
            {
                "id",
                "projectId",
                "title",
                "model",
                "modelSource",
                "status",
                "parentThreadId",
                "agentName",
                "role",
            },
        )
        self.assertEqual(record["threads"][0]["modelSource"], "runtime-event")
        self.assertEqual(record["schemaVersion"], 1)
        self.assertEqual(record["status"], "connected")
        self.assertEqual(record["observedAt"], "2026-12-03T01:02:03.000000Z")
        self.assertEqual(record["expiresAt"], "2026-12-03T01:02:15.000000Z")

        stored_text = (
            self.state_dir / "host-snapshots" / "codex.json"
        ).read_text(encoding="utf-8")
        self.assertNotIn("SECRET", stored_text)
        self.assertNotIn("rawPayload", stored_text)

    def test_completeness_defaults_and_read_round_trip(self):
        payload = self.payload()
        for field in ("complete", "omittedAgents", "scope"):
            payload.pop(field)

        record = self.host_state.write_snapshot(
            self.state_dir, payload, now=self.now
        )
        self.assertIs(record["complete"], False)
        self.assertEqual(record["omittedAgents"], 0)
        self.assertEqual(record["scope"], "selected")

        read_back = self.host_state.read_snapshots(
            self.state_dir, now=self.now + timedelta(seconds=1)
        )
        self.assertEqual(read_back[0]["complete"], False)
        self.assertEqual(read_back[0]["omittedAgents"], 0)
        self.assertEqual(read_back[0]["scope"], "selected")
        self.assertEqual(read_back[0]["availability"], "ready")
        self.assertIsNone(read_back[0]["reason"])
        self.assertEqual(read_back[0]["observedAt"], record["observedAt"])

    def test_unavailable_round_trip_and_read_are_never_connected(self):
        payload = self.payload("workbuddy")
        payload["availability"] = "not-running"
        payload["reason"] = "WorkBuddy process is not running"
        payload["threads"][0]["status"] = "active"

        record = self.host_state.write_snapshot(
            self.state_dir, payload, now=self.now
        )

        self.assertEqual(record["availability"], "not-running")
        self.assertEqual(record["reason"], "WorkBuddy process is not running")
        self.assertEqual(record["status"], "unavailable")
        self.assertEqual(record["threads"][0]["status"], "unknown")

        read_back = self.host_state.read_snapshots(
            self.state_dir, now=self.now + timedelta(seconds=1)
        )
        self.assertEqual(read_back[0]["availability"], "not-running")
        self.assertEqual(read_back[0]["status"], "unavailable")
        self.assertEqual(read_back[0]["threads"][0]["status"], "unknown")

        stale = self.host_state.read_snapshots(
            self.state_dir, now=self.now + timedelta(seconds=12)
        )
        self.assertEqual(stale[0]["status"], "stale")
        self.assertEqual(stale[0]["threads"][0]["status"], "unknown")

    def test_availability_rejects_invalid_values_and_large_reasons(self):
        maximum_reason = self.payload()
        maximum_reason["availability"] = "error"
        maximum_reason["reason"] = "x" * self.host_state.MAX_REASON_LENGTH
        record = self.host_state.write_snapshot(
            self.state_dir, maximum_reason, now=self.now
        )
        self.assertEqual(
            len(record["reason"]), self.host_state.MAX_REASON_LENGTH
        )

        invalid_cases = []
        for availability in ("", "offline", None, 1):
            payload = self.payload()
            payload["availability"] = availability
            invalid_cases.append(payload)

        for reason in ("x" * (self.host_state.MAX_REASON_LENGTH + 1), 123):
            payload = self.payload()
            payload["reason"] = reason
            invalid_cases.append(payload)

        for case in invalid_cases:
            with self.subTest(
                availability=case.get("availability"), reason=case.get("reason")
            ):
                with self.assertRaises(ValueError):
                    self.host_state.write_snapshot(
                        self.state_dir, case, now=self.now
                    )

    def test_fresh_unavailable_record_downgrades_stored_active_threads(self):
        self.host_state.write_snapshot(
            self.state_dir, self.payload("claude"), now=self.now
        )
        target = self.state_dir / "host-snapshots" / "claude.json"
        stored = json.loads(target.read_text(encoding="utf-8"))
        stored["availability"] = "not-installed"
        stored["reason"] = "Claude is not installed"
        stored["status"] = "unavailable"
        stored["threads"][0]["status"] = "active"
        target.write_text(json.dumps(stored), encoding="utf-8")

        read_back = self.host_state.read_snapshots(
            self.state_dir, now=self.now + timedelta(seconds=1)
        )

        self.assertEqual(read_back[0]["status"], "unavailable")
        self.assertEqual(read_back[0]["threads"][0]["status"], "unknown")

    def test_completeness_fields_reject_conflicts_and_bad_boundaries(self):
        valid_incomplete = self.payload()
        valid_incomplete["complete"] = False
        valid_incomplete["omittedAgents"] = self.host_state.MAX_OMITTED_AGENTS
        valid_incomplete["scope"] = "recent"
        record = self.host_state.write_snapshot(
            self.state_dir, valid_incomplete, now=self.now
        )
        self.assertEqual(
            record["omittedAgents"], self.host_state.MAX_OMITTED_AGENTS
        )

        invalid_cases = []

        conflicting = self.payload()
        conflicting["complete"] = True
        conflicting["omittedAgents"] = 1
        invalid_cases.append(conflicting)

        for omitted_agents in (
            -1,
            self.host_state.MAX_OMITTED_AGENTS + 1,
            True,
            1.5,
        ):
            payload = self.payload()
            payload["complete"] = False
            payload["omittedAgents"] = omitted_agents
            invalid_cases.append(payload)

        for complete in (1, "false", None):
            payload = self.payload()
            payload["complete"] = complete
            invalid_cases.append(payload)

        for scope in ("", "everything", None, ["selected"]):
            payload = self.payload()
            payload["scope"] = scope
            invalid_cases.append(payload)

        for case in invalid_cases:
            with self.subTest(
                complete=case.get("complete"),
                omittedAgents=case.get("omittedAgents"),
                scope=case.get("scope"),
            ):
                with self.assertRaises(ValueError):
                    self.host_state.write_snapshot(
                        self.state_dir, case, now=self.now
                    )

    def test_bounds_and_status_validation_raise_value_error(self):
        cases = []

        too_many_projects = self.payload()
        too_many_projects["projects"] = [
            {"id": f"p-{index}", "name": "n", "path": "p"}
            for index in range(self.host_state.MAX_PROJECTS + 1)
        ]
        cases.append(too_many_projects)

        too_many_threads = self.payload()
        too_many_threads["threads"] = [
            {"id": f"t-{index}", "status": "idle"}
            for index in range(self.host_state.MAX_THREADS + 1)
        ]
        cases.append(too_many_threads)

        invalid_status = self.payload()
        invalid_status["threads"][0]["status"] = "online"
        cases.append(invalid_status)

        overlong = self.payload()
        overlong["threads"][0]["title"] = "x" * 1025
        cases.append(overlong)

        for harness in ("", "UPPER", "../escape", "a" * 65, "with space"):
            payload = self.payload()
            payload["harness"] = harness
            cases.append(payload)

        for case in cases:
            with self.subTest(harness=case.get("harness")):
                with self.assertRaises(ValueError):
                    self.host_state.write_snapshot(self.state_dir, case, now=self.now)

        with self.assertRaises(ValueError):
            self.host_state.write_snapshot(
                self.state_dir,
                self.payload(),
                now=self.now,
                lease_seconds=61,
            )

        self.assertFalse((self.state_dir / "escape.json").exists())

    def test_read_uses_ttl_and_replaces_stale_thread_status(self):
        self.host_state.write_snapshot(self.state_dir, self.payload(), now=self.now)

        fresh = self.host_state.read_snapshots(
            self.state_dir, now=self.now + timedelta(seconds=11)
        )
        self.assertEqual(fresh[0]["status"], "connected")
        self.assertIs(fresh[0]["complete"], True)
        self.assertEqual(fresh[0]["omittedAgents"], 0)
        self.assertEqual(fresh[0]["scope"], "all-loaded")
        self.assertEqual(fresh[0]["threads"][0]["status"], "working")
        self.assertEqual(fresh[0]["observedAt"], "2026-12-03T01:02:03.000000Z")

        stale = self.host_state.read_snapshots(
            self.state_dir, now=self.now + timedelta(seconds=12)
        )
        self.assertEqual(stale[0]["status"], "stale")
        self.assertIs(stale[0]["complete"], True)
        self.assertEqual(stale[0]["omittedAgents"], 0)
        self.assertEqual(stale[0]["scope"], "all-loaded")
        self.assertEqual(stale[0]["threads"][0]["status"], "unknown")
        self.assertNotIn("originalStatus", stale[0]["threads"][0])

    def test_read_rejects_future_and_overlong_expiry(self):
        record = self.host_state.write_snapshot(
            self.state_dir, self.payload(), now=self.now
        )
        target = self.state_dir / "host-snapshots" / "codex.json"

        future = {
            **record,
            "observedAt": "2026-12-03T01:04:03.000000Z",
            "expiresAt": "2026-12-03T01:04:15.000000Z",
        }
        target.write_text(json.dumps(future), encoding="utf-8")
        self.assertEqual(
            self.host_state.read_snapshots(self.state_dir, now=self.now),
            [],
        )

        overlong = {
            **record,
            "expiresAt": "2026-12-03T01:03:04.000000Z",
        }
        target.write_text(json.dumps(overlong), encoding="utf-8")
        self.assertEqual(
            self.host_state.read_snapshots(self.state_dir, now=self.now),
            [],
        )

    def test_two_harnesses_are_isolated_with_identical_ids(self):
        self.host_state.write_snapshot(self.state_dir, self.payload("codex"), now=self.now)
        second = self.payload("agent-host")
        second["threads"][0]["title"] = "Second host"
        self.host_state.write_snapshot(self.state_dir, second, now=self.now)

        snapshots = self.host_state.read_snapshots(self.state_dir, now=self.now)
        self.assertEqual([item["harness"] for item in snapshots], ["agent-host", "codex"])
        self.assertEqual(
            [item["projects"][0]["id"] for item in snapshots],
            ["project-1", "project-1"],
        )
        self.assertEqual(
            [item["threads"][0]["id"] for item in snapshots],
            ["thread-1", "thread-1"],
        )
        self.assertEqual(snapshots[0]["threads"][0]["title"], "Second host")

    def test_atomic_replace_failure_preserves_the_original_file(self):
        self.host_state.write_snapshot(self.state_dir, self.payload(), now=self.now)
        target = self.state_dir / "host-snapshots" / "codex.json"
        original = target.read_bytes()

        changed = self.payload()
        changed["threads"][0]["title"] = "Should not replace"
        with mock.patch.object(self.host_state.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.host_state.write_snapshot(
                    self.state_dir,
                    changed,
                    now=self.now + timedelta(seconds=1),
                )

        self.assertEqual(target.read_bytes(), original)
        self.assertEqual(list(target.parent.glob("*.tmp")), [])

    def test_read_skips_malformed_files_and_ignores_unrelated_names(self):
        self.host_state.write_snapshot(self.state_dir, self.payload(), now=self.now)
        directory = self.state_dir / "host-snapshots"
        (directory / "broken.json").write_text("{not-json", encoding="utf-8")
        (directory / "wrong-version.json").write_text(
            json.dumps(
                {
                    **self.payload("wrong-version"),
                    "observedAt": "2026-12-03T01:02:03Z",
                    "expiresAt": "2026-12-03T01:02:15Z",
                    "schemaVersion": 2,
                    "status": "connected",
                }
            ),
            encoding="utf-8",
        )
        (directory / "wrong-content.json").write_text(
            json.dumps(
                {
                    **self.payload("codex"),
                    "observedAt": "2026-12-03T01:02:03Z",
                    "expiresAt": "2026-12-03T01:02:15Z",
                    "schemaVersion": 1,
                    "status": "connected",
                }
            ),
            encoding="utf-8",
        )
        contradictory = self.payload("contradictory")
        contradictory["complete"] = True
        contradictory["omittedAgents"] = 1
        (directory / "contradictory.json").write_text(
            json.dumps(
                {
                    **contradictory,
                    "observedAt": "2026-12-03T01:02:03Z",
                    "expiresAt": "2026-12-03T01:02:15Z",
                    "schemaVersion": 1,
                    "status": "connected",
                }
            ),
            encoding="utf-8",
        )
        (directory / "not-a-snapshot.txt").write_text("ignored", encoding="utf-8")
        (directory / "UPPER.json").write_text("ignored", encoding="utf-8")

        snapshots = self.host_state.read_snapshots(self.state_dir, now=self.now)

        self.assertEqual(len(snapshots), 1)
        self.assertEqual(snapshots[0]["harness"], "codex")

    def test_timestamp_overflow_skips_only_the_bad_snapshot(self):
        self.host_state.write_snapshot(self.state_dir, self.payload(), now=self.now)
        self.host_state.write_snapshot(
            self.state_dir, self.payload("overflow"), now=self.now
        )
        overflow_path = self.state_dir / "host-snapshots" / "overflow.json"
        overflow_record = json.loads(overflow_path.read_text(encoding="utf-8"))
        overflow_record["observedAt"] = "0001-01-01T00:00:00+01:00"
        overflow_record["expiresAt"] = "0001-01-01T00:00:01+01:00"
        overflow_path.write_text(json.dumps(overflow_record), encoding="utf-8")

        snapshots = self.host_state.read_snapshots(self.state_dir, now=self.now)

        self.assertEqual([item["harness"] for item in snapshots], ["codex"])

    def test_thread_parent_cycles_are_rejected_but_missing_parents_are_allowed(self):
        self_loop = self.payload()
        self_loop["threads"][0]["parentThreadId"] = "thread-1"
        with self.assertRaisesRegex(ValueError, "cycle"):
            self.host_state.write_snapshot(
                self.state_dir, self_loop, now=self.now
            )

        double_loop = self.payload()
        double_loop["threads"] = [
            {"id": "thread-a", "status": "idle", "parentThreadId": "thread-b"},
            {"id": "thread-b", "status": "idle", "parentThreadId": "thread-a"},
        ]
        with self.assertRaisesRegex(ValueError, "cycle"):
            self.host_state.write_snapshot(
                self.state_dir, double_loop, now=self.now
            )

        partial = self.payload()
        partial["threads"][0]["parentThreadId"] = "not-loaded"
        record = self.host_state.write_snapshot(
            self.state_dir, partial, now=self.now
        )
        self.assertEqual(record["threads"][0]["parentThreadId"], "not-loaded")

    def test_duplicate_nonempty_project_and_thread_ids_are_rejected(self):
        duplicate_project = self.payload()
        duplicate_project["projects"].append(
            {"id": "project-1", "name": "Duplicate", "path": "C:\\work\\other"}
        )
        with self.assertRaisesRegex(ValueError, "duplicate"):
            self.host_state.write_snapshot(
                self.state_dir, duplicate_project, now=self.now
            )

        duplicate_thread = self.payload()
        duplicate_thread["threads"].append(
            {"id": "thread-1", "status": "idle", "parentThreadId": None}
        )
        with self.assertRaisesRegex(ValueError, "duplicate"):
            self.host_state.write_snapshot(
                self.state_dir, duplicate_thread, now=self.now
            )

    def test_no_files_returns_no_snapshots_and_mtime_is_not_activity(self):
        self.assertEqual(self.host_state.read_snapshots(self.state_dir, now=self.now), [])
        directory = self.state_dir / "host-snapshots"
        directory.mkdir(parents=True)
        unrelated = directory / "unrelated.json"
        unrelated.write_text("{}", encoding="utf-8")

        self.assertEqual(self.host_state.read_snapshots(self.state_dir, now=self.now), [])


    def test_optional_telemetry_round_trip_and_stale_clears_stall_warning(self):
        payload = self.payload("antigravity")
        payload["threads"][0].update({
            "phase": "thinking",
            "step": 3,
            "maxSteps": 8,
            "elapsedSeconds": 120,
            "silentSeconds": 95,
            "stallSuspected": True,
            "toolCount": 4,
            "retryCount": 1,
            "recentActivity": [{"label": "run_command", "status": "completed", "durationMs": 320}],
        })
        record = self.host_state.write_snapshot(self.state_dir, payload, now=self.now)
        self.assertTrue(record["threads"][0]["stallSuspected"])
        self.assertEqual(record["threads"][0]["step"], 3)
        self.assertEqual(record["threads"][0]["recentActivity"][0]["durationMs"], 320)

        expired = self.host_state.read_snapshots(
            self.state_dir, now=self.now + timedelta(seconds=60)
        )
        self.assertEqual(expired[0]["status"], "stale")
        self.assertFalse(expired[0]["threads"][0]["stallSuspected"])

        bad = self.payload("antigravity")
        bad["threads"][0].update({"step": 9, "maxSteps": 4})
        with self.assertRaisesRegex(ValueError, "maxSteps"):
            self.host_state.write_snapshot(self.state_dir, bad, now=self.now)


if __name__ == "__main__":
    unittest.main()
