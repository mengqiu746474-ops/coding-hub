import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = PROJECT_ROOT / "skills" / "task-model-routing" / "scripts"


def load_module(module_name, path):
    spec = importlib.util.spec_from_file_location(module_name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


router = load_module("model_router_requested", SCRIPTS / "model-router.py")


def make_model(name):
    return router.ModelInfo(
        name, 64000, 64000, None, 4096, ("text",), ("text",), None,
        False, ("low",), "list", "", True, "live", "advertised",
    )


class RequestedModelRoutingTest(unittest.TestCase):
    def test_explicit_and_goal_models_reject_embedded_credentials(self):
        team = load_module("team_requested_model_validation", SCRIPTS / "team-runner.py")
        for model in ("sk-abcdefghijklmnopqrst", "team/model-sk-abcdefghijklmnopqrst"):
            with self.subTest(model=model):
                with self.assertRaises(team.TeamError):
                    team.requested_model(model)
                with self.assertRaises(team.TeamError):
                    team.requested_model_from_goal("指定模型: " + model)
        self.assertEqual(team.requested_model("namespace/glm-5.3"), "namespace/glm-5.3")

    def setUp(self):
        self.policy = {
            "defaults": {"cacheTtlSeconds": 900},
            "negativePatterns": [],
            "roles": [
                {
                    "id": "worker",
                    "minimumContext": 8000,
                    "requireTools": False,
                    "preferredModels": ["primary", "fallback"],
                    "preferencePatterns": [],
                }
            ],
        }
        self.settings = router.ApiSettings(
            "test-provider", "https://example.invalid/v1", "responses"
        )
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.project = Path(self.temporary.name).resolve()
        self.enterContext(mock.patch.dict(os.environ, CODING_HUB_STATE_DIR=str(self.project / 'runtime'), CODEX_HOME=str(self.project / 'codex-home')))
        self.checkpoint_path = self.project / ".task" / "checkpoint.json"
        self.models = {
            name: make_model(name) for name in ("primary", "fallback")
        }

    @staticmethod
    def success_response(model="primary"):
        return {
            "model": model,
            "output": [{"content": [{"type": "output_text", "text": "done"}]}],
        }

    def execute(self, requested_model, side_effect, *, max_attempts=4):
        with mock.patch.object(
            router, "request_json", side_effect=side_effect
        ) as request:
            result = router.execute_models(
                self.policy,
                self.settings,
                self.models,
                role_id="worker",
                prompt="Complete the test task.",
                project=self.project,
                task_id="T-001",
                checkpoint_path=self.checkpoint_path,
                health_state=router.empty_health_state(),
                max_attempts=max_attempts,
                timeout=1,
                requested_model=requested_model,
            )
        return result, request

    def test_requested_model_is_attempted_first_and_actual_model_prefers_response(self):
        result, request = self.execute(
            "fallback", [self.success_response("fallback-served")]
        )
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(
            [call.kwargs["payload"]["model"] for call in request.call_args_list],
            ["fallback"],
        )
        self.assertEqual(result["selected"]["routeSource"], "user-specified")
        self.assertEqual(result["selected"]["selectionLabel"], "指定")
        self.assertEqual(result["selected"]["requestedModel"], "fallback")
        self.assertEqual(result["selected"]["actualModel"], "fallback-served")
        self.assertEqual(result["selected"]["responseModel"], "fallback-served")

    def test_missing_requested_model_degrades_to_automatic_candidates(self):
        result, request = self.execute("ghost", [self.success_response("primary")])
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(
            [call.kwargs["payload"]["model"] for call in request.call_args_list],
            ["primary"],
        )
        self.assertEqual(result["selected"]["routeSource"], "fallback")
        self.assertEqual(result["selected"]["selectionLabel"], "指定·降级")
        self.assertEqual(result["selected"]["requestedModel"], "ghost")
        self.assertEqual(result["selected"]["actualModel"], "primary")
        self.assertIn("实时目录", result["selected"]["fallbackReason"])
        self.assertIn("ghost", result["warnings"][0])

    def test_requested_model_failure_keeps_normal_failover_boundary(self):
        result, request = self.execute(
            "primary",
            [
                router.ApiRequestError("cooldown", status=429),
                self.success_response("fallback"),
            ],
        )
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(
            [call.kwargs["payload"]["model"] for call in request.call_args_list],
            ["primary", "fallback"],
        )
        first, second = result["attempts"]
        self.assertEqual(first["routeSource"], "user-specified")
        self.assertEqual(first["selectionLabel"], "指定")
        self.assertEqual(first["outcome"], "failed")
        self.assertEqual(second["routeSource"], "fallback")
        self.assertEqual(second["selectionLabel"], "指定·降级")
        self.assertEqual(second["outcome"], "succeeded")
        self.assertEqual(result["selected"]["actualModel"], "fallback")
        self.assertIn("HTTP 429", result["selected"]["fallbackReason"])

    def test_requested_model_empty_response_uses_the_next_candidate(self):
        result, request = self.execute("primary", [{"output_text": " "}, self.success_response("fallback")])
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(request.call_count, 2)
        self.assertEqual(result["attempts"][0]["outcome"], "invalid_response")
        self.assertIn("空响应", result["selected"]["fallbackReason"])

    def test_requested_model_timeout_preserves_last_attempt_for_an_alternative(self):
        timeout = router.ApiRequestError("fixture timeout", network_timeout=True)
        result, request = self.execute("primary", [timeout, self.success_response("fallback")], max_attempts=2)
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual([call.kwargs["payload"]["model"] for call in request.call_args_list],
                         ["primary", "fallback"])
        self.assertEqual(result["attempts"][0]["outcome"], "failed")
        self.assertEqual(result["selected"]["fallbackReason"], "指定模型响应超时")

    def test_timeout_retries_the_only_eligible_model_and_exhausts_budget(self):
        del self.models["fallback"]
        timeout = router.ApiRequestError("fixture timeout", network_timeout=True)
        result, request = self.execute("primary", [timeout, timeout], max_attempts=2)
        self.assertEqual(result["status"], "failed")
        self.assertEqual([call.kwargs["payload"]["model"] for call in request.call_args_list],
                         ["primary", "primary"])
        self.assertEqual([attempt["outcome"] for attempt in result["attempts"]], ["timeout_retry", "failed"])

    def test_requested_model_401_stops_before_fallback(self):
        result, request = self.execute("primary", [router.ApiRequestError("auth", status=401)])
        request.assert_called_once()
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["sessionAction"]["action"], "fixProviderAuth")
        self.assertEqual(len(result["attempts"]), 1)
        self.assertEqual(result["attempts"][0]["httpStatus"], 401)

    def test_automatic_mode_keeps_compatible_labels(self):
        result, request = self.execute(None, [self.success_response("primary")])
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(result["selected"]["routeSource"], "automatic")
        self.assertEqual(result["selected"]["selectionLabel"], "自动")
        self.assertIsNone(result["selected"]["requestedModel"])
        self.assertEqual(result["selected"]["actualModel"], "primary")


if __name__ == "__main__":
    unittest.main()
