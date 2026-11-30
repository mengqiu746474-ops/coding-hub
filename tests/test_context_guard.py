import importlib.util
import json
from pathlib import Path
import tempfile
import tomllib
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "skills/task-model-routing/scripts/codex-context-guard.py"
spec = importlib.util.spec_from_file_location("context_guard", SCRIPT)
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)


class ContextGuardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.config = self.home / "config.toml"
        self.catalog = self.home / "models.json"
        self.config.write_text('model = "small"\nmodel_catalog_json = "models.json"\n'
                               '# keep comment\n[model_providers.example]\n'
                               'env_key = "EXAMPLE_KEY"\n', encoding="utf-8")
        self.models = {"models": [
            {"slug": "small", "context_window": 100000,
             "auto_compact_token_limit": 90000, "instructions": "preserve"},
            {"slug": "large", "context_window": 500000,
             "auto_compact_token_limit": 450000}]}
        self.save_catalog()

    def save_catalog(self):
        self.catalog.write_text(json.dumps(self.models), encoding="utf-8")

    def test_preview_and_apply_preserve_windows_and_provider(self):
        original = self.config.read_bytes()
        updates, report = guard.prepare(self.home)
        self.assertEqual(original, self.config.read_bytes())
        self.assertNotIn("model_auto_compact_token_limit", report["settings"])
        self.assertEqual("per-model", report["mode"])
        backup = Path(guard.apply(self.home, updates))
        cfg = tomllib.loads(self.config.read_text(encoding="utf-8"))
        self.assertEqual("small", cfg["model"])
        self.assertEqual({"example": {"env_key": "EXAMPLE_KEY"}}, cfg["model_providers"])
        self.assertIn("# keep comment", self.config.read_text(encoding="utf-8"))
        catalog = json.loads(self.catalog.read_text(encoding="utf-8"))
        self.assertEqual([100000, 500000], [m["context_window"] for m in catalog["models"]])
        self.assertEqual([66500, 332500], [m["auto_compact_token_limit"] for m in catalog["models"]])
        self.assertEqual("preserve", catalog["models"][0]["instructions"])
        manifest = json.loads((backup / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(original, (backup / manifest[0]["backup"]).read_bytes())
        self.assertFalse(report["liveCompactionVerified"])
        self.assertEqual([], guard.prepare(self.home)[0])

    def test_smaller_new_model_lowers_cap(self):
        self.models["models"].append({"slug": "tiny", "context_window": 16000})
        self.save_catalog()
        _, report = guard.prepare(self.home)
        self.assertNotIn("model_auto_compact_token_limit", report["settings"])
        self.assertEqual(10640, next(m["after"] for m in report["catalogChanges"] if m["model"] == "tiny"))

    def test_shared_cap_requires_explicit_choice(self):
        _, report = guard.prepare(self.home, percent=60, ceiling=60000)
        self.assertEqual("shared-cap", report["mode"])
        self.assertEqual(57000, report["settings"]["model_auto_compact_token_limit"])

    def test_earlier_limits_are_never_raised(self):
        self.models["models"][0]["auto_compact_token_limit"] = 30000
        self.save_catalog()
        self.config.write_text(self.config.read_text(encoding="utf-8").replace(
            '# keep comment', 'model_auto_compact_token_limit = 20000\n'
            'model_post_turn_compact_threshold_percent = 40\n# keep comment'), encoding="utf-8")
        updates, report = guard.prepare(self.home)
        self.assertEqual(20000, report["settings"]["model_auto_compact_token_limit"])
        self.assertEqual(40, report["settings"]["model_post_turn_compact_threshold_percent"])
        guard.apply(self.home, updates)
        self.assertEqual(30000, json.loads(self.catalog.read_text(encoding="utf-8"))["models"][0]["auto_compact_token_limit"])

    def test_missing_windows_reject_without_mutation(self):
        del self.models["models"][0]["context_window"]
        self.save_catalog()
        original = self.config.read_bytes()
        with self.assertRaises(ValueError):
            guard.prepare(self.home)
        self.assertEqual(original, self.config.read_bytes())
        self.assertFalse((self.home / "backups").exists())

    def test_file_drift_is_not_overwritten(self):
        updates, _ = guard.prepare(self.home)
        self.config.write_text('model = "user-edit"\n', encoding="utf-8")
        with self.assertRaises(ValueError):
            guard.apply(self.home, updates)
        self.assertIn("user-edit", self.config.read_text(encoding="utf-8"))

    def test_partial_failure_has_complete_backup_manifest(self):
        updates, _ = guard.prepare(self.home)
        with patch.object(guard.os, "replace", side_effect=OSError("simulated")):
            with self.assertRaises(OSError):
                guard.apply(self.home, updates)
        manifests = list((self.home / "backups").glob("*/manifest.json"))
        self.assertEqual(1, len(manifests))
        self.assertEqual(2, len(json.loads(manifests[0].read_text(encoding="utf-8"))))
        self.assertFalse(list(self.home.glob(".context-guard-*")))

    def test_bom_crlf_and_explicit_window_preserved(self):
        text = self.config.read_text(encoding="utf-8").replace(
            '# keep comment', 'model_context_window = 32000\n# keep comment')
        self.config.write_bytes(b"\xef\xbb\xbf" + text.replace("\n", "\r\n").encode("utf-8"))
        updates, report = guard.prepare(self.home)
        self.assertEqual(21280, report["settings"]["model_auto_compact_token_limit"])
        guard.apply(self.home, updates)
        data = self.config.read_bytes()
        self.assertTrue(data.startswith(b"\xef\xbb\xbf"))
        self.assertNotIn(b"\n", data.replace(b"\r\n", b""))
        self.assertEqual(32000, tomllib.loads(data.decode("utf-8-sig"))["model_context_window"])

    def test_ambiguous_root_edit_refuses(self):
        text = '"model_auto_compact_token_limit" = 30000\n[example]\nx = 1\n'
        with self.assertRaises(ValueError):
            guard.root_settings(text, {"model_auto_compact_token_limit": 20000})

    def test_unusable_override_rejects(self):
        text = self.config.read_text(encoding="utf-8").replace(
            '# keep comment', 'model_context_window = 1\n# keep comment')
        self.config.write_text(text, encoding="utf-8")
        with self.assertRaises(ValueError):
            guard.prepare(self.home)


if __name__ == "__main__":
    unittest.main()
