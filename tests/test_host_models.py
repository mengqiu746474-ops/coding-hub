import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock
from urllib.request import Request, urlopen


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills" / "task-model-routing" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import control_center
import custom_models
import host_models
import review_settings


class HostModelsDiscoveryTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = self.root / "state"
        self.state.mkdir()

    def test_discovers_workbuddy_codex_pi_and_claude_code_without_secrets(self):
        wb_dir = self.root / "wb"
        wb_dir.mkdir()
        (wb_dir / "models.json").write_text(
            json.dumps([
                {
                    "id": "gpt-6.1-sol",
                    "name": "gpt-6.1-sol",
                    "vendor": "Custom",
                    "url": "https://secret-wb-host.invalid/v1",
                    "apiKey": "sk-wb-secret-9999999999",
                    "supportsToolCall": True,
                    "supportsImages": True,
                    "supportsReasoning": True,
                    "reasoning": {"supportedEfforts": ["medium", "high"]},
                },
                {
                    "id": "sk-wb-secret-9999999999",
                    "name": "bad-id",
                    "apiKey": "sk-wb-secret-9999999999",
                },
            ]),
            encoding="utf-8",
        )
        wb_db = sqlite3.connect(wb_dir / "workbuddy.db")
        wb_db.execute(
            "CREATE TABLE sessions (id TEXT, transport TEXT, deleted_at INT, visibility TEXT, model TEXT, last_activity_at INT, updated_at INT)"
        )
        wb_db.execute(
            "INSERT INTO sessions VALUES ('s1', 'local', NULL, 'PUBLIC', 'hy4std', 200, 200)"
        )
        wb_db.execute(
            "INSERT INTO sessions VALUES ('s2', 'local', NULL, 'PUBLIC', 'custom-local:gpt-6.1-sol', 210, 210)"
        )
        wb_db.execute(
            "INSERT INTO sessions VALUES ('s3', 'local', NULL, 'PRIVATE', 'private-secret-model', 220, 220)"
        )
        wb_db.commit()
        wb_db.close()

        codex_dir = self.root / "codex"
        codex_dir.mkdir()
        (codex_dir / "auth.json").write_text(
            json.dumps({"OPENAI_API_KEY": "sk-codex-secret-888888"}),
            encoding="utf-8",
        )
        (codex_dir / "config.toml").write_text(
            'model = "gpt-6.1-sol"\nmodel_provider = "openai"\nmodel_reasoning_effort = "ultra"\n',
            encoding="utf-8",
        )
        (codex_dir / "models_cache.json").write_text(
            json.dumps({
                "models": [
                    {
                        "slug": "gpt-6.2-sol",
                        "display_name": "GPT-6.2-Sol",
                        "visibility": "list",
                        "context_window": 500000,
                        "input_modalities": ["text", "image"],
                        "supported_reasoning_levels": [{"effort": "medium"}, {"effort": "high"}],
                    },
                    {
                        "slug": "gpt-6.1-sol",
                        "display_name": "GPT-6.1-Sol",
                        "visibility": "list",
                        "context_window": 500000,
                    },
                    {
                        "slug": "hidden-internal-model",
                        "display_name": "Hidden",
                        "visibility": "hide",
                        "context_window": 128000,
                    },
                ]
            }),
            encoding="utf-8",
        )

        pi_dir = self.root / "pi-agent"
        pi_dir.mkdir()
        (pi_dir / "settings.json").write_text(
            json.dumps({
                "defaultProvider": "ollama",
                "defaultModel": "ollama/qwen2.5-coder:32b",
                "defaultThinkingLevel": "medium",
            }),
            encoding="utf-8",
        )
        (pi_dir / "models.json").write_text(
            json.dumps({
                "providers": {
                    "ollama": {
                        "baseUrl": "http://127.0.0.1:11434/v1",
                        "api": "openai-completions",
                        "apiKey": "sk-pi-secret-777777",
                        "models": [
                            {
                                "id": "qwen2.5-coder:32b",
                                "name": "Qwen2.5 Coder 32B",
                                "contextWindow": 65536,
                                "maxTokens": 16384,
                                "reasoning": True,
                            }
                        ],
                    }
                }
            }),
            encoding="utf-8",
        )

        cc_dir = self.root / "claude"
        cc_dir.mkdir()
        (cc_dir / "settings.json").write_text(
            json.dumps({
                "model": "sonnet",
                "availableModels": ["sonnet", "opus"],
                "env": {
                    "ANTHROPIC_API_KEY": "sk-ant-secret-666666",
                    "ANTHROPIC_DEFAULT_SONNET_MODEL": "claude-sonnet-5-5-custom",
                },
            }),
            encoding="utf-8",
        )

        with mock.patch.dict(
            os.environ,
            {
                "CODING_HUB_STATE_DIR": str(self.state),
                "WORKBUDDY_CONFIG_DIR": str(wb_dir),
                "CODEX_HOME": str(codex_dir),
                "PI_CODING_AGENT_DIR": str(pi_dir),
                "CLAUDE_CONFIG_DIR": str(cc_dir),
            },
        ):
            doc = host_models.discover_all(state_dir=self.state)

        serialized = json.dumps(doc, ensure_ascii=False)
        for forbidden in (
            "secret-wb-host.invalid",
            "sk-wb-secret-9999999999",
            "sk-codex-secret-888888",
            "sk-pi-secret-777777",
            "sk-ant-secret-666666",
            "private-secret-model",
            "hidden-internal-model",
        ):
            self.assertNotIn(forbidden, serialized)

        by_host = {h["host"]: h for h in doc["hosts"]}
        self.assertEqual(by_host["antigravity"]["modelCount"], 6)
        self.assertEqual(
            {m["upstreamModel"] for m in by_host["workbuddy"]["models"]},
            {"gpt-6.1-sol", "hy4std"},
        )
        self.assertEqual(
            {m["upstreamModel"] for m in by_host["codex"]["models"]},
            {"gpt-6.2-sol", "gpt-6.1-sol"},
        )
        self.assertTrue(
            next(m for m in by_host["codex"]["models"] if m["upstreamModel"] == "gpt-6.1-sol")["isDefault"]
        )
        self.assertEqual(
            {m["id"] for m in by_host["pi"]["models"]},
            {"host-native/pi/ollama/qwen2.5-coder:32b"},
        )
        self.assertEqual(
            {m["upstreamModel"] for m in by_host["claude-code"]["models"]},
            {"sonnet", "opus", "claude-sonnet-5-5-custom"},
        )

    def test_uninstalled_hosts_report_honestly_without_fake_models(self):
        missing_pi = self.root / "missing-pi"
        missing_cc = self.root / "missing-cc"
        with (
            mock.patch.dict(
                os.environ,
                {
                    "CODING_HUB_STATE_DIR": str(self.state),
                    "PI_CODING_AGENT_DIR": str(missing_pi),
                    "CLAUDE_CONFIG_DIR": str(missing_cc),
                },
            ),
            mock.patch("host_models.shutil.which", return_value=None),
            mock.patch("host_models._find_claude_binary", return_value=None),
        ):
            doc = host_models.discover_all(state_dir=self.state)
        by_host = {h["host"]: h for h in doc["hosts"]}
        self.assertFalse(by_host["pi"]["installed"])
        self.assertEqual(by_host["pi"]["models"], [])
        self.assertFalse(by_host["claude-code"]["installed"])
        self.assertEqual(by_host["claude-code"]["models"], [])

    def test_control_center_and_review_settings_expose_all_host_models_and_ui_labels(self):
        wb_dir = self.root / "wb-ui"
        wb_dir.mkdir()
        (wb_dir / "models.json").write_text(
            json.dumps([{"id": "wb-local-coder", "name": "WB Local Coder", "vendor": "Custom"}]),
            encoding="utf-8",
        )
        pi_dir = self.root / "pi-ui"
        pi_dir.mkdir()
        (pi_dir / "models.json").write_text(
            json.dumps({
                "providers": {
                    "lmstudio": {
                        "models": [{"id": "qwen3-32b", "name": "Qwen3 32B", "contextWindow": 256000}]
                    }
                }
            }),
            encoding="utf-8",
        )
        (pi_dir / "settings.json").write_text(
            json.dumps({"defaultProvider": "lmstudio", "defaultModel": "qwen3-32b"}),
            encoding="utf-8",
        )
        pt_dir = self.root / "pt"
        pt_dir.mkdir()
        (pt_dir / "quota-samples.json").write_text(
            json.dumps([
                {"id": "acct::gemini-5h", "active": True, "checkpoints": [{"fraction": 0.43}]},
                {"id": "acct::gemini-weekly", "active": True, "checkpoints": [{"fraction": 0.86}]},
                {"id": "acct::3p-5h", "active": True, "checkpoints": [{"fraction": 0.72}]},
            ]),
            encoding="utf-8",
        )

        # 1. Under Antigravity (even with WB and Pi present on disk), only Antigravity models + live plan quota show up.
        with mock.patch.dict(
            os.environ,
            {
                "CODING_HUB_STATE_DIR": str(self.state),
                "AGY_POWERTOOLS_DATA_DIR": str(pt_dir),
                "CODEX_HOME": str(self.root / "codex-empty"),
                "WORKBUDDY_CONFIG_DIR": str(wb_dir),
                "PI_CODING_AGENT_DIR": str(pi_dir),
                "CLAUDE_CONFIG_DIR": str(self.root / "claude-empty"),
                "CODING_HUB_HOST": "antigravity",
            },
        ):
            srv = control_center.HubServer(("127.0.0.1", 0), "tok-host")
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            self.addCleanup(t.join, 2)
            self.addCleanup(srv.server_close)
            self.addCleanup(srv.shutdown)

            with urlopen(Request(f"http://127.0.0.1:{port}/api/custom-models"), timeout=5) as resp:
                agy_cm_doc = json.loads(resp.read().decode("utf-8"))
            with urlopen(Request(f"http://127.0.0.1:{port}/api/host-models"), timeout=5) as resp:
                hm_doc = json.loads(resp.read().decode("utf-8"))
            agy_refreshed = review_settings.refresh(self.state)

        agy_native_ids = {m["id"] for m in agy_cm_doc["pools"]["hostNative"]}
        self.assertEqual(len(agy_native_ids), 6)
        self.assertIn("host-native/gemini-4-hydrogen", agy_native_ids)
        self.assertNotIn("host-native/workbuddy/wb-local-coder", agy_native_ids)
        self.assertNotIn("host-native/pi/lmstudio/qwen3-32b", agy_native_ids)
        self.assertEqual(agy_cm_doc["hostModels"]["currentHost"], "antigravity")
        self.assertEqual(agy_cm_doc["quotaSummary"]["hostNative"]["minPct"], 43)
        self.assertEqual(len(hm_doc["hosts"]), 5)
        self.assertNotIn("host-native/workbuddy/wb-local-coder", {m["id"] for m in agy_refreshed["models"]})

        # 2. Auto-switches cleanly when the active host environment is Pi (without mixing Antigravity/WB).
        with mock.patch.dict(
            os.environ,
            {
                "CODING_HUB_STATE_DIR": str(self.state),
                "CODEX_HOME": str(self.root / "codex-empty"),
                "WORKBUDDY_CONFIG_DIR": str(wb_dir),
                "PI_CODING_AGENT_DIR": str(pi_dir),
                "CLAUDE_CONFIG_DIR": str(self.root / "claude-empty"),
                "CODING_HUB_HOST": "pi",
            },
        ):
            with urlopen(Request(f"http://127.0.0.1:{port}/api/custom-models"), timeout=5) as resp:
                pi_cm_doc = json.loads(resp.read().decode("utf-8"))
            pi_refreshed = review_settings.refresh(self.state)

        self.assertEqual({m["id"] for m in pi_cm_doc["pools"]["hostNative"]}, {"host-native/pi/lmstudio/qwen3-32b"})
        self.assertEqual(pi_cm_doc["hostModels"]["currentHost"], "pi")
        pi_rev = {m["id"]: m for m in pi_refreshed["models"]}
        self.assertIn("host-native/pi/lmstudio/qwen3-32b", pi_rev)
        self.assertTrue(pi_rev["host-native/pi/lmstudio/qwen3-32b"]["eligible"])

        js_check = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
