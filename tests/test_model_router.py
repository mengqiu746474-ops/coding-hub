from __future__ import annotations

import importlib.util
import hashlib
import json
import queue
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = PROJECT_ROOT / "skills" / "task-model-routing" / "scripts"


def load_module(module_name: str, path: Path):
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


router = load_module("model_router", SCRIPTS / "model-router.py")
checkpoint_module = load_module(
    "task_checkpoint", SCRIPTS / "task-checkpoint.py"
)


def make_model(
    name: str,
    *,
    context: int = 272000,
    tools: bool | None = True,
    source: str = "live",
    inputs: tuple[str, ...] = ("text",),
    outputs: tuple[str, ...] = ("text",),
    specialty: str = "",
):
    return router.ModelInfo(
        name=name,
        context_window=context,
        max_context_window=max(context, 872000),
        auto_compact_token_limit=None,
        max_output_tokens=32768,
        input_modalities=inputs,
        output_modalities=outputs,
        tool_mode="function_calling" if tools else None,
        supports_tools=tools,
        reasoning_levels=("low", "medium", "high", "max"),
        visibility="list",
        specialty=specialty,
        metadata_known=True,
        source=source,
        availability="advertised" if source == "live" else "local-only",
    )


def model_map(*models):
    return {model.name: model for model in models}


class FakeStdioMcpClient:
    def __init__(self, responses):
        self.responses = responses
        self.sent = []
        self.closed = False

    def send(self, message):
        self.sent.append(message)

    def wait_for_response(self, request_id):
        return self.responses[request_id]

    def close(self):
        self.closed = True


def mcp_text_result(value):
    return {
        "content": [
            {
                "type": "text",
                "text": (
                    value
                    if isinstance(value, str)
                    else json.dumps(value)
                ),
            }
        ]
    }


class RouterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.policy = router.load_policy(
            PROJECT_ROOT
            / "skills"
            / "task-model-routing"
            / "assets"
            / "agentteams-routing.json"
        )
        cls.role_by_id = {
            role["id"]: role for role in cls.policy["roles"]
        }

    def select(self, role_id: str, models, health=None, avoid=None):
        return router.select_role(
            self.role_by_id[role_id],
            self.policy,
            models,
            provider="test-provider",
            health_state=health or router.empty_health_state(),
            avoid_models=set(avoid or ()),
            max_candidates=4,
        )

    def test_preferred_model_disappearing_uses_next_valid_candidate(self):
        result = self.select(
            "coding_implementer",
            model_map(make_model("deepseek-v4-pro", context=1048576)),
        )

        self.assertEqual(result["selected"]["model"], "deepseek-v4-pro")
        self.assertTrue(result["fallbackUsed"])
        self.assertIn(
            "gpt-6.2-sol", [item["model"] for item in result["degradation"]]
        )

    def test_explicit_preference_order_beats_generic_name_bonus(self):
        result = self.select(
            "fast_worker",
            model_map(
                make_model("deepseek-v4.1-flash", context=100000),
                make_model("super-flash"),
            ),
        )

        self.assertEqual(
            result["selected"]["model"], "deepseek-v4.1-flash"
        )
        self.assertFalse(result["fallbackUsed"])

    def test_http_400_403_429_and_5xx_cause_model_fallback(self):
        for status in (400, 403, 429, 500, 503):
            with self.subTest(status=status):
                health = router.empty_health_state()
                router.set_model_health(
                    health,
                    "test-provider",
                    "deepseek-v4.1-flash",
                    router.health_record_for_http(status),
                )
                result = self.select(
                    "fast_worker",
                    model_map(
                        make_model("deepseek-v4.1-flash", context=100000),
                        make_model("glm-5.3-flash"),
                    ),
                    health=health,
                )
                self.assertEqual(
                    result["selected"]["model"], "glm-5.3-flash"
                )
                self.assertTrue(result["fallbackUsed"])

    def test_record_failure_401_marks_provider_auth_blocked(self):
        with tempfile.TemporaryDirectory() as temporary:
            state_path = Path(temporary) / "health.json"
            code = router.record_failure_main(
                [
                    "--state",
                    str(state_path),
                    "--provider",
                    "test-provider",
                    "--model",
                    "some-model",
                    "--http-status",
                    "401",
                ]
            )
            state = json.loads(state_path.read_text(encoding="utf-8"))
            provider = state["providers"]["test-provider"]

            self.assertEqual(code, 0)
            self.assertEqual(
                provider["providerStatus"]["state"], "auth_error"
            )
            self.assertEqual(
                provider["models"]["some-model"]["state"], "auth_error"
            )

    def test_live_models_401_returns_blocked_exit_code_and_persists_state(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            catalog_path = root / "catalog.json"
            policy_path = root / "policy.json"
            config_path = root / "config.toml"
            state_path = root / "health.json"
            output_path = root / "route.json"
            catalog_path.write_text(
                json.dumps(
                    {
                        "models": [
                            {
                                "slug": "fallback-model",
                                "context_window": 200000,
                                "input_modalities": ["text"],
                                "output_modalities": ["text"],
                                "supports_tools": True,
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            policy_path.write_text(
                json.dumps(
                    {
                        "roles": [
                            {
                                "id": "worker",
                                "minimumContext": 64000,
                                "requireText": True,
                                "requireTools": True,
                                "preferredModels": ["fallback-model"],
                                "preferencePatterns": [],
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            config_path.write_text(
                "\n".join(
                    [
                        'model_provider = "test-provider"',
                        "[model_providers.test-provider]",
                        'base_url = "https://example.invalid/v1"',
                        'wire_api = "responses"',
                    ]
                ),
                encoding="utf-8",
            )

            failure = router.ApiRequestError("HTTP 401", status=401)
            with (
                mock.patch.object(router, "fetch_live_models", side_effect=failure),
                mock.patch.object(router, "request_json") as post,
            ):
                code = router.route_main(
                    [
                        "--policy",
                        str(policy_path),
                        "--catalog",
                        str(catalog_path),
                        "--config",
                        str(config_path),
                        "--health-state",
                        str(state_path),
                        "--probe",
                        "--format",
                        "json",
                        "--output",
                        str(output_path),
                        "--quiet",
                    ]
                )
            state = json.loads(state_path.read_text(encoding="utf-8"))
            document = json.loads(output_path.read_text(encoding="utf-8"))

            self.assertEqual(code, 2)
            post.assert_not_called()
            self.assertIsNone(document["roles"]["worker"]["selected"])
            self.assertEqual(
                state["providers"]["test-provider"]["providerStatus"]["state"],
                "auth_error",
            )
            self.assertIn("认证阻塞", document["source"]["liveModelsError"])

    def test_image_generation_model_is_never_a_text_role(self):
        image_model = make_model(
            "gpt-image-2.5",
            tools=False,
            outputs=("image",),
            specialty="image_generation",
        )
        accepted, reason, _, _ = router.role_acceptance(
            self.role_by_id["coding_implementer"], image_model, None
        )

        self.assertFalse(accepted)
        self.assertIn("图像生成模型", reason)

    def test_live_only_unknown_tool_model_is_rejected_but_known_local_is_warned(self):
        role = self.role_by_id["coding_implementer"]
        live_model = make_model("new-live-model", tools=None, source="live")
        local_model = make_model("old-local-model", tools=None, source="local")

        live_accepted, _, _, _ = router.role_acceptance(
            role, live_model, None
        )
        local_accepted, _, _, local_warnings = router.role_acceptance(
            role, local_model, None
        )

        self.assertFalse(live_accepted)
        self.assertTrue(local_accepted)
        self.assertTrue(
            any("需以小任务实测" in warning for warning in local_warnings)
        )

    def test_reviewer_avoids_the_selected_implementer(self):
        policy = {
            "roles": [
                {
                    "id": "coding_implementer",
                    "minimumContext": 64000,
                    "requireTools": True,
                    "preferredModels": ["model-a", "model-b"],
                    "preferencePatterns": [],
                },
                {
                    "id": "coding_reviewer",
                    "minimumContext": 64000,
                    "requireTools": True,
                    "preferredModels": ["model-a", "model-b"],
                    "preferencePatterns": [],
                },
            ],
            "negativePatterns": [],
        }
        result = router.route_roles(
            policy,
            model_map(make_model("model-a"), make_model("model-b")),
            provider="test-provider",
            health_state=router.empty_health_state(),
        )

        self.assertEqual(
            result["coding_implementer"]["selected"]["model"], "model-a"
        )
        self.assertEqual(
            result["coding_reviewer"]["selected"]["model"], "model-b"
        )

    def test_yaml_output_is_machine_parseable(self):
        result = self.select(
            "fast_worker", model_map(make_model("deepseek-v4.1-flash", context=100000))
        )
        rendered = router.render_output(
            {
                "schemaVersion": 1,
                "roles": {"fast_worker": result},
                "probes": [],
            },
            "yaml",
        )
        parsed = yaml.safe_load(rendered)

        self.assertEqual(parsed["schemaVersion"], 1)
        self.assertEqual(
            parsed["roles"]["fast_worker"]["selected"]["model"],
            "deepseek-v4.1-flash",
        )


class ExecutionTests(unittest.TestCase):
    def setUp(self):
        self.policy = {
            "defaults": {"cacheTtlSeconds": 900},
            "roles": [
                {
                    "id": "worker",
                    "minimumContext": 64000,
                    "requireTools": True,
                    "preferredModels": ["primary", "secondary", "larger"],
                    "preferencePatterns": [],
                }
            ],
            "negativePatterns": [],
        }
        self.settings = router.ApiSettings(
            provider="test-provider",
            base_url="https://example.invalid/v1",
            wire_api="responses",
            token=None,
        )
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.project = Path(self.temporary.name).resolve()
        self.checkpoint_path = self.project / ".task" / "checkpoint.json"
        self.response = {
            "output": [
                {
                    "content": [
                        {"type": "output_text", "text": "completed"}
                    ]
                }
            ]
        }

    def execute(self, models, request_side_effect, **overrides):
        options = {
            "role_id": "worker",
            "prompt": "Complete the test task.",
            "project": self.project,
            "task_id": "T-001",
            "checkpoint_path": self.checkpoint_path,
            "health_state": router.empty_health_state(),
            "max_attempts": 4,
            "timeout": 1,
            "max_output_tokens_cap": None,
            "allow_muse": False,
            "muse_non_sensitive": False,
            "approved_for_muse": False,
            "muse_delegate": None,
            "modified_files": [],
        }
        options.update(overrides)
        with mock.patch.object(
            router, "request_json", side_effect=request_side_effect
        ) as request:
            result = router.execute_models(
                self.policy,
                self.settings,
                models,
                **options,
            )
        return result, request

    def test_429_and_503_cool_down_model_then_switch(self):
        for status in (429, 503):
            with self.subTest(status=status):
                models = model_map(
                    make_model("primary"),
                    make_model("secondary"),
                )
                result, request = self.execute(
                    models,
                    [
                        router.ApiRequestError("HTTP failure", status=status),
                        self.response,
                    ],
                )

                self.assertEqual(result["status"], "succeeded")
                self.assertEqual(
                    [call.kwargs["payload"]["model"]
                     for call in request.call_args_list],
                    ["primary", "secondary"],
                )
                self.assertEqual(
                    result["selected"]["model"], "secondary"
                )
                self.assertEqual(
                    result["attempts"][0]["httpStatus"], status
                )
                checkpoint = checkpoint_module.load_checkpoint(
                    self.checkpoint_path
                )
                self.assertEqual(
                    checkpoint["sourceWorker"]["model"],
                    "primary",
                )
                self.assertEqual(
                    checkpoint["targetWorker"]["model"],
                    "secondary",
                )

    def test_empty_response_cools_down_model_then_switches(self):
        models = model_map(
            make_model("primary"),
            make_model("secondary"),
        )
        result, request = self.execute(
            models,
            [{}, self.response],
        )

        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(
            [
                call.kwargs["payload"]["model"]
                for call in request.call_args_list
            ],
            ["primary", "secondary"],
        )
        self.assertEqual(
            result["attempts"][0]["outcome"],
            "invalid_response",
        )
        checkpoint = checkpoint_module.load_checkpoint(
            self.checkpoint_path
        )
        self.assertEqual(checkpoint["targetWorker"]["model"], "secondary")
        self.assertEqual(
            checkpoint["sourceWorker"]["model"],
            "primary",
        )

    def test_probe_requires_completed_assistant_text(self):
        for response in (
            {}, {"status": "failed", "output_text": "partial"},
            {"error": {"message": "private"}, "output_text": "partial"},
            {"status": "queued", "output_text": "partial"},
            {"output": [{"type": "reasoning", "content": [{"type": "reasoning_text", "text": "notes"}]}]},
            {"output": [{"role": "user", "content": [{"text": "echoed prompt"}]}]},
        ):
            with self.subTest(response=response):
                health = router.empty_health_state()
                models = model_map(make_model("primary"), make_model("secondary"))
                with mock.patch.object(router, "request_json", side_effect=[response, self.response]):
                    records, blocked = router.probe_candidates(
                        self.settings, self.policy, models, health, requested_roles=["worker"],
                        max_candidates=2, probe_limit=2, probe_timeout=1, probe_max_output_tokens=64,
                    )
                self.assertFalse(blocked)
                self.assertEqual([record["state"] for record in records], ["unavailable", "healthy"])
                selected = router.select_execution_role(
                    self.policy, models, provider=self.settings.provider, health_state=health,
                    role_id="worker", max_candidates=2,
                )["selected"]
                self.assertEqual(selected["model"], "secondary")

    def test_zero_probe_budget_and_provider_auth_block_prevent_further_posts(self):
        models = model_map(make_model("primary"), make_model("secondary"))
        health = router.empty_health_state()
        def probe(limit):
            return router.probe_candidates(
                self.settings, self.policy, models, health, requested_roles=["worker"],
                max_candidates=2, probe_limit=limit, probe_timeout=1, probe_max_output_tokens=64,
            )
        with mock.patch.object(router, "request_json", side_effect=router.ApiRequestError("auth", status=401)) as post:
            self.assertEqual(probe(0), ([], False))
            post.assert_not_called()
            _, blocked = probe(2)
            self.assertTrue(blocked)
            post.assert_called_once()
            selected = router.select_execution_role(
                self.policy, models, provider=self.settings.provider, health_state=health,
                role_id="worker", max_candidates=2,
            )["selected"]
            self.assertIsNone(selected)
            probe(2)
            post.assert_called_once()

    def test_output_limit_is_inconclusive_for_model_health(self):
        truncated = {
            "status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"},
            "output_text": "partial", "usage": {"output_tokens": 64},
        }
        models = model_map(make_model("primary"), make_model("secondary"))
        health = router.empty_health_state()
        with mock.patch.object(router, "request_json", return_value=truncated):
            records, _ = router.probe_candidates(
                self.settings, self.policy, models, health, requested_roles=["worker"],
                max_candidates=1, probe_limit=1, probe_timeout=1, probe_max_output_tokens=64,
            )
        self.assertEqual(records[0]["state"], "unknown")
        self.assertIsNone(router.get_model_health(health, self.settings.provider, "primary"))
        result, request = self.execute(models, [truncated, self.response], health_state=health,
                                       requested_model="primary", max_attempts=2)
        self.assertEqual([c.kwargs["payload"]["model"] for c in request.call_args_list],
                         ["primary", "secondary"])
        self.assertEqual(result["text"], "completed")
        self.assertEqual(result["attempts"][0]["usage"]["outputTokens"], 64)
        self.assertIn("max_output_tokens", result["selected"]["fallbackReason"])
        self.assertIsNone(router.get_model_health(health, self.settings.provider, "primary"))

    def test_restored_checkpoint_context_is_sent_to_available_model(self):
        checkpoint_module.save_checkpoint(
            self.checkpoint_path,
            {
                "taskId": "T-001",
                "project": str(self.project),
                "goal": "Preserve the recovered task goal.",
                "remainingSteps": ["Finish the verified remaining step."],
            },
        )
        health = router.empty_health_state()
        router.set_model_health(
            health,
            "test-provider",
            "primary",
            router.health_record_for_http(429),
        )

        result, request = self.execute(
            model_map(
                make_model("primary"),
                make_model("secondary"),
            ),
            [self.response],
            health_state=health,
        )

        payload = request.call_args.kwargs["payload"]
        self.assertEqual(payload["model"], "secondary")
        self.assertIn("[本地检查点恢复上下文]", payload["input"])
        self.assertIn("Preserve the recovered task goal.", payload["input"])
        self.assertEqual(result["status"], "succeeded")
        self.assertTrue(
            any(
                "检查点恢复任务上下文" in warning
                for warning in result["warnings"]
            )
        )

    def test_modified_file_drift_blocks_execution_without_model_request(self):
        source = self.project / "src" / "worker.py"
        source.parent.mkdir(parents=True)
        source.write_text("value = 1\n", encoding="utf-8")
        base_checkpoint = self.project / ".task" / "base.json"
        router.save_failover_checkpoint(
            base_checkpoint,
            project=self.project,
            task_id="T-001",
            role_id="worker",
            prompt="Continue after verified file state.",
            source_model=make_model("primary"),
            target_model=make_model("secondary"),
            provider="test-provider",
            reason="HTTP 429",
            modified_files=["src/worker.py"],
        )
        self.checkpoint_path.write_text(
            base_checkpoint.read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        source.write_text("value = 2\n", encoding="utf-8")

        result, request = self.execute(
            model_map(make_model("secondary")),
            self.response,
        )

        self.assertEqual(request.call_count, 0)
        self.assertEqual(result["status"], "checkpoint_unverified")
        self.assertEqual(result["sessionAction"]["action"], "manualTakeover")
        self.assertEqual(router.execution_exit_code(result), 5)

    def test_pending_external_operation_blocks_execution_without_request(self):
        checkpoint_module.save_checkpoint(
            self.checkpoint_path,
            {
                "taskId": "T-001",
                "project": str(self.project),
                "goal": "Do not repeat an unverified external operation.",
                "operations": [
                    {
                        "id": "publish-1",
                        "state": "started",
                    }
                ],
            },
        )

        result, request = self.execute(
            model_map(make_model("secondary")),
            self.response,
        )

        self.assertEqual(request.call_count, 0)
        self.assertEqual(result["status"], "checkpoint_unverified")
        self.assertEqual(router.execution_exit_code(result), 5)

    def test_execution_payload_rejects_tools_and_persistent_storage(self):
        with self.assertRaisesRegex(router.RouterError, "不允许的字段"):
            router.validate_execution_payload(
                {
                    "model": "primary",
                    "input": "text",
                    "store": False,
                    "tools": [],
                }
            )

        with self.assertRaisesRegex(router.RouterError, "store=False"):
            router.validate_execution_payload(
                {
                    "model": "primary",
                    "input": "text",
                    "store": True,
                }
            )

    def test_switch_passes_modified_files_to_checkpoint(self):
        models = model_map(
            make_model("primary"),
            make_model("secondary"),
        )
        result, _ = self.execute(
            models,
            [
                router.ApiRequestError("HTTP 429", status=429),
                self.response,
            ],
            modified_files=["src/worker.py", "tests/test_worker.py"],
        )

        self.assertEqual(result["status"], "succeeded")
        checkpoint = checkpoint_module.load_checkpoint(self.checkpoint_path)
        self.assertEqual(
            [
                record["path"]
                for record in checkpoint["modifiedFiles"]
            ],
            ["src/worker.py", "tests/test_worker.py"],
        )

    def test_first_network_timeout_retries_same_model_once(self):
        models = model_map(make_model("primary"))
        result, request = self.execute(
            models,
            [
                router.ApiRequestError(
                    "网络超时", network_timeout=True
                ),
                self.response,
            ],
        )

        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(
            [call.kwargs["payload"]["model"]
             for call in request.call_args_list],
            ["primary", "primary"],
        )
        self.assertEqual(result["attempts"][0]["outcome"], "timeout_retry")
        self.assertEqual(result["attempts"][1]["outcome"], "succeeded")

    def test_401_stops_without_retry_or_model_switch(self):
        health = router.empty_health_state()
        models = model_map(
            make_model("primary"),
            make_model("secondary"),
        )
        result, request = self.execute(
            models,
            router.ApiRequestError("HTTP 401", status=401),
            health_state=health,
        )

        self.assertEqual(request.call_count, 1)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["sessionAction"]["action"], "fixProviderAuth")
        self.assertEqual(router.execution_exit_code(result), 2)
        self.assertFalse(self.checkpoint_path.exists())
        self.assertEqual(
            health["providers"]["test-provider"]["providerStatus"]["state"],
            "auth_error",
        )

    def test_switched_model_uses_its_own_output_limit(self):
        primary = make_model("primary")
        secondary = router.replace(primary, name="secondary", max_output_tokens=8192)
        result, request = self.execute(
            model_map(primary, secondary),
            [
                router.ApiRequestError("HTTP 429", status=429),
                self.response,
            ],
        )

        secondary_payload = request.call_args_list[1].kwargs["payload"]
        self.assertEqual(secondary_payload["model"], "secondary")
        self.assertEqual(secondary_payload["max_output_tokens"], 8192)
        self.assertEqual(result["selected"]["maxOutputTokens"], 8192)
        checkpoint = checkpoint_module.load_checkpoint(self.checkpoint_path)
        self.assertEqual(
            checkpoint["targetWorker"]["maxOutputTokens"],
            8192,
        )

    def test_missing_output_limit_is_omitted_with_warning(self):
        primary = make_model("primary")
        secondary = router.replace(
            primary, name="secondary", max_output_tokens=None
        )
        result, request = self.execute(
            model_map(primary, secondary),
            [
                router.ApiRequestError("HTTP 503", status=503),
                self.response,
            ],
        )

        secondary_payload = request.call_args_list[1].kwargs["payload"]
        self.assertNotIn("max_output_tokens", secondary_payload)
        self.assertIsNone(result["selected"]["maxOutputTokens"])
        self.assertTrue(
            any("未声明 maxOutputTokens" in warning
                for warning in result["warnings"])
        )

    def test_explicit_output_cap_survives_switch_to_unknown_model_limit(self):
        primary = make_model("primary")
        secondary = router.replace(primary, name="secondary", max_output_tokens=None)
        result, request = self.execute(
            model_map(primary, secondary),
            [router.ApiRequestError("HTTP 429", status=429), self.response],
            max_output_tokens_cap=600,
        )
        self.assertEqual(
            [call.kwargs["payload"]["max_output_tokens"] for call in request.call_args_list],
            [600, 600],
        )
        self.assertEqual(result["selected"]["maxOutputTokens"], 600)

    def test_success_records_provider_usage_and_response_model(self):
        response = {**self.response, "model": "reported-backend-label",
                    "usage": {"input_tokens": 7, "output_tokens": 3, "total_tokens": 10}}
        result, _ = self.execute(model_map(make_model("primary")), [response])
        attempt = result["attempts"][0]
        self.assertEqual(attempt["usage"]["totalTokens"], 10)
        self.assertEqual(attempt["responseModel"], "reported-backend-label")
        self.assertEqual(attempt["model"], "primary")
        self.assertGreaterEqual(attempt["durationMs"], 0)

    def test_empty_but_billed_response_keeps_usage_when_switching(self):
        result, _ = self.execute(
            model_map(make_model("primary"), make_model("secondary")),
            [{"usage": {"input_tokens": 4, "output_tokens": 9, "total_tokens": 13}}, self.response],
        )
        self.assertEqual(result["attempts"][0]["outcome"], "invalid_response")
        self.assertEqual(result["attempts"][0]["usage"]["totalTokens"], 13)
        self.assertIsNone(result["attempts"][1]["usage"]["totalTokens"])

    def test_explicit_output_cap_respects_known_limit(self):
        primary = router.replace(make_model("primary"), max_output_tokens=128)
        result, request = self.execute(
            model_map(primary), [self.response], max_output_tokens_cap=600
        )
        self.assertEqual(request.call_args.kwargs["payload"]["max_output_tokens"], 128)
        self.assertEqual(result["selected"]["maxOutputTokens"], 128)

    def test_context_exceeded_uses_strictly_larger_window_and_rebuilds(self):
        primary = make_model("primary", context=64000)
        secondary = make_model("secondary", context=64000)
        larger = make_model("larger", context=128000)
        result, request = self.execute(
            model_map(primary, secondary, larger),
            [
                router.ApiRequestError(
                    "HTTP 400 (context_window_exceeded)",
                    status=400,
                    error_code="context_window_exceeded",
                    context_exceeded=True,
                ),
                self.response,
            ],
        )

        self.assertEqual(
            [call.kwargs["payload"]["model"]
             for call in request.call_args_list],
            ["primary", "larger"],
        )
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(
            result["sessionAction"]["action"], "rebuildSession"
        )
        checkpoint = checkpoint_module.load_checkpoint(self.checkpoint_path)
        self.assertEqual(
            checkpoint["targetWorker"]["model"],
            "larger",
        )

    def test_muse_requires_all_authorization_and_a_verified_callback(self):
        models = model_map(make_model("primary"))
        callback = mock.Mock(return_value="muse result")

        cases = [
            {"allow_muse": False, "muse_delegate": callback},
            {
                "allow_muse": True,
                "muse_non_sensitive": True,
                "approved_for_muse": False,
                "muse_delegate": callback,
            },
            {
                "allow_muse": True,
                "muse_non_sensitive": True,
                "approved_for_muse": True,
                "muse_delegate": None,
            },
        ]
        for overrides in cases:
            with self.subTest(overrides=overrides):
                result, request = self.execute(
                    models,
                    router.ApiRequestError("HTTP 503", status=503),
                    max_attempts=1,
                    **overrides,
                )
                self.assertEqual(request.call_count, 1)
                self.assertEqual(result["status"], "failed")
                if callback in overrides.values():
                    self.assertFalse(callback.called)

    def test_muse_cli_delegate_uses_explicit_project_and_runs_once(self):
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary).resolve()
            script = project / "muse_delegate.py"
            script.write_text("# test delegate\n", encoding="utf-8")
            delegate = router.make_muse_cli_delegate(
                script,
                project,
                timeout=7,
            )

            def fake_run(command, **kwargs):
                self.assertEqual(kwargs["cwd"], project)
                self.assertEqual(kwargs["input"], "non-sensitive text")
                self.assertFalse(kwargs["shell"])
                output_index = command.index("--output") + 1
                output_path = project / command[output_index]
                output_path.parent.mkdir(parents=True, exist_ok=True)
                output_path.write_text("muse answer\n", encoding="utf-8")
                return mock.Mock(returncode=0, stdout="", stderr="")

            with mock.patch.object(
                router.subprocess, "run", side_effect=fake_run
            ) as run:
                result = delegate(
                    text="non-sensitive text",
                    project_id="ignored-caller-id",
                    task_id="T-001",
                )

            expected_project_id = (
                "muse-" + hashlib.sha256(str(project).encode("utf-8")).hexdigest()[:12]
            )
            recorded_command = run.call_args.args[0]
            self.assertEqual(run.call_count, 1)
            self.assertEqual(result, "muse answer\n")
            self.assertEqual(
                recorded_command[recorded_command.index("--project") + 1],
                expected_project_id,
            )
            self.assertEqual(
                recorded_command[recorded_command.index("--root") + 1],
                str(project),
            )
            self.assertIn("--task-stdin", recorded_command)
            self.assertIn("T-001", recorded_command[recorded_command.index("--output") + 1])

    def test_max_attempts_stops_after_bounded_failovers(self):
        models = model_map(
            make_model("primary"),
            make_model("secondary"),
        )
        result, request = self.execute(
            models,
            [
                router.ApiRequestError("HTTP 429", status=429),
                router.ApiRequestError("HTTP 503", status=503),
            ],
            max_attempts=2,
        )

        self.assertEqual(request.call_count, 2)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(router.execution_exit_code(result), 4)

    def test_execute_subcommand_is_dispatched(self):
        with mock.patch.object(router, "execute_main", return_value=7) as run:
            code = router.main(["execute", "--role", "worker"])

        self.assertEqual(code, 7)
        run.assert_called_once_with(["--role", "worker"])

    def test_strict_requested_blocks_fallback_and_failover_checkpoint(self):
        models = model_map(
            make_model("primary"),
            make_model("secondary"),
        )
        # 1. Missing model
        res_missing, req_missing = self.execute(
            models, [], requested_model="missing-seat", strict_requested=True, max_attempts=2,
        )
        self.assertEqual(res_missing["status"], "model_unavailable")
        self.assertEqual(req_missing.call_count, 0)
        self.assertEqual(res_missing["sessionAction"]["action"], "substituteSeat")
        self.assertFalse(self.checkpoint_path.exists())

        # 2. Model in cooldown
        cooldown_health = router.empty_health_state()
        router.set_model_health(
            cooldown_health,
            self.settings.provider,
            "primary",
            router.health_record_for_http(503, reason="down"),
        )
        res_cool, req_cool = self.execute(
            models, [], requested_model="primary", strict_requested=True,
            max_attempts=2, health_state=cooldown_health,
        )
        self.assertEqual(res_cool["status"], "model_unavailable")
        self.assertEqual(req_cool.call_count, 0)
        self.assertFalse(self.checkpoint_path.exists())

        # 3a. Single default provider auth_error blocked -> "blocked"
        blocked_health = router.empty_health_state()
        router.set_provider_health(
            blocked_health,
            self.settings.provider,
            router.health_record_for_http(401, reason="bad key"),
        )
        res_prov, req_prov = self.execute(
            models, [], requested_model="primary", strict_requested=True,
            max_attempts=2, health_state=blocked_health,
        )
        self.assertEqual(res_prov["status"], "blocked")
        self.assertEqual(req_prov.call_count, 0)

        # 3b. Alternate custom provider auth_error with healthy local backup -> "model_unavailable" (no fallback!)
        import dataclasses
        alt_model = dataclasses.replace(
            make_model("alt::c1"), pool="custom", provider_id="alt", upstream_model="c1",
        )
        multi_models = model_map(make_model("secondary"), alt_model)
        alt_blocked = router.empty_health_state()
        router.set_provider_health(
            alt_blocked, "alt", router.health_record_for_http(401, reason="alt bad key"),
        )
        res_alt, req_alt = self.execute(
            multi_models, [], requested_model="alt::c1", strict_requested=True,
            max_attempts=2, health_state=alt_blocked,
            custom_providers={"alt": {"id": "alt", "baseUrl": "https://alt.invalid/v1", "wireApi": "responses", "apiKey": "k"}},
        )
        self.assertEqual(res_alt["status"], "model_unavailable")
        self.assertEqual(req_alt.call_count, 0)

        # 4. Runtime HTTP 503 with max_attempts=2 must not fall back or write failover checkpoint
        res_http, req_http = self.execute(
            models,
            [router.ApiRequestError("HTTP 503", status=503), self.response],
            requested_model="primary",
            strict_requested=True,
            max_attempts=2,
        )
        self.assertEqual(res_http["status"], "failed")
        self.assertEqual(req_http.call_count, 1)
        self.assertEqual([att["model"] for att in res_http["attempts"]], ["primary"])
        self.assertIsNone(res_http["checkpoint"])
        self.assertFalse(self.checkpoint_path.exists())


class McpDelegateTests(unittest.TestCase):
    def make_delegate(
        self,
        project: Path,
        *,
        tools,
        tool_result=None,
        call_response=None,
        wait_side_effect=None,
        timeout=12,
    ):
        script = project / "muse_mcp.py"
        script.write_text("# test MCP server\n", encoding="utf-8")
        responses = {
            1: {
                "jsonrpc": "2.0",
                "id": 1,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "serverInfo": {"name": "test-muse", "version": "1"},
                },
            },
            2: {
                "jsonrpc": "2.0",
                "id": 2,
                "result": {
                    "tools": [{"name": name} for name in tools],
                },
            },
            3: call_response
            or {
                "jsonrpc": "2.0",
                "id": 3,
                "result": tool_result or mcp_text_result({"reply": "answer"}),
            },
        }
        client = FakeStdioMcpClient(responses)
        if wait_side_effect is not None:
            client.wait_for_response = mock.Mock(side_effect=wait_side_effect)
        delegate = router.make_muse_mcp_delegate(
            script,
            project,
            timeout=timeout,
        )
        return delegate, client

    def test_mcp_handshake_prefers_new_chat_and_uses_strict_arguments(self):
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary).resolve()
            delegate, client = self.make_delegate(
                project,
                tools=(
                    "muse_delegate_text",
                    "muse_chat",
                    "muse_new_chat_text",
                ),
                tool_result=mcp_text_result(
                    {"reply": "browser Muse answer"}
                ),
            )

            with mock.patch.object(
                router,
                "StdioMcpClient",
                return_value=client,
            ) as client_factory:
                answer = delegate(
                    text="non-sensitive text",
                    project_id="untrusted-caller-id",
                    task_id="T-001",
                )

            client_factory.assert_called_once()
            self.assertEqual(answer, "browser Muse answer")
            self.assertTrue(client.closed)
            self.assertEqual(
                [message["method"] for message in client.sent],
                [
                    "initialize",
                    "notifications/initialized",
                    "tools/list",
                    "tools/call",
                ],
            )
            self.assertNotIn("id", client.sent[1])
            self.assertEqual(
                client.sent[3]["params"],
                {
                    "name": "muse_new_chat_text",
                    "arguments": {
                        "prompt": "non-sensitive text",
                        "timeout_sec": 12,
                    },
                },
            )

    def test_mcp_uses_existing_chat_before_http_delegate(self):
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary).resolve()
            delegate, client = self.make_delegate(
                project,
                tools=("muse_delegate_text", "muse_chat"),
                tool_result=mcp_text_result({"reply": "existing chat"}),
            )

            with mock.patch.object(
                router,
                "StdioMcpClient",
                return_value=client,
            ):
                answer = delegate(
                    text="selected text",
                    project_id="caller-id",
                    task_id="T-002",
                )

            self.assertEqual(answer, "existing chat")
            self.assertEqual(
                client.sent[3]["params"]["name"],
                "muse_chat",
            )

    def test_browser_mcp_passes_600_seconds_without_shortening(self):
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary).resolve()
            delegate, client = self.make_delegate(
                project,
                tools=("muse_new_chat_text",),
                tool_result=mcp_text_result({"reply": "long browser answer"}),
                timeout=600,
            )

            with mock.patch.object(
                router,
                "StdioMcpClient",
                return_value=client,
            ):
                answer = delegate(
                    text="selected text",
                    project_id="caller-id",
                    task_id="T-600",
                )

            self.assertEqual(answer, "long browser answer")
            self.assertEqual(
                client.sent[3]["params"]["arguments"]["timeout_sec"],
                600,
            )

    def test_mcp_timeout_boundaries_are_explicit(self):
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary).resolve()
            script = project / "muse_mcp.py"
            script.write_text("# test MCP server\n", encoding="utf-8")

            with self.assertRaisesRegex(
                router.RouterError,
                "0 到 600",
            ):
                router.make_muse_mcp_delegate(
                    script,
                    project,
                    timeout=601,
                )

            delegate, client = self.make_delegate(
                project,
                tools=("muse_delegate_text",),
                timeout=121,
            )
            with mock.patch.object(
                router,
                "StdioMcpClient",
                return_value=client,
            ):
                with self.assertRaisesRegex(
                    router.RouterError,
                    "旧 HTTP Muse MCP.*上限为 120 秒",
                ):
                    delegate(
                        text="selected text",
                        project_id="caller-id",
                        task_id="T-121",
                    )

            self.assertEqual(
                [message["method"] for message in client.sent],
                [
                    "initialize",
                    "notifications/initialized",
                    "tools/list",
                ],
            )
            self.assertTrue(client.closed)

    def test_http_muse_delegate_success_path(self):
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary).resolve()
            delegate, client = self.make_delegate(
                project,
                tools=("muse_delegate_text",),
                tool_result=mcp_text_result(
                    {
                        "status": "delegated",
                        "result": "HTTP Muse answer",
                    }
                ),
            )

            with mock.patch.object(
                router,
                "StdioMcpClient",
                return_value=client,
            ):
                answer = delegate(
                    text="approved non-sensitive text",
                    project_id="caller-id",
                    task_id="T-003",
                )

            expected_project = (
                "muse-"
                + hashlib.sha256(str(project).encode("utf-8")).hexdigest()[:12]
            )
            self.assertEqual(answer, "HTTP Muse answer")
            arguments = client.sent[3]["params"]["arguments"]
            self.assertEqual(
                arguments,
                {
                    "project_id": expected_project,
                    "task_id": "T-003",
                    "text": "approved non-sensitive text",
                    "classification": "non_sensitive_text",
                    "approved_for_muse": True,
                    "timeout_seconds": 12,
                },
            )

    def test_mcp_rejects_error_empty_timeout_and_approval_states(self):
        cases = {
            "isError": {
                "content": [{"type": "text", "text": "failed"}],
                "isError": True,
            },
            "empty": {"content": []},
            "timedOut": mcp_text_result({"timedOut": True}),
            "needsApproval": mcp_text_result({"needsApproval": True}),
            "error": mcp_text_result({"error": "browser failure"}),
            "missingReply": mcp_text_result({"status": "ok"}),
        }
        for label, tool_result in cases.items():
            with self.subTest(label=label):
                with tempfile.TemporaryDirectory() as temporary:
                    project = Path(temporary).resolve()
                    delegate, client = self.make_delegate(
                        project,
                        tools=("muse_new_chat_text",),
                        tool_result=tool_result,
                    )
                    with mock.patch.object(
                        router,
                        "StdioMcpClient",
                        return_value=client,
                    ):
                        with self.assertRaises(router.RouterError):
                            delegate(
                                text="text",
                                project_id="caller-id",
                                task_id=label,
                            )
                    self.assertTrue(client.closed)

    def test_jsonrpc_error_is_reported_and_client_is_closed(self):
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary).resolve()
            delegate, client = self.make_delegate(
                project,
                tools=("muse_new_chat_text",),
                call_response={
                    "jsonrpc": "2.0",
                    "id": 3,
                    "error": {
                        "code": -32000,
                        "message": "Muse unavailable",
                    },
                },
            )

            with mock.patch.object(
                router,
                "StdioMcpClient",
                return_value=client,
            ):
                with self.assertRaisesRegex(
                    router.RouterError,
                    "code=-32000",
                ):
                    delegate(
                        text="text",
                        project_id="caller-id",
                        task_id="jsonrpc-error",
                    )

            self.assertTrue(client.closed)

    def test_mcp_redacts_credentials_from_tool_errors(self):
        secret = "mcp-secret-token-123"
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary).resolve()
            delegate, client = self.make_delegate(
                project,
                tools=("muse_chat",),
                tool_result=mcp_text_result(
                    {
                        "error": (
                            "request failed: "
                            f"Authorization: Bearer {secret}"
                        )
                    }
                ),
            )

            with mock.patch.object(
                router,
                "StdioMcpClient",
                return_value=client,
            ):
                with self.assertRaises(router.RouterError) as raised:
                    delegate(
                        text="text",
                        project_id="caller-id",
                        task_id="redaction",
                    )

            message = str(raised.exception)
            self.assertNotIn(secret, message)
            self.assertIn("<redacted>", message)

    def test_mcp_missing_tool_fails_without_tool_call(self):
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary).resolve()
            delegate, client = self.make_delegate(
                project,
                tools=("unrelated_tool",),
            )

            with mock.patch.object(
                router,
                "StdioMcpClient",
                return_value=client,
            ):
                with self.assertRaisesRegex(
                    router.RouterError,
                    "未提供受支持的文本工具",
                ):
                    delegate(
                        text="text",
                        project_id="caller-id",
                        task_id="missing-tool",
                    )

            self.assertEqual(
                [message["method"] for message in client.sent],
                [
                    "initialize",
                    "notifications/initialized",
                    "tools/list",
                ],
            )
            self.assertTrue(client.closed)

    def test_mcp_closes_client_when_protocol_wait_fails(self):
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary).resolve()
            delegate, client = self.make_delegate(
                project,
                tools=("muse_chat",),
                wait_side_effect=router.RouterError("server exited"),
            )

            with mock.patch.object(
                router,
                "StdioMcpClient",
                return_value=client,
            ):
                with self.assertRaisesRegex(
                    router.RouterError,
                    "server exited",
                ):
                    delegate(
                        text="text",
                        project_id="caller-id",
                        task_id="server-exit",
                    )

            self.assertTrue(client.closed)

    def test_mcp_server_command_supports_python_and_javascript(self):
        python_command = router.mcp_server_command(Path("server.py"))
        self.assertEqual(
            python_command,
            [sys.executable, "server.py"],
        )

        with mock.patch.object(
            router.shutil,
            "which",
            return_value="C:/runtime/node.exe",
        ) as which:
            for suffix in (".js", ".mjs"):
                with self.subTest(suffix=suffix):
                    command = router.mcp_server_command(
                        Path(f"server{suffix}")
                    )
                    self.assertEqual(
                        command,
                        [
                            "C:/runtime/node.exe",
                            f"server{suffix}",
                        ],
                    )
        self.assertEqual(which.call_count, 2)

        with self.assertRaisesRegex(router.RouterError, "只支持"):
            router.mcp_server_command(Path("server.bat"))


