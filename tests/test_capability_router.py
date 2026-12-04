from __future__ import annotations

import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "skills" / "task-model-routing" / "scripts" / "capability-router.py"
SPEC = importlib.util.spec_from_file_location("capability_router", SCRIPT)
router = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = router
SPEC.loader.exec_module(router)


class FakeMxbridge:
    def __init__(self, wait_result):
        self.wait_result = wait_result
        self.calls = []

    def call(self, tool, arguments, **kwargs):
        self.calls.append((tool, arguments, kwargs))
        if tool == "mb_task_create":
            return {"task": {"id": "task_muse_test"}}
        if tool == "mb_task_wait":
            return self.wait_result
        raise AssertionError(tool)


class CapabilityRouterTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        temporary = Path(directory.name)
        self.enterContext(mock.patch.dict(os.environ, {
            "CODING_HUB_STATE_DIR": str(temporary / "runtime"),
            "CODEX_HOME": str(temporary / "codex"),
        }))

    def test_media_dry_run_selects_muse_without_calling_teams(self):
        with mock.patch.object(router, "teams_route") as teams:
            result = router.route_document(
                "生成一个3秒MP4视频",
                project=ROOT,
                task_id="route-test",
                team_role="manager",
                offline_teams=False,
            )
        self.assertEqual(result["route"], "muse_media")
        self.assertEqual(result["capability"]["mediaTypes"], ["video"])
        teams.assert_not_called()

    def test_text_or_code_uses_existing_teams_router(self):
        selected = {"roles": {"coding_implementer": {"selected": {"model": "m"}}}}
        with mock.patch.object(router, "teams_route", return_value=selected) as teams:
            result = router.route_document(
                "写一个视频剪辑Python脚本",
                project=ROOT,
                task_id="route-test",
                team_role="coding_implementer",
                offline_teams=True,
            )
        self.assertEqual(result["route"], "teams")
        self.assertIs(result["modelRoute"], selected)
        teams.assert_called_once_with("coding_implementer", offline=True)

    def test_dispatch_preserves_prompt_and_sets_worker_media_tags(self):
        client = FakeMxbridge(
            {
                "terminal": True,
                "task": {
                    "status": "completed",
                    "result": "video ready",
                    "artifacts": [".codex/media/test.mp4"],
                    "attachments": [{"path": ".codex/media/test.mp4"}],
                },
            }
        )
        prompt = "  生成一个蓝底白圆视频\n不要字幕  "
        result = router.dispatch_muse(
            client,
            prompt,
            route_task_id="route-video",
            media_types=["video"],
            wait_seconds=30,
        )
        create = client.calls[0][1]
        self.assertEqual(create["description"], prompt)
        self.assertEqual(create["tags"], ["muse", "media", "video"])
        self.assertTrue(result["accepted"])
        self.assertEqual(result["taskId"], "task_muse_test")

    def test_completed_text_without_media_is_not_accepted(self):
        client = FakeMxbridge(
            {
                "terminal": True,
                "task": {"status": "completed", "result": "marker", "artifacts": []},
            }
        )
        result = router.dispatch_muse(
            client,
            "生成视频",
            route_task_id="route-video",
            media_types=["video"],
            wait_seconds=30,
        )
        self.assertFalse(result["accepted"])

    def test_execution_requires_explicit_scope_and_non_sensitive_marker(self):
        with self.assertRaises(router.CapabilityRouteError):
            router.assert_muse_authorized("生成视频", False, True)
        with self.assertRaises(router.CapabilityRouteError):
            router.assert_muse_authorized("生成视频", True, False)
        with self.assertRaises(router.CapabilityRouteError):
            router.assert_muse_authorized("生成视频 password=abc123", True, True)
        router.assert_muse_authorized("生成视频", True, True)

    def test_wait_failure_preserves_created_task_id_for_resume(self):
        client = FakeMxbridge(None)
        original = client.call

        def fail_wait(tool, arguments, **kwargs):
            if tool == "mb_task_wait":
                raise router.CapabilityRouteError("mxbridge 请求结果未知")
            return original(tool, arguments, **kwargs)

        client.call = fail_wait
        with self.assertRaises(router.CapabilityRouteError) as caught:
            router.dispatch_muse(
                client,
                "生成视频",
                route_task_id="route-video",
                media_types=["video"],
                wait_seconds=30,
            )
        self.assertIn("task_muse_test", str(caught.exception))
        self.assertIn("--resume-task task_muse_test", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
