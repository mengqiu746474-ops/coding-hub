from __future__ import annotations

import importlib.util
import http.client
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen


SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "task-model-routing" / "scripts"


def load_control_center():
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    spec = importlib.util.spec_from_file_location("_coding_hub_control_center_test", SCRIPTS / "control_center.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ControlCenterTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state = Path(directory.name).resolve()
        self.enterContext(
            mock.patch.object(
                tempfile,
                "gettempdir",
                return_value=str(self.state / "system-temp"),
            )
        )
        self.enterContext(mock.patch.dict(os.environ, CODING_HUB_STATE_DIR=str(self.state / "state"), CODEX_HOME=str(self.state / "codex-home")))
        self.cc = load_control_center()
        self.cc._invalidate_snapshot_quota_cache()
        self.cc._LIVE_HOST_LAST_ATTEMPT.clear()
        self.token = "test-token-123"
        self.server = self.cc.HubServer(("127.0.0.1", 0), self.token)
        self.port = self.server.server_address[1]
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=False)
        self._thread.start()
        self.addCleanup(self._stop_server)

    def _stop_server(self):
        self.server.shutdown()
        self._thread.join(timeout=5)
        self.server.server_close()

    def base(self, path: str):
        return f"http://127.0.0.1:{self.port}{path}"

    def get(self, path: str, headers=None):
        request = Request(self.base(path), headers=headers or {})
        try:
            with urlopen(request, timeout=5) as response:
                return response.status, response.read().decode("utf-8"), response.headers
        except HTTPError as exc:
            return exc.code, exc.read().decode("utf-8"), exc.headers

    def post(self, path: str, payload: dict, headers=None):
        request = Request(
            self.base(path),
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", **(headers or {})},
            method="POST",
        )
        try:
            with urlopen(request, timeout=5) as response:
                return response.status, response.read().decode("utf-8")
        except HTTPError as exc:
            return exc.code, exc.read().decode("utf-8")

    def test_healthz_and_snapshot_and_bootstrap(self):
        self.assertEqual(self.get("/healthz")[0], 200)
        status, body, _ = self.get("/api/snapshot")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data["counts"]["active"], 0)
        self.assertIn("projects", data)
        self.assertIn("components", data)
        status, body, _ = self.get("/api/bootstrap")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["token"], self.token)

    def test_component_registry_is_exposed_without_write_token(self):
        status, body, _ = self.get("/api/components")
        self.assertEqual(status, 200)
        ids = {component["id"] for component in json.loads(body)["components"]}
        self.assertIn("ponytail", ids)
        self.assertIn("agentteams", ids)

    def test_write_requires_token(self):
        status, body = self.post("/api/projects", {"path": str(self.state)})
        self.assertEqual(status, 403)

    def test_muse_browser_endpoints_validate_and_authenticate_without_auto_wake(self):
        muse = self.cc.muse_browser
        api = "/api/muse-browser"
        settings_api = api + "/settings"
        wake_api = api + "/wake"
        port = 9337 if self.port != 9337 else 9338
        updated = {"port": port, "browser": "edge"}
        auth = {"X-Coding-Hub-Token": self.token}
        with (
            mock.patch.object(muse, "configured_bridge", return_value=(None, None, 9222)),
            mock.patch.object(muse, "bridge_command", return_value=None),
            mock.patch.object(muse, "_endpoint", return_value="offline"),
            mock.patch.object(muse, "wake", return_value={"status": {"state": "starting"}}) as wake,
        ):
            status, body, _ = self.get(api)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["settings"], {"port": 9222, "browser": "default"})
            wake.assert_not_called()
            self.assertEqual(self.post(settings_api, updated)[0], 403)
            self.assertEqual(self.post(wake_api, {})[0], 403)
            self.assertEqual(self.post(settings_api, {**updated, "port": self.port}, auth)[0], 400)
            self.assertEqual(self.post(wake_api, {"url": "https://example.invalid"}, auth)[0], 400)
            wake.assert_not_called()
            status, body = self.post(settings_api, updated, auth)
            self.assertEqual(status, 200)
            payload = json.loads(body)
            self.assertEqual(payload["settings"], updated)
            self.assertEqual(payload["bridge"]["routedPort"], port)
            self.assertEqual(json.loads(self.get(api)[1])["settings"], updated)
            wake.assert_not_called()
            status, body = self.post(wake_api, {}, auth)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["status"]["state"], "starting")
            wake.assert_called_once_with(self.state / "state", console_port=self.port)

    def test_review_settings_http_round_trip_requires_token_for_changes(self):
        api = "/api/review-settings"
        refresh = "/api/review-models/refresh"
        router = self.cc.review_settings.load_router()
        manual = {"mode": "manual", "model": "test/manual-absent"}
        auth = {"X-Coding-Hub-Token": self.token}
        with mock.patch.object(router, "request_json") as network:
            status, body, _ = self.get(api)
            self.assertEqual(status, 200)
            initial = json.loads(body)
            self.assertEqual(initial["settings"], {"mode": "auto", "model": None})
            self.assertEqual(initial["fallback"], {"enabled": True})
            self.assertEqual(self.post(api, manual)[0], 403)
            self.assertEqual(self.post(refresh, {})[0], 403)
            self.assertEqual(self.post(api, {"mode": "manual", "model": "bad model"}, auth)[0], 400)
            state_path = self.state / "state" / "review-settings.json"
            self.assertFalse(state_path.exists())
            status, body = self.post(api, manual, auth)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["settings"], manual)
            self.assertEqual(json.loads(state_path.read_text(encoding="utf-8")), manual)
            self.assertEqual(json.loads(self.get(api)[1])["settings"], manual)
            network.assert_not_called()

    def test_review_catalog_refresh_uses_only_list_and_filters_public_output(self):
        api = "/api/review-settings"
        refresh = "/api/review-models/refresh"
        router = self.cc.review_settings.load_router()
        credentials = router.ApiSettings(
            "test-provider", "https://private-host.invalid/v1", "responses", "private-token-123",
            {"X-Private": "private-header-123"},
        )
        upstream = {"data": [
            {"id": "good-model", "context_window": 256000, "supports_tools": True},
            {"id": "small-model", "context_window": 8192, "supports_tools": True},
            {"id": "unknown-model"},
            {"id": credentials.token},
            {"id": credentials.base_url},
            {"id": "private-header-123"},
            {"id": "malformed!"},
        ]}
        local = router.normalize_model_items([
            {"id": "good-model", "context_window": 256000, "supports_tools": True},
            {"id": "local-model", "context_window": 256000, "supports_tools": True},
        ], source="local")
        # The real models parser and reviewer policy run against a fixture request.
        with (
            mock.patch.object(router, "load_api_settings", return_value=credentials),
            mock.patch.object(router, "load_catalog", return_value=local),
            mock.patch.object(router, "request_json", side_effect=[
                upstream, router.ApiRequestError("private host and private-token-123", status=401),
            ]) as network,
        ):
            status, body = self.post(refresh, {}, {"X-Coding-Hub-Token": self.token})
            self.assertEqual(status, 200)
            refreshed = json.loads(body)
            self.assertEqual(refreshed["catalog"]["source"], "live")
            self.assertEqual({row["id"]: row["eligible"] for row in refreshed["models"]},
                             {"good-model": True, "small-model": False, "unknown-model": False})
            self.assertNotIn("private", body)
            network.assert_called_once_with(credentials, "models", timeout=8)
            cached = json.loads(self.get(api)[1])
            self.assertEqual(cached["catalog"]["source"], "cached")
            self.assertEqual(cached["catalog"]["updatedAt"], refreshed["catalog"]["updatedAt"])
            self.assertEqual(cached["models"], refreshed["models"])
            self.assertEqual(network.call_count, 1)
            status, body = self.post(refresh, {}, {"X-Coding-Hub-Token": self.token})
            self.assertEqual(status, 200)
            self.assertNotIn("private", body)
            failed = json.loads(body)
            self.assertEqual(failed["catalog"]["source"], "cached")
            self.assertIn("HTTP 401", failed["catalog"]["error"])
            self.assertEqual(failed["models"], refreshed["models"])
            self.assertEqual(network.call_args_list, [mock.call(credentials, "models", timeout=8)] * 2)

    def test_host_status_ingress_is_authenticated_and_sanitized(self):
        payload = {"harness": "workbuddy", "projects": [{"id": "P", "name": "WorkBuddy项目", "path": str(self.state)}],
                   "threads": [{"id": "T", "projectId": "P", "title": "工作任务", "status": "active", "prompt": "PRIVATE"}]}
        self.assertEqual(self.post("/api/host-snapshots", payload)[0], 403)
        status, body = self.post("/api/host-snapshots", payload, headers={"X-Coding-Hub-Token": self.token})
        self.assertEqual(status, 200, body)
        status, body, _ = self.get("/api/snapshot")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertNotIn("PRIVATE", body)
        self.assertEqual(data["counts"]["activeProjects"], 1)
        self.assertEqual(data["counts"]["activeTurns"], 1)
        self.assertTrue(any(p["name"] == "WorkBuddy项目" for p in data["projectTree"]))

    def test_runtime_location_contains_no_management_token(self):
        with mock.patch.object(self.cc, "WEB_ROOT", self.state):
            self.cc.publish_runtime_location(self.base("/"))
        stored = (self.state / "runtime-location.json").read_text(encoding="utf-8")
        self.assertNotIn(self.token, stored)
        self.assertEqual(json.loads(stored)["url"], self.base("/"))
        self.assertEqual(self.get("/api/version")[0], 200)

    def test_invalid_request_lengths_return_errors_without_dispatch(self):
        cases = [
            ([('Content-Length', 'invalid')], 400),
            ([('Content-Length', '-1')], 400),
            ([('Content-Length', '+2')], 400),
            ([('Content-Length', '')], 400),
            ([('Content-Length', '0\u00a0')], 400),
            ([('Content-Length', '9' * 5000)], 413),
            ([('Content-Length', '131073')], 413),
            ([('Content-Length', '0'), ('Content-Length', '0')], 400),
            ([('Transfer-Encoding', 'chunked')], 400),
            ([('Transfer-Encoding', '')], 400),
        ]
        with mock.patch.object(self.cc, 'snapshot') as snapshot:
            for headers, expected in cases:
                with self.subTest(headers=headers[:1]):
                    connection = http.client.HTTPConnection('127.0.0.1', self.port, timeout=2)
                    try:
                        connection.putrequest('POST', '/api/sync')
                        connection.putheader('X-Coding-Hub-Token', self.token)
                        for name, value in headers:
                            connection.putheader(name, value)
                        connection.endheaders()
                        response = connection.getresponse()
                        self.assertEqual(response.status, expected)
                        self.assertIn('error', json.loads(response.read()))
                    finally:
                        connection.close()
            snapshot.assert_not_called()
        self.assertEqual(self.get('/healthz')[0], 200)

    def test_incomplete_and_stalled_bodies_do_not_dispatch(self):
        with mock.patch.object(self.cc, 'REQUEST_TIMEOUT_SECONDS', 0.1), mock.patch.object(self.cc, 'snapshot') as snapshot:
            for incomplete in (True, False):
                with self.subTest(incomplete=incomplete):
                    connection = http.client.HTTPConnection('127.0.0.1', self.port, timeout=2)
                    try:
                        connection.putrequest('POST', '/api/sync')
                        connection.putheader('X-Coding-Hub-Token', self.token)
                        connection.putheader('Content-Length', '10')
                        connection.endheaders(b'{')
                        if incomplete:
                            connection.sock.shutdown(socket.SHUT_WR)
                        response = connection.getresponse()
                        self.assertEqual(response.status, 400 if incomplete else 408)
                        self.assertEqual(json.loads(response.read())['error'],
                                         'incomplete_body' if incomplete else 'request_timeout')
                    finally:
                        connection.close()
            snapshot.assert_not_called()

    def test_non_ascii_token_is_rejected_without_disconnect(self):
        status, body = self.post('/api/sync', {}, headers={'X-Coding-Hub-Token': 'caf\u00e9'})
        self.assertEqual(status, 403)
        self.assertEqual(json.loads(body)['error'], 'forbidden')

    def test_invalid_json_limits_return_errors_without_dispatch(self):
        bodies = (b'1' * 5000, b'[' * 20000 + b']' * 20000, b'\xff')
        with mock.patch.object(self.cc, 'snapshot') as snapshot:
            for body in bodies:
                with self.subTest(body_length=len(body)):
                    connection = http.client.HTTPConnection('127.0.0.1', self.port, timeout=2)
                    try:
                        connection.request('POST', '/api/sync', body=body,
                                           headers={'X-Coding-Hub-Token': self.token})
                        response = connection.getresponse()
                        self.assertEqual(response.status, 400)
                        self.assertEqual(json.loads(response.read())['error'], 'invalid_json')
                    finally:
                        connection.close()
            snapshot.assert_not_called()

    @unittest.skipUnless(socket.has_ipv6, 'IPv6 unavailable')
    def test_ipv6_loopback_server_can_start_and_authorize(self):
        try:
            with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as probe:
                probe.bind(('::1', 0))
        except OSError as exc:
            self.skipTest(f'IPv6 loopback unavailable: {exc}')
        server = self.cc.HubServer(('::1', 0), self.token)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        connection = http.client.HTTPConnection('::1', server.server_port, timeout=2)
        try:
            connection.request('POST', '/api/sync', body=b'{}',
                               headers={'X-Coding-Hub-Token': self.token})
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            self.assertIn('counts', json.loads(response.read()))
        finally:
            connection.close()
            server.shutdown()
            thread.join(timeout=5)
            server.server_close()

    def test_component_write_endpoints_require_token(self):
        paths = (
            "/api/components/check",
            "/api/components/update",
            "/api/components/ignore",
            "/api/components/rollback",
            "/api/components/policy",
        )
        for path in paths:
            with self.subTest(path=path):
                status, body = self.post(
                    path,
                    {"id": "example", "commit": "a" * 40, "policy": "manual"},
                    headers={"X-Coding-Hub-Token": "wrong-token"},
                )
                self.assertEqual(status, 403)
                self.assertEqual(json.loads(body)["error"], "forbidden")

    def test_components_list_and_check_are_wired(self):
        class FakeUpdater:
            class ComponentError(Exception):
                pass

            def __init__(self):
                self.check_calls = []

            def list_components(self, root, *, include_source_digest=True):
                return [{"id": "context-mode", "name": "context-mode"}]

            def component_status(self, root, component_id):
                return {
                    "id": component_id,
                    "name": "context-mode",
                    "currentCommit": "1" * 40,
                }

            def check_component(self, root, component_id):
                self.check_calls.append((root, component_id))
                return {
                    "latestCommit": "2" * 40,
                    "updateAvailable": True,
                    "ignored": False,
                    "releaseNotesUrl": "https://example.test/compare",
                    "checkedAt": "2026-12-02T00:00:00.000Z",
                    "diff": {"files": [{"path": "src/context.py", "status": "M"}]},
                    "adaptationImpact": [{"path": "plugins/coding-hub"}],
                    "licenseChanged": True,
                    "licenseImpact": {
                        "current": {"license": "MIT", "licenseSha256": "a" * 64},
                        "latest": {"license": "Apache-2.0", "licenseSha256": "b" * 64},
                    },
                }

        updater = FakeUpdater()
        unified_statuses = {
            "context-mode": {
                "id": "context-mode",
                "currentVersion": "v2.2.4",
                "marketplaceVisible": True,
                "installed": False,
            }
        }
        with (
            mock.patch.object(self.cc, "_components", return_value=updater),
            mock.patch.object(
                self.cc,
                "_unified_component_statuses",
                return_value=unified_statuses,
            ),
        ):
            status, body, _ = self.get("/api/components")
            self.assertEqual(status, 200)
            listed = json.loads(body)["components"][0]
            self.assertEqual(listed["id"], "context-mode")
            self.assertEqual(listed["currentVersion"], "v2.2.4")
            self.assertTrue(listed["marketplaceVisible"])
            self.assertFalse(listed["installed"])

            status, body = self.post(
                "/api/components/check",
                {"id": "context-mode"},
                headers={"X-Coding-Hub-Token": self.token},
            )
            self.assertEqual(status, 200)
            component = json.loads(body)["component"]
            self.assertEqual(component["latestCommit"], "2" * 40)
            self.assertTrue(component["updateAvailable"])
            self.assertEqual(component["currentVersion"], "v2.2.4")
            self.assertTrue(component["marketplaceVisible"])
            self.assertFalse(component["installed"])
            self.assertEqual(component["adaptationImpact"], [{"path": "plugins/coding-hub"}])
            self.assertTrue(component["licenseChanged"])
            self.assertEqual(component["licenseImpact"]["current"]["license"], "MIT")
            self.assertEqual(component["licenseImpact"]["latest"]["license"], "Apache-2.0")
            self.assertEqual(updater.check_calls, [(self.cc.REPO_ROOT, "context-mode")])

    def test_real_updater_check_returns_persisted_summary_over_http(self):
        from tests.test_component_descriptions import ComponentDescriptionsTest

        fixture = ComponentDescriptionsTest("runTest")
        self.addCleanup(fixture.doCleanups)
        (self.state / "system-temp").mkdir(parents=True, exist_ok=True)
        fixture.setUp()
        fixture.write_catalog()
        with (
            mock.patch.object(self.cc, "REPO_ROOT", fixture.root),
            mock.patch.object(self.cc, "_components", return_value=fixture.updater),
            mock.patch.object(self.cc, "_unified_component_statuses", return_value={}),
        ):
            status, body = self.post(
                "/api/components/check", {"id": fixture.component_id},
                headers={"X-Coding-Hub-Token": self.token},
            )
            self.assertEqual(status, 200, body)
            checked = json.loads(body)["component"]
            status, body, _ = self.get("/api/components")
            self.assertEqual(status, 200)
            listed = json.loads(body)["components"][0]
        self.assertIn("修复中文路径", checked["updateSummary"])
        self.assertTrue(checked["updateHighlights"])
        self.assertEqual(checked["updateSummary"], listed["updateSummary"])
        self.assertEqual(checked["updateHighlights"], listed["updateHighlights"])

    def test_component_state_is_merged_without_inferring_operational_evidence(self):
        class FakeUpdater:
            class ComponentError(Exception):
                pass

            def list_components(self, root, *, include_source_digest=True):
                return [{
                    "id": "context-mode",
                    "name": "context-mode",
                    "currentCommit": "legacy-commit",
                    "updatePolicy": "manual",
                    "latestCommit": "latest-from-updater",
                    "source": {"treeSha256": "legacy-tree-digest"},
                }]

            def component_status(self, root, component_id):
                return self.list_components(root)[0]

            def check_component(self, root, component_id):
                return {
                    "latestCommit": "latest-from-check",
                    "updateAvailable": True,
                    "ignored": False,
                    "releaseNotesUrl": "https://example.test/compare",
                    "checkedAt": "2026-12-02T00:00:00.000Z",
                    "diff": {"files": []},
                    "adaptationImpact": [],
                }

        unified_statuses = {
            "context-mode": {
                "id": "context-mode",
                "currentVersion": "v2.2.4",
                "currentCommit": "pinned-commit",
                "sourcePath": "components/upstreams/context-mode/source",
                "vendored": True,
                "marketplaceVisible": True,
                "installed": False,
                "installPath": None,
                "installedVersion": None,
                "hasHooks": True,
                "hookTrust": "unknown",
                "hasMcp": True,
                "mcpEnabled": "unknown",
                "runtimeObserved": False,
                "actualRun": False,
            }
        }
        with (
            mock.patch.object(self.cc, "_components", return_value=FakeUpdater()),
            mock.patch.object(
                self.cc,
                "_unified_component_statuses",
                return_value=unified_statuses,
            ),
        ):
            status, body, _ = self.get("/api/components")
            self.assertEqual(status, 200)
            listed = json.loads(body)["components"][0]

            self.assertEqual(listed["currentVersion"], "v2.2.4")
            self.assertEqual(listed["currentCommit"], "pinned-commit")
            self.assertTrue(listed["vendored"])
            self.assertTrue(listed["marketplaceVisible"])
            self.assertFalse(listed["installed"])
            self.assertIsNone(listed["installPath"])
            self.assertIsNone(listed["installedVersion"])
            self.assertTrue(listed["hasHooks"])
            self.assertEqual(listed["hookTrust"], "unknown")
            self.assertTrue(listed["hasMcp"])
            self.assertEqual(listed["mcpEnabled"], "unknown")
            self.assertFalse(listed["runtimeObserved"])
            self.assertFalse(listed["actualRun"])
            self.assertEqual(listed["latestCommit"], "latest-from-updater")
            self.assertEqual(listed["source"], {"treeSha256": "legacy-tree-digest"})

            status, body = self.post(
                "/api/components/check",
                {"id": "context-mode"},
                headers={"X-Coding-Hub-Token": self.token},
            )
            self.assertEqual(status, 200)
            checked = json.loads(body)["component"]
            self.assertEqual(checked["latestCommit"], "latest-from-check")
            self.assertEqual(checked["currentVersion"], "v2.2.4")
            self.assertTrue(checked["hasHooks"])
            self.assertEqual(checked["hookTrust"], "unknown")
            self.assertEqual(checked["mcpEnabled"], "unknown")
            self.assertFalse(checked["runtimeObserved"])
            self.assertFalse(checked["actualRun"])

    def test_component_list_survives_unified_status_failure(self):
        class FakeUpdater:
            class ComponentError(Exception):
                pass

            def list_components(self, root, *, include_source_digest=True):
                return [{"id": "ponytail", "name": "Ponytail", "currentVersion": "v5.3.3"}]

        with (
            mock.patch.object(self.cc, "_components", return_value=FakeUpdater()),
            mock.patch.object(
                self.cc,
                "_unified_component_statuses",
                side_effect=RuntimeError("unified state unavailable"),
            ),
        ):
            status, body, _ = self.get("/api/components")

        self.assertEqual(status, 200)
        self.assertEqual(
            json.loads(body)["components"],
            [{"id": "ponytail", "name": "Ponytail", "currentVersion": "v5.3.3"}],
        )

    def test_component_mutation_endpoints_use_expected_arguments(self):
        class FakeUpdater:
            class ComponentError(Exception):
                pass

            def __init__(self):
                self.calls = []

            def _result(self, root, component_id):
                self.calls.append((root, component_id))
                return {"id": component_id}

            def update_component(self, root, component_id, commit, **kwargs):
                self.calls.append((root, component_id, commit, kwargs))
                return {"id": component_id}

            def ignore_version(self, root, component_id, commit):
                self.calls.append((root, component_id, commit))
                return {"id": component_id}

            def rollback_component(self, root, component_id, *, target):
                self.calls.append((root, component_id, target))
                return {"id": component_id}

            def set_policy(self, root, component_id, policy):
                self.calls.append((root, component_id, policy))
                return {"id": component_id}

        commit = "a" * 40
        updater = FakeUpdater()
        headers = {"X-Coding-Hub-Token": self.token}
        operations = (
            ("/api/components/update", {"id": "team", "commit": commit, "version": "v2"}, None),
            (
                "/api/components/update",
                {
                    "id": "team",
                    "commit": commit,
                    "version": "v2",
                    "allowLicenseChange": True,
                },
                None,
            ),
            ("/api/components/ignore", {"id": "team", "commit": commit}, None),
            ("/api/components/rollback", {"id": "team", "target": "v1"}, None),
            ("/api/components/policy", {"id": "team", "policy": "auto"}, None),
        )
        with mock.patch.object(self.cc, "_components", return_value=updater):
            for path, payload, _ in operations:
                with self.subTest(path=path):
                    status, body = self.post(path, payload, headers=headers)
                    self.assertEqual(status, 200, body)
                    self.assertEqual(json.loads(body)["component"]["id"], "team")

        self.assertEqual(
            updater.calls,
            [
                (self.cc.REPO_ROOT, "team", commit, {"version": "v2", "allow_license_change": False}),
                (self.cc.REPO_ROOT, "team", commit, {"version": "v2", "allow_license_change": True}),
                (self.cc.REPO_ROOT, "team", commit),
                (self.cc.REPO_ROOT, "team", "v1"),
                (self.cc.REPO_ROOT, "team", "auto"),
            ],
        )

    def test_frontend_license_confirmation_guards_update_request(self):
        module_path = Path(__file__).resolve().parents[1] / "control-center" / "component-update.js"
        script = r"""
const assert = require("node:assert/strict");
require(process.argv[1]);

const component = {
  id: "team",
  latestCommit: "a".repeat(40),
  latestVersion: "v2",
  licenseChanged: true,
  licenseImpact: {
    current: { license: "MIT", licenseFile: "LICENSE", licenseSha256: "old" },
    latest: { license: "Apache-2.0", licenseFile: "LICENSE", licenseSha256: "new" },
  },
};

(async () => {
  let rejectedRequests = 0;
  const rejected = await CodingHubComponentUpdate.guardedUpdate(component, {
    confirmUpdate: () => false,
    send: async () => {
      rejectedRequests += 1;
    },
  });
  assert.equal(rejectedRequests, 0);
  assert.equal(rejected.requested, false);
  assert.equal(rejected.requestPayload, null);
  assert.match(rejected.message, /没有发送许可证变更授权/);

  let acceptedRequests = 0;
  let acceptedPayload = null;
  const accepted = await CodingHubComponentUpdate.guardedUpdate(component, {
    confirmUpdate: () => true,
    send: async payload => {
      acceptedRequests += 1;
      acceptedPayload = payload;
      return { id: "team" };
    },
  });
  assert.equal(acceptedRequests, 1);
  assert.equal(accepted.requested, true);
  assert.equal(acceptedPayload.allowLicenseChange, true);
  assert.deepEqual(accepted.response, { id: "team" });

  let unchangedRequests = 0;
  let unchangedPayload = null;
  const unchanged = await CodingHubComponentUpdate.guardedUpdate(
    { ...component, licenseChanged: false },
    {
      confirmUpdate: () => {
        throw new Error("license confirmation must not be requested");
      },
      send: async payload => {
        unchangedRequests += 1;
        unchangedPayload = payload;
        return { id: "team" };
      },
    },
  );
  assert.equal(unchangedRequests, 1);
  assert.equal(unchanged.requested, true);
  assert.equal(unchangedPayload.allowLicenseChange, false);
})().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
"""
        result = subprocess.run(
            ["node", "-e", script, str(module_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)

    def test_component_api_reports_validation_and_updater_errors(self):
        class FakeUpdater:
            class ComponentError(Exception):
                pass

            def list_components(self, root, *, include_source_digest=True):
                return []

            def check_component(self, root, component_id):
                raise self.ComponentError("组件不存在")

        headers = {"X-Coding-Hub-Token": self.token}
        with mock.patch.object(self.cc, "_components", return_value=FakeUpdater()):
            status, body = self.post("/api/components/check", {}, headers=headers)
            self.assertEqual(status, 400)
            self.assertEqual(json.loads(body)["error"], "id must be a non-empty string")

            status, body = self.post(
                "/api/components/check",
                {"id": "missing"},
                headers=headers,
            )
            self.assertEqual(status, 400)
            self.assertEqual(json.loads(body)["error"], "组件不存在")

    def test_component_environment_failure_is_a_server_error(self):
        updater = mock.Mock()
        updater.ComponentError = type('ComponentError', (Exception,), {})
        updater.check_component.side_effect = OSError('injected registry failure')
        with mock.patch.object(self.cc, '_components', return_value=updater):
            status, body = self.post('/api/components/check', {'id': 'fixture'},
                                     headers={'X-Coding-Hub-Token': self.token})
        self.assertEqual(status, 500)
        self.assertEqual(json.loads(body)['error'], 'internal_error')
        self.assertEqual(self.get('/healthz')[0], 200)

    def test_project_registration_round_trip(self):
        project = self.state / "project"
        project.mkdir()
        status, body = self.post(
            "/api/projects", {"path": str(project)},
            headers={"X-Coding-Hub-Token": self.token},
        )
        self.assertEqual(status, 201)
        self.assertIn("path", json.loads(body))
        status, body, _ = self.get("/api/snapshot")
        self.assertEqual(json.loads(body)["projects"][0]["path"], str(project))

    def test_project_registration_rejects_relative_and_missing(self):
        status, _ = self.post("/api/projects", {"path": "relative"},
                              headers={"X-Coding-Hub-Token": self.token})
        self.assertEqual(status, 400)
        status, _ = self.post("/api/projects", {"path": str(self.state / "nope")},
                              headers={"X-Coding-Hub-Token": self.token})
        self.assertEqual(status, 400)

    def test_origin_is_restricted(self):
        status, body, _ = self.get("/api/snapshot", headers={"Origin": "https://evil.example"})
        self.assertEqual(status, 403)

    def test_origin_and_host_authorities_are_parsed(self):
        valid_hosts = ('localhost', '127.0.0.1:80', '[::1]', '[::1]:8766')
        invalid_hosts = ('localhost:not-a-port', 'localhost:', 'localhost:99999',
                         'localhost:80@evil.example', 'localhost/path', 'localhost?query',
                         'localhost#fragment', 'localhost\u00a0')
        for host in valid_hosts + invalid_hosts:
            with self.subTest(host=host):
                self.assertEqual(self.get('/healthz', headers={'Host': host})[0],
                                 200 if host in valid_hosts else 403)
        for origin in ('http://localhost', 'http://localhost:80', 'http://[::1]'):
            with self.subTest(origin=origin):
                self.assertEqual(self.get('/healthz', headers={'Origin': origin})[0], 200)
        for origin in ('http://localhost:not-a-port', 'http://localhost:80@evil.example',
                       'http://localhost/path', 'null', ''):
            with self.subTest(origin=origin):
                self.assertEqual(self.get('/healthz', headers={'Origin': origin})[0], 403)

    def test_duplicate_or_missing_http11_host_is_rejected(self):
        for hosts in ([], ['localhost', 'localhost']):
            with self.subTest(hosts=hosts):
                connection = http.client.HTTPConnection('127.0.0.1', self.port, timeout=2)
                try:
                    connection.putrequest('GET', '/healthz', skip_host=True)
                    for host in hosts:
                        connection.putheader('Host', host)
                    connection.endheaders()
                    self.assertEqual(connection.getresponse().status, 403)
                finally:
                    connection.close()

    def test_static_path_traversal_is_blocked(self):
        status, body, _ = self.get("/assets/..%2f..%2fsecret.txt")
        self.assertIn(status, (403, 404))
        self.assertNotIn("secret", body)
        status, body, _ = self.get("/assets/../../Windows/win.ini")
        self.assertIn(status, (403, 404))
        self.assertNotIn("bitmap", body.lower())

    def test_malformed_request_targets_return_errors_without_disconnect(self):
        for target in (b'http://[', b'/assets/\x00'):
            with self.subTest(target=target):
                with socket.create_connection(('127.0.0.1', self.port), timeout=2) as connection:
                    connection.sendall(b'GET ' + target + b' HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n')
                    with http.client.HTTPResponse(connection) as response:
                        response.begin()
                        self.assertEqual(response.status, 400)
                        self.assertEqual(json.loads(response.read())['error'], 'invalid_path')
        self.assertEqual(self.get('/healthz')[0], 200)

    def test_static_mime_types(self):
        _, _, headers = self.get("/")
        self.assertIn("text/html", headers["Content-Type"])
        _, _, headers = self.get("/assets/app.css")
        self.assertIn("text/css", headers["Content-Type"])
        _, _, headers = self.get("/assets/app.js")
        self.assertIn("application/javascript", headers["Content-Type"])

    def test_non_loopback_is_rejected(self):
        self.assertFalse(self.cc._loopback("10.0.0.1"))
        self.assertTrue(self.cc._loopback("127.0.0.1"))

    def test_snapshot_includes_sanitized_quota_summary(self):
        import time

        pt_dir = self.state / "pt-quota"
        pt_dir.mkdir()
        now_ms = int(time.time() * 1000)
        (pt_dir / "quota-samples.json").write_text(
            json.dumps([{
                "id": "owner@secret-domain.invalid::gemini-5h",
                "resetTimeMs": now_ms + 3_600_000,
                "active": True,
                "lastAt": now_ms - 1000,
                "checkpoints": [{"fraction": 0.18}],
            }]),
            encoding="utf-8",
        )
        with mock.patch.dict(os.environ, {"AGY_POWERTOOLS_DATA_DIR": str(pt_dir)}):
            status, body, _ = self.get("/api/snapshot")
        self.assertEqual(status, 200)
        self.assertNotIn("secret-domain.invalid", body)
        self.assertNotIn("@", body)
        parsed = json.loads(body)
        self.assertIn("quotaSummary", parsed)
        self.assertEqual(parsed["quotaSummary"]["hostNative"]["groups"]["gemini"]["fiveHour"]["pct"], 18)
        self.assertEqual(parsed["quotaSummary"]["hostNative"]["groups"]["gemini"]["displayTone"], "warning")

    def test_live_host_refresh_on_demand_and_fresh_query(self):
        called = []

        class FakeBridge:
            @staticmethod
            def write_once(root):
                called.append(Path(root))
                from datetime import datetime, timezone
                self.cc.write_snapshot(
                    root,
                    {
                        "harness": "antigravity",
                        "availability": "ready",
                        "projects": [{"id": "ag-live", "name": "Live AG", "path": str(self.state)}],
                        "threads": [{"id": "t-live", "projectId": "ag-live", "title": "On-Demand", "status": "working"}],
                    },
                    now=datetime.now(timezone.utc),
                )

        srv = self.cc.HubServer(("127.0.0.1", 0), "tok-live", live_host_refresh=True)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        with mock.patch.object(self.cc, "_antigravity_bridge", return_value=FakeBridge):
            with urlopen(f"http://127.0.0.1:{port}/api/snapshot?fresh=1", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                data = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(len(called), 1)
        self.assertTrue(any(p.get("name") == "Live AG" for p in data["projectTree"]))

    def test_custom_provider_secret_endpoint_stores_encrypted_key_and_deletes(self):
        auth_headers = {"X-Coding-Hub-Token": self.token}
        state_root = self.state / "state"
        st, body = self.post("/api/custom-models", {
            "schemaVersion": 1,
            "splitPolicy": {"includeHostNative": True, "defaultPool": "auto", "rolePools": {}},
            "providers": [{
                "id": "vault-http",
                "name": "Vault HTTP",
                "source": "manual",
                "protocol": "openai",
                "baseUrl": "http://127.0.0.1:18080/v1",
                "enabled": True,
                "models": ["gpt-6.1-sol"],
            }],
            "customModels": [],
        }, headers=auth_headers)
        self.assertEqual(st, 200, body)

        # Unauthenticated POST must be rejected.
        st_unauth, _ = self.post("/api/custom-models/provider-secret", {
            "providerId": "vault-http",
            "apiKey": "sk-unauth",
        })
        self.assertEqual(st_unauth, 403)

        st, body = self.post("/api/custom-models/provider-secret", {
            "providerId": "vault-http",
            "apiKey": "sk-http-vault-9999",
        }, headers=auth_headers)
        self.assertEqual(st, 200, body)
        self.assertNotIn("sk-http-vault-9999", body)
        doc = json.loads(body)
        self.assertEqual(doc["secretAction"], "saved")
        self.assertTrue(doc["store"]["providers"][0]["hasLocalSecret"])
        self.assertTrue(doc["store"]["providers"][0]["hasApiKey"])

        raw_store = (state_root / "custom-models.json").read_text(encoding="utf-8")
        raw_secrets = (state_root / "custom-provider-secrets.json").read_text(encoding="utf-8")
        self.assertNotIn("sk-http-vault-9999", raw_store)
        self.assertNotIn("sk-http-vault-9999", raw_secrets)

        st, body = self.post("/api/custom-models/provider-secret", {
            "providerId": "vault-http",
            "action": "delete",
            "apiKey": "",
        }, headers=auth_headers)
        self.assertEqual(st, 200, body)
        doc_del = json.loads(body)
        self.assertEqual(doc_del["secretAction"], "deleted")
        self.assertFalse(doc_del["store"]["providers"][0]["hasLocalSecret"])
        self.assertFalse((state_root / "custom-provider-secrets.json").exists())

    def test_snapshot_surfaces_recent_completed_api_agents_without_counting_active(self):
        project_dir = self.state / "proj-recent"
        project_dir.mkdir()
        runtime = self.cc.team_runtime() if hasattr(self.cc, "team_runtime") else None
        del runtime
        import team_runtime
        with team_runtime.activity(
            source="api",
            agent_id="api_done_1",
            model="api::deepseek-v4.1-flash",
            actualModel="deepseek-v4.1-flash",
            role="fast_worker",
            project=project_dir,
            task_id="api_done_1",
            selectionLabel="自动",
        ):
            pass
        status, body, _ = self.get("/api/snapshot")
        self.assertEqual(status, 200)
        snap = json.loads(body)
        self.assertEqual(snap["counts"]["active"], 0)
        self.assertEqual(snap["agents"], [])
        self.assertTrue(any(
            a.get("agentId") == "api_done_1"
            and a.get("actualModel") == "deepseek-v4.1-flash"
            and a.get("status") == "succeeded"
            for a in snap.get("recentCompletedAgents", [])
        ))
        self.assertTrue(any(
            a.get("agentId") == "api_done_1"
            and a.get("actualModel") == "deepseek-v4.1-flash"
            and a.get("status") == "succeeded"
            for proj in snap.get("projectTree", [])
            if str(project_dir).casefold() in (proj.get("path") or "").casefold()
            for chat in proj.get("chats", [])
            for a in chat.get("agents", [])
        ))


if __name__ == "__main__":
    unittest.main()
