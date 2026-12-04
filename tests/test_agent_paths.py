"""Tests for per-agent install/data directory policies, C-drive checks, and non-ASCII path handling."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills" / "task-model-routing" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import agent_paths  # noqa: E402
import control_center  # noqa: E402
import custom_models  # noqa: E402


class AgentPathsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state = Path(self.temp.name) / "state"
        self.state.mkdir(parents=True)

    def test_unset_data_dir_follows_install_dir_not_c_drive(self):
        saved = agent_paths.save_store(
            self.state,
            {
                "schemaVersion": 1,
                "defaultInstallRoot": "D:\\工具",
                "preferInstallDirForData": True,
                "agents": [
                    {
                        "id": "workbuddy",
                        "name": "WorkBuddy (WB)",
                        "installDir": "D:\\WorkBuddy",
                        "dataDir": None,
                    },
                    {
                        "id": "codex",
                        "name": "Codex",
                        "installDir": "D:\\工具\\Codex",
                        "dataDir": "D:\\用户数据\\Codex\\.codex",
                    },
                ],
            },
        )
        with mock.patch.dict(os.environ, {}, clear=False):
            for env_key in ("WORKBUDDY_HOME", "WORKBUDDY_DATA_DIR", "CODEX_HOME"):
                os.environ.pop(env_key, None)
            doc = agent_paths.document(self.state, store=saved)
        by_id = {item["id"]: item for item in doc["resolved"]}
        wb = by_id["workbuddy"]
        self.assertEqual(wb["effectiveInstallDir"], "D:\\WorkBuddy")
        self.assertEqual(wb["effectiveDataDir"], "D:\\WorkBuddy")
        self.assertEqual(wb["dataSource"], "follow-install-dir")
        self.assertFalse(wb["dataCompat"]["isSystemDrive"])

        codex = by_id["codex"]
        self.assertEqual(codex["effectiveDataDir"], "D:\\用户数据\\Codex\\.codex")
        self.assertEqual(codex["dataSource"], "configured")
        self.assertTrue(codex["dataCompat"]["hasNonAscii"])

    def test_c_drive_necessity_and_non_ascii_special_char_remediation(self):
        reloc_on_c = agent_paths.diagnose(
            self.state,
            {
                "componentName": "python-venv",
                "targetPath": "C:\\Users\\demo\\venv",
            },
        )
        self.assertFalse(reloc_on_c["cDriveCheck"]["mustUseSystemDrive"])
        self.assertTrue(reloc_on_c["isSystemDrive"])
        self.assertTrue(any(s["kind"] == "prefer_agent_or_custom_dir" for s in reloc_on_c["strategies"]))

        sys_only = agent_paths.diagnose(
            self.state,
            {
                "componentName": "Microsoft Visual C++ Redistributable (vcredist)",
                "targetPath": "D:\\WorkBuddy\\runtime",
            },
        )
        self.assertTrue(sys_only["cDriveCheck"]["mustUseSystemDrive"])
        self.assertTrue(sys_only["overrideToSystemDrive"])
        self.assertEqual(sys_only["drive"], "C")
        self.assertTrue(any(s["kind"] == "force_system_drive" for s in sys_only["strategies"]))

        cn_special = agent_paths.diagnose(
            self.state,
            {
                "componentName": "playwright",
                "targetPath": "D:\\用户数据\\测试 (中文)&[1]",
            },
        )
        self.assertFalse(cn_special["cDriveCheck"]["mustUseSystemDrive"])
        self.assertTrue(cn_special["hasNonAscii"])
        self.assertTrue(cn_special["hasSpaces"])
        self.assertTrue(cn_special["hasShellSpecials"])
        self.assertEqual(cn_special["status"], "needs-bridge-for-legacy")
        kinds = {s["kind"]: s for s in cn_special["strategies"]}
        self.assertIn("native_utf8", kinds)
        self.assertIn("ascii_junction", kinds)
        self.assertIn("subst_virtual_drive", kinds)
        self.assertIn("D:\\_ascii_links\\", kinds["ascii_junction"]["command"])
        self.assertIn("D:\\用户数据\\测试 (中文)&[1]", kinds["ascii_junction"]["command"])

    def test_control_center_agent_paths_http_and_ui_plus_6_host_models_display(self):
        with mock.patch.dict(os.environ, CODING_HUB_STATE_DIR=str(self.state)):
            srv = control_center.HubServer(("127.0.0.1", 0), "tok-paths")
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            self.addCleanup(t.join, 2)
            self.addCleanup(srv.server_close)
            self.addCleanup(srv.shutdown)

            def req(path: str, body=None, token: str | None = None):
                headers = {"Content-Type": "application/json"}
                if token:
                    headers["X-Coding-Hub-Token"] = token
                r = Request(
                    f"http://127.0.0.1:{port}{path}",
                    data=None if body is None else json.dumps(body).encode("utf-8"),
                    headers=headers,
                    method="GET" if body is None else "POST",
                )
                try:
                    with urlopen(r, timeout=5) as resp:
                        return resp.status, json.loads(resp.read().decode("utf-8"))
                except HTTPError as exc:
                    return exc.code, json.loads(exc.read().decode("utf-8"))

            st, doc = req("/api/agent-paths")
            self.assertEqual(st, 200)
            self.assertTrue(any(item["id"] == "workbuddy" for item in doc["resolved"]))

            self.assertEqual(req("/api/agent-paths", {"schemaVersion": 1, "agents": []})[0], 403)
            st, saved = req(
                "/api/agent-paths",
                {
                    "schemaVersion": 1,
                    "defaultInstallRoot": "D:\\工具",
                    "preferInstallDirForData": True,
                    "agents": [
                        {"id": "workbuddy", "name": "WorkBuddy (WB)", "installDir": "D:\\WorkBuddy", "dataDir": None}
                    ],
                },
                token="tok-paths",
            )
            self.assertEqual(st, 200)
            wb = next(item for item in saved["resolved"] if item["id"] == "workbuddy")
            self.assertEqual(wb["effectiveDataDir"], "D:\\WorkBuddy")

            st, diag = req(
                "/api/agent-paths/diagnose",
                {"componentName": "python-venv", "targetPath": "D:\\中文路径 (测试)"},
                token="tok-paths",
            )
            self.assertEqual(st, 200)
            self.assertTrue(diag["hasNonAscii"])
            self.assertFalse(diag["cDriveCheck"]["mustUseSystemDrive"])

        # Also verify host-native pools expose all 6 individual Antigravity client models & UI renders Agent Paths controls.
        import review_settings  # noqa: E402
        router = review_settings.load_router()
        models_map, _, _ = router.merge_custom_and_native_models(
            {}, custom_models.default_store(), include_host_native=True
        )
        native_summary = custom_models.pools_summary(
            models_map,
            custom_models.default_store(),
        )
        self.assertEqual(len(native_summary["hostNative"]), 6)
        all_names = [row.get("displayName", "") for row in native_summary["hostNative"]]
        self.assertTrue(any("Orchestrator (Gemini 4 Neon High)" in name for name in all_names))
        self.assertTrue(any("Claude Opus 5.5" in name for name in all_names))

        node = shutil.which("node")
        self.assertIsNotNone(node)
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
const element = id => { if (!elements.has(id)) elements.set(id, new Element()); return elements.get(id); };
const metrics = Object.fromEntries(['activeProjects','activeTurns','active','native','api','muse','waiting','unknown'].map(k => { const d = new Element('dd'); d.dataset.count = k; return [k, d]; }));
const context = vm.createContext({
  document: { getElementById: element, querySelectorAll: s => s === '[data-count]' ? Object.values(metrics) : [], createElement: t => new Element(t), addEventListener() {}, hidden: false },
  location: { hash: '#projects', origin: '' }, addEventListener() {}, URL,
  AbortSignal: { timeout() {} }, setTimeout() {}, clearTimeout() {},
  fetch: () => new Promise(() => {}),
});
context.window = context;
for (const name of ['component-update.js', 'app.js']) {
  vm.runInContext(fs.readFileSync(path.join(process.argv[1], name), 'utf8'), context);
}
vm.runInContext("state.ready = true; state.agentPathsBusy = '';", context);
const run = code => vm.runInContext(code, context);
const html = fs.readFileSync(path.join(process.argv[1], 'index.html'), 'utf8');
assert.match(html, /id="agent-paths-form"/);
assert.match(html, /id="agent-path-diagnose-form"/);
context.docFixture = {
  store: { schemaVersion: 1, defaultInstallRoot: 'D:\\工具', preferInstallDirForData: true, agents: [] },
  resolved: [{
    id: 'workbuddy', name: 'WorkBuddy (WB)',
    effectiveInstallDir: 'D:\\WorkBuddy', effectiveDataDir: 'D:\\WorkBuddy',
    installSource: 'configured', dataSource: 'follow-install-dir',
    dataCompat: { hasNonAscii: false, isSystemDrive: false, cDriveCheck: { mustUseSystemDrive: false }, summary: 'OK' },
  }],
};
run('renderAgentPathsDoc(docFixture)');
assert.match(element('agent-paths-list').textContent, /D:\\WorkBuddy/);
assert.match(element('agent-paths-list').textContent, /随安装目录/);
'''
        res = subprocess.run(
            [node, "-e", script, str(ROOT / "control-center")],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.assertEqual(res.returncode, 0, res.stderr or res.stdout)

    def test_strict_boolean_system_only_and_single_quote_escaping(self):
        with self.assertRaises(ValueError):
            agent_paths.diagnose(self.state, {"targetPath": r"D:\WorkBuddy", "systemOnly": "false"})
        diag = agent_paths.diagnose(
            self.state,
            {"componentName": "python-venv", "targetPath": r"D:\O'Connor (测试)\bin"},
        )
        utf8_cmd = next(s["command"] for s in diag["strategies"] if s["kind"] == "native_utf8")
        self.assertIn("O''Connor", utf8_cmd)


if __name__ == "__main__":
    unittest.main()
