import copy
import importlib.util
from pathlib import Path
import unittest

path = Path(__file__).resolve().parents[1] / "skills/task-model-routing/scripts/team_usage.py"
spec = importlib.util.spec_from_file_location("team_usage_upgrade", path)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class UsageUpgradeTests(unittest.TestCase):
    def test_all_rounds_and_probes(self):
        state = {"tasks": {"build": {"role": "fast_worker", "round": 1, "attempts": [{"model": "new", "usage": {"inputTokens": 5, "outputTokens": 2, "totalTokens": 7}}], "history": [{"round": 0, "attempts": [{"model": "old"}]}]}}, "probes": [{"id": "probe-1", "role": "health", "attempts": [{"model": "new", "usage": {"inputTokens": 3, "outputTokens": 1, "totalTokens": 4}}]}]}
        before = copy.deepcopy(state)
        report = module.usage_report(state)
        self.assertEqual(state, before)
        self.assertEqual(len(report["rows"]), 3)
        self.assertEqual(report["totals"]["attempts"], 3)
        self.assertEqual(report["totals"]["totalTokens"], 11)
        self.assertEqual(report["totals"]["missingUsageAttempts"], 1)
        self.assertFalse(report["totals"]["complete"])
        self.assertTrue(any(row["totalTokens"] is None for row in report["rows"]))
        self.assertEqual({row["phase"] for row in report["rows"]}, {"task", "health"})

    def test_zero_and_partial(self):
        state = {"tasks": {"one": {"attempts": [{"usage": {"inputTokens": 0, "outputTokens": 0, "totalTokens": 0}}, {"usage": {"inputTokens": True, "outputTokens": 9}}]}}}
        totals = module.usage_report(state)["totals"]
        self.assertEqual(totals["reportedUsageAttempts"], 1)
        self.assertEqual(totals["missingUsageAttempts"], 1)
        self.assertEqual(totals["inputTokens"], 0)
        self.assertFalse(totals["complete"])

    def test_empty(self):
        report = module.usage_report({})
        self.assertEqual(report["rows"], [])
        self.assertEqual(report["totals"]["attempts"], 0)

    def test_history_role_uses_its_attempt_not_current_role(self):
        state = {"tasks": {"member": {"role": "reviewer", "attempts": [], "history": [
            {"attempts": [{"role": "coder", "model": "old"}]}]}}}
        self.assertEqual(module.usage_report(state)["rows"][0]["role"], "coder")
