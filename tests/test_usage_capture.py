import importlib.util
from pathlib import Path
import sys
import unittest

path = Path(__file__).resolve().parents[1] / "skills/task-model-routing/scripts/model-router.py"
spec = importlib.util.spec_from_file_location("usage_capture_router", path)
router = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = router
spec.loader.exec_module(router)


class UsageCaptureTests(unittest.TestCase):
    def test_responses_and_derived_total(self):
        usage = router.extract_response_usage({"usage": {"input_tokens": 20, "output_tokens": 8, "input_tokens_details": {"cached_tokens": 10}, "output_tokens_details": {"reasoning_tokens": 2}}})
        self.assertEqual((usage["inputTokens"], usage["outputTokens"], usage["totalTokens"]), (20, 8, None))
        self.assertEqual(usage["totalSource"], "missing")
        self.assertEqual(usage["derivedTotalTokens"], 28)
        self.assertEqual((usage["cachedInputTokens"], usage["reasoningTokens"]), (10, 2))

    def test_missing_is_not_zero(self):
        usage = router.extract_response_usage(None)
        self.assertIsNone(usage["totalTokens"])
        self.assertEqual(usage["source"], "unavailable")
        malformed = router.extract_response_usage({"usage": {"input_tokens": True, "output_tokens": -2, "total_tokens": "12"}})
        self.assertIsNone(malformed["totalTokens"])

    def test_chat_aliases_and_zero(self):
        usage = router.extract_response_usage({"usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}})
        self.assertEqual(usage["totalTokens"], 0)
        self.assertEqual(usage["totalSource"], "provider")
