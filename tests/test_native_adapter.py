from __future__ import annotations

import importlib.util
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock


HOOKS = Path(__file__).resolve().parents[1] / "plugins" / "coding-hub" / "hooks"


def load_adapter():
    spec = importlib.util.spec_from_file_location("_coding_hub_native_adapter", HOOKS / "record_native.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class NativeAdapterTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.enterContext(mock.patch.dict(os.environ, CODEX_HOME=str(Path(directory.name) / "codex-home")))
        self.adapter = load_adapter()

    def test_parse_event_keeps_only_whitelist_and_drops_secrets(self):
        payload = {
            "hook_event_name": "PreModelRequest",
            "agent_id": "sub-1",
            "agent_type": "worker",
            "cwd": "C:\\project",
            "model": "gpt-x",
            "permission_mode": "workspace-write",
            "session_id": "s1",
            "turn_id": "t1",
            "status": "running",
            "prompt": "TOP-SECRET-PROMPT",
            "response": "TOP-SECRET-RESPONSE",
            "transcript_path": "/secret/transcript.json",
            "authorization": "Bearer secret",
        }
        event = self.adapter.parse_event(json.dumps(payload))
        self.assertEqual(event["agent_id"], "sub-1")
        self.assertEqual(event["cwd"], "C:\\project")
        self.assertEqual(event["model"], "gpt-x")
        self.assertEqual(event["permission_mode"], "workspace-write")
        self.assertNotIn("prompt", event)
        self.assertNotIn("response", event)
        self.assertNotIn("transcript_path", event)
        self.assertNotIn("authorization", event)

    def test_parse_event_handles_empty_and_invalid(self):
        self.assertIsNone(self.adapter.parse_event(""))
        self.assertIsNone(self.adapter.parse_event("not-json"))
        self.assertIsNone(self.adapter.parse_event("[]"))

    def test_malformed_unselected_fields_do_not_fail_the_hook_process(self):
        samples = (
            '{"hook_event_name":"PreModelRequest","session_id":"s1","unused":' + '1' * 5000 + '}',
            '{"hook_event_name":"PreModelRequest","session_id":"s1","unused":' + '[' * 20000 + ']' * 20000 + '}',
        )
        for raw in samples:
            with self.subTest(length=len(raw)):
                self.assertIsNone(self.adapter.parse_event(raw))
                process = subprocess.run(
                    [sys.executable, '-B', str(HOOKS / 'record_native.py')],
                    input=raw.encode('utf-8'), capture_output=True, timeout=5,
                )
                self.assertEqual(process.returncode, 0, process.stderr.decode(errors='replace'))
                self.assertEqual(process.stdout, b'')
                self.assertEqual(process.stderr, b'')

    def test_find_runtime_prefers_coding_hub_root(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            runtime = root / "skills" / "task-model-routing" / "scripts" / "team_runtime.py"
            runtime.parent.mkdir(parents=True)
            runtime.write_text("# placeholder\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"CODING_HUB_ROOT": str(root)}):
                self.assertEqual(self.adapter.find_runtime(), runtime)

    def test_find_runtime_uses_codex_home_location(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            hub = root / "hub"
            runtime = hub / "skills" / "task-model-routing" / "scripts" / "team_runtime.py"
            runtime.parent.mkdir(parents=True)
            runtime.write_text("# placeholder\n", encoding="utf-8")
            codex_home = root / "codex-home"
            location = codex_home / "skills" / "coding-team-auto" / "hub-location.json"
            location.parent.mkdir(parents=True)
            location.write_text(json.dumps({"hubRoot": str(hub)}), encoding="utf-8")
            environment = {"CODEX_HOME": str(codex_home)}
            with mock.patch.dict(os.environ, environment):
                os.environ.pop("CODING_HUB_ROOT", None)
                self.assertEqual(self.adapter.find_runtime(), runtime.resolve())

    def test_find_runtime_uses_default_user_codex_location(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            hub = root / "hub"
            runtime = hub / "skills" / "task-model-routing" / "scripts" / "team_runtime.py"
            runtime.parent.mkdir(parents=True)
            runtime.write_text("# placeholder\n", encoding="utf-8")
            user_home = root / "user"
            location = user_home / ".codex" / "skills" / "coding-team-auto" / "hub-location.json"
            location.parent.mkdir(parents=True)
            location.write_text(json.dumps({"hubRoot": str(hub)}), encoding="utf-8")
            with mock.patch.dict(os.environ):
                os.environ.pop("CODING_HUB_ROOT", None)
                os.environ.pop("CODEX_HOME", None)
                with mock.patch.object(Path, "home", return_value=user_home):
                    self.assertEqual(self.adapter.find_runtime(), runtime.resolve())

    def test_top_level_request_without_agent_id_is_forwarded(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            runtime = root / "skills" / "task-model-routing" / "scripts" / "team_runtime.py"
            runtime.parent.mkdir(parents=True)
            runtime.write_text(
                "def native_event(*a, **k):\n    assert a[0]['session_id'] == 's1'\n",
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"CODING_HUB_ROOT": str(root)}):
                with mock.patch.object(self.adapter, "find_runtime", return_value=runtime):
                    event = {
                        "hook_event_name": "UserPromptSubmit",
                        "model": "gpt",
                        "session_id": "s1",
                        "turn_id": "t1",
                        "cwd": str(root),
                    }
                    with mock.patch.object(self.adapter.sys, "stdin", io.StringIO(json.dumps(event))):
                        self.assertEqual(self.adapter.main(), 0)
                    self.assertEqual(
                        self.adapter.parse_event(json.dumps(event)),
                        event,
                    )

    def test_utf8_chinese_project_hook_reaches_real_runtime_under_gbk(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            project = root / '中文项目'
            project.mkdir()
            system_temp = root / 'system-temp'
            system_temp.mkdir()
            repository = HOOKS.parents[2]
            state = root / 'state'
            environment = {
                **os.environ, 'CODING_HUB_ROOT': str(repository),
                'CODING_HUB_STATE_DIR': str(state), 'PYTHONUTF8': '0',
                'PYTHONIOENCODING': 'gbk', 'TEMP': str(system_temp), 'TMP': str(system_temp),
            }
            event = {
                'hook_event_name': 'UserPromptSubmit', 'cwd': str(project),
                'session_id': 'utf8-session', 'turn_id': 'utf8-turn',
                'model': 'main-model', 'requestedModel': 'requested-model',
                'actualModel': 'main-model', 'routeSource': 'user-specified',
                'selectionLabel': '指定', 'prompt': 'MUST-NOT-BE-PERSISTED',
            }
            process = subprocess.run(
                [sys.executable, '-B', str(HOOKS / 'record_native.py')],
                input=json.dumps(event, ensure_ascii=False).encode('utf-8'),
                capture_output=True, env=environment, timeout=5,
            )
            self.assertEqual(process.returncode, 0, process.stderr.decode(errors='replace'))
            self.assertEqual(process.stdout, b'')
            with mock.patch.dict(os.environ, environment), mock.patch.object(tempfile, 'gettempdir', return_value=str(system_temp)):
                runtime = self.adapter.load_runtime(repository / 'skills/task-model-routing/scripts/team_runtime.py')
                snapshot = runtime.snapshot()
                self.assertEqual(snapshot['activeProjects'], 1)
                self.assertEqual(snapshot['activeTurns'], 1)
                self.assertEqual(snapshot['activeTurnDetails'][0]['project'], str(project))
                self.assertEqual(snapshot['activeTurnDetails'][0]['requestedModel'], 'requested-model')
                self.assertEqual(snapshot['activeTurnDetails'][0]['selectionLabel'], '指定')
            with closing(sqlite3.connect(state / 'runtime.sqlite3')) as connection:
                self.assertNotIn('MUST-NOT-BE-PERSISTED', '\n'.join(connection.iterdump()))

    def test_antigravity_hook_sets_antigravity_harness_without_mixing_codex_project(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            project = root / 'Antigravity项目'
            project.mkdir()
            system_temp = root / 'system-temp'
            system_temp.mkdir()
            repository = HOOKS.parents[2]
            state = root / 'state'
            codex_home = root / 'codex'
            codex_home.mkdir()
            isolated_home = root / 'home'
            isolated_home.mkdir()
            environment = {
                **os.environ,
                'HOME': str(isolated_home),
                'USERPROFILE': str(isolated_home),
                'CODING_HUB_ROOT': str(repository),
                'CODING_HUB_STATE_DIR': str(state),
                'CODEX_HOME': str(codex_home),
                'TEMP': str(system_temp),
                'TMP': str(system_temp),
            }
            event = {
                'hookEventName': 'PreInvocation',
                'conversationId': '133fcf89-test-conv',
                'workspacePaths': [str(project)],
                'modelName': 'gemini-test-model',
            }
            process = subprocess.run(
                [sys.executable, '-B', str(HOOKS / 'record_native.py'), '--host', 'antigravity'],
                input=json.dumps(event, ensure_ascii=False).encode('utf-8'),
                capture_output=True, env=environment, timeout=5,
            )
            self.assertEqual(process.returncode, 0, process.stderr.decode(errors='replace'))
            with mock.patch.dict(os.environ, environment), mock.patch.object(tempfile, 'gettempdir', return_value=str(system_temp)):
                runtime = self.adapter.load_runtime(repository / 'skills/task-model-routing/scripts/team_runtime.py')
                snapshot = runtime.snapshot()
                [turn] = snapshot['activeTurnDetails']
                self.assertEqual(turn['harness'], 'antigravity')
                self.assertEqual(turn['harnessName'], 'Antigravity')
                self.assertEqual(turn['model'], 'gemini-test-model')
                self.assertTrue(all(p.get('harness') == 'antigravity' for p in snapshot['projectTree']))
                project_node = next(
                    p for p in snapshot['projectTree']
                    if any(c.get('sessionId') == '133fcf89-test-conv' for c in p.get('chats', []))
                )
                self.assertEqual(project_node['harness'], 'antigravity')
                self.assertEqual(project_node['harnessName'], 'Antigravity')
                self.assertEqual(project_node['chats'][0]['harness'], 'antigravity')
                # Direct runtime snapshot without fresh host snapshot still preserves antigravity attribution.
                for p in (state / 'host-snapshots').glob('*.json'):
                    p.unlink()
                no_feed_snap = runtime.snapshot()
                [raw_turn] = no_feed_snap['activeTurnDetails']
                self.assertEqual(raw_turn['routeSource'], 'antigravity-host')
                self.assertEqual(raw_turn['harness'], 'antigravity')
                self.assertEqual(raw_turn['harnessName'], 'Antigravity')
                self.assertEqual(no_feed_snap['projectTree'][0]['harness'], 'antigravity')


if __name__ == "__main__":
    unittest.main()
