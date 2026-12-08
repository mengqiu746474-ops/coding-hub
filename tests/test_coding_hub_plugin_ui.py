from __future__ import annotations

import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_ROOT = ROOT / "plugins" / "coding-hub"
SCRIPTS = ROOT / "skills" / "task-model-routing" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import custom_models  # noqa: E402


class CodingHubPluginUiAndMcpTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.state = self.root / "state"
        self.state.mkdir()
        self.pt_dir = self.root / "pt"
        self.pt_dir.mkdir()
        (self.pt_dir / "ai-providers.json").write_text(
            json.dumps({
                "providers": [{
                    "id": "prov_demo",
                    "name": "测试自定义供应商",
                    "protocol": "openai",
                    "baseUrl": "http://127.0.0.1:18080/v1",
                    "apiKey": "sk-test-secret-never-return-1234",
                    "models": ["custom-coder-v1"],
                }]
            }),
            encoding="utf-8",
        )

    def test_plugin_manifests_for_sidecar_and_mcp(self):
        plugin_meta = json.loads((PLUGIN_ROOT / "plugin.json").read_text(encoding="utf-8"))
        allowed = {"name", "description", "logo", "suggestedPrompts", "displayName", "version", "author", "homepage", "repository", "disabled"}
        self.assertLessEqual(set(plugin_meta), allowed)
        self.assertEqual(plugin_meta["name"], "coding-hub")
        self.assertTrue((PLUGIN_ROOT / plugin_meta["logo"]).is_file())

        sidecar = json.loads((PLUGIN_ROOT / "sidecars" / "console" / "sidecar.json").read_text(encoding="utf-8"))
        self.assertTrue(sidecar["has_web_ui"])
        self.assertEqual(sidecar["ui_config"]["views"][0]["entrypoint"], "SIDECAR_UI_ENTRYPOINT_AUX_PANE")
        self.assertIn("custom-models", sidecar["ui_config"]["views"][0]["path"])

        mcp_cfg = json.loads((PLUGIN_ROOT / "mcp_config.json").read_text(encoding="utf-8"))
        self.assertIn("console", mcp_cfg["mcpServers"])

    def test_mcp_stdio_roundtrip_and_split_policy(self):
        mcp_script = (PLUGIN_ROOT / "scripts" / "coding-hub-mcp.mjs").resolve()
        env = os.environ.copy()
        env["CODING_HUB_ROOT"] = str(ROOT)
        env["CODING_HUB_PYTHON"] = sys.executable
        env["CODING_HUB_STATE_DIR"] = str(self.state)
        env["AGY_POWERTOOLS_DATA_DIR"] = str(self.pt_dir)
        codex_home = self.root / "codex_home_mcp"
        codex_home.mkdir()
        (codex_home / "cockpit-model-catalog.json").write_text(
            json.dumps({"models": [{"id": "local-gw-model", "context_window": 256000, "supports_tools": True}]}),
            encoding="utf-8",
        )
        env["CODEX_HOME"] = str(codex_home)
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "coding_hub_custom_models_status", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "coding_hub_sync_powertools", "arguments": {}}},
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "coding_hub_set_split_policy",
                    "arguments": {"includeHostNative": False, "defaultPool": "auto", "rolePools": {"coding_implementer": "custom"}},
                },
            },
            {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "coding_hub_route", "arguments": {"offline": True, "pool": "custom"}}},
            {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "coding_hub_route", "arguments": {"pool": "invalid_pool"}}},
            {
                "jsonrpc": "2.0",
                "id": 8,
                "method": "tools/call",
                "params": {
                    "name": "coding_hub_upsert_provider",
                    "arguments": {
                        "id": "prov_manual_sub2",
                        "name": "Sub2 中转",
                        "protocol": "openai",
                        "baseUrl": "http://127.0.0.1:18080/v1",
                        "tokenEnv": "SUB2_TEST_KEY",
                        "models": ["custom-sonnet"],
                        "modelMapping": {"claude-alias": "custom-sonnet"},
                        "contextWindow": 200000,
                    },
                },
            },
            {"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "coding_hub_custom_models_status", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "coding_hub_toggle_provider", "arguments": {"id": "prov_manual_sub2", "enabled": False}}},
            {"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {"name": "coding_hub_remove_provider", "arguments": {"id": "prov_manual_sub2"}}},
            {"jsonrpc": "2.0", "id": 12, "method": "tools/call", "params": {"name": "coding_hub_upsert_provider", "arguments": {"id": "bad", "baseUrl": "http://127.0.0.1:1/v1", "apiKey": "sk-secret", "models": ["m"]}}},
        ]
        stdin_text = "\n".join(json.dumps(item) for item in requests) + "\n"
        proc = subprocess.run(
            ["node", str(mcp_script)],
            input=stdin_text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=30,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("sk-test-secret-never-return-1234", proc.stdout)
        responses = {msg["id"]: msg for msg in (json.loads(line) for line in proc.stdout.splitlines() if line.strip())}
        self.assertEqual(set(responses), {1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12})
        self.assertEqual(responses[1]["result"]["serverInfo"]["name"], "coding-hub-mcp")
        tool_names = {t["name"] for t in responses[2]["result"]["tools"]}
        self.assertEqual(
            tool_names,
            {
                "coding_hub_custom_models_status",
                "coding_hub_route",
                "coding_hub_execute",
                "coding_hub_sync_powertools",
                "coding_hub_set_split_policy",
                "coding_hub_upsert_provider",
                "coding_hub_toggle_provider",
                "coding_hub_remove_provider",
            },
        )
        self.assertEqual(responses[4]["result"]["structuredContent"]["syncedProviders"], 1)
        self.assertFalse(responses[5]["result"]["structuredContent"]["splitPolicy"]["includeHostNative"])
        self.assertEqual(responses[6]["result"]["structuredContent"]["roles"]["coding_implementer"]["selected"]["pool"], "custom")
        self.assertTrue(responses[7]["result"]["isError"])
        self.assertFalse(responses[8]["result"]["isError"])
        status_after = responses[9]["result"]["structuredContent"]
        self.assertGreaterEqual(status_after["pools"]["counts"]["custom"], 3)
        self.assertGreaterEqual(status_after["pools"]["counts"]["localGateway"], 1)
        self.assertFalse(next(p for p in responses[10]["result"]["structuredContent"]["providers"] if p["id"] == "prov_manual_sub2")["enabled"])
        self.assertFalse(any(p["id"] == "prov_manual_sub2" for p in responses[11]["result"]["structuredContent"]["providers"]))
        self.assertTrue(responses[12]["result"]["isError"])

    def test_sidecar_proxy_auth_origin_stripping_and_html_bridge(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("cc_sidecar_test", SCRIPTS / "control_center.py")
        cc = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cc)

        codex_home = self.root / "codex_home"
        codex_home.mkdir()
        (codex_home / "cockpit-model-catalog.json").write_text(
            json.dumps({"models": [{"id": "local-gw-model", "context_window": 256000, "supports_tools": True}]}),
            encoding="utf-8",
        )
        backend_token = "real-internal-backend-secret-9999"
        sidecar_token = "sidecar-ui-token-abc"
        main_mjs = (PLUGIN_ROOT / "sidecars" / "console" / "main.mjs").as_uri()
        with mock.patch.dict(os.environ, CODING_HUB_STATE_DIR=str(self.state), CODEX_HOME=str(codex_home), AGY_POWERTOOLS_DATA_DIR=str(self.pt_dir)):
            srv = cc.HubServer(("127.0.0.1", 0), backend_token)
            backend_port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            self.addCleanup(t.join, 2)
            self.addCleanup(srv.server_close)
            self.addCleanup(srv.shutdown)

            script = r'''
import assert from 'node:assert/strict';
import http from 'node:http';
const mod = await import(process.argv[1]);
const backendPort = Number(process.argv[2]);
const backendToken = process.argv[3];
const sidecarToken = process.argv[4];
const proxy = mod.createProxy(backendPort, backendToken, sidecarToken, '/*preload*/');
await new Promise(resolve => proxy.listen(0, '127.0.0.1', resolve));
const port = proxy.address().port;
try {
  const htmlRes = await fetch(`http://127.0.0.1:${port}/?view=custom-models&token=${sidecarToken}`);
  assert.equal(htmlRes.status, 200);
  const html = await htmlRes.text();
  assert.match(html, /\/preload\.js/);
  assert.match(html, /__CODING_HUB_SIDECAR_BRIDGE__/);

  const preloadRes = await fetch(`http://127.0.0.1:${port}/preload.js`);
  assert.equal(preloadRes.status, 200);
  assert.equal(await preloadRes.text(), '/*preload*/');

  const unauthApi = await fetch(`http://127.0.0.1:${port}/api/custom-models`);
  assert.equal(unauthApi.status, 401);

  const bootRes = await fetch(`http://127.0.0.1:${port}/api/bootstrap`, { headers: { 'X-Sidecar-Token': sidecarToken } });
  assert.equal(bootRes.status, 200);
  const boot = await bootRes.json();
  assert.equal(boot.token, 'sidecar-session');
  assert.notEqual(boot.token, backendToken);

  const postOk = await new Promise((resolve, reject) => {
    const body = Buffer.from('{}');
    const req = http.request({
      host: '127.0.0.1', port, method: 'POST', path: '/api/custom-models/preview-route',
      headers: {
        'Content-Type': 'application/json',
        'Content-Length': body.length,
        'Origin': 'null',
        'X-Sidecar-Token': sidecarToken,
      },
    }, res => {
      let data = '';
      res.setEncoding('utf8');
      res.on('data', chunk => { data += chunk; });
      res.on('end', () => resolve({ status: res.statusCode, data }));
    });
    req.on('error', reject);
    req.end(body);
  });
  assert.equal(postOk.status, 200, postOk.data);
  const preview = JSON.parse(postOk.data);
  assert.ok(preview.route && preview.route.roles && preview.route.roles.coding_implementer);
} finally {
  proxy.close();
  proxy.closeAllConnections();
}
'''
            proc = subprocess.run(
                ["node", "--input-type=module", "-e", script, main_mjs, str(backend_port), backend_token, sidecar_token],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

    def test_mcp_execute_dispatches_routed_custom_model_with_local_vault(self):
        class OpenAIMockHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.headers.get("Authorization") != "Bearer sk-mcp-exec-9876":
                    self.send_response(401)
                    self.end_headers()
                    return
                if self.path == "/v1/models":
                    raw = json.dumps({"data": [{"id": "deepseek-v4.1-flash", "context_window": 128000}]}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                self.send_response(404)
                self.end_headers()

            def do_POST(self):
                if self.headers.get("Authorization") != "Bearer sk-mcp-exec-9876":
                    self.send_response(401)
                    self.end_headers()
                    return
                if self.path == "/v1/chat/completions":
                    length = int(self.headers.get("Content-Length") or "0")
                    req_body = json.loads(self.rfile.read(length).decode("utf-8"))
                    raw = json.dumps({
                        "model": req_body.get("model"),
                        "choices": [{"message": {"content": "MCP_EXEC_OK"}, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 12, "completion_tokens": 4, "total_tokens": 16},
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

        srv = http.server.HTTPServer(("127.0.0.1", 0), OpenAIMockHandler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        self.addCleanup(th.join, 2)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        proj_dir = self.root / "external_project"
        proj_dir.mkdir()
        custom_models.save_store(self.state, {
            "schemaVersion": 1,
            "splitPolicy": {"includeHostNative": True, "defaultPool": "custom", "rolePools": {}},
            "providers": [{
                "id": "api-mcp",
                "name": "MCP Vault API",
                "source": "manual",
                "protocol": "openai",
                "baseUrl": f"http://127.0.0.1:{port}/v1",
                "enabled": True,
                "models": ["deepseek-v4.1-flash"],
            }],
            "customModels": [],
        })
        self.assertTrue(custom_models.save_provider_secret(self.state, "api-mcp", "sk-mcp-exec-9876"))

        mcp_script = (PLUGIN_ROOT / "scripts" / "coding-hub-mcp.mjs").resolve()
        env = os.environ.copy()
        env["CODING_HUB_ROOT"] = str(ROOT)
        env["CODING_HUB_PYTHON"] = sys.executable
        env["CODING_HUB_STATE_DIR"] = str(self.state)
        env["HOME"] = str(self.root / "isolated_home")
        env["USERPROFILE"] = str(self.root / "isolated_home")

        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "coding_hub_execute",
                    "arguments": {
                        "role": "fast_worker",
                        "prompt": "Reply with MCP_EXEC_OK.",
                        "project": str(proj_dir),
                        "taskId": "mcp_test_exec_1",
                        "pool": "custom",
                        "maxOutputTokens": 64,
                        "timeout": 15,
                    },
                },
            },
        ]
        proc = subprocess.run(
            ["node", str(mcp_script)],
            input="\n".join(json.dumps(r) for r in requests) + "\n",
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=30,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("sk-mcp-exec-9876", proc.stdout)
        responses = {m["id"]: m for m in (json.loads(line) for line in proc.stdout.splitlines() if line.strip())}
        res = responses[2]["result"]
        self.assertFalse(res["isError"], res)
        payload = res["structuredContent"]
        self.assertEqual(payload["status"], "succeeded")
        self.assertEqual(payload["selected"]["upstreamModel"], "deepseek-v4.1-flash")
        self.assertEqual(payload["text"], "MCP_EXEC_OK")

        sys_temp = self.root / "system-temp"
        sys_temp.mkdir()
        import team_runtime
        with mock.patch.dict(os.environ, env), mock.patch.object(tempfile, "gettempdir", return_value=str(sys_temp)):
            snap = team_runtime.snapshot()
        self.assertEqual(snap["counts"]["active"], 0)
        self.assertTrue(any(
            item.get("agentId") == "mcp_test_exec_1"
            and item.get("source") == "api"
            and item.get("actualModel") == "deepseek-v4.1-flash"
            and item.get("endedAt")
            for item in snap.get("recentCompletedAgents", [])
        ), snap.get("recentCompletedAgents"))


if __name__ == "__main__":
    unittest.main()
