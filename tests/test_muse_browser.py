import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock


SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "task-model-routing" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import muse_browser as muse


class MuseBrowserTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.enterContext(mock.patch.dict(os.environ, CODING_HUB_STATE_DIR=str(self.root)))
        self.enterContext(mock.patch.object(muse, "STARTING", {}))
        self.console_port = 7777
        self.port = 9323
        self.settings = {"browser": "edge", "port": self.port}

    def save(self):
        return muse.save(self.root, self.settings, console_port=self.console_port)

    def test_settings_validate_persist_and_fail_safely_on_corruption(self):
        self.assertEqual(muse.read(self.root), ({"port": 9222, "browser": "default"}, None))
        self.assertEqual(self.save(), self.settings)
        self.assertEqual(muse.read(self.root), (self.settings, None))
        for value in (True, "9222", 1023, 65536, self.console_port):
            with self.subTest(value=value), self.assertRaises(ValueError):
                muse.save(self.root, {"port": value, "browser": "edge"}, console_port=self.console_port)
        for value in (
            {**self.settings, "browser": "firefox"},
            {**self.settings, "url": "https://example.invalid"},
            {**self.settings, "args": ["--remote-allow-origins=*"]},
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                muse.save(self.root, value, console_port=self.console_port)
        self.assertEqual(muse.read(self.root), (self.settings, None))
        (self.root / muse.SETTINGS_FILE).write_text('{"broken": true}', encoding="utf-8")
        with mock.patch.object(muse, "_launch") as launch:
            self.assertEqual(muse.wake(self.root, console_port=self.console_port)["status"]["state"],
                             "settings_invalid")
            launch.assert_not_called()

    def test_get_status_never_launches_or_navigates_and_reports_both_ports(self):
        self.save()
        flags = {"browserRunning": True, "loggedIn": True, "composerReady": True, "headless": False}
        command = ["node", str(self.root / muse.SAFE_SCRIPT)]
        with (
            mock.patch.object(muse, "configured_bridge", return_value=(None, None, 9222)),
            mock.patch.object(muse, "bridge_command", return_value=command),
            mock.patch.object(muse, "_endpoint", return_value="cdp") as endpoint,
            mock.patch.object(muse, "_bridge_status", return_value=flags) as status,
            mock.patch.object(muse, "_open_muse_tab") as open_tab,
            mock.patch.object(muse, "_launch") as launch,
        ):
            result = muse.document(self.root, console_port=self.console_port)
        endpoint.assert_called_once_with(self.port)
        status.assert_called_once_with(command, self.port)
        launch.assert_not_called()
        open_tab.assert_not_called()
        self.assertEqual(result["status"]["state"], "ready")
        self.assertEqual(result["settings"], self.settings)
        self.assertEqual(result["bridge"], {"routedPort": self.port, "configuredPort": 9222, "portApplied": False})

    def test_wake_uses_fixed_page_visible_browser_and_an_isolated_profile(self):
        self.save()
        exe = self.root / "msedge.exe"
        with (
            mock.patch.object(muse, "configured_bridge", return_value=(None, None, None)),
            mock.patch.object(muse, "bridge_command", return_value=None),
            mock.patch.object(muse, "_endpoint", return_value="offline"),
            mock.patch.object(muse, "_windows_browser", return_value=("edge", exe)),
            mock.patch.object(muse.subprocess, "Popen") as popen,
        ):
            for _ in range(2):
                result = muse.wake(self.root, console_port=self.console_port)
                self.assertEqual(result["status"]["state"], "starting")
        expected_profile = self.root / "muse-browser-profiles" / "edge" / str(self.port)
        popen.assert_called_once()
        args = popen.call_args.args[0]
        self.assertEqual(args[0], str(exe))
        self.assertEqual(args[-1], muse.MUSE_URL)
        self.assertIn(f"--user-data-dir={expected_profile}", args)
        self.assertIn("--remote-debugging-address=127.0.0.1", args)
        self.assertIn(f"--remote-debugging-port={self.port}", args)
        self.assertIn("--new-window", args)
        self.assertNotIn("--headless", " ".join(args))
        self.assertFalse(popen.call_args.kwargs["shell"])
        self.assertTrue(expected_profile.is_dir())

    def test_port_conflict_and_unsupported_browser_do_not_launch(self):
        self.save()
        with (
            mock.patch.object(muse, "_endpoint", side_effect=["port_conflict", "offline"]),
            mock.patch.object(muse, "_windows_browser", return_value=(None, None)) as resolve,
            mock.patch.object(muse, "_launch") as launch,
        ):
            self.assertEqual(muse.wake(self.root, console_port=self.console_port)["status"]["state"],
                             "port_conflict")
            resolve.assert_not_called()
            self.assertEqual(muse.wake(self.root, console_port=self.console_port)["status"]["state"],
                             "unsupported_browser")
            launch.assert_not_called()

    def test_only_loopback_devtools_endpoints_are_recognized(self):
        good = {"Browser": "Chrome/147.0", "webSocketDebuggerUrl":
                f"ws://127.0.0.1:{self.port}/devtools/browser/connection"}
        for value, expected in (
            (good, "cdp"),
            ({}, "port_conflict"),
            ({**good, "webSocketDebuggerUrl":
              f"ws://example.invalid:{self.port}/devtools/browser/connection"}, "port_conflict"),
            ({**good, "webSocketDebuggerUrl":
              "ws://127.0.0.1:9300/devtools/browser/connection"}, "port_conflict"),
        ):
            with self.subTest(expected=expected), mock.patch.object(muse, "_cdp_json", return_value=value):
                self.assertEqual(muse._endpoint(self.port), expected)
        with mock.patch.object(muse, "_cdp_json", side_effect=ConnectionRefusedError):
            self.assertEqual(muse._endpoint(self.port), "offline")
        with mock.patch.object(muse, "_cdp_json", side_effect=TimeoutError):
            self.assertEqual(muse._endpoint(self.port), "port_conflict")
        with mock.patch.object(muse.http.client, "HTTPConnection") as conn:
            conn.side_effect = ConnectionRefusedError
            self.assertEqual(muse._endpoint(self.port), "offline")
            self.assertGreaterEqual(conn.call_args.kwargs["timeout"], 2.5)

    def test_existing_muse_tab_is_reused_and_missing_tab_opens_fixed_url(self):
        self.save()
        target = {"type": "page", "url": "https://muse.ai/synthetic-chat",
                  "title": "PRIVATE-FIXTURE", "webSocketDebuggerUrl": "PRIVATE-WEBSOCKET"}
        with (
            mock.patch.object(muse, "_endpoint", return_value="cdp"),
            mock.patch.object(muse, "_cdp_json", side_effect=[[target], []]),
            mock.patch.object(muse, "_active_status", return_value={"state": "ready"}) as state,
            mock.patch.object(muse.http.client, "HTTPConnection") as connection,
            mock.patch.object(muse, "_launch") as launch,
        ):
            first = muse.wake(self.root, console_port=self.console_port)
            connection.assert_not_called()
            connection.return_value.getresponse.return_value.status = 200
            second = muse.wake(self.root, console_port=self.console_port)
        self.assertEqual(first["status"]["state"], "ready")
        self.assertEqual(second["status"]["state"], "starting")
        self.assertNotIn("PRIVATE", json.dumps(first) + json.dumps(second))
        state.assert_called_once()
        connection.assert_called_once_with("127.0.0.1", self.port, timeout=0.8)
        connection.return_value.request.assert_called_once_with("PUT", "/json/new?https://muse.ai/")
        launch.assert_not_called()

    def test_status_uses_read_only_mcp_and_keeps_only_four_boolean_fields(self):
        router = muse.load_router()
        status = {"browserRunning": True, "loggedIn": True, "composerReady": True, "headless": False}
        content = {"type": "text", "text": json.dumps({**status, "title": "PRIVATE-FIXTURE",
                                                       "response": "PRIVATE-RESPONSE"})}
        with mock.patch.object(router, "StdioMcpClient") as client:
            client.return_value.wait_for_response.side_effect = [
                {"result": {}}, {"result": {"content": [content]}},
            ]
            result = muse._bridge_status(["node", str(self.root / muse.SAFE_SCRIPT)], self.port)
        self.assertEqual(result, status)
        self.assertEqual(client.call_args.kwargs["env"]["MUSE_CDP"], muse.cdp_url(self.port))
        messages = [call.args[0] for call in client.return_value.send.call_args_list]
        self.assertEqual([message["method"] for message in messages],
                         ["initialize", "notifications/initialized", "tools/call"])
        self.assertEqual(messages[-1]["params"], {"name": "muse_status", "arguments": {}})
        client.return_value.close.assert_called_once()

    def test_browser_delegate_reads_latest_saved_port_for_its_child(self):
        self.save()
        router = muse.load_router()
        fixtures = [
            {"result": {}}, {"result": {"tools": [{"name": "muse_new_chat_text"}]}},
            {"result": {"content": [{"text": '{"reply":"mock reply"}'}]}},
        ]
        with (
            mock.patch.object(muse, "configured_bridge", return_value=(None, None, 9222)),
            mock.patch.object(muse, "bridge_command", return_value=["node", muse.SAFE_SCRIPT]),
            mock.patch.object(router, "StdioMcpClient") as client,
        ):
            client.return_value.wait_for_response.side_effect = fixtures
            delegate = router.make_muse_mcp_delegate(None, self.root, timeout=2)
            self.settings["port"] = self.port + 1
            self.save()
            self.assertEqual(delegate(text="fixture", project_id="fixture", task_id="fixture"), "mock reply")
        self.assertEqual(client.call_args.kwargs["env"]["MUSE_CDP"], muse.cdp_url(self.port + 1))

    @unittest.skipUnless(os.name == "nt", "uses Windows registry constants")
    def test_windows_default_resolver_accepts_only_chrome_and_edge(self):
        chrome = self.root / "Directory with spaces" / "chrome.exe"
        chrome.parent.mkdir()
        chrome.touch()
        with mock.patch.object(muse, "_read_registry", side_effect=[
            "ChromeHTML", f'"{chrome}" "%1" --ignored-browser-arg',
        ]):
            self.assertEqual(muse._windows_browser("default"), ("chrome", chrome))
        with mock.patch.object(muse, "_read_registry", return_value="FirefoxURL"):
            self.assertEqual(muse._windows_browser("default"), (None, None))

    def test_wake_reuses_existing_bridge_muse_profile_for_chrome_when_present(self):
        self.save()
        bridge_dir = self.root / "bridge"
        bridge_dir.mkdir()
        script = bridge_dir / muse.SAFE_SCRIPT
        script.write_text("// safe bridge\n", encoding="utf-8")
        existing_profile = bridge_dir / ".muse-profile"
        existing_profile.mkdir()
        exe = self.root / "chrome.exe"
        with (
            mock.patch.object(muse, "configured_bridge", return_value=(script, "node", self.port)),
            mock.patch.object(muse, "bridge_command", return_value=None),
            mock.patch.object(muse, "_endpoint", return_value="offline"),
            mock.patch.object(muse, "_windows_browser", return_value=("chrome", exe)),
            mock.patch.object(muse.subprocess, "Popen") as popen,
        ):
            result = muse.wake(self.root, console_port=self.console_port)
        self.assertEqual(result["status"]["state"], "starting")
        args = popen.call_args.args[0]
        self.assertIn(f"--user-data-dir={existing_profile}", args)
        self.assertFalse((self.root / "muse-browser-profiles" / "chrome" / str(self.port)).exists())


if __name__ == "__main__":
    unittest.main()