class CheckpointTests(unittest.TestCase):
    def test_router_failover_checkpoint_hashes_files_and_blocks_drift(self):
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary).resolve()
            source = project / "src" / "worker.py"
            source.parent.mkdir(parents=True)
            source.write_text("value = 1\n", encoding="utf-8")
            checkpoint_path = project / ".task" / "router.json"
            source_model = make_model("primary")
            target_model = make_model(
                "secondary",
                context=128000,
            )

            saved = router.save_failover_checkpoint(
                checkpoint_path,
                project=project,
                task_id="T-42",
                role_id="worker",
                prompt="continue the same task",
                source_model=source_model,
                target_model=target_model,
                provider="test-provider",
                reason="HTTP 429",
                modified_files=["src/worker.py"],
            )
            checkpoint = checkpoint_module.load_checkpoint(checkpoint_path)

            self.assertEqual(saved["taskId"], "T-42")
            self.assertEqual(checkpoint["taskId"], "T-42")
            self.assertEqual(
                checkpoint["modifiedFiles"][0]["sha256"],
                hashlib.sha256(source.read_bytes()).hexdigest(),
            )
            self.assertEqual(
                checkpoint["targetWorker"]["model"], "secondary"
            )

            source.write_text("value = 2\n", encoding="utf-8")
            _, code = checkpoint_module.resume_checkpoint(
                checkpoint_path,
                output_format="markdown",
            )
            verification = checkpoint_module.verify_checkpoint(checkpoint)

            self.assertEqual(code, 3)
            self.assertFalse(verification["resumeAllowed"])

    def test_save_resume_pending_operation_and_file_drift(self):
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary)
            source = project / "src" / "worker.py"
            source.parent.mkdir(parents=True)
            source.write_text("value = 1\n", encoding="utf-8")
            checkpoint_path = project / ".task" / "checkpoint.json"
            spec = {
                "taskId": "task-42",
                "project": str(project),
                "goal": "continue the same task",
                "remainingSteps": ["run verification"],
                "modifiedFiles": ["src/worker.py"],
                "operations": [
                    {"id": "publish-1", "state": "started"}
                ],
                "sourceWorker": {"provider": "p1", "model": "old-model"},
                "targetWorker": {"provider": "p2", "model": "new-model"},
            }

            saved = checkpoint_module.save_checkpoint(checkpoint_path, spec)
            rendered, code = checkpoint_module.resume_checkpoint(
                checkpoint_path, output_format="markdown"
            )

            self.assertEqual(saved["taskId"], "task-42")
            self.assertEqual(code, 0)
            self.assertIn("Task ID", rendered)
            self.assertIn("先核实实际结果", rendered)
            self.assertIn("先查真实结果", rendered)

            source.write_text("value = 2\n", encoding="utf-8")
            _, drift_code = checkpoint_module.resume_checkpoint(
                checkpoint_path, output_format="markdown"
            )
            verification = checkpoint_module.verify_checkpoint(
                checkpoint_module.load_checkpoint(checkpoint_path)
            )

            self.assertEqual(drift_code, 3)
            self.assertFalse(verification["resumeAllowed"])
            self.assertEqual(verification["driftCount"], 1)

    def test_checkpoint_redacts_credentials_and_headers(self):
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary)
            checkpoint_path = project / "checkpoint.json"
            spec = {
                "taskId": "redaction-test",
                "project": str(project),
                "apiKey": "api-secret-value",
                "headers": {"Authorization": "Bearer header-secret-value"},
                "notes": (
                    "Authorization: Bearer text-secret-value; "
                    "password=password-secret-value"
                ),
            }

            checkpoint_module.save_checkpoint(checkpoint_path, spec)
            stored = checkpoint_path.read_text(encoding="utf-8")

            for secret in (
                "api-secret-value",
                "header-secret-value",
                "text-secret-value",
                "password-secret-value",
            ):
                self.assertNotIn(secret, stored)
            self.assertIn("<redacted>", stored)

    def test_verified_operation_requires_evidence(self):
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary)
            checkpoint_path = project / "checkpoint.json"
            checkpoint_module.save_checkpoint(
                checkpoint_path,
                {
                    "taskId": "evidence-test",
                    "project": str(project),
                },
            )

            with self.assertRaises(checkpoint_module.CheckpointError):
                checkpoint_module.update_operation(
                    checkpoint_path,
                    operation_id="external-write",
                    state="verified",
                    evidence=None,
                )


