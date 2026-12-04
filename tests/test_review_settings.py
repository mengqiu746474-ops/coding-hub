import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock


SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "task-model-routing" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import review_settings


class ReviewSettingsTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def test_defaults_corruption_and_atomic_replacement(self):
        path = self.root / review_settings.SETTINGS_FILE
        self.assertEqual(review_settings.read(self.root), ({"mode": "auto", "model": None}, None))
        path.write_text('{"mode": {"broken": true}}', encoding="utf-8")
        self.assertEqual(review_settings.read(self.root), ({"mode": "auto", "model": None},
                                                         review_settings.SETTINGS_ERROR))
        expected = {"mode": "manual", "model": "team/glm-5.3:preview"}
        self.assertEqual(review_settings.save(self.root, expected), expected)
        self.assertEqual(review_settings.read(self.root), (expected, None))
        self.assertEqual(list(self.root.iterdir()), [path])

    def test_invalid_preferences_never_replace_the_saved_choice(self):
        expected = {"mode": "manual", "model": "unknown-but-safe"}
        review_settings.save(self.root, expected)
        for value in (
            None, [], {"mode": ["auto"]}, {"mode": "manual", "model": ""},
            {"mode": "AUTO"}, {"mode": "auto", "model": "model-id"},
            {"mode": "manual", "model": "https://example.invalid/v1"},
            {"mode": "manual", "model": "sk-a0000000000000000000000"},
            {"mode": "manual", "model": "team/sk-a0000000000000000000000"},
            {"mode": "manual", "model": "team/model-sk-abcdefghijkl"},
            {"mode": "manual", "model": "team/model:ghp_a00000000000000000"},
            {"mode": "manual", "model": "x" * 201},
            {"mode": "manual", "model": "x\ny"},
            {"mode": "manual", "model": "id", "token": "unused"},
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                review_settings.save(self.root, value)
        self.assertEqual(review_settings.read(self.root), (expected, None))

    def test_catalog_omits_namespaced_credentials_from_disk_and_cache(self):
        router = review_settings.load_router()
        public_id = "team/task-model-version"
        rejected_id = "team/sk-a0000000000000000000000"
        local = router.normalize_model_items([
            {"id": name, "context_window": 256000, "supports_tools": True}
            for name in (public_id, rejected_id, "team/model-sk-abcdefghijkl")
        ], source="local")
        with mock.patch.object(router, "load_catalog", return_value=local):
            data = review_settings.document(self.root)
            self.assertEqual(data["models"], [{"id": public_id, "eligible": True}])
            cache = self.root / review_settings.CATALOG_FILE
            cache.write_text(json.dumps({
                "updatedAt": router.iso_utc(), "models": [{"id": name, "eligible": True}
                    for name in (rejected_id, "team/model-sk-abcdefghijkl")],
            }), encoding="utf-8")
            data = review_settings.document(self.root)
            self.assertEqual(data["catalog"]["source"], "local")
            self.assertEqual(data["catalog"]["error"], review_settings.CATALOG_ERROR)
            self.assertEqual(data["models"], [{"id": public_id, "eligible": True}])

    def test_council_validation_defaults_and_dual_pool_preselection(self):
        router = review_settings.load_router()
        with mock.patch.object(router, "load_catalog", return_value={}):
            doc = review_settings.document(self.root)
        self.assertEqual(doc["council"]["settings"], {
            "enabled": False, "selectionMode": "auto", "seatCount": 3,
            "trigger": "immediate", "passRule": "majority", "seats": [],
        })
        saved = review_settings.save(self.root, {
            "mode": "auto",
            "model": None,
            "council": {
                "enabled": True,
                "selectionMode": "manual",
                "seatCount": 5,
                "trigger": "after_rework",
                "passRule": "unanimous",
                "seats": ["m1", "m2", "m1"],
            },
        })
        self.assertEqual(saved["council"]["seats"], ["m1", "m2"])
        self.assertEqual(review_settings.read(self.root)[0], saved)
        for bad in (
            {"mode": "auto", "model": None, "council": {"enabled": "yes"}},
            {"mode": "auto", "model": None, "council": {"selectionMode": "random"}},
            {"mode": "auto", "model": None, "council": {"seatCount": 4}},
            {"mode": "auto", "model": None, "council": {"trigger": "never"}},
            {"mode": "auto", "model": None, "council": {"passRule": "plurality"}},
            {"mode": "auto", "model": None, "council": {"enabled": True, "selectionMode": "manual", "seats": []}},
            {"mode": "auto", "model": None, "council": {"seats": ["m1", "m2", "m3", "m4", "m5", "m6"]}},
            {"mode": "auto", "model": None, "council": {"seats": ["sk-a0000000000000000000000"]}},
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                review_settings.save(self.root, bad)

        policy = router.load_policy(review_settings.POLICY)
        local_models = router.normalize_model_items([
            {"id": "local-a", "context_window": 256000, "supports_tools": True},
            {"id": "local-b", "context_window": 256000, "supports_tools": True},
            {"id": "local-c", "context_window": 256000, "supports_tools": True},
        ], source="local")
        local_only = review_settings.preselect_council(local_models, policy, seat_count=3)
        self.assertTrue(local_only["fallbackApplied"])
        self.assertEqual(local_only["pools"]["customEligible"], 0)
        self.assertEqual([s["id"] for s in local_only["selected"]], ["local-a", "local-b", "local-c"])

        mixed_models = dict(local_models)
        base_info = local_models["local-a"]
        import dataclasses
        custom_a = dataclasses.replace(
            base_info, name="prov_1::api-a", pool="custom", channel="custom",
            provider_id="prov_1", upstream_model="api-a",
        )
        custom_b = dataclasses.replace(
            base_info, name="prov_1::api-b", pool="custom", channel="custom",
            provider_id="prov_1", upstream_model="api-b",
        )
        mixed_models[custom_a.name] = custom_a
        mixed_models[custom_b.name] = custom_b
        dual = review_settings.preselect_council(
            mixed_models, policy, seat_count=3, avoid_models={"local-a"},
        )
        self.assertFalse(dual["fallbackApplied"])
        selected_ids = [s["id"] for s in dual["selected"]]
        self.assertNotIn("local-a", selected_ids)
        self.assertEqual(len(selected_ids), 3)
        pools = {s["pool"] for s in dual["selected"]}
        self.assertEqual(pools, {"custom", "local"})


if __name__ == "__main__":
    unittest.main()
