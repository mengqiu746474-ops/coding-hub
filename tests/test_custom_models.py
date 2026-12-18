from __future__ import annotations

import http.server
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills" / "task-model-routing" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import custom_models  # noqa: E402
import review_settings  # noqa: E402


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


router = load_module("model_router_custom_test", SCRIPTS / "model-router.py")
team = load_module("team_runner_custom_test", SCRIPTS / "team-runner.py")
control_center = load_module("control_center_custom_test", SCRIPTS / "control_center.py")


class MockCustomProtocolHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        return

    def _send(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        expected = getattr(self.server, "required_token", None)
        if expected and self.headers.get("Authorization") != f"Bearer {expected}":
            self._send(401, {"error": {"code": "invalid_api_key", "message": "bad key"}})
            return
        if self.path == "/v1/models":
            self._send(200, {
                "data": [
                    {"id": "local-gateway-model", "context_window": 256000, "supports_tools": True},
                    {"id": "upstream-sync-coder", "context_window": 200000, "max_output_tokens": 16384},
                ]
            })
            return
        self._send(404, {"error": "not_found"})

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or "0")
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        self.server.calls.append({"path": self.path, "headers": dict(self.headers), "body": body})
        if self.path == "/v1/chat/completions":
            msg_text = json.dumps(body.get("messages", []), ensure_ascii=False)
            is_review = ("findings" in msg_text) or ("审查" in msg_text)
            resp_obj = (
                {"approved": True, "findings": []}
                if is_review
                else {"summary": "custom openai ok", "files": [{"path": "out.py", "content": "VALUE = 42\n"}]}
            )
            self._send(200, {
                "model": body["model"],
                "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(resp_obj)}}],
                "usage": {"prompt_tokens": 11, "completion_tokens": 22, "total_tokens": 33},
            })
            return
        if self.path == "/v1/messages":
            self._send(200, {
                "model": body["model"],
                "stop_reason": "end_turn",
                "content": [{"type": "text", "text": json.dumps({"approved": True, "findings": []})}],
                "usage": {"input_tokens": 5, "output_tokens": 7},
            })
            return
        if self.path == "/v1/responses":
            input_text = json.dumps(body.get("input", ""), ensure_ascii=False)
            is_review = ("findings" in input_text) or ("审查" in input_text)
            resp_obj = (
                {"approved": True, "findings": []}
                if is_review
                else {"summary": "local responses ok", "files": [{"path": "out.py", "content": "VALUE = 42\n"}]}
            )
            self._send(200, {
                "model": body["model"],
                "output": [{"content": [{"type": "output_text", "text": json.dumps(resp_obj)}]}],
                "usage": {"input_tokens": 3, "output_tokens": 4, "total_tokens": 7},
            })
            return
        self._send(404, {"error": "unsupported"})


class CustomModelsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.state = self.root / "state"
        self.state.mkdir()
        self.pt_file = self.root / "ai-providers.json"

    def test_store_rejects_plaintext_secrets_and_invalid_urls(self):
        with self.assertRaisesRegex(ValueError, "明文密钥"):
            custom_models.validate_provider({
                "id": "p1", "name": "Bad", "protocol": "openai",
                "baseUrl": "http://127.0.0.1:8080/v1", "apiKey": "sk-secret1234567890",
                "models": ["m1"],
            })
        with self.assertRaisesRegex(ValueError, "内嵌"):
            custom_models.validate_provider({
                "id": "p1", "name": "BadUrl", "protocol": "openai",
                "baseUrl": "https://user:pass@example.com/v1", "models": ["m1"],
            })
        with self.assertRaisesRegex(ValueError, "凭据|敏感特征"):
            custom_models.validate_provider({
                "id": "p1", "name": "BadModel", "protocol": "openai",
                "baseUrl": "http://127.0.0.1:8080/v1", "models": ["sk-a0000000000000000000000"],
            })

    def test_powertools_sync_strips_secret_and_resolves_in_memory(self):
        self.pt_file.write_text(json.dumps({
            "providers": [{
                "id": "prov_demo",
                "name": "蒙湫专用",
                "protocol": "openai",
                "baseUrl": "http://127.0.0.1:53153/v1",
                "apiKey": "sk-test-secret-never-persist-9999",
                "models": ["gpt-6.2-astra", "gpt-image-2", "bad/sk-a0000000000000000000000"],
                "modelMeta": {"gpt-6.2-astra": {"contextWindow": 272000}},
            }]
        }), encoding="utf-8")
        saved, stats = custom_models.sync_powertools(self.state, powertools_path=self.pt_file)
        self.assertEqual(stats["syncedProviders"], 1)
        self.assertEqual(saved["providers"][0]["models"], ["gpt-6.2-astra", "gpt-image-2"])
        self.assertTrue(saved["providers"][0]["hasApiKey"])
        raw_disk = (self.state / custom_models.STORE_FILE).read_text(encoding="utf-8")
        self.assertNotIn("sk-test-secret-never-persist-9999", raw_disk)
        resolved = custom_models.resolve_provider_secret(saved["providers"][0], powertools_path=self.pt_file)
        self.assertEqual(resolved, "sk-test-secret-never-persist-9999")

    def test_split_routing_between_custom_local_gateway_and_host_native(self):
        store = custom_models.validate_store({
            "schemaVersion": 1,
            "splitPolicy": {
                "includeHostNative": True,
                "defaultPool": "auto",
                "rolePools": {
                    "coding_implementer": "custom",
                    "fast_worker": "host-native",
                    "coding_reviewer": "local-gateway",
                },
            },
            "providers": [{
                "id": "prov_custom",
                "name": "自建渠道",
                "source": "manual",
                "protocol": "openai",
                "baseUrl": "http://127.0.0.1:18080/v1",
                "tokenEnv": "CUSTOM_TEST_KEY",
                "enabled": True,
                "models": ["gpt-6.2-astra", "my-custom-coder"],
                "modelMapping": {"astra-alias": "gpt-6.2-astra"},
                "defaultContextWindow": 272000,
                "defaultSupportsTools": True,
            }],
            "customModels": [],
        })
        base_models = {
            "gpt-6.2-astra": router.ModelInfo(
                name="gpt-6.2-astra", context_window=272000, max_context_window=272000,
                auto_compact_token_limit=None, max_output_tokens=32768,
                input_modalities=("text", "image"), output_modalities=("text",),
                tool_mode="code_mode_only", supports_tools=True,
                reasoning_levels=("high",), visibility="list", specialty="",
                metadata_known=True, source="live", availability="advertised",
            ),
            "gpt-6.1-sol": router.ModelInfo(
                name="gpt-6.1-sol", context_window=500000, max_context_window=500000,
                auto_compact_token_limit=None, max_output_tokens=32768,
                input_modalities=("text", "image"), output_modalities=("text",),
                tool_mode="code_mode_only", supports_tools=True,
                reasoning_levels=("high",), visibility="list", specialty="",
                metadata_known=True, source="live", availability="advertised",
            ),
        }
        merged, _, _ = router.merge_custom_and_native_models(base_models, store, include_host_native=True)
        self.assertIn("prov_custom::gpt-6.2-astra", merged)
        self.assertIn("astra-alias", merged)
        self.assertEqual(merged["astra-alias"].upstream_model, "gpt-6.2-astra")
        self.assertIn("host-native/gemini-4-hydrogen", merged)
        self.assertIn("host-native/claude-opus-5.5", merged)

        policy = router.load_policy(ROOT / "skills" / "task-model-routing" / "assets" / "agentteams-routing.json")
        doc = router.build_route_document(
            policy, merged,
            settings=router.ApiSettings(provider="codex_local_access", base_url="http://127.0.0.1:53153/v1", wire_api="responses"),
            health_state=router.empty_health_state(),
            live_models=base_models, live_error=None, offline=False, dry_run=True,
            gateway_provider=None, requested_roles=["coding_implementer", "fast_worker", "coding_reviewer"],
            avoid_models=set(), max_candidates=4, probe_records=[],
            custom_store=store, include_host_native=True,
        )
        self.assertEqual(doc["roles"]["coding_implementer"]["selected"]["pool"], "custom")
        self.assertEqual(doc["roles"]["coding_implementer"]["selected"]["model"], "prov_custom::gpt-6.2-astra")
        self.assertEqual(doc["roles"]["fast_worker"]["selected"]["model"], "host-native/gemini-4-carbon")
        self.assertEqual(doc["roles"]["fast_worker"]["selected"]["hostSubagentModel"], "flash_lite")
        self.assertEqual(doc["roles"]["fast_worker"]["selected"]["channel"], "host-native")
        self.assertEqual(doc["roles"]["fast_worker"]["selected"]["executionTransport"], "host-subagent")
        self.assertEqual(doc["roles"]["coding_reviewer"]["selected"]["model"], "gpt-6.1-sol")
        self.assertEqual(doc["roles"]["coding_reviewer"]["selected"]["channel"], "local-gateway")

    def test_auto_coallocates_when_custom_exists_and_defaults_local_without_custom(self):
        base_models = {
            "gpt-6.2-astra": router.ModelInfo(
                name="gpt-6.2-astra", context_window=272000, max_context_window=272000,
                auto_compact_token_limit=None, max_output_tokens=32768,
                input_modalities=("text", "image"), output_modalities=("text",),
                tool_mode="code_mode_only", supports_tools=True,
                reasoning_levels=("high",), visibility="list", specialty="",
                metadata_known=True, source="live", availability="advertised",
            ),
            "gpt-6.1-sol": router.ModelInfo(
                name="gpt-6.1-sol", context_window=500000, max_context_window=500000,
                auto_compact_token_limit=None, max_output_tokens=32768,
                input_modalities=("text", "image"), output_modalities=("text",),
                tool_mode="code_mode_only", supports_tools=True,
                reasoning_levels=("high",), visibility="list", specialty="",
                metadata_known=True, source="live", availability="advertised",
            ),
            "deepseek-v4.1-flash": router.ModelInfo(
                name="deepseek-v4.1-flash", context_window=200000, max_context_window=200000,
                auto_compact_token_limit=None, max_output_tokens=16384,
                input_modalities=("text",), output_modalities=("text",),
                tool_mode="code_mode_only", supports_tools=True,
                reasoning_levels=("medium",), visibility="list", specialty="",
                metadata_known=True, source="live", availability="advertised",
            ),
        }
        policy = router.load_policy(ROOT / "skills" / "task-model-routing" / "assets" / "agentteams-routing.json")
        settings = router.ApiSettings(provider="codex_local_access", base_url="http://127.0.0.1:53153/v1", wire_api="responses")

        # 1) 无可用自定义 API：即便有残留 custom rolePool，仍全部默认回退到本地模型
        no_custom_store = custom_models.validate_store({
            "schemaVersion": 1,
            "splitPolicy": {
                "includeHostNative": False,
                "defaultPool": "auto",
                "rolePools": {"coding_implementer": "custom"},
            },
            "providers": [],
            "customModels": [],
        })
        local_only_merged, _, _ = router.merge_custom_and_native_models(base_models, no_custom_store, include_host_native=False)
        no_custom_doc = router.build_route_document(
            policy, local_only_merged, settings=settings, health_state=router.empty_health_state(),
            live_models=base_models, live_error=None, offline=False, dry_run=True,
            gateway_provider=None, requested_roles=None, avoid_models=set(),
            max_candidates=4, probe_records=[], custom_store=no_custom_store, include_host_native=False,
        )
        for role_id, rdoc in no_custom_doc["roles"].items():
            self.assertIsNotNone(rdoc["selected"], role_id)
            self.assertEqual(rdoc["selected"]["pool"], "local", role_id)
        self.assertTrue(any("未配置可用自定义 API" in w for w in no_custom_doc["roles"]["coding_implementer"]["warnings"]))

        # 2) 有可用自定义 API 且默认 auto：自定义 API 与本地模型自动混合分配任务（即便模型名称不在 preferredModels 中）
        with_custom_store = custom_models.validate_store({
            "schemaVersion": 1,
            "splitPolicy": {"includeHostNative": False, "defaultPool": "auto", "rolePools": {}},
            "providers": [{
                "id": "prov_ext",
                "name": "外部聚合",
                "source": "manual",
                "protocol": "openai",
                "baseUrl": "http://127.0.0.1:18080/v1",
                "tokenEnv": "CUSTOM_TEST_KEY",
                "enabled": True,
                "models": ["custom-opus-coder"],
                "defaultContextWindow": 200000,
                "defaultSupportsTools": True,
            }],
            "customModels": [],
        })
        mixed_merged, _, _ = router.merge_custom_and_native_models(base_models, with_custom_store, include_host_native=False)
        mixed_doc = router.build_route_document(
            policy, mixed_merged, settings=settings, health_state=router.empty_health_state(),
            live_models=base_models, live_error=None, offline=False, dry_run=True,
            gateway_provider=None, requested_roles=None, avoid_models=set(),
            max_candidates=4, probe_records=[], custom_store=with_custom_store, include_host_native=False,
        )
        assigned_pools = {r["selected"]["pool"] for r in mixed_doc["roles"].values() if r.get("selected")}
        self.assertEqual(assigned_pools, {"custom", "local"})

        # 3) 多任务 team-runner 在纯 auto 模式下自动跨 custom 与 local-gateway 混合执行
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MockCustomProtocolHandler)
        server.calls = []
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base_url = f"http://127.0.0.1:{server.server_address[1]}/v1"

        proj = self.root / "proj_auto"
        proj.mkdir()
        (proj / "req.md").write_text("Write out.py", encoding="utf-8")
        codex_home = self.root / "codex_home_auto"
        codex_home.mkdir()
        (codex_home / "config.toml").write_text(
            f'model_provider = "local_gw"\n[model_providers.local_gw]\nbase_url = "{base_url}"\nwire_api = "responses"\n',
            encoding="utf-8",
        )
        (codex_home / "cockpit-model-catalog.json").write_text(
            json.dumps({"models": [{"id": "local-gateway-model", "context_window": 272000, "supports_tools": True}]}),
            encoding="utf-8",
        )
        auto_state = self.root / "state_auto"
        auto_state.mkdir()
        custom_models.save_store(auto_state, {
            "schemaVersion": 1,
            "splitPolicy": {"includeHostNative": False, "defaultPool": "auto", "rolePools": {}},
            "providers": [{
                "id": "prov_ext",
                "name": "外部聚合",
                "source": "manual",
                "protocol": "openai",
                "baseUrl": base_url,
                "tokenEnv": "MOCK_CUSTOM_TOKEN",
                "enabled": True,
                "models": ["custom-opus-reviewer"],
                "defaultContextWindow": 200000,
                "defaultSupportsTools": True,
            }],
            "customModels": [],
        })
        plan = {
            "schemaVersion": 1,
            "project": str(proj),
            "taskId": "auto-coalloc",
            "tasks": [
                {
                    "id": "impl",
                    "kind": "implement",
                    "role": "coding_implementer",
                    "goal": "Write out.py",
                    "dependsOn": [],
                    "inputFiles": ["req.md"],
                    "ownedFiles": ["out.py"],
                    "checks": [[sys.executable, "-c", "import out; assert out.VALUE == 42"]],
                },
                {
                    "id": "rev",
                    "kind": "review",
                    "role": "coding_reviewer",
                    "goal": "Review out.py",
                    "dependsOn": ["impl"],
                    "inputFiles": ["req.md", "out.py"],
                },
            ],
        }
        with mock.patch.dict(os.environ, CODING_HUB_STATE_DIR=str(auto_state), CODEX_HOME=str(codex_home), MOCK_CUSTOM_TOKEN="tok-auto"):
            res = team.execute_team(plan, proj / ".task" / "auto-coalloc" / "team.json")
        self.assertEqual(res["status"], "completed", json.dumps(res, ensure_ascii=False))
        pools_used = {
            res["tasks"]["impl"]["attempts"][0]["pool"],
            res["tasks"]["rev"]["attempts"][0]["pool"],
        }
        self.assertEqual(pools_used, {"custom", "local"})
        self.assertIn("/v1/responses", [c["path"] for c in server.calls])
        self.assertIn("/v1/chat/completions", [c["path"] for c in server.calls])

    def test_team_runner_executes_split_pools_with_mapping_and_rejects_host_native_pool(self):
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MockCustomProtocolHandler)
        server.calls = []
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base_url = f"http://127.0.0.1:{server.server_address[1]}/v1"

        project = self.root / "proj"
        project.mkdir()
        (project / "req.md").write_text("write VALUE=42", encoding="utf-8")
        codex_home = self.root / "codex_home"
        codex_home.mkdir()
        (codex_home / "config.toml").write_text(
            f'model_provider = "local_gw"\n[model_providers.local_gw]\nbase_url = "{base_url}"\nwire_api = "responses"\n',
            encoding="utf-8",
        )
        (codex_home / "cockpit-model-catalog.json").write_text(
            json.dumps({"models": [{"id": "local-gateway-model", "context_window": 256000, "supports_tools": True}]}),
            encoding="utf-8",
        )
        custom_models.save_store(self.state, {
            "schemaVersion": 1,
            "splitPolicy": {"includeHostNative": True, "defaultPool": "auto", "rolePools": {}},
            "providers": [
                {
                    "id": "custom_openai",
                    "name": "Custom OpenAI",
                    "source": "manual",
                    "protocol": "openai",
                    "baseUrl": base_url,
                    "tokenEnv": "MOCK_CUSTOM_TOKEN",
                    "enabled": True,
                    "models": [],
                    "modelMapping": {"mapped-coder": "upstream-coder-v2"},
                    "defaultContextWindow": 200000,
                    "defaultSupportsTools": True,
                },
                {
                    "id": "custom_anthropic",
                    "name": "Custom Anthropic",
                    "source": "manual",
                    "protocol": "anthropic",
                    "baseUrl": base_url,
                    "tokenEnv": "MOCK_CUSTOM_TOKEN",
                    "enabled": True,
                    "models": ["claude-custom-reviewer"],
                    "defaultContextWindow": 200000,
                    "defaultSupportsTools": True,
                },
            ],
            "customModels": [],
        })

        bad_plan = {
            "schemaVersion": 1, "project": str(project), "taskId": "bad-native",
            "tasks": [{"id": "r", "kind": "review", "pool": "host-native", "goal": "check", "inputFiles": ["req.md"]}],
        }
        with self.assertRaisesRegex(team.TeamError, "host-native"):
            team.validate_plan(bad_plan)

        plan = {
            "schemaVersion": 1,
            "project": str(project),
            "taskId": "split-run",
            "tasks": [
                {
                    "id": "impl",
                    "kind": "implement",
                    "role": "coding_implementer",
                    "pool": "custom",
                    "requestedModel": "mapped-coder",
                    "goal": "Write out.py",
                    "dependsOn": [],
                    "inputFiles": ["req.md"],
                    "ownedFiles": ["out.py"],
                    "checks": [[sys.executable, "-c", "import out; assert out.VALUE == 42"]],
                },
                {
                    "id": "rev",
                    "kind": "review",
                    "role": "coding_reviewer",
                    "pool": "local-gateway",
                    "goal": "Review out.py",
                    "dependsOn": ["impl"],
                    "inputFiles": ["req.md", "out.py"],
                },
            ],
        }
        with mock.patch.dict(os.environ, CODING_HUB_STATE_DIR=str(self.state), CODEX_HOME=str(codex_home), MOCK_CUSTOM_TOKEN="tok-123"):
            result = team.execute_team(plan, project / ".task" / "split-run" / "team.json")
        self.assertEqual(result["status"], "completed")
        self.assertEqual((project / "out.py").read_text(encoding="utf-8"), "VALUE = 42\n")
        paths = [c["path"] for c in server.calls]
        self.assertIn("/v1/chat/completions", paths)
        self.assertIn("/v1/responses", paths)
        chat_call = next(c for c in server.calls if c["path"] == "/v1/chat/completions")
        self.assertEqual(chat_call["body"]["model"], "upstream-coder-v2")
        self.assertEqual(result["tasks"]["impl"]["attempts"][0]["pool"], "custom")
        self.assertEqual(result["tasks"]["rev"]["attempts"][0]["pool"], "local")

    def test_control_center_custom_models_api_and_ui(self):
        self.pt_file.write_text(json.dumps({
            "providers": [{
                "id": "prov_pt",
                "name": "蒙湫专用",
                "protocol": "openai",
                "baseUrl": "http://127.0.0.1:53153/v1",
                "apiKey": "sk-secret-api-key-0001",
                "models": ["gpt-6.2-astra", "deepseek-v4-pro"],
            }]
        }), encoding="utf-8")
        codex_home = self.root / "codex_home_api"
        codex_home.mkdir()
        (codex_home / "cockpit-model-catalog.json").write_text(
            json.dumps({"models": [{"id": "gpt-6.1-sol", "context_window": 500000, "supports_tools": True}]}),
            encoding="utf-8",
        )
        with mock.patch.dict(os.environ, CODING_HUB_STATE_DIR=str(self.state), CODEX_HOME=str(codex_home), AGY_POWERTOOLS_DATA_DIR=str(self.root)):
            srv = control_center.HubServer(("127.0.0.1", 0), "tok-cc")
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            self.addCleanup(t.join, 2)
            self.addCleanup(srv.server_close)
            self.addCleanup(srv.shutdown)

            def req(path, body=None, token=None):
                headers = {"Content-Type": "application/json"}
                if token:
                    headers["X-Coding-Hub-Token"] = token
                r = Request(f"http://127.0.0.1:{port}{path}", data=None if body is None else json.dumps(body).encode(), headers=headers, method="GET" if body is None else "POST")
                try:
                    with urlopen(r, timeout=5) as resp:
                        return resp.status, resp.read().decode("utf-8")
                except HTTPError as exc:
                    return exc.code, exc.read().decode("utf-8")

            self.assertEqual(req("/api/custom-models", {})[0], 403)
            st, body = req("/api/custom-models/sync-powertools", {}, token="tok-cc")
            self.assertEqual(st, 200)
            self.assertNotIn("sk-secret-api-key-0001", body)
            doc = json.loads(body)
            self.assertEqual(doc["sync"]["syncedProviders"], 1)
            self.assertGreaterEqual(doc["pools"]["counts"]["custom"], 2)
            # Without a live local gateway configured, stale catalog snapshot rows must not be listed.
            self.assertEqual(doc["pools"]["counts"]["localGateway"], 0)
            self.assertEqual(doc["catalogInfo"]["source"], "live-only")

            st, preview_body = req("/api/custom-models/preview-route", {}, token="tok-cc")
            self.assertEqual(st, 200)
            preview = json.loads(preview_body)
            self.assertIn("coding_implementer", preview["route"]["roles"])

        script = r'''
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
class Element {
  constructor(tagName) {
    this.tagName = tagName; this.attributes = new Set(); this.dataset = {};
    this.children = []; this.value = ''; this.checked = false; this.disabled = false;
    this.hidden = false; this.listeners = {}; this.classList = { toggle() {} }; this._text = '';
  }
  set textContent(v) { this._text = String(v); this.children = []; }
  get textContent() { return this._text + this.children.map(c => c.textContent ?? c).join(''); }
  append(...items) { this.children.push(...items); }
  replaceChildren(...items) { this._text = ''; this.children = items; }
  addEventListener(n, fn) { this.listeners[n] = fn; }
  setAttribute() {} focus() {}
  toggleAttribute(n, e) { e ? this.attributes.add(n) : this.attributes.delete(n); }
}
const elements = new Map();
const findById = (node, id) => {
  if (!node || typeof node !== 'object') return null;
  if (node.id === id) return node;
  for (const child of node.children || []) {
    const found = findById(child, id);
    if (found) return found;
  }
  return null;
};
const element = id => {
  if (!elements.has(id)) {
    for (const root of elements.values()) {
      const found = findById(root, id);
      if (found) { elements.set(id, found); return found; }
    }
    elements.set(id, new Element());
  }
  return elements.get(id);
};
const metrics = Object.fromEntries(['activeProjects','activeTurns','active','native','api','muse','waiting','unknown'].map(k => { const d = new Element('dd'); d.dataset.count = k; return [k, d]; }));
const context = vm.createContext({
  document: { getElementById: element, querySelectorAll: s => s === '[data-count]' ? Object.values(metrics) : [], createElement: t => new Element(t), addEventListener() {}, hidden: false },
  location: { hash: '#custom-models', origin: '' }, addEventListener() {}, URL,
  AbortSignal: { timeout() {} }, setTimeout() {}, clearTimeout() {},
  fetch: () => new Promise(() => {}),
});
context.window = context;
for (const name of ['component-update.js', 'app.js']) {
  vm.runInContext(fs.readFileSync(path.join(process.argv[1], name), 'utf8'), context);
}
vm.runInContext("state.ready = true; state.customModelsBusy = ''; state.reviewBusy = '';", context);
const run = code => vm.runInContext(code, context);
const flush = () => new Promise(r => setImmediate(r));
const response = (ok, payload) => ({ ok, status: ok ? 200 : 500, json: async () => payload });

(async () => {
  const html = fs.readFileSync(path.join(process.argv[1], 'index.html'), 'utf8');
  assert.match(html, /href="#custom-models"/);
  assert.match(html, /id="custom-provider-form"/);
  assert.match(html, /id="custom-split-form"/);
  context.docFixture = {
    store: {
      schemaVersion: 1,
      splitPolicy: { includeHostNative: true, defaultPool: 'auto', rolePools: { coding_implementer: 'custom', fast_worker: 'host-native' } },
      providers: [{ id: 'prov_pt', name: '蒙湫专用', source: 'powertools', protocol: 'openai', baseUrl: 'http://127.0.0.1:53153/v1', hasApiKey: true, enabled: true, models: ['gpt-6.2-astra'], modelMapping: {} }],
      customModels: [],
    },
    powertools: { available: true, providers: [{ id: 'prov_pt', name: '蒙湫专用' }] },
    pools: {
      custom: [{ id: 'gpt-6.2-astra', channel: 'custom:prov_pt', upstreamModel: 'gpt-6.2-astra', protocol: 'openai', executionTransport: 'http-api' }],
      localGateway: [{ id: 'gpt-6.1-sol', channel: 'local-gateway', upstreamModel: 'gpt-6.1-sol', protocol: 'openai-responses', executionTransport: 'http-api' }],
      hostNative: [{ id: 'host-native/flash', channel: 'host-native', upstreamModel: 'flash', protocol: 'host-subagent', executionTransport: 'host-subagent' }],
      counts: { custom: 1, localGateway: 1, hostNative: 1, localTotal: 2 },
    },
  };
  run("renderCustomModelsDoc(docFixture)");
  assert.match(element('custom-powertools-status').textContent, /蒙湫专用/);
  assert.match(element('custom-pool-summary').textContent, /自定义模型 1.*本机实时网关 1.*宿主原生 1/);
  assert.match(element('custom-provider-list').textContent, /蒙湫专用.*Powertools 同步/);
  assert.equal(element('custom-role-select-coding_implementer').value, 'custom');
  assert.equal(element('custom-role-select-fast_worker').value, 'host-native');

  const posts = [];
  element('component-token').value = 'tok-ui';
  context.fetch = async (url, options = {}) => {
    posts.push({ url, options });
    return response(true, { ...context.docFixture, sync: { syncedProviders: 1, syncedModels: 1 } });
  };
  element('custom-sync-powertools').listeners.click();
  await flush();
  assert.ok(posts.some(p => p.url === '/api/custom-models/sync-powertools'));

  // Inline test-provider and fetch-models buttons should use transient apiKey without saving it.
  element('custom-provider-id').value = 'manual-gw';
  element('custom-provider-name').value = 'Manual GW';
  element('custom-provider-protocol').value = 'openai';
  element('custom-provider-baseurl').value = 'http://127.0.0.1:18080/v1';
  element('custom-provider-apikey').value = 'sk-ephemeral-ui-secret-99';
  context.fetch = async (url, options = {}) => {
    posts.push({ url, options });
    if (url === '/api/custom-models/fetch-models') {
      return response(true, { ok: true, models: ['synced-model-a', 'synced-model-b'], modelMeta: { 'synced-model-a': { contextWindow: 200000 } }, message: 'ok 2' });
    }
    if (url === '/api/custom-models/test-provider') {
      return response(true, { ok: true, message: 'probe ok' });
    }
    if (url === '/api/custom-models') {
      return response(true, context.docFixture);
    }
    return response(true, {});
  };
  element('custom-provider-fetch').listeners.click();
  await flush();
  assert.match(element('custom-provider-models').value, /synced-model-a/);
  assert.match(element('custom-provider-test-result').textContent, /ok 2/);
  element('custom-provider-test').listeners.click();
  await flush();
  assert.match(element('custom-provider-test-result').textContent, /probe ok/);
  await run("submitCustomProvider({ preventDefault() {} })");
  const saveCall = posts.find(p => p.url === '/api/custom-models');
  assert.ok(saveCall);
  assert.ok(!saveCall.options.body.includes('sk-ephemeral-ui-secret-99'));
  assert.equal(element('custom-provider-apikey').value, '');

  // When save-secret checkbox is checked, config saves secret-free first, then posts /api/custom-models/provider-secret.
  posts.length = 0;
  element('custom-provider-id').value = 'manual-vault';
  element('custom-provider-name').value = 'Manual Vault';
  element('custom-provider-apikey').value = 'sk-persist-vault-secret-77';
  element('custom-provider-save-secret').checked = true;
  await run("submitCustomProvider({ preventDefault() {} })");
  const vaultConfigCall = posts.find(p => p.url === '/api/custom-models');
  const vaultSecretCall = posts.find(p => p.url === '/api/custom-models/provider-secret');
  assert.ok(vaultConfigCall);
  assert.ok(vaultSecretCall);
  assert.ok(!vaultConfigCall.options.body.includes('sk-persist-vault-secret-77'));
  assert.equal(JSON.parse(vaultSecretCall.options.body).providerId, 'manual-vault');
  assert.equal(JSON.parse(vaultSecretCall.options.body).apiKey, 'sk-persist-vault-secret-77');
  assert.equal(element('custom-provider-apikey').value, '');
})();
'''
        proc = subprocess.run(["node", "-e", script, str(ROOT / "control-center")], capture_output=True, text=True, encoding="utf-8", check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

    def test_fetch_models_and_test_provider_never_persist_transient_key(self):
        srv_up = http.server.HTTPServer(("127.0.0.1", 0), MockCustomProtocolHandler)
        srv_up.calls = []
        srv_up.required_token = "sk-transient-only-token-8888"
        up_port = srv_up.server_address[1]
        th_up = threading.Thread(target=srv_up.serve_forever, daemon=True)
        th_up.start()
        self.addCleanup(th_up.join, 2)
        self.addCleanup(srv_up.server_close)
        self.addCleanup(srv_up.shutdown)

        base_url = f"http://127.0.0.1:{up_port}/v1"
        with mock.patch.dict(os.environ, CODING_HUB_STATE_DIR=str(self.state), AGY_POWERTOOLS_DATA_DIR=str(self.root)):
            hub = control_center.HubServer(("127.0.0.1", 0), "tok-test-api")
            hub_port = hub.server_address[1]
            th_hub = threading.Thread(target=hub.serve_forever, daemon=True)
            th_hub.start()
            self.addCleanup(th_hub.join, 2)
            self.addCleanup(hub.server_close)
            self.addCleanup(hub.shutdown)

            def post(path, payload):
                req = Request(
                    f"http://127.0.0.1:{hub_port}{path}",
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json", "X-Coding-Hub-Token": "tok-test-api"},
                    method="POST",
                )
                with urlopen(req, timeout=8) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))

            st, bad = post("/api/custom-models/fetch-models", {
                "protocol": "openai",
                "baseUrl": base_url,
                "apiKey": "sk-wrong-key-9999",
            })
            self.assertEqual(st, 200)
            self.assertFalse(bad["ok"])
            self.assertEqual(bad["httpStatus"], 401)
            self.assertNotIn("sk-wrong-key-9999", json.dumps(bad))

            st, synced = post("/api/custom-models/fetch-models", {
                "protocol": "openai",
                "baseUrl": base_url,
                "apiKey": "sk-transient-only-token-8888",
            })
            self.assertEqual(st, 200)
            self.assertTrue(synced["ok"])
            self.assertIn("upstream-sync-coder", synced["models"])
            self.assertEqual(synced["modelMeta"]["upstream-sync-coder"]["contextWindow"], 200000)

            st, tested = post("/api/custom-models/test-provider", {
                "protocol": "openai",
                "baseUrl": base_url,
                "apiKey": "sk-transient-only-token-8888",
            })
            self.assertEqual(st, 200)
            self.assertTrue(tested["ok"])
            self.assertTrue(tested["inferenceOk"])
            self.assertNotIn("sk-transient-only-token-8888", json.dumps(tested))
            self.assertFalse((self.state / custom_models.STORE_FILE).exists())

    def test_provider_error_detail_redacts_secrets_and_reports_probe_stage(self):
        class ProbeFailHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/v1/models":
                    raw = json.dumps({
                        "data": [{"id": "codex-auto-review"}, {"id": "gpt-6.2-astra"}]
                    }).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                self.send_response(404)
                self.end_headers()

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                raw = json.dumps({
                    "error": {
                        "code": "server_error",
                        "message": "Use /v1/responses instead for user@example.com with sk-secret-inline-9999",
                    }
                }).encode("utf-8")
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, format, *args):
                pass

        srv = http.server.HTTPServer(("127.0.0.1", 0), ProbeFailHandler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        self.addCleanup(th.join, 2)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        with mock.patch.dict(os.environ, CODING_HUB_STATE_DIR=str(self.state), AGY_POWERTOOLS_DATA_DIR=str(self.root)):
            res = custom_models.test_provider_connection(
                self.state,
                {
                    "protocol": "openai",
                    "baseUrl": f"http://127.0.0.1:{port}/v1",
                    "apiKey": "sk-secret-inline-9999",
                },
            )
            self.assertFalse(res["ok"])
            self.assertTrue(res["modelsOk"])
            self.assertEqual(res["modelsCount"], 2)
            self.assertEqual(res["testedModel"], "gpt-6.2-astra")
            self.assertEqual(res["endpoint"], "/chat/completions")
            self.assertIn("目录 /models 已连通", res["error"])
            self.assertIn("Use /v1/responses instead", res["error"])
            self.assertIn("OpenAI Responses (/responses)", res["error"])
            self.assertNotIn("user@example.com", res["error"])
            self.assertNotIn("sk-secret-inline-9999", res["error"])

    def test_probe_prioritizes_flagship_and_retries_next_candidate_on_model_error(self):
        called_models = []

        class SelectiveResponsesHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/v1/models":
                    raw = json.dumps({
                        "data": [
                            {"id": "hy4-preview-f"},
                            {"id": "gpt-6.2-astra"},
                            {"id": "deepseek-v4-pro"},
                        ]
                    }).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                self.send_response(404)
                self.end_headers()

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
                model_id = body.get("model")
                called_models.append((self.path, model_id))
                if self.path == "/v1/responses" and model_id == "deepseek-v4-pro":
                    raw = json.dumps({"status": "completed", "output_text": "OK"}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                raw = json.dumps({"error": {"code": "server_error", "message": f"model [{model_id}] service info not found"}}).encode("utf-8")
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, format, *args):
                pass

        srv = http.server.HTTPServer(("127.0.0.1", 0), SelectiveResponsesHandler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        self.addCleanup(th.join, 2)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        with mock.patch.dict(os.environ, CODING_HUB_STATE_DIR=str(self.state), AGY_POWERTOOLS_DATA_DIR=str(self.root)):
            res = custom_models.test_provider_connection(
                self.state,
                {
                    "protocol": "openai-responses",
                    "baseUrl": f"http://127.0.0.1:{port}/v1",
                    "apiKey": "sk-test-multi-1234",
                },
            )
            self.assertTrue(res["ok"])
            self.assertTrue(res["inferenceOk"])
            self.assertEqual(res["testedModel"], "deepseek-v4-pro")
            self.assertEqual(called_models, [("/v1/responses", "gpt-6.2-astra"), ("/v1/responses", "deepseek-v4-pro")])

    def test_validate_enabled_null_sync_manual_collision_and_health_summary_counts(self):
        import pool_quota

        # P1 #6: explicit enabled=None must normalize cleanly to True.
        prov = custom_models.validate_provider({
            "id": "prov-null-enabled",
            "protocol": "openai",
            "baseUrl": "http://127.0.0.1:18080/v1",
            "enabled": None,
            "models": ["m1"],
        })
        self.assertTrue(prov["enabled"])

        # P0 #3: sync_powertools must merge rather than crash when a manual entry shares the same case-insensitive ID.
        pt_file = self.root / "providers-collision.json"
        pt_file.write_text(json.dumps({
            "providers": [{
                "id": "pt-acme",
                "name": "Acme PT",
                "protocol": "openai",
                "baseUrl": "http://127.0.0.1:18080/v1",
                "apiKey": "sk-pt-secret-99999",
                "models": ["m-pt"],
            }]
        }), encoding="utf-8")
        custom_models.save_store(self.state, {
            "schemaVersion": 1,
            "providers": [{
                "id": "PT-ACME",
                "name": "Edited PT",
                "source": "manual",
                "protocol": "openai",
                "baseUrl": "http://127.0.0.1:18080/v1",
                "enabled": False,
                "models": ["m-pt"],
                "modelMapping": {"alias-pt": "m-pt"},
            }],
            "customModels": [
                {"id": "extra-1", "providerId": "PT-ACME", "enabled": True},
            ],
        })
        synced, _ = custom_models.sync_powertools(self.state, powertools_path=pt_file)
        self.assertEqual(len(synced["providers"]), 1)
        self.assertEqual(synced["providers"][0]["source"], "powertools")
        self.assertFalse(synced["providers"][0]["enabled"])
        self.assertEqual(synced["providers"][0]["modelMapping"], {"alias-pt": "m-pt"})

        # P2 #11: deduplicate overlapping model/mapping names and count enabled customModels.
        summary = pool_quota.build_custom_pool_health_summary({
            "providers": [{
                "id": "p1",
                "enabled": True,
                "models": ["m1", "m2"],
                "modelMapping": {"m1": "upstream-m1", "m-alias": "m2"},
            }],
            "customModels": [{"id": "standalone-m", "providerId": "p1", "enabled": True}],
        }, None)
        self.assertEqual(summary["enabledModels"], 4)

    def test_live_route_skips_unconfigured_local_gateway_and_uses_custom_and_host_native(self):
        codex_home = self.root / "codex_no_gw"
        codex_home.mkdir()
        (codex_home / "config.toml").write_text('model_provider = "openai"\n', encoding="utf-8")
        (codex_home / "cockpit-model-catalog.json").write_text(
            json.dumps({"models": [{"id": "deepseek-v4-pro", "context_window": 256000, "supports_tools": True}]}),
            encoding="utf-8",
        )
        custom_models.save_store(self.state, {
            "schemaVersion": 1,
            "splitPolicy": {"includeHostNative": True, "defaultPool": "auto", "rolePools": {}},
            "providers": [{
                "id": "api",
                "name": "Custom API",
                "source": "manual",
                "protocol": "openai",
                "baseUrl": "http://127.0.0.1:18080/v1",
                "enabled": True,
                "models": ["gpt-6.1-sol", "deepseek-v4-pro"],
            }],
            "customModels": [],
        })
        env = os.environ.copy()
        env["CODING_HUB_STATE_DIR"] = str(self.state)
        env["CODEX_HOME"] = str(codex_home)
        env["HOME"] = str(self.root / "empty_home")
        env["USERPROFILE"] = str(self.root / "empty_home")
        out_path = self.root / "live_route.json"
        code = router.main([
            "route", "--dry-run", "--format", "json", "--output", str(out_path), "--quiet",
        ]) if False else None
        del code
        proc = subprocess.run(
            [sys.executable, "-B", str(SCRIPTS / "model-router.py"), "route", "--dry-run", "--format", "json"],
            capture_output=True, text=True, encoding="utf-8", env=env, timeout=20, check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        doc = json.loads(proc.stdout)
        self.assertEqual(doc["pools"]["localGateway"], 0)
        self.assertEqual(doc["roles"]["coding_implementer"]["selected"]["pool"], "custom")
        self.assertIn(
            doc["roles"]["coding_reviewer"]["selected"]["channel"],
            {"custom:api", "host-native"},
        )

    def test_local_encrypted_vault_persists_secret_outside_store_and_executes_without_env(self):
        srv_up = http.server.HTTPServer(("127.0.0.1", 0), MockCustomProtocolHandler)
        srv_up.calls = []
        srv_up.required_token = "sk-vault-cross-host-2026"
        up_port = srv_up.server_address[1]
        th_up = threading.Thread(target=srv_up.serve_forever, daemon=True)
        th_up.start()
        self.addCleanup(th_up.join, 2)
        self.addCleanup(srv_up.server_close)
        self.addCleanup(srv_up.shutdown)

        base_url = f"http://127.0.0.1:{up_port}/v1"
        saved = custom_models.save_store(self.state, {
            "schemaVersion": 1,
            "splitPolicy": {"includeHostNative": True, "defaultPool": "custom", "rolePools": {}},
            "providers": [{
                "id": "api-vault",
                "name": "Local Vault Pool",
                "source": "manual",
                "protocol": "openai",
                "baseUrl": base_url,
                "enabled": True,
                "models": ["gpt-6.2-astra", "upstream-sync-coder"],
            }],
            "customModels": [],
        })
        doc_before = custom_models.document(self.state, store=saved)
        self.assertFalse(doc_before["store"]["providers"][0]["hasLocalSecret"])
        self.assertFalse(doc_before["store"]["providers"][0]["hasApiKey"])

        # Saving via vault stores DPAPI/0600 encrypted blob only in SECRETS_FILE, never in custom-models.json.
        self.assertTrue(custom_models.save_provider_secret(self.state, "api-vault", "sk-vault-cross-host-2026"))
        raw_store = (self.state / custom_models.STORE_FILE).read_text(encoding="utf-8")
        raw_secrets = (self.state / custom_models.SECRETS_FILE).read_text(encoding="utf-8")
        self.assertNotIn("sk-vault-cross-host-2026", raw_store)
        self.assertNotIn("sk-vault-cross-host-2026", raw_secrets)
        parsed_secrets = json.loads(raw_secrets)
        expected_prefix = "dpapi:" if os.name == "nt" else "posix0600:"
        self.assertTrue(parsed_secrets["secrets"]["api-vault"].startswith(expected_prefix))

        doc_after = custom_models.document(self.state)
        self.assertNotIn("sk-vault-cross-host-2026", json.dumps(doc_after, ensure_ascii=False))
        prov_after = doc_after["store"]["providers"][0]
        self.assertTrue(prov_after["hasLocalSecret"])
        self.assertTrue(prov_after["hasApiKey"])
        self.assertEqual(prov_after["credentialSource"], "local-vault")

        # Connection test + live execution work without env vars or Powertools.
        test_res = custom_models.test_provider_connection(self.state, {"providerId": "api-vault"})
        self.assertTrue(test_res["ok"], test_res)
        self.assertTrue(test_res["inferenceOk"], test_res)
        self.assertEqual(test_res["credentialSource"], "local-vault")

        text, issue, _, _ = custom_models.execute_custom_provider_call(
            saved["providers"][0],
            upstream_model="upstream-sync-coder",
            prompt="hello vault",
            max_output_tokens=64,
            reasoning_effort=None,
            timeout=5.0,
            router_module=router,
            state_dir=self.state,
        )
        self.assertIsNone(issue)
        self.assertTrue(text)

        # Deleting the provider from custom-models.json prunes its encrypted secret automatically.
        custom_models.save_store(self.state, custom_models.default_store())
        self.assertFalse(custom_models.has_saved_secret(self.state, "api-vault"))
        self.assertFalse((self.state / custom_models.SECRETS_FILE).exists())

    def test_custom_only_execute_skips_phantom_catalog_and_persists_400_health(self):
        called_models: list[str] = []

        class SplitCompatHandler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                if self.path == "/v1/chat/completions":
                    length = int(self.headers.get("Content-Length") or "0")
                    body = json.loads(self.rfile.read(length).decode("utf-8"))
                    mid = body.get("model")
                    called_models.append(mid)
                    if mid == "gpt-6.2-astra":
                        raw = json.dumps({"error": {"message": "The 'gpt-6.2-astra' model is not supported"}}).encode("utf-8")
                        self.send_response(400)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(raw)))
                        self.end_headers()
                        self.wfile.write(raw)
                        return
                    raw = json.dumps({
                        "model": mid,
                        "choices": [{"message": {"content": "COMPAT_OK"}, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 8, "completion_tokens": 2, "total_tokens": 10},
                    }).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                self.send_response(404)
                self.end_headers()

            def log_message(self, format, *args):
                return

        srv = http.server.HTTPServer(("127.0.0.1", 0), SplitCompatHandler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        self.addCleanup(th.join, 2)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        codex_home = self.root / "codex_phantom"
        codex_home.mkdir()
        (codex_home / "config.toml").write_text('model_provider = "openai"\n', encoding="utf-8")
        # Phantom catalog snapshot entry shares the same gpt-6.2-astra name as the custom model.
        (codex_home / "model-catalog-snapshot.json").write_text(
            json.dumps({"models": [{"id": "gpt-6.2-astra", "context_window": 272000, "supports_tools": True}]}),
            encoding="utf-8",
        )
        proj = self.root / "proj_compat"
        proj.mkdir()
        custom_models.save_store(self.state, {
            "schemaVersion": 1,
            "splitPolicy": {"includeHostNative": False, "defaultPool": "auto", "rolePools": {}},
            "providers": [{
                "id": "api",
                "name": "Compat API",
                "source": "manual",
                "protocol": "openai",
                "baseUrl": f"http://127.0.0.1:{port}/v1",
                "enabled": True,
                "models": ["gpt-6.2-astra", "deepseek-v4-pro"],
            }],
            "customModels": [],
        })
        self.assertTrue(custom_models.save_provider_secret(self.state, "api", "sk-compat-123"))

        env = os.environ.copy()
        env["CODING_HUB_STATE_DIR"] = str(self.state)
        env["CODEX_HOME"] = str(codex_home)
        env["HOME"] = str(self.root / "empty_home")
        env["USERPROFILE"] = str(self.root / "empty_home")

        # First execution tries gpt-6.2-astra (400), skips phantom 127.0.0.1:1 duplicate, and hits deepseek-v4-pro directly.
        p1 = subprocess.run(
            [
                sys.executable, "-B", str(SCRIPTS / "model-router.py"), "execute",
                "--role", "coding_implementer", "--prompt", "OK", "--project", str(proj), "--task-id", "compat1",
            ],
            capture_output=True, text=True, encoding="utf-8", env=env, timeout=20, check=False,
        )
        self.assertEqual(p1.returncode, 0, p1.stderr or p1.stdout)
        res1 = json.loads(p1.stdout)
        self.assertEqual([a["model"] for a in res1["attempts"]], ["gpt-6.2-astra", "deepseek-v4-pro"])
        self.assertEqual([a["provider"] for a in res1["attempts"]], ["api", "api"])
        self.assertTrue((self.state / "router-health.json").is_file())

        # Second execution reads persisted 400 incompatibility and picks deepseek-v4-pro on attempt 1.
        called_models.clear()
        p2 = subprocess.run(
            [
                sys.executable, "-B", str(SCRIPTS / "model-router.py"), "execute",
                "--role", "coding_implementer", "--prompt", "OK", "--project", str(proj), "--task-id", "compat2",
            ],
            capture_output=True, text=True, encoding="utf-8", env=env, timeout=20, check=False,
        )
        self.assertEqual(p2.returncode, 0, p2.stderr or p2.stdout)
        res2 = json.loads(p2.stdout)
        self.assertEqual([a["model"] for a in res2["attempts"]], ["deepseek-v4-pro"])
        self.assertEqual(called_models, ["deepseek-v4-pro"])

    def test_split_policy_force_routing_default_and_toggle(self):
        defaults = custom_models.default_split_policy()
        self.assertTrue(defaults["forceRouting"])
        self.assertEqual(defaults["forceRoutingMode"], "light")

        validated_default = custom_models.validate_split_policy({})
        self.assertTrue(validated_default["forceRouting"])
        self.assertEqual(validated_default["forceRoutingMode"], "light")

        validated_off = custom_models.validate_split_policy({"forceRouting": False})
        self.assertFalse(validated_off["forceRouting"])
        self.assertEqual(validated_off["forceRoutingMode"], "off")

        validated_strict = custom_models.validate_split_policy({"forceRoutingMode": "strict"})
        self.assertTrue(validated_strict["forceRouting"])
        self.assertEqual(validated_strict["forceRoutingMode"], "strict")

        validated_mode_off = custom_models.validate_split_policy({"forceRouting": True, "forceRoutingMode": "off"})
        self.assertFalse(validated_mode_off["forceRouting"])
        self.assertEqual(validated_mode_off["forceRoutingMode"], "off")

        with self.assertRaises(ValueError):
            custom_models.validate_split_policy({"forceRouting": "yes"})
        with self.assertRaises(ValueError):
            custom_models.validate_split_policy({"forceRoutingMode": "invalid"})


if __name__ == "__main__":
    unittest.main()