class QuotaAwareRoutingTests(unittest.TestCase):
    def test_host_native_quota_strips_emails_and_avoids_tight_pool(self):
        import pool_quota

        with tempfile.TemporaryDirectory() as temporary:
            temp = Path(temporary)
            pt_dir = temp / "powertools"
            pt_dir.mkdir()
            secret_email = "private-user@secret.example.com"
            now_ms = 1_800_000_000_000
            samples = [
                {
                    "id": f"{secret_email}::gemini-5h",
                    "resetTimeMs": now_ms + 3_600_000,
                    "active": True,
                    "lastAt": now_ms - 5_000,
                    "checkpoints": [{"fraction": 0.65}],
                },
                {
                    "id": f"{secret_email}::gemini-weekly",
                    "resetTimeMs": now_ms + 86_400_000,
                    "active": True,
                    "lastAt": now_ms - 5_000,
                    "checkpoints": [{"fraction": 0.08}],
                },
                {
                    "id": f"{secret_email}::3p-5h",
                    "resetTimeMs": now_ms + 3_600_000,
                    "active": True,
                    "lastAt": now_ms - 5_000,
                    "checkpoints": [{"fraction": 0.05}],
                },
            ]
            (pt_dir / "quota-samples.json").write_text(
                json.dumps(samples), encoding="utf-8"
            )
            hn_quota = pool_quota.read_host_native_quota(
                quota_path=pt_dir / "quota-samples.json", now_ms=now_ms
            )
            serialized = json.dumps(hn_quota, ensure_ascii=False)
            self.assertNotIn("secret.example.com", serialized)
            self.assertNotIn("@", serialized)
            self.assertTrue(hn_quota["groups"]["gemini"]["weeklyTight"])
            self.assertTrue(hn_quota["avoidRecommended"])

            # Expired sample resets and must not permanently avoid host-native.
            samples_reset = [
                {
                    "id": f"{secret_email}::3p-5h",
                    "resetTimeMs": now_ms - 1_000,
                    "active": True,
                    "lastAt": now_ms - 2_000,
                    "checkpoints": [{"fraction": 0.0}],
                }
            ]
            (pt_dir / "quota-samples.json").write_text(
                json.dumps(samples_reset), encoding="utf-8"
            )
            reset_quota = pool_quota.read_host_native_quota(
                quota_path=pt_dir / "quota-samples.json", now_ms=now_ms
            )
            self.assertTrue(reset_quota["groups"]["3p"]["fiveHour"]["isReset"])
            self.assertFalse(reset_quota["avoidRecommended"])

            models = {
                "host-native/pro": router.ModelInfo(
                    name="host-native/pro",
                    context_window=1000000,
                    max_context_window=1000000,
                    auto_compact_token_limit=None,
                    max_output_tokens=65536,
                    input_modalities=("text", "image"),
                    output_modalities=("text",),
                    tool_mode="host_subagent",
                    supports_tools=True,
                    reasoning_levels=("high",),
                    visibility="list",
                    specialty="",
                    metadata_known=True,
                    source="host-native",
                    availability="host-native",
                    pool="local",
                    channel="host-native",
                    execution_transport="host-subagent",
                    protocol="host-subagent",
                    host_subagent_model="pro",
                ),
                "gpt-6.1-sol": make_model("gpt-6.1-sol"),
            }
            policy = router.load_policy(
                PROJECT_ROOT / "skills" / "task-model-routing" / "assets" / "agentteams-routing.json"
            )
            routed = router.route_roles(
                policy,
                models,
                provider="local",
                health_state=router.empty_health_state(),
                requested_roles=["coding_implementer"],
                allow_host_subagent=True,
                quota_context={"hostNative": hn_quota, "localGateway": {"available": False}},
            )
            self.assertEqual(
                routed["coding_implementer"]["selected"]["model"], "gpt-6.1-sol"
            )
            self.assertIn("已因额度/限流避让", routed["coding_implementer"]["selectionReason"])

    def test_gateway_exhausted_health_avoids_local_and_offline_makes_zero_network_calls(self):
        import pool_quota

        with tempfile.TemporaryDirectory() as temporary:
            temp = Path(temporary)
            catalog_path = temp / "catalog.json"
            config_path = temp / "config.toml"
            policy_path = temp / "policy.json"
            state_dir = temp / "state"
            state_dir.mkdir()
            catalog_path.write_text(
                json.dumps(
                    {
                        "models": [
                            {
                                "id": "gw-model",
                                "context_window": 256000,
                                "supports_tools": True,
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            policy_path.write_text(
                json.dumps(
                    {
                        "roles": [
                            {
                                "id": "coding_implementer",
                                "minimumContext": 64000,
                                "requireText": True,
                                "requireTools": True,
                                "preferredModels": ["gw-model"],
                                "preferencePatterns": [],
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            config_path.write_text(
                "\n".join(
                    [
                        'model_provider = "gw"',
                        "[model_providers.gw]",
                        'base_url = "http://127.0.0.1:19999/v1"',
                        'wire_api = "responses"',
                    ]
                ),
                encoding="utf-8",
            )
            with mock.patch("urllib.request.urlopen", side_effect=AssertionError("offline must make 0 HTTP calls")):
                offline_gw = pool_quota.read_local_gateway_health(
                    base_url="http://127.0.0.1:19999/v1",
                    offline=True,
                    state_dir=state_dir,
                )
                self.assertEqual(offline_gw["status"], "offline-skipped")
                out_path = temp / "offline-route.json"
                code = router.route_main(
                    [
                        "--policy",
                        str(policy_path),
                        "--catalog",
                        str(catalog_path),
                        "--config",
                        str(config_path),
                        "--no-custom-models",
                        "--offline",
                        "--dry-run",
                        "--output",
                        str(out_path),
                        "--quiet",
                    ]
                )
            self.assertEqual(code, 0)
            offline_doc = json.loads(out_path.read_text(encoding="utf-8"))
            self.assertEqual(offline_doc["quota"]["localGateway"]["status"], "offline-skipped")

            # Live exhausted gateway (/health accounts_ready=0) diverts to custom pool cleanly.
            gw_exhausted = {
                "configured": True,
                "available": True,
                "status": "exhausted",
                "tone": "critical",
                "accountsReady": 0,
                "expiringPriority": 0,
                "rateLimited10m": 4,
                "avoidRecommended": True,
                "reason": "本地网关就绪账号为 0（accounts_ready=0）",
            }
            custom_m = router.ModelInfo(
                name="prov_c::custom-coder",
                context_window=200000,
                max_context_window=200000,
                auto_compact_token_limit=None,
                max_output_tokens=32768,
                input_modalities=("text",),
                output_modalities=("text",),
                tool_mode="function_calling",
                supports_tools=True,
                reasoning_levels=("high",),
                visibility="list",
                specialty="",
                metadata_known=True,
                source="custom:manual",
                availability="advertised",
                pool="custom",
                channel="custom:prov_c",
                provider_id="prov_c",
                upstream_model="custom-coder",
                execution_transport="http-api",
                protocol="openai",
            )
            gw_m = make_model("gw-model")
            policy = json.loads(policy_path.read_text(encoding="utf-8"))
            routed = router.route_roles(
                policy,
                {"gw-model": gw_m, "prov_c::custom-coder": custom_m},
                provider="gw",
                health_state=router.empty_health_state(),
                requested_roles=["coding_implementer"],
                quota_context={"hostNative": {"available": False}, "localGateway": gw_exhausted},
            )
            self.assertEqual(
                routed["coding_implementer"]["selected"]["model"],
                "prov_c::custom-coder",
            )
            self.assertEqual(
                routed["coding_implementer"]["candidates"][1]["quotaTone"], "critical"
            )


if __name__ == "__main__":
    unittest.main()
