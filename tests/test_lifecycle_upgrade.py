import copy
import importlib.util
from pathlib import Path
import unittest

path = Path(__file__).resolve().parents[1] / "skills/task-model-routing/scripts/team_lifecycle.py"
spec = importlib.util.spec_from_file_location("team_lifecycle_upgrade", path)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class LifecycleUpgradeTests(unittest.TestCase):
    def setUp(self):
        self.tasks = {"build": {"kind": "implement", "role": "fast_worker", "dependsOn": [], "ownedFiles": ["x.py"]}, "review": {"kind": "review", "role": "coding_reviewer", "dependsOn": ["build"], "ownedFiles": []}, "independent": {"kind": "review", "role": "fast_worker", "dependsOn": [], "ownedFiles": []}}
        self.state = {"status": "failed", "requestsUsed": 3, "files": {"x.py": {"sha256": "old"}}, "tasks": {"build": {"status": "succeeded", "attempts": [{"model": "old"}], "proposalSha256": "digest", "approval": {"approved": True}}, "review": {"status": "rejected", "attempts": [{"model": "reviewer"}], "result": {"approved": False, "findings": ["bug"]}}, "independent": {"status": "succeeded", "attempts": []}}}

    def test_preserve_receipts_and_reset_descendants(self):
        before = copy.deepcopy(self.state)
        result = module.prepare_rework(self.state, self.tasks, "build", "fix rejected edge case")
        self.assertEqual(self.state, before)
        self.assertEqual(result["requestsUsed"], 3)
        self.assertEqual(result["files"], self.state["files"])
        self.assertEqual(result["tasks"]["independent"], self.state["tasks"]["independent"])
        build = result["tasks"]["build"]
        self.assertEqual((build["status"], build["round"], build["reworkCount"]), ("pending", 1, 1))
        self.assertNotIn("approval", build)
        self.assertEqual(build["history"][0]["proposalSha256"], "digest")
        self.assertEqual(result["tasks"]["review"]["history"][0]["status"], "rejected")

    def test_budget_and_unknown_operations_block(self):
        for status in ("running", "applying", "checking"):
            self.state["tasks"]["independent"]["status"] = status
            with self.assertRaises(ValueError):
                module.prepare_rework(self.state, self.tasks, "build", "fix")
        self.state["tasks"]["independent"]["status"] = "succeeded"
        self.state["tasks"]["build"]["reworkCount"] = 1
        with self.assertRaises(ValueError):
            module.prepare_rework(self.state, self.tasks, "build", "fix")

    def test_no_rejected_descendant_does_not_reopen_success(self):
        self.state["tasks"]["review"]["status"] = "succeeded"
        with self.assertRaises(ValueError):
            module.prepare_rework(self.state, self.tasks, "build", "arbitrary redo")

    def test_invalid_reason_and_review_target(self):
        for reason in ("", None, "x" * 4001):
            with self.assertRaises(ValueError):
                module.prepare_rework(self.state, self.tasks, "build", reason)
        with self.assertRaises(ValueError):
            module.prepare_rework(self.state, self.tasks, "review", "fix")

    def test_unknown_or_missing_status_is_never_reset(self):
        for status in ("unknown", None):
            self.state["tasks"]["review"]["status"] = status
            with self.assertRaises(ValueError):
                module.prepare_rework(self.state, self.tasks, "build", "fix")
