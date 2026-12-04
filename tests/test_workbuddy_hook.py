from __future__ import annotations

import contextlib
import io
import json
import os
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "task-model-routing" / "scripts"
sys.path.insert(0, str(SCRIPTS))
import workbuddy_hook as hook


def payload(event, session="root", generation="run-a", **fields):
    return {
        "hook_event_name": event, "session_id": session,
        "generation_id": generation, **fields,
    }


class WorkBuddyHookTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def record(self, event, now):
        hook.record_input(self.root, io.BytesIO(json.dumps(event).encode()), now=now)

    def states(self, now):
        return {row["id"]: row for row in hook.recent_events(self.root, limit=20, now=now)}

    def test_generation_guard_and_lease_only_refresh_with_real_events(self):
        self.record(payload("UserPromptSubmit", generation="old"), 100)
        self.record(payload("UserPromptSubmit", generation="new", model="actual-model"), 102)
        self.record(payload("Stop", generation="old"), 103)
        self.record(payload("SessionEnd", generation="old"), 103.5)
        self.record(payload("PostToolUse", generation="old"), 104)
        self.assertEqual(self.states(105)["root"]["status"], "working")
        self.assertEqual(self.states(105)["root"]["observed_at"], 102)
        self.record(payload("PreToolUse", generation="new", tool_input={"password": "fixture-only"}), 107)
        self.assertEqual(self.states(111)["root"]["observed_at"], 107)
        self.assertEqual(self.states(111)["root"]["model"], "actual-model")
        self.assertEqual(self.states(119), {})
        self.record(payload("Stop", generation="new", last_assistant_message="fixture-only"), 120)
        self.assertEqual(self.states(121)["root"]["status"], "idle")

    def test_unknown_generation_does_not_close_another_turn(self):
        self.record(payload("UserPromptSubmit", generation=None), 100)
        self.record(payload("Stop", generation=None), 101)
        self.assertEqual(self.states(105)["root"]["status"], "working")
        self.assertEqual(self.states(112), {})
        self.record(payload("SessionEnd", generation=None), 113)
        self.assertEqual(self.states(114)["root"]["status"], "notLoaded")

    def test_subagent_parent_and_role_without_assuming_its_model(self):
        self.record(payload("UserPromptSubmit", model="parent-model"), 100)
        self.record(payload("SubagentStart", agent_id="child", agent_type="Investigator",
                            model="child-model", transcript_path="fixture-only"), 104)
        child = self.states(105)["child"]
        self.assertEqual((child["parent_id"], child["role"], child["model"]), ("root", "Investigator", None))
        self.record(payload("SubagentStop", agent_id="child"), 106)
        self.assertEqual(self.states(107)["child"]["status"], "idle")
        self.assertEqual(self.states(107)["root"]["status"], "working")
        with contextlib.closing(sqlite3.connect(self.root / hook.EVENT_DATABASE)) as db:
            columns = [row[1] for row in db.execute("PRAGMA table_info(observations)")]
        self.assertEqual(columns, ["id", "parent_id", "generation_id", "model", "role", "status", "observed_at"])
        self.assertNotIn(b"fixture-only", (self.root / hook.EVENT_DATABASE).read_bytes())

    def test_windows_command_preserves_stdin_and_paths_and_never_outputs_content(self):
        destination = self.root / "path with spaces 中文 apostrophe's"
        command = hook._shell_command(destination)
        result = subprocess.run(
            shlex.split(command),
            input=json.dumps(payload("UserPromptSubmit", prompt="fixture-only")).encode(),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15, check=True,
        )
        self.assertEqual(result.stdout, b"")
        self.assertEqual(result.stderr, b"")
        rows = hook.recent_events(destination, limit=10)
        self.assertEqual([(row["id"], row["status"]) for row in rows], [("root", "working")])

    def test_settings_merge_backups_permissions_and_idempotence(self):
        path = self.root / "settings.json"
        original = {
            "other": {"secret-fixture": "same unchanged data", "nested": [1, 2, 3]},
            "hooks": {
                "Stop": [{"matcher": "example", "hooks": [{"type": "command", "command": "existing"}]}],
                "Notification": [{"hooks": [{"type": "command", "command": "existing-notification"}]}],
            },
        }
        data = json.dumps(original, ensure_ascii=False, indent=4).encode()
        path.write_bytes(data)
        if os.name != "nt":
            path.chmod(0o640)
        mode = path.stat().st_mode
        added, backup = hook.install_hooks(path, self.root / "observe this")
        self.assertEqual(set(added), set(hook.EVENTS))
        self.assertEqual(backup.parent, self.root)
        self.assertEqual(backup.read_bytes(), data)
        self.assertEqual(path.stat().st_mode, mode)
        current = json.loads(path.read_bytes())
        self.assertEqual(current["other"], original["other"])
        self.assertEqual(current["hooks"]["Notification"], original["hooks"]["Notification"])
        self.assertEqual(current["hooks"]["Stop"][0], original["hooks"]["Stop"][0])
        unchanged = path.read_bytes()
        self.assertEqual(hook.install_hooks(path, self.root / "observe this"), ([], None))
        self.assertEqual(path.read_bytes(), unchanged)
        self.assertEqual(len(list(self.root.glob("settings.json.coding-hub-*.bak"))), 1)

    def test_install_rebases_once_on_concurrent_settings_write(self):
        path = self.root / "settings.json"
        path.write_bytes(b'{"custom": "before"}')
        concurrent = b'{"custom": "updated-concurrently"}'
        replace = hook._replace_with_backup
        attempts = []

        def racing_replace(target, temporary, backup):
            attempts.append(backup)
            if len(attempts) == 1:
                target.write_bytes(concurrent)
            replace(target, temporary, backup)

        with mock.patch.object(hook, "_replace_with_backup", side_effect=racing_replace):
            added, backup = hook.install_hooks(path, self.root)
        self.assertEqual(set(added), set(hook.EVENTS))
        self.assertEqual(len(attempts), 2)
        self.assertEqual(backup.read_bytes(), concurrent)
        self.assertEqual(json.loads(path.read_bytes())["custom"], "updated-concurrently")

    def test_install_conflict_keeps_a_later_settings_update_intact(self):
        path = self.root / "settings.json"
        path.write_bytes(b'{"custom": "before"}')
        concurrent = b'{"custom": "updated-concurrently"}'
        later = b'{"custom": "updated-after-replacement"}'
        replace = hook._replace_with_backup

        def racing_replace(target, temporary, backup):
            target.write_bytes(concurrent)
            replace(target, temporary, backup)
            target.write_bytes(later)

        with mock.patch.object(hook, "_replace_with_backup", side_effect=racing_replace) as writer:
            with self.assertRaises(hook.SettingsConflict) as error:
                hook.install_hooks(path, self.root)
        self.assertEqual(writer.call_count, 1)
        self.assertEqual(path.read_bytes(), later)
        self.assertEqual(error.exception.backups[0].read_bytes(), concurrent)


if __name__ == "__main__":
    unittest.main()

