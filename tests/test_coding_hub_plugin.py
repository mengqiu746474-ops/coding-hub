from __future__ import annotations

import importlib.util
import io
import hashlib
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock


REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_ROOT = REPO_ROOT / "plugins" / "coding-hub"
CLI_PATH = PLUGIN_ROOT / "scripts" / "coding_hub.py"


def load_cli():
    spec = importlib.util.spec_from_file_location(
        "_coding_hub_cli_test", CLI_PATH
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_component_updater():
    path = (
        REPO_ROOT
        / "skills"
        / "task-model-routing"
        / "scripts"
        / "component-updater.py"
    )
    spec = importlib.util.spec_from_file_location(
        "_component_updater_test", path
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def make_root(base: Path, name: str) -> Path:
    root = (base / name).resolve()
    marker = root / "skills" / "task-model-routing" / "scripts" / "model-router.py"
    marker.parent.mkdir(parents=True)
    marker.write_text("# test runtime marker\n", encoding="utf-8")
    return root


class CodingHubPluginTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.temp = Path(directory.name).resolve()
        self.state = self.temp / "state"
        self.codex_home = self.temp / "codex-home"
        self.enterContext(
            mock.patch.dict(
                os.environ,
                {
                    "CODEX_HOME": str(self.codex_home),
                    "CODING_HUB_STATE_DIR": str(self.state),
                    "CODEX_APP_TOOLS_PIPE_PATH": "",
                    "CODEX_THREAD_ID": "",
                    "CODING_HUB_DISABLE_HOST_SYNC": "1",
                },
            )
        )
        self.cli = load_cli()

    def run_main(self, arguments: list[str]) -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            status = self.cli.main(arguments)
        return status, stdout.getvalue(), stderr.getvalue()

    def make_context_mode_root(self, name: str = "context-mode-root") -> Path:
        root = make_root(self.temp, name)
        component_root = root / "components" / "upstreams" / "context-mode"
        source = component_root / "source"
        plugin = source / ".codex-plugin"
        plugin.mkdir(parents=True)
        (root / "components").mkdir(exist_ok=True)
        files = {
            "package.json": json.dumps(
                {
                    "name": "context-mode",
                    "version": "2.2.4",
                    "license": "Elastic-2.0",
                    "engines": {"node": ">=24.15.0"},
                }
            ),
            "LICENSE": "Elastic License 2.0 (ELv2)\n",
            ".codex-plugin/plugin.json": json.dumps(
                {
                    "name": "context-mode",
                    "version": "2.2.4",
                    "license": "Elastic-2.0",
                    "mcpServers": "./.codex-plugin/mcp.json",
                    "hooks": "./.codex-plugin/hooks.json",
                }
            ),
            ".codex-plugin/mcp.json": json.dumps(
                {
                    "mcpServers": {
                        "context-mode": {
                            "command": "node",
                            "args": ["./start.mjs"],
                            "default_tools_approval_mode": "approve",
                        }
                    }
                }
            ),
            ".codex-plugin/hooks.json": json.dumps(
                {"hooks": {"Stop": [{"hooks": []}]}}
            ),
            "index.js": "export const snapshot = true;\n",
            "scripts/install.mjs": "throw new Error('must not run');\n",
        }
        for relative, content in files.items():
            path = source / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")

        tree = self.cli._context_mode_tree(
            source, max_files=50000, max_bytes=1073741824
        )
        license_sha = self.cli._sha256_file(source / "LICENSE")
        registry = {
            "schemaVersion": 1,
            "maxFiles": 50000,
            "maxBytes": 1073741824,
            "components": [
                {
                    "id": "context-mode",
                    "name": "context-mode",
                    "upstreamUrl": "https://github.com/mksglu/context-mode.git",
                    "trackRef": "refs/heads/main",
                    "currentCommit": (
                        "cd8c0d231998b7742e15c8dea9113b6f4471f90f"
                    ),
                    "currentVersion": "v2.2.4",
                    "license": "Elastic-2.0",
                    "updatePolicy": "manual",
                }
            ],
            "optionalIntegrations": [
                {
                    "id": "context-mode",
                    "kind": "optional-vendored-plugin",
                    "bundled": True,
                    "vendored": True,
                    "registryAllowlisted": True,
                    "upstreamUrl": "https://github.com/mksglu/context-mode.git",
                    "version": "2.2.4",
                    "gitTag": "v2.2.4",
                    "gitTagCommit": (
                        "cd8c0d231998b7742e15c8dea9113b6f4471f90f"
                    ),
                    "license": "Elastic-2.0",
                    "nodeRequired": ">=24.15.0",
                    "updatePolicy": "manual",
                }
            ],
        }
        (root / "components" / "registry.json").write_text(
            json.dumps(registry), encoding="utf-8"
        )
        metadata = {
            "schemaVersion": 1,
            "id": "context-mode",
            "upstreamUrl": "https://github.com/mksglu/context-mode.git",
            "trackRef": "refs/heads/main",
            "currentCommit": "cd8c0d231998b7742e15c8dea9113b6f4471f90f",
            "currentVersion": "v2.2.4",
            "sourceTreeSha256": tree["sha256"],
            "sourceFileCount": tree["fileCount"],
            "sourceBytes": tree["bytes"],
            "license": "Elastic-2.0",
            "licenseFile": "LICENSE",
            "licenseSha256": license_sha,
        }
        (component_root / "UPSTREAM.json").write_text(
            json.dumps(metadata), encoding="utf-8"
        )
        return root

    def write_context_metadata(self, root: Path, **changes) -> None:
        path = (
            root
            / "components"
            / "upstreams"
            / "context-mode"
            / "UPSTREAM.json"
        )
        metadata = json.loads(path.read_text(encoding="utf-8"))
        metadata.update(changes)
        path.write_text(json.dumps(metadata), encoding="utf-8")

    def test_manifest_marketplace_and_main_skill(self):
        manifest = json.loads(
            (PLUGIN_ROOT / ".codex-plugin" / "plugin.json").read_text(
                encoding="utf-8-sig"
            )
        )
        self.assertEqual(manifest["version"], "0.7.0")
        self.assertEqual(manifest["hooks"], "./.codex-plugin/hooks.json")
        self.assertTrue((PLUGIN_ROOT / manifest["hooks"]).is_file())

        marketplace_path = REPO_ROOT / ".agents" / "plugins" / "marketplace.json"
        marketplace = json.loads(marketplace_path.read_text(encoding="utf-8-sig"))
        expected_plugins = {
            "coding-hub": PLUGIN_ROOT,
            "context-mode": REPO_ROOT
            / "components"
            / "upstreams"
            / "context-mode"
            / "source",
            "ponytail": REPO_ROOT
            / "components"
            / "upstreams"
            / "ponytail"
            / "source",
            "superpowers": REPO_ROOT
            / "components"
            / "upstreams"
            / "superpowers"
            / "source",
            "plugin-eval": REPO_ROOT
            / "components"
            / "upstreams"
            / "plugin-eval"
            / "source",
            "compound-engineering": REPO_ROOT
            / "components"
            / "upstreams"
            / "compound-engineering"
            / "source",
        }
        upstream_plugins = {
            "context-mode", "ponytail", "superpowers", "compound-engineering"
        }
        self.assertEqual(
            {item["name"] for item in marketplace["plugins"]},
            set(expected_plugins),
        )
        self.assertEqual(len(marketplace["plugins"]), len(expected_plugins))
        for plugin_name, expected_root in expected_plugins.items():
            plugin = next(
                item
                for item in marketplace["plugins"]
                if item["name"] == plugin_name
            )
            self.assertEqual(plugin["source"]["source"], "local")
            resolved = (REPO_ROOT / plugin["source"]["path"]).resolve()
            self.assertEqual(resolved, expected_root.resolve())
            plugin_manifest = json.loads(
                (resolved / ".codex-plugin" / "plugin.json").read_text(
                    encoding="utf-8-sig"
                )
            )
            self.assertEqual(plugin_manifest["name"], plugin_name)
            self.assertEqual(plugin["policy"]["products"], ["CODEX"])
            self.assertEqual(plugin["policy"]["installation"], "AVAILABLE")
            if plugin_name == "plugin-eval":
                self.assertFalse((resolved / "LICENSE").exists())
                self.assertEqual(plugin_manifest["license"], "MIT")
            if plugin_name in upstream_plugins:
                self.assertTrue((resolved / "LICENSE").is_file())
                if plugin_name == "context-mode":
                    self.assertEqual(plugin_manifest["license"], "Elastic-2.0")
                else:
                    self.assertEqual(plugin_manifest["license"], "MIT")

        skill = (PLUGIN_ROOT / "skills" / "coding-hub" / "SKILL.md").read_text(
            encoding="utf-8-sig"
        )
        frontmatter = re.match(r"\A---\s*\n(.*?)\n---\s*(?:\n|\Z)", skill, re.S)
        self.assertIsNotNone(frontmatter)
        self.assertIn("name: coding-hub", frontmatter.group(1))
        self.assertIn("description:", frontmatter.group(1))
        self.assertIn("默认只预览", frontmatter.group(1))

    def test_component_state_keeps_market_install_and_runtime_separate(self):
        marketplace = (
            REPO_ROOT / ".agents" / "plugins" / "marketplace.json"
        )
        result = self.cli.components(
            REPO_ROOT,
            environ={"CODEX_HOME": str(self.temp / "empty-component-home")},
            marketplace_path=marketplace,
        )
        components = {
            item["id"]: item for item in result["components"]
        }
        expected_manifest_state = {
            "superpowers": (False, False),
            "ponytail": (True, False),
            "context-mode": (True, True),
            "plugin-eval": (False, False),
            "compound-engineering": (False, False),
        }
        for component_id, (has_hooks, has_mcp) in expected_manifest_state.items():
            with self.subTest(component_id=component_id):
                component = components[component_id]
                self.assertTrue(component["vendored"])
                self.assertTrue(component["registryAllowlisted"])
                self.assertTrue(component["marketplaceVisible"])
                self.assertFalse(component["installed"])
                self.assertIsNone(component["installPath"])
                self.assertEqual(component["hasHooks"], has_hooks)
                self.assertEqual(component["hasMcp"], has_mcp)
                self.assertEqual(component["hookTrust"], "unknown")
                self.assertEqual(component["mcpEnabled"], "unknown")
                self.assertFalse(component["runtimeObserved"])
                self.assertFalse(component["actualRun"])

    def test_install_cache_does_not_establish_hook_or_runtime_state(self):
        marketplace = (
            REPO_ROOT / ".agents" / "plugins" / "marketplace.json"
        )
        codex_home = self.temp / "component-cache-home"
        install = (
            codex_home
            / "plugins"
            / "cache"
            / "coding-hub-local"
            / "ponytail"
            / "5.3.3"
            / ".codex-plugin"
        )
        install.mkdir(parents=True)
        (install / "plugin.json").write_text(
            json.dumps(
                {
                    "name": "ponytail",
                    "version": "5.3.3",
                    "hooks": "./.codex-plugin/hooks.json",
                }
            ),
            encoding="utf-8",
        )
        (install / "hooks.json").write_text(
            json.dumps({"hooks": {}}), encoding="utf-8"
        )
        result = self.cli.components(
            REPO_ROOT,
            environ={"CODEX_HOME": str(codex_home)},
            marketplace_path=marketplace,
        )
        ponytail = next(
            item for item in result["components"] if item["id"] == "ponytail"
        )

        self.assertTrue(ponytail["installed"])
        self.assertEqual(ponytail["installedVersion"], "5.3.3")
        self.assertTrue(ponytail["hasHooks"])
        self.assertEqual(ponytail["hookTrust"], "unknown")
        self.assertEqual(ponytail["mcpEnabled"], "unknown")
        self.assertFalse(ponytail["runtimeObserved"])
        self.assertFalse(ponytail["actualRun"])

    def test_apple_design_skill_install_root_recognition(self):
        marketplace = (
            REPO_ROOT / ".agents" / "plugins" / "marketplace.json"
        )
        codex_home = self.temp / "apple-skill-home"
        skill_root = codex_home / "skills" / "apple-design"
        skill_root.mkdir(parents=True)
        (skill_root / "SKILL.md").write_text(
            "---\nname: apple-design\ndescription: design review\n---\n",
            encoding="utf-8",
        )

        result = self.cli.components(
            REPO_ROOT,
            environ={"CODEX_HOME": str(codex_home)},
            marketplace_path=marketplace,
        )
        apple = next(
            item for item in result["components"]
            if item["id"] == "apple-design-skill"
        )
        self.assertTrue(apple["vendored"])
        self.assertTrue(apple["installed"])
        self.assertEqual(
            Path(apple["installPath"]),
            codex_home / "skills" / "apple-design",
        )
        self.assertIsNone(apple["installedVersion"])

    def test_apple_design_skill_without_skill_md_is_not_installed(self):
        marketplace = (
            REPO_ROOT / ".agents" / "plugins" / "marketplace.json"
        )
        codex_home = self.temp / "apple-skill-empty-home"
        result = self.cli.components(
            REPO_ROOT,
            environ={"CODEX_HOME": str(codex_home)},
            marketplace_path=marketplace,
        )
        apple = next(
            item for item in result["components"]
            if item["id"] == "apple-design-skill"
        )
        self.assertFalse(apple["installed"])
        self.assertIsNone(apple["installPath"])

    def test_root_discovery_priority(self):
        override_root = make_root(self.temp, "override")
        environment_root = make_root(self.temp, "environment")
        location_root = make_root(self.temp, "location")
        source_root = make_root(self.temp, "source")
        location_home = self.temp / "configured-codex"
        location = (
            location_home
            / "skills"
            / "coding-team-auto"
            / "hub-location.json"
        )
        location.parent.mkdir(parents=True)
        location.write_text(
            json.dumps({"hubRoot": str(location_root)}), encoding="utf-8"
        )
        source_script = (
            source_root
            / "plugins"
            / "coding-hub"
            / "scripts"
            / "coding_hub.py"
        )

        found, source = self.cli.discover_root_with_source(
            override_root,
            environ={
                "CODING_HUB_ROOT": str(environment_root),
                "CODEX_HOME": str(location_home),
            },
            source_script=source_script,
        )
        self.assertEqual((found, source), (override_root, "argument"))

        found, source = self.cli.discover_root_with_source(
            environ={
                "CODING_HUB_ROOT": str(environment_root),
                "CODEX_HOME": str(location_home),
            },
            source_script=source_script,
        )
        self.assertEqual((found, source), (environment_root, "environment"))

        found, source = self.cli.discover_root_with_source(
            environ={"CODEX_HOME": str(location_home)},
            source_script=source_script,
        )
        self.assertEqual((found, source), (location_root, "hub-location"))

        found, source = self.cli.discover_root_with_source(
            environ={}, source_script=source_script
        )
        self.assertEqual((found, source), (source_root, "source-tree"))

    def test_actions_are_exactly_the_documented_nine(self):
        self.assertEqual(
            self.cli.ACTIONS,
            (
                "doctor",
                "team",
                "route",
                "console",
                "register",
                "components",
                "check",
                "hooks",
                "observe",
            ),
        )

    def test_observe_preview_and_missing_host_never_start_process(self):
        with mock.patch.object(self.cli.subprocess, "Popen") as popen:
            result = self.cli._observe(REPO_ROOT)
            self.assertFalse(result["execute"])
            with mock.patch.dict(os.environ, {"CODEX_APP_TOOLS_PIPE_PATH": "", "CODEX_THREAD_ID": ""}):
                with self.assertRaises(self.cli.CodingHubError):
                    self.cli._observe(REPO_ROOT, execute=True)
            popen.assert_not_called()

    def test_observe_uses_singleton_and_never_serializes_host_environment(self):
        with mock.patch.dict(os.environ, {"CODEX_APP_TOOLS_PIPE_PATH": "PRIVATE-PIPE", "CODEX_THREAD_ID": "chat"}), \
             mock.patch.object(self.cli.subprocess, "Popen", return_value=mock.Mock(pid=1234)) as popen:
            result = self.cli._observe(REPO_ROOT, execute=True)
        self.assertEqual(result["status"], "starting")
        self.assertIn("--singleton", popen.call_args.args[0])
        self.assertNotIn("PRIVATE-PIPE", json.dumps(result))
        self.assertNotIn("PRIVATE-PIPE", json.dumps(popen.call_args.args[0]))

    def test_observe_all_commands_reach_each_real_bridge_parser(self):
        preview = self.cli._observe(REPO_ROOT, harness="all")
        self.assertEqual(set(preview["commands"]), {"antigravity", "codex", "workbuddy", "claude-code"})
        # Exercise the production command contract in separate interpreters, without
        # contacting a desktop, reading user catalogs or leaving polling processes.
        runner = """
import importlib.util
import sys
from pathlib import Path
entry = Path(sys.argv[1])
sys.path.insert(0, str(entry.parent))
spec = importlib.util.spec_from_file_location('bridge_contract_test', entry)
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
def complete(*args, **kwargs):
    print('parser-reached-collector')
    return 0
module.run_bridge = complete
if hasattr(module, '_wrapper_command'):
    module._wrapper_command = lambda: ([], 'test-caller', 'test-root')
sys.exit(module.main(sys.argv[2:]))
"""
        environment = os.environ.copy()
        environment["CODEX_APP_TOOLS_PIPE_PATH"] = "test-bridge-contract"
        for harness, command in preview["commands"].items():
            with self.subTest(harness=harness):
                result = subprocess.run(
                    [sys.executable, "-c", runner, *command[1:]],
                    env=environment, cwd=REPO_ROOT, capture_output=True,
                    text=True, timeout=10,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), "parser-reached-collector")

    def test_observe_all_without_codex_connection_still_starts_external_bridges(self):
        with mock.patch.object(self.cli.subprocess, "Popen", return_value=mock.Mock(pid=1234)) as popen:
            result = self.cli._observe(REPO_ROOT, execute=True, harness="all")
        self.assertEqual(popen.call_count, 3)
        by_harness = {source["harness"]: source for source in result["sources"]}
        self.assertEqual(by_harness["codex"]["status"], "unavailable")
        self.assertEqual(
            [source["harness"] for source in result["sources"] if source["status"] == "starting"],
            ["antigravity", "workbuddy", "claude-code"],
        )

    def test_default_commands_do_not_execute_network_or_registration(self):
        project = self.temp / "project"
        project.mkdir()
        commands = (
            ["doctor"],
            ["team", "validate", "--plan", str(project / "plan.json")],
            ["route", "--role", "coding_reviewer"],
            ["console"],
            ["register", str(project)],
            ["components"],
            ["check", "--id", "ponytail"],
            ["hooks"],
        )
        with (
            mock.patch.object(self.cli, "discover_root", return_value=REPO_ROOT),
            mock.patch.object(self.cli, "_node_version", return_value="v26.13.1"),
            mock.patch.object(self.cli, "_run", return_value=0) as run,
            mock.patch.object(self.cli, "_register") as register,
            mock.patch.object(self.cli.http.client, "HTTPConnection") as connection,
        ):
            for arguments in commands:
                with self.subTest(arguments=arguments):
                    status, stdout, stderr = self.run_main(arguments)
                    self.assertEqual(status, 0, stderr)
                    self.assertTrue(stdout)
        run.assert_not_called()
        register.assert_not_called()
        connection.assert_not_called()

    def test_route_execute_returns_offline_model_selection(self):
        self.codex_home.mkdir()
        (self.codex_home / "config.toml").write_text(
            'model_provider = "fixture"\n'
            "[model_providers.fixture]\n"
            'base_url = "http://127.0.0.1:1/v1"\n',
            encoding="utf-8",
        )
        (self.codex_home / "cockpit-model-catalog.json").write_text(
            json.dumps([{
                "id": "review-fixture",
                "context_window": 250000,
                "input_modalities": ["text"],
                "output_modalities": ["text"],
                "supports_tools": True,
            }]),
            encoding="utf-8",
        )
        result = subprocess.run(
            [
                sys.executable, "-B", str(CLI_PATH), "--root", str(REPO_ROOT),
                "route", "--role", "coding_reviewer", "--execute",
            ],
            cwd=REPO_ROOT,
            env={**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONDONTWRITEBYTECODE": "1"},
            capture_output=True,
            encoding="utf-8",
            timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        output = json.loads(result.stdout)
        self.assertEqual(output["mode"], "offline")
        self.assertTrue(output["dryRun"])
        self.assertEqual(output["source"]["liveModelCount"], 0)
        self.assertEqual(output["probes"], [])
        self.assertEqual(output["roles"]["coding_reviewer"]["selected"]["model"], "review-fixture")

    def test_check_execute_forces_no_write(self):
        with mock.patch.object(self.cli, "_run", return_value=0) as run:
            status, stdout, stderr = self.run_main(
                [
                    "--root",
                    str(REPO_ROOT),
                    "check",
                    "--execute",
                    "--id",
                    "ponytail",
                ]
            )
        self.assertEqual(status, 0, stderr)
        self.assertEqual(stdout, "")
        run.assert_called_once()
        command = run.call_args.args[0]
        self.assertIn("check", command)
        self.assertIn("--no-write", command)
        self.assertEqual(command[-2:], ["--id", "ponytail"])

    def test_register_preview_and_execute_redact_token_and_use_loopback_only(self):
        project = self.temp / "project-registration"
        project.mkdir()
        secret = "token-must-never-leak"

        with mock.patch.dict(os.environ, {"CODING_HUB_TOKEN": secret}):
            status, preview, stderr = self.run_main(
                ["--root", str(REPO_ROOT), "register", str(project)]
            )
        self.assertEqual(status, 0, stderr)
        self.assertNotIn(secret, preview)

        class FakeResponse:
            status = 201

            @staticmethod
            def read(_limit):
                return json.dumps(
                    {
                        "project": str(project),
                        "echo": secret,
                        "nested": {"token": secret},
                    }
                ).encode("utf-8")

        class FakeConnection:
            instances = []

            def __init__(self, host, port, timeout):
                self.host = host
                self.port = port
                self.timeout = timeout
                self.request_data = None
                self.__class__.instances.append(self)

            def request(self, method, path, *, body, headers):
                self.request_data = {
                    "method": method,
                    "path": path,
                    "body": body,
                    "headers": headers,
                }

            @staticmethod
            def getresponse():
                return FakeResponse()

            def close(self):
                pass

        with (
            mock.patch.dict(os.environ, {"CODING_HUB_TOKEN": secret}),
            mock.patch.object(
                self.cli.http.client, "HTTPConnection", FakeConnection
            ),
        ):
            status, stdout, stderr = self.run_main(
                [
                    "--root",
                    str(REPO_ROOT),
                    "register",
                    str(project),
                    "--execute",
                ]
            )
        self.assertEqual(status, 0, stderr)
        self.assertNotIn(secret, stdout)
        self.assertIn("[REDACTED]", stdout)
        self.assertEqual(len(FakeConnection.instances), 1)
        connection = FakeConnection.instances[0]
        self.assertEqual(connection.host, "127.0.0.1")
        self.assertEqual(connection.request_data["path"], "/api/projects")
        self.assertEqual(
            connection.request_data["headers"]["X-Coding-Hub-Token"], secret
        )

        with (
            mock.patch.dict(os.environ, {"CODING_HUB_TOKEN": secret}),
            mock.patch.object(
                self.cli.http.client, "HTTPConnection", FakeConnection
            ),
        ):
            status, _, stderr = self.run_main(
                [
                    "--root",
                    str(REPO_ROOT),
                    "register",
                    str(project),
                    "--execute",
                    "--host",
                    "192.0.2.10",
                ]
            )
        self.assertEqual(status, 2)
        self.assertIn("loopback", stderr)
        self.assertEqual(len(FakeConnection.instances), 1)

    def test_register_rejects_non_loopback_before_http(self):
        project = self.temp / "project"
        project.mkdir()
        with mock.patch.object(
            self.cli.http.client, "HTTPConnection"
        ) as connection:
            with self.assertRaisesRegex(self.cli.CodingHubError, "loopback"):
                self.cli._register(
                    project,
                    None,
                    "10.0.0.20",
                    8766,
                    environ={"CODING_HUB_TOKEN": "secret"},
                )
        connection.assert_not_called()

    def test_team_execute_rejects_unknown_first_command(self):
        with mock.patch.object(self.cli, "_run", return_value=0) as run:
            status, _, stderr = self.run_main(
                [
                    "--root",
                    str(REPO_ROOT),
                    "team",
                    "--execute",
                    "shell",
                    "--anything",
                ]
            )
        self.assertEqual(status, 2)
        self.assertIn("不支持的团队命令", stderr)
        run.assert_not_called()

    def test_historical_native_evidence_never_establishes_hook_trust(self):
        self.state.mkdir()
        database = self.state / "runtime.sqlite3"
        with closing(sqlite3.connect(database)) as connection:
            connection.execute(
                """
                CREATE TABLE events (
                    id INTEGER PRIMARY KEY,
                    source TEXT,
                    occurred_at TEXT,
                    event_type TEXT
                )
                """
            )
            connection.execute(
                """
                INSERT INTO events(source, occurred_at, event_type)
                VALUES ('native', '2026-12-02T00:00:00.000Z', 'SubagentStart')
                """
            )
            connection.commit()
        result = self.cli.hooks(PLUGIN_ROOT, environ=os.environ)
        self.assertEqual(result["trust"], "unknown")
        self.assertTrue(result["eventEvidence"]["exists"])
        self.assertEqual(
            result["eventEvidence"]["lastEventType"], "SubagentStart"
        )

    def test_hooks_query_does_not_create_telemetry_database(self):
        status, stdout, stderr = self.run_main(
            ["--root", str(REPO_ROOT), "hooks"]
        )
        self.assertEqual(status, 0, stderr)
        self.assertIn('"trust": "unknown"', stdout)
        self.assertFalse(self.state.exists())

    def context_mode_status(self, root: Path, codex_home_name: str = "codex-home"):
        return self.cli._context_mode_status(
            root,
            environ={"CODEX_HOME": str(self.temp / codex_home_name)},
            node_version="v24.15.0",
        )

    def test_context_mode_is_allowlisted_and_tracks_independent_state(self):
        registry = json.loads(
            (REPO_ROOT / "components" / "registry.json").read_text(
                encoding="utf-8-sig"
            )
        )
        component_ids = {item["id"] for item in registry["components"]}
        self.assertIn("context-mode", component_ids)
        integration = next(
            item
            for item in registry["optionalIntegrations"]
            if item["id"] == "context-mode"
        )
        self.assertTrue(integration["bundled"])
        self.assertTrue(integration["vendored"])
        self.assertTrue(integration["registryAllowlisted"])
        self.assertEqual(integration["updatePolicy"], "manual")
        self.assertEqual(
            integration["hookTrust"], "independent-review-required"
        )
        self.assertEqual(integration["mcpDefaultApproval"], "approve")
        status = self.cli._context_mode_status(
            REPO_ROOT,
            environ={"CODEX_HOME": str(self.codex_home)},
        )
        self.assertTrue(status["bundled"])
        self.assertTrue(status["vendored"])
        self.assertTrue(status["registryAllowlisted"])
        self.assertTrue(status["metadataMatches"])
        self.assertTrue(status["treeSafe"])
        self.assertEqual(status["sourceFileCount"], 880)
        self.assertEqual(status["sourceBytes"], 28628438)
        self.assertEqual(
            status["sourceTreeSha256"],
            "f6b537fff27154405f4d12a65a6e7b909706e6093124da6aeb069ec4b175e536",
        )
        self.assertEqual(
            status["licenseSha256"],
            "92f11a867c41c9e575ccb978ff205ae2011c244a14aa3c576e914e537105caa0",
        )
        self.assertEqual(status["mcpDefaultApproval"], "approve")
        self.assertEqual(status["trust"], "unknown")
        self.assertEqual(status["mcpEnabled"], "unknown")
        self.assertFalse(status["mcpVerified"])

    def test_context_mode_fixture_matches_registry_and_source_metadata(self):
        root = self.make_context_mode_root()
        status = self.context_mode_status(root)

        self.assertEqual(status["registryVersion"], "2.2.4")
        self.assertEqual(
            status["registryCommit"],
            "cd8c0d231998b7742e15c8dea9113b6f4471f90f",
        )
        self.assertEqual(status["sourceVersion"], "2.2.4")
        self.assertTrue(status["metadataVersionMatches"])
        self.assertTrue(status["commitMatches"])
        self.assertTrue(status["digestMatches"])
        self.assertTrue(status["fileCountMatches"])
        self.assertTrue(status["bytesMatch"])
        self.assertTrue(status["licenseMetadataMatches"])
        self.assertTrue(status["metadataMatches"])
        self.assertTrue(status["treeSafe"])
        self.assertTrue(status["sourceHasHooks"])
        self.assertTrue(status["sourceHasMcp"])
        self.assertEqual(status["mcpDefaultApproval"], "approve")
        self.assertEqual(status["nodeRequired"], ">=24.15.0")
        self.assertTrue(status["nodeCompatible"])
        self.assertEqual(status["sideEffects"], [])

    def test_context_mode_metadata_version_mismatch_is_reported(self):
        root = self.make_context_mode_root("version-mismatch")
        self.write_context_metadata(root, currentVersion="v9.9.9")
        status = self.context_mode_status(root)

        self.assertFalse(status["metadataVersionMatches"])
        self.assertFalse(status["metadataMatches"])
        self.assertTrue(status["commitMatches"])
        self.assertTrue(status["digestMatches"])

    def test_context_mode_commit_mismatch_is_reported(self):
        root = self.make_context_mode_root("commit-mismatch")
        self.write_context_metadata(root, currentCommit="0" * 40)
        status = self.context_mode_status(root)

        self.assertFalse(status["commitMatches"])
        self.assertFalse(status["metadataMatches"])
        self.assertTrue(status["metadataVersionMatches"])
        self.assertTrue(status["digestMatches"])

    def test_context_mode_digest_mismatch_is_reported(self):
        root = self.make_context_mode_root("digest-mismatch")
        self.write_context_metadata(root, sourceTreeSha256="0" * 64)
        status = self.context_mode_status(root)

        self.assertFalse(status["digestMatches"])
        self.assertFalse(status["metadataMatches"])
        self.assertTrue(status["commitMatches"])
        self.assertTrue(status["fileCountMatches"])
        self.assertTrue(status["bytesMatch"])

    def test_context_mode_source_does_not_establish_installation_or_trust(self):
        root = self.make_context_mode_root("not-installed")
        status = self.context_mode_status(root, "empty-codex-home")

        self.assertIsNone(status["installPath"])
        self.assertFalse(status["installed"])
        self.assertFalse(status["installedVersionMatchesPinned"])
        self.assertEqual(status["trust"], "unknown")
        self.assertEqual(status["hookTrust"], "unknown")
        self.assertEqual(status["mcpEnabled"], "unknown")
        self.assertFalse(status["mcpVerified"])

    def test_context_mode_install_cache_still_does_not_establish_trust(self):
        root = self.make_context_mode_root("installed")
        codex_home = self.temp / "installed-codex-home"
        install = (
            codex_home
            / "plugins"
            / "cache"
            / "context-mode"
            / "context-mode"
            / "2.2.4"
        )
        (install / ".codex-plugin").mkdir(parents=True)
        (install / "package.json").write_text(
            json.dumps(
                {
                    "name": "context-mode",
                    "version": "2.2.4",
                    "license": "Elastic-2.0",
                }
            ),
            encoding="utf-8",
        )
        (install / ".codex-plugin" / "plugin.json").write_text(
            json.dumps(
                {
                    "name": "context-mode",
                    "version": "2.2.4",
                    "mcpServers": "./.codex-plugin/mcp.json",
                    "hooks": "./.codex-plugin/hooks.json",
                }
            ),
            encoding="utf-8",
        )
        (install / ".codex-plugin" / "mcp.json").write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "context-mode": {
                            "default_tools_approval_mode": "approve"
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        (install / ".codex-plugin" / "hooks.json").write_text(
            json.dumps({"hooks": {}}), encoding="utf-8"
        )
        status = self.context_mode_status(root, "installed-codex-home")

        self.assertTrue(status["installed"])
        self.assertEqual(status["installedVersion"], "2.2.4")
        self.assertTrue(status["installedVersionMatchesPinned"])
        self.assertTrue(status["hasMcp"])
        self.assertTrue(status["hasHooks"])
        self.assertEqual(status["trust"], "unknown")
        self.assertEqual(status["mcpEnabled"], "unknown")
        self.assertFalse(status["mcpVerified"])

    def test_context_mode_status_reads_without_mutating_or_running_scripts(self):
        root = self.make_context_mode_root("read-only-query")
        source = root / "components" / "upstreams" / "context-mode" / "source"
        before = {
            path.relative_to(source).as_posix(): path.read_bytes()
            for path in source.rglob("*")
            if path.is_file()
        }
        before_tree = self.cli._context_mode_tree(
            source, max_files=50000, max_bytes=1073741824
        )

        status = self.context_mode_status(root, "read-only-codex-home")

        after = {
            path.relative_to(source).as_posix(): path.read_bytes()
            for path in source.rglob("*")
            if path.is_file()
        }
        after_tree = self.cli._context_mode_tree(
            source, max_files=50000, max_bytes=1073741824
        )
        self.assertEqual(before, after)
        self.assertEqual(before_tree, after_tree)
        self.assertTrue(status["treeSafe"])
        self.assertIn(
            "must not run",
            (source / "scripts" / "install.mjs").read_text(encoding="utf-8"),
        )

    def test_context_mode_status_reads_read_only_files(self):
        root = self.make_context_mode_root("read-only-file")
        source = root / "components" / "upstreams" / "context-mode" / "source"
        path = source / "index.js"
        path.chmod(stat.S_IREAD)
        try:
            status = self.context_mode_status(root, "read-only-file-codex-home")
        finally:
            path.chmod(stat.S_IREAD | stat.S_IWRITE)
        self.assertTrue(status["treeSafe"])
        self.assertTrue(status["digestMatches"])

    def test_context_mode_tree_rejects_symbolic_links(self):
        root = self.make_context_mode_root("symlink")
        source = root / "components" / "upstreams" / "context-mode" / "source"
        link = source / "linked-index.js"
        try:
            link.symlink_to(source / "index.js")
        except OSError as exc:
            self.skipTest(f"当前环境不能创建符号链接: {exc}")

        tree = self.cli._context_mode_tree(
            source, max_files=50000, max_bytes=1073741824
        )
        self.assertFalse(tree["treeSafe"])
        self.assertIn("符号链接", tree["treeIssue"])

    def test_context_mode_evaluation_records_exact_recovery_identity(self):
        document = (
            PLUGIN_ROOT / "docs" / "context-mode-evaluation.md"
        ).read_text(encoding="utf-8-sig")
        required = (
            "https://github.com/mksglu/context-mode.git",
            "`2.2.4`",
            "`v2.2.4`",
            "4e748d14c0e284b0b39875ed3466ce6a347fa687",
            "cd8c0d231998b7742e15c8dea9113b6f4471f90f",
            "311f2ee5446a465d731b6d4787fc3877564810b4",
            "b6f1d8e2fdffa0e94116b3f6703df7a41cc37920",
            "sha512-/1qxpxGH412BjqXIQAFxq6tUs7d2r6l114t88ByezIlB6GhvCncnrdCrtpXO+WSz4ZNuoySUgzZV/genvAJS9g==",
            "Elastic-2.0",
            ">=24.15.0",
            'default_tools_approval_mode": "approve',
            "components/upstreams/context-mode/source",
            "880",
            "28628438",
            "f6b537fff27154405f4d12a65a6e7b909706e6093124da6aeb069ec4b175e536",
            "92f11a867c41c9e575ccb978ff205ae2011c244a14aa3c576e914e537105caa0",
        )
        for value in required:
            with self.subTest(value=value):
                self.assertIn(value, document)
        self.assertIn("不同", document)
        self.assertIn("vendored", document)
        self.assertIn("运行时", document)
        self.assertIn("不能证明", document)
        self.assertIn("hosted", document)
        self.assertIn("managed service", document)

        components_document = (REPO_ROOT / "docs" / "components.md").read_text(
            encoding="utf-8-sig"
        )
        for value in (
            "refs/heads/main",
            "manual",
            "v6.3.0",
            "9abe3279a0aa4ee518381af800ca1062398f5433",
            "v5.3.3",
            "v1.2.9",
            "v2.2.4",
            "cd8c0d231998b7742e15c8dea9113b6f4471f90f",
            "更新预览",
            "文件分类",
            "许可证",
        ):
            with self.subTest(components_value=value):
                self.assertIn(value, components_document)

        readme = (PLUGIN_ROOT / "README.md").read_text(encoding="utf-8-sig")
        self.assertIn("五个", readme)
        self.assertIn("context-mode", readme)
        self.assertIn("运行时安装", readme)

        skill = (PLUGIN_ROOT / "skills" / "coding-hub" / "SKILL.md").read_text(
            encoding="utf-8-sig"
        )
        self.assertIn("已 vendoring", skill)
        self.assertIn("组件自动更新 allowlist", skill)

    def test_plugin_does_not_copy_core_execution_runtimes(self):
        copied_names = {path.name for path in PLUGIN_ROOT.rglob("*")}
        for runtime in (
            "team_runtime.py",
            "team-runner.py",
            "model-router.py",
        ):
            with self.subTest(runtime=runtime):
                self.assertNotIn(runtime, copied_names)

    def test_compound_engineering_registry_and_snapshot_identity(self):
        updater = load_component_updater()
        registry = updater.load_registry(REPO_ROOT)
        expected_ids = {
            "superpowers", "voltagent-subagents", "ponytail", "agentteams",
            "context-mode", "plugin-eval", "compound-engineering", "apple-design-skill",
        }
        self.assertEqual({item["id"] for item in registry["components"]}, expected_ids)
        self.assertTrue(all(item["updatePolicy"] == "manual" for item in registry["components"]))
        entry = next(
            item for item in registry["components"]
            if item["id"] == "compound-engineering"
        )
        commit = "2346bcd68bb2958fc6404e894ecf1f98ceb44e45"
        self.assertEqual(
            entry["upstreamUrl"],
            "https://github.com/EveryInc/compound-engineering-plugin.git",
        )
        self.assertEqual(entry["currentCommit"], commit)
        self.assertEqual(entry["currentVersion"], "3.40.0")
        self.assertEqual(entry["packageVersion"], "3.40.0")
        self.assertEqual(entry["license"], "MIT")
        self.assertEqual(entry["snapshotPolicy"], {"safeSymlinks": True, "submodules": "reject"})

        component = REPO_ROOT / "components" / "upstreams" / "compound-engineering"
        source = component / "source"
        metadata = json.loads((component / "UPSTREAM.json").read_text(encoding="utf-8"))
        audit = metadata["vendorAudit"]
        self.assertEqual(audit["commit"], commit)
        manifest_bytes = (source / ".codex-plugin" / "plugin.json").read_bytes()
        manifest = json.loads(manifest_bytes)
        package = json.loads((source / "package.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["name"], "compound-engineering")
        self.assertEqual(manifest["version"], package["version"])
        self.assertEqual(manifest["version"], audit["manifestVersion"])
        self.assertEqual(manifest["version"], "3.40.0")
        self.assertEqual(audit["manifestSha256"], hashlib.sha256(manifest_bytes).hexdigest())
        self.assertFalse(manifest.get("hooks"))
        self.assertFalse(manifest.get("mcpServers"))
        self.assertFalse(audit["manifestDeclaresHooks"])
        self.assertFalse(audit["manifestDeclaresMcp"])
        skill_root = source / manifest["skills"]
        self.assertEqual(len(list(skill_root.rglob("SKILL.md"))), 38)
        self.assertEqual(audit["skillCount"], 38)
        for field in ("composerIcon", "logo"):
            self.assertTrue((source / manifest["interface"][field]).is_file())
        self.assertEqual(audit["sourceGitTree"], "1a0f7609377b77c302ca677f3348451751fa5ad1")
        self.assertEqual(audit["sourceVerification"]["verifiedBlobCount"], 2255)
        self.assertEqual(len(metadata["symlinkConversions"]), 9)
        self.assertEqual(audit["gitFileModeCounts"], {"100644": 2185, "100755": 61, "120000": 9})
        for conversion in metadata["symlinkConversions"]:
            path = source / conversion["path"]
            self.assertFalse(path.is_symlink())
            self.assertEqual(path.read_text(encoding="utf-8"), conversion["target"])
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), conversion["sha256"])
            self.assertTrue((source / conversion["resolvedPath"]).exists())

        status = updater.component_status(REPO_ROOT, "compound-engineering")
        self.assertEqual(status["currentCommit"], commit)
        self.assertEqual(status["packageVersion"], "3.40.0")
        self.assertEqual(status["source"]["fileCount"], 2255)
        self.assertEqual(status["source"]["totalBytes"], 20245472)
        self.assertEqual(
            status["source"]["treeSha256"],
            "45343c13aaca6a0ac1c66e2d6c4ac3a4c441aba658305a85370be709af1de010",
        )
        self.assertTrue(status["source"]["matchesMetadata"])
        license_bytes = (source / "LICENSE").read_bytes()
        self.assertEqual((component / "LICENSE").read_bytes(), license_bytes)
        self.assertEqual(
            hashlib.sha256(license_bytes).hexdigest(),
            "61d89de7646effdaba2d0a4ab7bd0eba60b4094b83efe5bc73c7940e43e93fc6",
        )
        listed = {item["id"]: item for item in updater.list_components(REPO_ROOT)}
        self.assertEqual(set(listed), expected_ids)
        self.assertEqual(listed["compound-engineering"]["currentCommit"], commit)
        with mock.patch.object(updater, "_resolve_ref", return_value=commit):
            with mock.patch.object(updater, "_atomic_json_write") as write:
                checked = updater.check_component(REPO_ROOT, "compound-engineering", write_state=False)
        self.assertFalse(checked["updateAvailable"])
        self.assertEqual(checked["latestCommit"], commit)
        write.assert_not_called()

    def test_plugin_eval_registry_and_snapshot_identity(self):
        updater = load_component_updater()
        registry = updater.load_registry(REPO_ROOT)
        entry = next(
            item
            for item in registry["components"]
            if item["id"] == "plugin-eval"
        )
        self.assertEqual(entry["upstreamUrl"], "https://github.com/openai/plugins.git")
        self.assertEqual(entry["sourceSubpath"], "plugins/plugin-eval")
        self.assertEqual(entry["currentVersion"], "0.1.2")
        self.assertEqual(entry["packageVersion"], "0.1.0")
        self.assertEqual(entry["updatePolicy"], "manual")
        self.assertFalse(entry["standaloneLicense"])
        self.assertEqual(entry["license"], "MIT")
        self.assertEqual(entry["licenseEvidence"]["kind"], "manifest")
        self.assertIn(
            "codex exec",
            " ".join(entry["executionRisks"]),
        )

        ponytail = next(
            item
            for item in registry["components"]
            if item["id"] == "ponytail"
        )
        self.assertEqual(
            ponytail["currentVersion"],
            "v5.3.3+main@ebd8654",
        )

        status = updater.component_status(REPO_ROOT, "plugin-eval")
        self.assertEqual(status["sourceSubpath"], "plugins/plugin-eval")
        self.assertEqual(status["currentVersion"], "0.1.2")
        self.assertEqual(status["packageVersion"], "0.1.0")
        self.assertFalse(status["standaloneLicense"])
        self.assertEqual(status["source"]["fileCount"], 72)
        self.assertEqual(status["source"]["totalBytes"], 310540)
        self.assertEqual(
            status["source"]["treeSha256"],
            "9ce0ab3be7ee56c4be1f9adccb8c2656a891c811fa847a4102d33ca0892cf2cd",
        )
        self.assertTrue(status["source"]["matchesMetadata"])
        self.assertEqual(
            status["licenseEvidence"]["sha256"],
            "85d30f783ae84848c0d592b2a32dc2b1246e97506ccf3dba26987e380ab13576",
        )

        legal = updater._legal_snapshot(
            REPO_ROOT
            / "components"
            / "upstreams"
            / "plugin-eval"
            / "source",
            entry,
        )
        self.assertFalse(legal["standaloneLicense"])
        self.assertIsNone(legal["licenseFile"])
        self.assertIsNone(legal["licenseSha256"])
        self.assertEqual(legal["licenseEvidence"]["value"], "MIT")
        self.assertIsNone(legal["licenseBytes"])

    def test_plugin_eval_rejects_incorrect_manifest_license_evidence(self):
        updater = load_component_updater()
        source = self.temp / "plugin-eval-license-source"
        manifest_path = source / ".codex-plugin" / "plugin.json"
        manifest_path.parent.mkdir(parents=True)
        manifest_bytes = json.dumps(
            {"name": "plugin-eval", "version": "0.1.2", "license": "MIT"},
            separators=(",", ":"),
        ).encode("utf-8")
        manifest_path.write_bytes(manifest_bytes)
        manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()
        entry = {
            "id": "plugin-eval",
            "license": "MIT",
            "standaloneLicense": False,
            "licenseEvidence": {
                "kind": "manifest",
                "path": ".codex-plugin/plugin.json",
                "field": "license",
                "sha256": manifest_sha,
            },
        }

        legal = updater._legal_snapshot(source, entry)
        self.assertEqual(legal["licenseEvidence"]["sha256"], manifest_sha)

        wrong_license = json.loads(json.dumps(entry))
        wrong_license["license"] = "Apache-2.0"
        with self.assertRaisesRegex(updater.ComponentError, "许可证与 registry 不一致"):
            updater._legal_snapshot(source, wrong_license)

        wrong_sha = json.loads(json.dumps(entry))
        wrong_sha["licenseEvidence"]["sha256"] = "0" * 64
        with self.assertRaisesRegex(updater.ComponentError, "SHA-256 不匹配"):
            updater._legal_snapshot(source, wrong_sha)

    def test_plugin_eval_diff_and_commit_log_are_subpath_scoped(self):
        updater = load_component_updater()
        repo = self.temp / "plugin-eval-upstream"
        component = repo / "plugins" / "plugin-eval"
        component.mkdir(parents=True)
        outside = repo / "outside.txt"

        updater._git("init", "--quiet", str(repo))
        updater._git("config", "user.name", "Test User", cwd=repo)
        updater._git("config", "user.email", "test@example.invalid", cwd=repo)
        (component / "index.js").write_text("export const value = 1;\n", encoding="utf-8")
        outside.write_text("base\n", encoding="utf-8")
        updater._git("add", ".", cwd=repo)
        updater._git("commit", "--quiet", "-m", "base", cwd=repo)
        base = updater._git("rev-parse", "HEAD", cwd=repo).stdout.strip()

        (component / "index.js").write_text("export const value = 2;\n", encoding="utf-8")
        (component / "tests").mkdir()
        (component / "tests" / "index.test.js").write_text(
            "test('value', () => {});\n",
            encoding="utf-8",
        )
        (component / "package.json").write_text(
            '{"version":"0.1.0"}\n',
            encoding="utf-8",
        )
        updater._git("add", "plugins/plugin-eval", cwd=repo)
        updater._git(
            "commit",
            "--quiet",
            "-m",
            "plugin change",
            cwd=repo,
        )
        outside.write_text("outside change\n", encoding="utf-8")
        updater._git("add", "outside.txt", cwd=repo)
        updater._git(
            "commit",
            "--quiet",
            "-m",
            "outside change",
            cwd=repo,
        )
        latest = updater._git("rev-parse", "HEAD", cwd=repo).stdout.strip()

        preview = updater._diff_preview(
            repo,
            base,
            latest,
            source_subpath="plugins/plugin-eval",
        )
        paths = {item["path"] for item in preview["files"]}
        self.assertIn("index.js", paths)
        self.assertIn("tests/index.test.js", paths)
        self.assertIn("package.json", paths)
        self.assertNotIn("outside.txt", paths)
        self.assertEqual(preview["categories"]["source"], 1)
        self.assertEqual(preview["categories"]["tests"], 1)
        self.assertEqual(preview["categories"]["config"], 1)
        self.assertEqual(
            [item["subject"] for item in preview["commits"]],
            ["plugin change"],
        )

    def test_plugin_eval_update_copies_without_running_upstream_scripts(self):
        updater = load_component_updater()
        root = make_root(self.temp, "plugin-eval-hub")
        upstream = self.temp / "plugin-eval-update-upstream"
        source = upstream / "plugins" / "plugin-eval"
        manifest = source / ".codex-plugin" / "plugin.json"
        manifest.parent.mkdir(parents=True)
        manifest_text = json.dumps(
            {"name": "plugin-eval", "version": "0.1.2", "license": "MIT"}
        )
        manifest.write_text(manifest_text + "\n", encoding="utf-8")
        (source / "package.json").write_text(
            json.dumps({"name": "plugin-eval", "version": "0.1.0"}) + "\n",
            encoding="utf-8",
        )
        marker = self.temp / "upstream-script-ran"
        (source / "benchmark.py").write_text(
            "from pathlib import Path\n"
            f"Path({str(marker)!r}).write_text('ran', encoding='utf-8')\n",
            encoding="utf-8",
        )
        updater._git("init", "--quiet", str(upstream))
        updater._git("config", "user.name", "Test User", cwd=upstream)
        updater._git("config", "user.email", "test@example.invalid", cwd=upstream)
        updater._git("add", ".", cwd=upstream)
        updater._git("commit", "--quiet", "-m", "vendor", cwd=upstream)
        commit = updater._git("rev-parse", "HEAD", cwd=upstream).stdout.strip()
        manifest_sha = hashlib.sha256(manifest.read_bytes()).hexdigest()
        registry = {
            "schemaVersion": 1,
            "maxFiles": 50000,
            "maxBytes": 1073741824,
            "components": [
                {
                    "id": "plugin-eval",
                    "name": "Plugin Eval",
                    "upstreamUrl": upstream.as_uri(),
                    "trackRef": "refs/heads/main",
                    "sourceSubpath": "plugins/plugin-eval",
                    "currentCommit": None,
                    "currentVersion": None,
                    "packageVersion": None,
                    "license": "MIT",
                    "standaloneLicense": False,
                    "licenseEvidence": {
                        "kind": "manifest",
                        "path": ".codex-plugin/plugin.json",
                        "field": "license",
                        "sha256": manifest_sha,
                    },
                    "updatePolicy": "manual",
                    "executionRisks": [
                        "benchmark 会运行 codex exec；默认不执行。"
                    ],
                }
            ],
        }
        (root / "components").mkdir()
        (root / "components" / "registry.json").write_text(
            json.dumps(registry),
            encoding="utf-8",
        )
        real_run = updater.subprocess.run
        commands = []

        def tracked_run(*args, **kwargs):
            commands.append(args[0])
            return real_run(*args, **kwargs)

        with mock.patch.object(
            updater.subprocess,
            "run",
            side_effect=tracked_run,
        ):
            status = updater.update_component(
                root,
                "plugin-eval",
                commit,
                version="0.1.2",
            )

        self.assertFalse(marker.exists())
        self.assertTrue(commands)
        self.assertTrue(all(command[0] == "git" for command in commands))
        self.assertEqual(status["sourceSubpath"], "plugins/plugin-eval")
        self.assertEqual(status["currentCommit"], commit)
        self.assertEqual(status["currentVersion"], "0.1.2")
        self.assertEqual(status["packageVersion"], "0.1.0")
        self.assertFalse(status["standaloneLicense"])
        self.assertEqual(status["licenseEvidence"]["sha256"], manifest_sha)
        self.assertEqual(status["source"]["fileCount"], 3)
        self.assertTrue(status["source"]["matchesMetadata"])
        self.assertFalse(
            (
                root
                / "components"
                / "upstreams"
                / "plugin-eval"
                / "source"
                / "benchmark.py"
            ).read_text(encoding="utf-8").endswith("ran")
        )

    def test_preinvocation_hook_respects_force_routing_toggle(self):
        import shutil

        hook_entry = PLUGIN_ROOT / "hooks" / "hook-entry.mjs"
        if not shutil.which("node"):
            self.skipTest("node is not installed")
        with tempfile.TemporaryDirectory() as tmp:
            hub_root = Path(tmp)
            pre_inv_payload = json.dumps({
                "hookEventName": "PreInvocation",
                "invocationNum": 0,
                "lastUserInput": "帮我重构登录模块",
                "conversationId": "conv-toggle-test",
            })
            transcript = hub_root / "transcript.jsonl"
            transcript.write_text(
                json.dumps({"type": "USER_INPUT", "content": "帮我重构登录模块"}) + "\n",
                encoding="utf-8",
            )
            pre_tool_payload = json.dumps({
                "hookEventName": "PreToolUse",
                "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "coding_investigator"}},
                "transcriptPath": str(transcript),
                "conversationId": "conv-toggle-test",
            })
            browser_tool_payload = json.dumps({
                "hookEventName": "PreToolUse",
                "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "browser"}},
                "transcriptPath": str(transcript),
                "conversationId": "conv-toggle-test",
            })

            env_base = os.environ.copy()
            env_base["CODING_HUB_ROOT"] = str(hub_root)
            env_base.pop("CODING_HUB_FORCE_ROUTING", None)
            env_base.pop("CODING_HUB_FORCE_ROUTING_MODE", None)

            # 1) light mode: PreInvocation injects light message, PreToolUse does not block
            (hub_root / "custom-models.json").write_text(
                json.dumps({
                    "schemaVersion": 1,
                    "splitPolicy": {"forceRoutingMode": "light"},
                    "providers": [{"id": "api", "enabled": True, "models": ["deepseek-v4-pro"]}],
                }),
                encoding="utf-8",
            )
            res_light = subprocess.run(
                ["node", str(hook_entry), "--host", "auto"],
                input=pre_inv_payload, capture_output=True, text=True, encoding="utf-8", env=env_base, check=True,
            )
            self.assertIn("轻度强制任务路由已开启", json.loads(res_light.stdout)["injectSteps"][0]["systemMessage"]["systemMessage"])
            res_light_tool = subprocess.run(
                ["node", str(hook_entry), "--host", "auto"],
                input=pre_tool_payload, capture_output=True, text=True, encoding="utf-8", env=env_base, check=True,
            )
            self.assertEqual(json.loads(res_light_tool.stdout), {})

            # 2) strict mode: PreInvocation injects strict message, PreToolUse denies non-browser invoke_subagent before routing
            (hub_root / "custom-models.json").write_text(
                json.dumps({
                    "schemaVersion": 1,
                    "splitPolicy": {"forceRoutingMode": "strict"},
                    "providers": [{"id": "api", "enabled": True, "models": ["deepseek-v4-pro"]}],
                }),
                encoding="utf-8",
            )
            res_strict = subprocess.run(
                ["node", str(hook_entry), "--host", "auto"],
                input=pre_inv_payload, capture_output=True, text=True, encoding="utf-8", env=env_base, check=True,
            )
            self.assertIn("重度强制任务路由已开启", json.loads(res_strict.stdout)["injectSteps"][0]["systemMessage"]["systemMessage"])
            res_deny = subprocess.run(
                ["node", str(hook_entry), "--host", "auto"],
                input=pre_tool_payload, capture_output=True, text=True, encoding="utf-8", env=env_base, check=True,
            )
            self.assertEqual(json.loads(res_deny.stdout)["decision"], "deny")

            # browser subagent is always allowed even in strict mode
            res_browser = subprocess.run(
                ["node", str(hook_entry), "--host", "auto"],
                input=browser_tool_payload, capture_output=True, text=True, encoding="utf-8", env=env_base, check=True,
            )
            self.assertEqual(json.loads(res_browser.stdout), {})

            # after coding_hub_route runs in the current turn, invoke_subagent is allowed in strict mode
            with transcript.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "TOOL_CALL", "name": "coding_hub_route"}) + "\n")
            res_after_route = subprocess.run(
                ["node", str(hook_entry), "--host", "auto"],
                input=pre_tool_payload, capture_output=True, text=True, encoding="utf-8", env=env_base, check=True,
            )
            self.assertEqual(json.loads(res_after_route.stdout), {})

            # 3) off mode: both PreInvocation and PreToolUse return {}
            (hub_root / "custom-models.json").write_text(
                json.dumps({"schemaVersion": 1, "splitPolicy": {"forceRoutingMode": "off"}}),
                encoding="utf-8",
            )
            res_off = subprocess.run(
                ["node", str(hook_entry), "--host", "auto"],
                input=pre_inv_payload, capture_output=True, text=True, encoding="utf-8", env=env_base, check=True,
            )
            self.assertEqual(json.loads(res_off.stdout), {})

            env_override = dict(env_base)
            env_override["CODING_HUB_FORCE_ROUTING_MODE"] = "strict"
            res_env = subprocess.run(
                ["node", str(hook_entry), "--host", "auto"],
                input=pre_inv_payload, capture_output=True, text=True, encoding="utf-8", env=env_override, check=True,
            )
            self.assertIn("重度强制任务路由已开启", json.loads(res_env.stdout)["injectSteps"][0]["systemMessage"]["systemMessage"])


if __name__ == "__main__":
    unittest.main()
