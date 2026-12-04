from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock


PROJECT_ROOT = Path(__file__).resolve().parents[1]
UPDATER_PATH = (
    PROJECT_ROOT
    / "skills"
    / "task-model-routing"
    / "scripts"
    / "component-updater.py"
)


def load_updater():
    spec = importlib.util.spec_from_file_location(
        "_coding_hub_component_descriptions_test",
        UPDATER_PATH,
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ComponentDescriptionsTest(unittest.TestCase):
    component_id = "fixture-component"

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.upstream = self.root / "upstream"
        subprocess.run(
            [
                "git",
                "init",
                "--quiet",
                "--initial-branch=main",
                str(self.upstream),
            ],
            check=True,
            env=self.git_environment(),
        )
        self.git("config", "user.name", "Coding Hub Tests")
        self.git("config", "user.email", "coding-hub-tests@example.invalid")
        self.git("config", "core.autocrlf", "false")
        self.first_commit = self.commit_files(
            "initial snapshot",
            {
                ".gitattributes": b"* -text\n",
                "LICENSE": b"MIT License\n\nFixture grant.\n",
                "README.md": b"fixture v1\n",
                "docs/guide.md": b"guide v1\n",
                "src/app.py": b"VALUE = 1\n",
                "pyproject.toml": b"[project]\nversion = '1.0.0'\n",
            },
        )
        self.second_commit = self.commit_files(
            "修复中文路径",
            {
                "docs/guide.md": b"guide v2\n",
                "src/app.py": b"VALUE = 2\n",
                "pyproject.toml": b"[project]\nversion = '1.1.0'\n",
            },
        )
        self.registry = {
            "schemaVersion": 1,
            "maxFiles": 100,
            "maxBytes": 1024 * 1024,
            "components": [
                {
                    "id": self.component_id,
                    "name": "Fixture Component",
                    "upstreamUrl": self.upstream.as_uri(),
                    "trackRef": "refs/heads/main",
                    "currentCommit": self.first_commit,
                    "currentVersion": "1.0.0",
                    "license": "MIT",
                    "licenseFile": "LICENSE",
                    "updatePolicy": "manual",
                    "ignoredCommit": None,
                    "snapshotPolicy": {
                        "safeSymlinks": False,
                        "submodules": "reject",
                    },
                    "localAdapters": [],
                }
            ],
            "optionalIntegrations": [],
        }
        self.registry_path = self.root / "components" / "registry.json"
        self.registry_path.parent.mkdir(parents=True)
        self.registry_path.write_text(
            json.dumps(self.registry, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        self.updater = load_updater()
        self.updater.update_component(
            self.root,
            self.component_id,
            self.first_commit,
            version="1.0.0",
        )
        self.catalog_path = self.root / "components" / "descriptions.json"
        self.metadata_path = (
            self.root
            / "components"
            / "upstreams"
            / self.component_id
            / "UPSTREAM.json"
        )

    @staticmethod
    def git_environment():
        return {
            **os.environ,
            "GIT_AUTHOR_NAME": "Coding Hub Tests",
            "GIT_AUTHOR_EMAIL": "coding-hub-tests@example.invalid",
            "GIT_COMMITTER_NAME": "Coding Hub Tests",
            "GIT_COMMITTER_EMAIL": "coding-hub-tests@example.invalid",
        }

    def git(self, *args):
        return subprocess.run(
            ["git", *args],
            cwd=self.upstream,
            check=True,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=self.git_environment(),
        )

    def commit_files(self, message: str, files: dict[str, bytes]):
        for relative, content in files.items():
            path = self.upstream / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        self.git("add", "--all")
        self.git("commit", "--quiet", "--message", message)
        return self.git("rev-parse", "HEAD").stdout.strip()

    def write_catalog(self, last_check=None):
        catalog = {
            "schemaVersion": 1,
            "components": {
                self.component_id: {
                    "purpose": "验证组件说明目录与更新状态。",
                    "description": "一个用于临时 Git 仓库测试的描述条目。",
                    "features": ["读取可信描述", "合并检查状态"],
                    "hubUsage": "测试夹具使用，不代表真实运行能力。",
                    "lastCheck": last_check,
                }
            },
        }
        self.catalog_path.write_text(
            json.dumps(catalog, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return catalog

    def state_snapshot(self):
        components = self.root / "components"
        return {
            path.relative_to(components).as_posix(): path.read_bytes()
            for path in sorted(components.rglob("*"))
            if path.is_file()
        }

    def test_real_catalog_contains_all_eight_components_and_status_merges_copy(self):
        catalog = self.updater.load_descriptions(PROJECT_ROOT)
        self.assertEqual(catalog["schemaVersion"], 1)
        expected = {
            "superpowers",
            "voltagent-subagents",
            "ponytail",
            "agentteams",
            "context-mode",
            "plugin-eval",
            "compound-engineering",
            "apple-design-skill",
        }
        self.assertEqual(set(catalog["components"]), expected)
        registry = self.updater.load_registry(PROJECT_ROOT)
        self.assertEqual(
            {item["id"] for item in registry["components"]},
            expected,
        )
        statuses = {
            item["id"]: item
            for item in self.updater.list_components(
                PROJECT_ROOT,
                include_source_digest=False,
            )
        }
        for component_id in expected:
            with self.subTest(component_id=component_id):
                self.assertEqual(
                    statuses[component_id]["purpose"],
                    catalog["components"][component_id]["purpose"],
                )
                self.assertEqual(
                    statuses[component_id]["features"],
                    catalog["components"][component_id]["features"],
                )
                self.assertEqual(
                    statuses[component_id]["hubUsage"],
                    catalog["components"][component_id]["hubUsage"],
                )
                self.assertIn(
                    statuses[component_id]["lastCheckStatus"],
                    {"current", "not_checked", "stale"},
                )

    def test_check_persists_real_subject_and_file_categories(self):
        self.write_catalog()
        result = self.updater.check_component(self.root, self.component_id)
        self.assertEqual(result["diff"]["commits"][0]["subject"], "修复中文路径")
        self.assertEqual(result["diff"]["categories"]["docs"], 1)
        self.assertEqual(result["diff"]["categories"]["source"], 1)
        self.assertEqual(result["diff"]["categories"]["config"], 1)

        metadata = json.loads(self.metadata_path.read_text(encoding="utf-8"))
        catalog = json.loads(self.catalog_path.read_text(encoding="utf-8"))
        persisted = catalog["components"][self.component_id]["lastCheck"]
        self.assertEqual(result["updateSummary"], persisted["summary"])
        self.assertEqual(result["updateHighlights"], persisted["highlights"])
        for value in (metadata["lastCheck"], persisted):
            self.assertEqual(value["commit"], self.first_commit)
            self.assertEqual(value["checkedAt"], result["checkedAt"])
            self.assertIn("修复中文路径", value["summary"])
            self.assertIn("文档 1 项", value["summary"])
            self.assertIn("源码 1 项", value["summary"])
            self.assertIn("配置 1 项", value["summary"])
            self.assertTrue(
                any("可能影响本地适配" in item for item in value["highlights"])
            )
            self.assertTrue(
                any("可能影响运行与安装" in item for item in value["highlights"])
            )

        status = self.updater.component_status(
            self.root,
            self.component_id,
            include_source_digest=False,
        )
        self.assertEqual(status["lastCheckStatus"], "current")
        self.assertEqual(status["lastCheck"], persisted)
        self.assertEqual(status["updateSummary"], persisted["summary"])
        self.assertEqual(status["updateHighlights"], persisted["highlights"])

    def test_no_update_has_trusted_fallback_message(self):
        self.write_catalog()
        self.updater.update_component(
            self.root,
            self.component_id,
            self.second_commit,
        )
        result = self.updater.check_component(self.root, self.component_id)
        catalog = json.loads(self.catalog_path.read_text(encoding="utf-8"))
        persisted = catalog["components"][self.component_id]["lastCheck"]
        self.assertEqual(result["updateSummary"], persisted["summary"])
        self.assertEqual(result["updateHighlights"], persisted["highlights"])
        status = self.updater.component_status(
            self.root,
            self.component_id,
            include_source_digest=False,
        )
        self.assertEqual(status["lastCheckStatus"], "current")
        self.assertEqual(status["lastCheck"]["commit"], self.second_commit)
        self.assertEqual(status["lastCheckMessage"], self.updater.NO_UPDATE_MESSAGE)
        self.assertEqual(status["updateSummary"], self.updater.NO_UPDATE_MESSAGE)

    def test_not_checked_and_missing_summary_use_safe_messages(self):
        self.write_catalog()
        status = self.updater.component_status(
            self.root,
            self.component_id,
            include_source_digest=False,
        )
        self.assertEqual(status["lastCheckStatus"], "not_checked")
        self.assertIsNone(status["lastCheck"])
        self.assertEqual(status["lastCheckMessage"], self.updater.NOT_CHECKED_MESSAGE)
        self.assertEqual(status["updateSummary"], self.updater.NOT_CHECKED_MESSAGE)

        self.updater.check_component(self.root, self.component_id)
        catalog = json.loads(self.catalog_path.read_text(encoding="utf-8"))
        catalog["components"][self.component_id]["lastCheck"]["summary"] = None
        self.catalog_path.write_text(
            json.dumps(catalog, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        missing = self.updater.component_status(
            self.root,
            self.component_id,
            include_source_digest=False,
        )
        self.assertEqual(missing["lastCheckStatus"], "current")
        self.assertEqual(missing["lastCheckMessage"], self.updater.NO_UPDATE_MESSAGE)

    def test_commit_mismatch_hides_stale_check_and_summary(self):
        self.write_catalog()
        result = self.updater.check_component(self.root, self.component_id)
        catalog = json.loads(self.catalog_path.read_text(encoding="utf-8"))
        catalog["components"][self.component_id]["lastCheck"]["commit"] = self.second_commit
        self.catalog_path.write_text(
            json.dumps(catalog, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        status = self.updater.component_status(
            self.root,
            self.component_id,
            include_source_digest=False,
        )
        self.assertEqual(status["lastCheckStatus"], "stale")
        self.assertIsNone(status["lastCheck"])
        self.assertEqual(status["updateSummary"], self.updater.STALE_CHECK_MESSAGE)
        self.assertNotIn("修复中文路径", status["updateSummary"])
        self.assertNotEqual(status["updateSummary"], result["diff"]["commits"][0]["subject"])

    def test_update_and_rollback_do_not_reuse_old_check_summary(self):
        self.write_catalog()
        self.updater.check_component(self.root, self.component_id)
        self.updater.update_component(
            self.root,
            self.component_id,
            self.second_commit,
        )
        metadata = json.loads(self.metadata_path.read_text(encoding="utf-8"))
        self.assertIsNone(metadata["lastCheck"])
        after_update = self.updater.component_status(
            self.root,
            self.component_id,
            include_source_digest=False,
        )
        self.assertEqual(after_update["lastCheckStatus"], "stale")
        self.assertIsNone(after_update["lastCheck"])

        self.updater.rollback_component(
            self.root,
            self.component_id,
            target=self.first_commit,
        )
        metadata = json.loads(self.metadata_path.read_text(encoding="utf-8"))
        self.assertIsNone(metadata["lastCheck"])
        after_rollback = self.updater.component_status(
            self.root,
            self.component_id,
            include_source_digest=False,
        )
        self.assertEqual(after_rollback["lastCheckStatus"], "stale")
        self.assertIsNone(after_rollback["lastCheck"])
        self.assertEqual(
            after_rollback["updateSummary"],
            self.updater.STALE_CHECK_MESSAGE,
        )

    def test_no_write_does_not_persist_descriptions_or_component_state(self):
        self.write_catalog()
        before = self.state_snapshot()
        with mock.patch.object(self.updater, "_atomic_json_write") as write:
            with mock.patch.object(self.updater, "_component_lock") as lock:
                result = self.updater.check_component(
                    self.root,
                    self.component_id,
                    write_state=False,
                )
        self.assertTrue(result["updateAvailable"])
        self.assertIn("修复中文路径", result["updateSummary"])
        self.assertTrue(result["updateHighlights"])
        write.assert_not_called()
        lock.assert_not_called()
        self.assertEqual(self.state_snapshot(), before)

    def test_without_catalog_check_keeps_exact_two_file_write_order(self):
        metadata = json.loads(self.metadata_path.read_text(encoding="utf-8"))
        metadata.pop("lastCheck", None)
        self.metadata_path.write_text(
            json.dumps(metadata, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        writes = []
        write = self.updater._atomic_json_write

        def record_write(path, value):
            writes.append(path)
            return write(path, value)

        with mock.patch.object(
            self.updater,
            "_atomic_json_write",
            side_effect=record_write,
        ):
            self.updater.check_component(self.root, self.component_id)
        self.assertEqual(writes, [self.metadata_path, self.registry_path])
        metadata = json.loads(self.metadata_path.read_text(encoding="utf-8"))
        self.assertNotIn("lastCheck", metadata)
        self.assertFalse(self.catalog_path.exists())

    def test_third_catalog_write_failure_restores_all_three_files(self):
        self.write_catalog()
        before = self.state_snapshot()
        writes = []
        write = self.updater._atomic_json_write

        def fail_third_write(path, value):
            writes.append(path)
            if len(writes) == 3:
                raise OSError("injected catalog write failure")
            return write(path, value)

        with mock.patch.object(
            self.updater,
            "_atomic_json_write",
            side_effect=fail_third_write,
        ):
            with self.assertRaisesRegex(OSError, "injected catalog write failure"):
                self.updater.check_component(self.root, self.component_id)

        self.assertEqual(
            writes,
            [self.metadata_path, self.registry_path, self.catalog_path],
        )
        self.assertEqual(self.state_snapshot(), before)
        self.assertFalse((self.root / "components" / ".update.lock").exists())


if __name__ == "__main__":
    unittest.main()
