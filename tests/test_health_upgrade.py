import importlib.util
from pathlib import Path
import unittest

path = Path(__file__).resolve().parents[1] / "skills/task-model-routing/scripts/team_health.py"
spec = importlib.util.spec_from_file_location("team_health_upgrade", path)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class HealthUpgradeTests(unittest.TestCase):
    def call_probe(self, invoke, **overrides):
        options = dict(role="fast_worker", project=Path.cwd(), task_id="probe1", budget=1, timeout=10, token_cap=128)
        options.update(overrides)
        return module.run_health_probe(invoke, **options)

    def test_only_actual_marker_response_is_healthy(self):
        captured = []
        def invoke(task, prompt, project, task_id, budget, timeout, token_cap):
            captured.append((task, prompt))
            import re
            marker = re.findall(r"[0-9a-f]{32}|[0-9a-f]{8}-[0-9a-f-]{27,}", prompt)[-1]
            return {"status": "succeeded", "text": marker, "attempts": [{"model": "live", "usage": {"totalTokens": 8}}]}
        result = self.call_probe(invoke)
        self.assertTrue(result["healthy"])
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0][0]["ownedFiles"], [])
        self.assertEqual(result["attempts"][0]["usage"]["totalTokens"], 8)
        self.assertNotIn("prompt", result)

    def test_process_alive_or_random_text_is_not_health(self):
        result = self.call_probe(lambda *args: {"status": "succeeded", "text": "process alive", "attempts": [{"model": "x"}]})
        self.assertFalse(result["healthy"])

    def test_reject_overspend_and_unknown_outcome(self):
        with self.assertRaises(ValueError):
            self.call_probe(lambda *args: {"status": "succeeded", "text": "x", "attempts": []})
        with self.assertRaises(ValueError):
            self.call_probe(lambda *args: {"status": "failed", "attempts": [{}, {}]})
        with self.assertRaises(ValueError):
            self.call_probe(lambda *args: self.fail("must not call"), budget=0)
        with self.assertRaises(RuntimeError):
            self.call_probe(lambda *args: (_ for _ in ()).throw(RuntimeError("unknown")))

    def test_nonfinite_timeout_is_rejected_before_call(self):
        for timeout in (float("nan"), float("inf"), -float("inf")):
            with self.assertRaises(ValueError):
                self.call_probe(lambda *args: self.fail("must not call"), timeout=timeout)

    def test_unknown_or_missing_receipt_is_not_settled(self):
        for reply in ({"status": "unknown", "attempts": []}, {"attempts": []}):
            with self.assertRaises(ValueError):
                self.call_probe(lambda *args: reply)
