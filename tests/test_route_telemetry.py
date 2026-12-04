import importlib.util
import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch


SCRIPTS = Path(__file__).resolve().parents[1] / "skills/task-model-routing/scripts"


def load_script(name):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class RouteTelemetryTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        self.project = root / "project"
        self.project.mkdir()
        self.runtime_root = root / "runtime"
        self.enterContext(
            patch.object(
                tempfile,
                "gettempdir",
                return_value=str(root / "system-temp"),
            )
        )
        self.enterContext(patch.dict(os.environ, CODING_HUB_STATE_DIR=str(self.runtime_root), CODEX_HOME=str(root / "codex-home")))
        self.team = load_script("team-runner")
        self.router = self.team.load_router()
        self.muse = load_script("capability-router")
        self.runtime = self.router.hub_observer._runtime()
        self.settings = self.router.ApiSettings(
            "test-provider", "https://example.invalid/v1", "responses"
        )

    def test_team_counts_only_requested_model_and_records_switch(self):
        models = {
            name: self.router.ModelInfo(
                name, 64000, 64000, None, 4096, ("text",), ("text",), None,
                False, ("low",), "list", "", True, "live", "advertised",
            )
            for name in ("primary", "fallback")
        }
        policy = {"defaults": {}, "negativePatterns": [], "roles": [
            {"id": "coding_reviewer", "minimumContext": 8000, "requireTools": False,
             "preferredModels": ["primary", "fallback"], "preferencePatterns": []},
        ]}
        manifest = {
            "schemaVersion": 1, "project": str(self.project), "taskId": "dispatch",
            "tasks": [{"id": "review", "kind": "review", "goal": "private-test-task",
                       "requestedModel": "primary", "inputFiles": []}],
        }
        leases = []

        def request(settings, endpoint, *, payload, timeout):
            state = self.runtime.snapshot()
            self.assertEqual(state["counts"]["active"], 1)
            self.assertEqual(state["counts"]["api"], 1)
            self.assertEqual(state["components"]["team"]["runtimeStatus"], "running")
            self.assertEqual(state["components"]["team"]["activeRuns"], 1)
            [agent] = state["agents"]
            self.assertEqual(agent["agentId"], "review")
            self.assertEqual(agent["taskId"], "dispatch--review")
            self.assertEqual(agent["project"], str(self.project))
            self.assertEqual(agent["model"], payload["model"])
            self.assertEqual(agent["requestedModel"], "primary")
            self.assertEqual(agent["actualModel"], payload["model"])
            self.assertEqual(agent["routeSource"], 'user-specified' if payload["model"] == 'primary' else 'fallback')
            self.assertEqual(agent["selectionLabel"], '指定' if payload["model"] == 'primary' else '指定·降级')
            leases.append(agent["leaseId"])
            if payload["model"] == "primary":
                raise self.router.ApiRequestError("private-test-error", status=429)
            return {"model": "fallback-served", "output_text": '{"approved": true, "findings": []}'}

        with (
            patch.object(self.router, "load_api_settings", return_value=self.settings),
            patch.object(self.router, "load_catalog", return_value={}),
            patch.object(self.router, "fetch_live_models", return_value=models),
            patch.object(self.router, "load_policy", return_value=policy),
            patch.object(self.router, "request_json", side_effect=request) as post,
        ):
            state = self.team.execute_team(manifest, self.project / "team.json")

        self.assertEqual(state["status"], "completed")
        self.assertEqual(state["requestsUsed"], 2)
        self.assertEqual([c.kwargs["payload"]["model"] for c in post.call_args_list],
                         ["primary", "fallback"])
        self.assertEqual(len(set(leases)), 2)
        state_snapshot = self.runtime.snapshot()
        self.assertEqual(state_snapshot["counts"]["active"], 0)
        self.assertEqual(state_snapshot["components"]["team"]["runtimeStatus"], "idle")
        self.assertEqual(state_snapshot["components"]["team"]["activeRuns"], 0)
        self.assertIn(str(self.project), [p["path"] for p in state_snapshot["projects"]])
        with closing(sqlite3.connect(self.runtime.database_path())) as connection:
            switches = connection.execute(
                "SELECT model FROM events WHERE event_type='model_switch'"
            ).fetchall()
            self.assertEqual(switches, [("fallback",)])
            rows = connection.execute("SELECT model,status,metadata_json FROM agents WHERE source='api' ORDER BY started_at").fetchall()
            self.assertEqual([(row[0], row[1]) for row in rows], [('primary', 'failed'), ('fallback', 'succeeded')])
            self.assertEqual(json.loads(rows[-1][2])['actualModel'], 'fallback-served')
            self.assertEqual(json.loads(rows[-1][2])['requestedModel'], 'primary')
            self.assertEqual(connection.execute(
                "SELECT status FROM agents WHERE source='team' AND role='team-controller'"
            ).fetchall(), [('succeeded',)])
            dump = "\n".join(connection.iterdump())
        self.assertNotIn("private-test-task", dump)
        self.assertNotIn("private-test-error", dump)

    def test_muse_unknown_wait_is_replaced_by_terminal_resume(self):
        task_id = "task_media_runtime"

        def dispatch_call(tool, arguments, **kwargs):
            if tool == "mb_task_create":
                self.assertFalse(self.runtime_root.exists())
                return {"task": {"id": task_id}}
            check_wait(tool, arguments)
            return {"terminal": False, "task": {"status": "running"}}

        def check_wait(tool, arguments):
            self.assertEqual(tool, "mb_task_wait")
            self.assertEqual(arguments["task_id"], task_id)
            state = self.runtime.snapshot()
            self.assertEqual(state["counts"]["active"], 0)
            self.assertEqual(state["counts"]["waiting"], 1)
            self.assertEqual(state["counts"]["unknown"], 0)
            [agent] = state["agents"]
            self.assertEqual(agent["agentId"], task_id)
            self.assertEqual(agent["taskId"], task_id)
            self.assertIsNone(agent["model"])

        client = Mock()
        client.call.side_effect = dispatch_call
        result = self.muse.dispatch_muse(
            client, "生成一段视频", route_task_id="local-route", media_types=["video"],
            wait_seconds=1, project=self.project,
        )
        self.assertFalse(result["terminal"])
        self.assertEqual(self.runtime.snapshot()["counts"]["unknown"], 1)

        def resume_call(tool, arguments, **kwargs):
            check_wait(tool, arguments)
            return {"terminal": True,
                    "task": {"status": "completed", "artifacts": ["clip.mp4"]}}

        client.call.reset_mock(side_effect=True)
        client.call.side_effect = resume_call
        with patch.object(self.muse, "MxbridgeClient", return_value=client), redirect_stdout(io.StringIO()):
            self.assertEqual(self.muse.main(["--resume-task", task_id, "--wait-seconds", "1"]), 0)
        self.assertEqual(client.call.call_count, 1)
        self.assertEqual(self.runtime.snapshot()["counts"]["unknown"], 0)

    def test_muse_wait_exception_preserves_id_and_unknown_state(self):
        client = Mock()
        client.call.side_effect = [
            {"task": {"id": "task_wait_error"}},
            self.muse.CapabilityRouteError("timeout"),
        ]
        with self.assertRaisesRegex(self.muse.CapabilityRouteError, "--resume-task task_wait_error"):
            self.muse.dispatch_muse(
                client, "生成一段视频", route_task_id="local-route",
                media_types=["video"], wait_seconds=1, project=self.project,
            )
        self.assertEqual(client.call.call_count, 2)
        [agent] = self.runtime.snapshot()["agents"]
        self.assertEqual(agent["status"], "unknown")

    def test_unavailable_telemetry_does_not_change_posts_or_exceptions(self):
        def broken_exit(*args):
            raise RuntimeError("unavailable telemetry")

        manager = Mock(__enter__=Mock(return_value=Mock()), __exit__=Mock(side_effect=broken_exit))
        runtime = self.router.hub_observer
        api_error = self.router.ApiRequestError("provider rejected request", status=401)
        observer_failures = [OSError("no state dir"), Mock(activity=Mock(return_value=manager))]
        for telemetry in observer_failures:
            with (
                self.subTest(telemetry=type(telemetry).__name__),
                patch.object(runtime, "_runtime", side_effect=[telemetry]),
                patch.object(self.router, "request_json", side_effect=api_error) as post,
            ):
                with self.assertRaises(self.router.ApiRequestError) as caught:
                    self.router.probe_model(self.settings, "primary", timeout=1, max_output_tokens=16)
                self.assertIs(caught.exception, api_error)
                post.assert_called_once()

    def test_dry_run_does_not_register_runtime(self):
        with patch.object(self.muse, "MxbridgeClient") as client, redirect_stdout(io.StringIO()):
            self.assertEqual(self.muse.main(["--prompt", "生成一段视频"]), 0)
        client.assert_not_called()
        self.assertFalse(self.runtime_root.exists())


if __name__ == "__main__":
    unittest.main()