class Element {
  constructor(tagName) {
    this.tagName = tagName; this.attributes = new Set(); this.dataset = {};
    this.children = []; this.value = ''; this.checked = false; this.disabled = false;
    this.hidden = false; this.listeners = {}; this.classList = { toggle() {} }; this._text = '';
    this.style = {};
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
const element = id => {
  if (!elements.has(id)) elements.set(id, new Element('div'));
  return elements.get(id);
};
const context = vm.createContext({
  document: { getElementById: element, querySelectorAll: () => [], createElement: t => new Element(t), addEventListener() {}, hidden: false },
  location: { hash: '#custom-models' }, addEventListener() {}, URL,
  AbortSignal: { timeout() {} }, setTimeout() {}, clearTimeout() {},
  fetch: () => new Promise(() => {}),
});
context.window = context;
for (const name of ['component-update.js', 'app.js']) {
  vm.runInContext(fs.readFileSync(path.join(process.argv[1], name), 'utf8'), context);
}
context.agyDoc = JSON.parse(process.argv[2]);
vm.runInContext('renderCustomModelsDoc(agyDoc)', context);
assert.equal(element('custom-host-models-summary').hidden, false);
assert.match(element('custom-host-models-summary').textContent, /本地套餐与额度 · Antigravity/);
assert.match(element('custom-host-models-summary').textContent, /5h\s*43%/);
assert.doesNotMatch(element('custom-host-models-summary').textContent, /WorkBuddy/);
assert.doesNotMatch(element('custom-host-models-summary').textContent, /未安装 \/ 未配置/);
context.piDoc = JSON.parse(process.argv[3]);
vm.runInContext('renderCustomModelsDoc(piDoc)', context);
assert.match(element('custom-host-models-summary').textContent, /本地套餐与额度 · Pi/);
assert.match(element('custom-host-models-summary').textContent, /qwen3-32b/);
assert.equal(vm.runInContext("reviewModelPoolTag({id:'host-native/codex/gpt-6.2-sol',channel:'host-native'})", context), 'Codex 本地');
assert.equal(vm.runInContext("reviewModelPoolTag({id:'host-native/claude-code/sonnet',channel:'host-native'})", context), 'Claude Code 本地');
"""
        proc = subprocess.run(
            [
                "node",
                "-e",
                js_check,
                str(ROOT / "control-center"),
                json.dumps(agy_cm_doc, ensure_ascii=False),
                json.dumps(pi_cm_doc, ensure_ascii=False),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)

    def test_workbuddy_dict_models_safe_ids_and_pool_quota_isolation(self):
        import pool_quota

        # P0 #2 + P1 #5: dict-format models.json & legitimate dashed model IDs must work cleanly.
        wb_dir = self.root / "wb-dict"
        wb_dir.mkdir()
        (wb_dir / "models.json").write_text(
            json.dumps({
                "providers": {
                    "customgw": {
                        "name": "Local Proxy",
                        "models": [
                            {"id": "task-12345678", "name": "Task Model", "reasoning": True},
                            {"id": "desk-abcdefgh", "name": "Desk Model"},
                            {"id": "flask-12345678", "name": "Flask Model"},
                        ],
                    }
                }
            }),
            encoding="utf-8",
        )
        with mock.patch.dict(os.environ, CODING_HUB_STATE_DIR=str(self.state), WORKBUDDY_CONFIG_DIR=str(wb_dir)):
            doc = host_models.discover_all(state_dir=self.state)
        wb_models = {m["upstreamModel"] for m in next(h for h in doc["hosts"] if h["host"] == "workbuddy")["models"]}
        self.assertEqual(wb_models, {"task-12345678", "desk-abcdefgh", "flask-12345678"})
        self.assertIsNone(host_models.safe_model_id("sk-wb-secret-9999999"))

        # P0 #1: remote third-party gateway URL must never be probed or receive auth headers, and unreachable errors negative-cache.
        with mock.patch("urllib.request.urlopen", side_effect=AssertionError("non-loopback gateway must not be probed")):
            remote = pool_quota.read_local_gateway_health(
                base_url="https://api.thirdparty-provider.example/v1",
                token="sk-secret-do-not-leak",
                offline=False,
                state_dir=self.state,
            )
        self.assertEqual(remote["status"], "non-loopback-skipped")
        self.assertFalse(remote["available"])

        with mock.patch("pool_quota._http_get_json", return_value=(None, None, "连接拒绝")) as mocked_http:
            first_fail = pool_quota.read_local_gateway_health(
                base_url="http://127.0.0.1:18999/v1",
                offline=False,
                state_dir=self.state,
            )
            cached_fail = pool_quota.read_local_gateway_health(
                base_url="http://127.0.0.1:18999/v1",
                offline=False,
                state_dir=self.state,
            )
        self.assertEqual(first_fail["status"], "unreachable")
        self.assertEqual(cached_fail["source"], "gateway-cache")
        mocked_http.assert_called_once()

        # P1 #4: critical Antigravity quota must not penalize non-Antigravity host models.
        quota_ctx = {
            "hostNative": {
                "available": True,
                "groups": {
                    "gemini": {"group": "gemini", "displayTone": "critical", "effectivePct": 0, "weeklyTight": True},
                    "3p": {"group": "3p", "displayTone": "critical", "effectivePct": 0, "weeklyTight": True},
                },
            }
        }
        for other_id in (
            "host-native/codex/gpt-6.2-sol",
            "host-native/workbuddy/gpt-6.1-sol",
            "host-native/pi/ollama/qwen3-32b",
            "host-native/claude-code/sonnet",
        ):
            ev = pool_quota.evaluate_model_quota(
                model_name=other_id, pool="local", channel="host-native", quota_context=quota_ctx
            )
            self.assertFalse(ev["avoid"], msg=other_id)
            self.assertEqual(ev["scoreDelta"], 0, msg=other_id)


if __name__ == "__main__":
    unittest.main()
