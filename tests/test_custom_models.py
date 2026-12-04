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
        if self.path == "/v1/models":
            self._send(200, {"data": [{"id": "local-gateway-model", "context_window": 256000, "supports_tools": True}]})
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
        self.assertIn("host-native/pro", merged)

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
        self.assertEqual(doc["roles"]["fast_worker"]["selected"]["model"], "host-native/flash_lite")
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
  assert.match(element('custom-pool-summary').textContent, /自定义模型 1.*本机网关 1.*宿主自有 1/);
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
})();
'''
        proc = subprocess.run(["node", "-e", script, str(ROOT / "control-center")], capture_output=True, text=True, encoding="utf-8", check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)


if __name__ == "__main__":
    unittest.main()
