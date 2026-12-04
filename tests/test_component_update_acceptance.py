from __future__ import annotations

import importlib.util
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "task-model-routing" / "scripts"
UPDATER = SCRIPTS / "component-updater.py"


def load_updater():
    spec = importlib.util.spec_from_file_location(
        "_coding_hub_component_updater_acceptance_test",
        UPDATER,
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ComponentUpdaterAcceptanceTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.upstream = self.root / "upstream"
        self.component_id = "fixture-component"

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

        self.initial_license = b"MIT License\n\nInitial grant.\n"
        self.updated_license = b"Apache License\n\nVersion 2.0, January 2004.\n"
        self.first_commit = self.commit_files(
            "initial",
            {
                ".gitattributes": b"* -text\n",
                "LICENSE": self.initial_license,
                "README.md": b"fixture v1\n",
                "keep.txt": b"keep-v1\n",
                "obsolete.txt": b"remove-me\n",
            },
        )
        self.file_update_commit = self.commit_files(
            "replace files",
            {
                "README.md": b"fixture v2\n",
                "keep.txt": b"keep-v2\n",
                "obsolete.txt": None,
                "nested/new.txt": b"new-file\n",
            },
        )
        self.license_update_commit = self.commit_files(
            "change license",
            {
                "LICENSE": self.updated_license,
                "README.md": b"fixture v3\n",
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
            json.dumps(self.registry, indent=2) + "\n",
            encoding="utf-8",
        )

        self.updater = load_updater()
        self.updater.update_component(
            self.root,
            self.component_id,
            self.first_commit,
            version="1.0.0",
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

    def git(self, *args, check=True):
        return subprocess.run(
            ["git", *args],
            cwd=self.upstream,
            check=check,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=self.git_environment(),
        )

    def commit_files(self, message, files):
        for relative, content in files.items():
            path = self.upstream / relative
            if content is None:
                path.unlink()
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        self.git("add", "--all")
        self.git("commit", "--quiet", "--message", message)
        return self.git("rev-parse", "HEAD").stdout.strip()

    def component_root(self):
        return self.root / "components" / "upstreams" / self.component_id

    def state_snapshot(self):
        components = self.root / "components"
        return {
            path.relative_to(components).as_posix(): path.read_bytes()
            for path in sorted(components.rglob("*"))
            if path.is_file()
        }

    def run_cli(self, *args):
        return subprocess.run(
            [
                sys.executable,
                "-B",
                str(UPDATER),
                "--root",
                str(self.root),
                *args,
            ],
            check=False,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=os.environ.copy(),
        )

    def test_cli_license_consent_replaces_files_and_rollback_restores_state(self):
        before = self.state_snapshot()
        refused = self.run_cli(
            "update",
            "--id",
            self.component_id,
            "--commit",
            self.license_update_commit,
        )
        self.assertEqual(refused.returncode, 2)
        self.assertIn("许可证变化", refused.stderr)
        self.assertEqual(self.state_snapshot(), before)

        accepted = self.run_cli(
            "update",
            "--id",
            self.component_id,
            "--commit",
            self.license_update_commit,
            "--allow-license-change",
        )
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        updated = json.loads(accepted.stdout)["component"]
        self.assertEqual(updated["currentCommit"], self.license_update_commit)
        self.assertEqual(updated["license"], "MIT")
        self.assertEqual(
            updated["licenseImpact"]["latest"]["licenseSha256"],
            updated["licenseFiles"]["LICENSE"],
        )
        self.assertTrue(updated["licenseImpact"]["changed"])
        self.assertTrue(updated["source"]["matchesMetadata"])
        root = self.component_root()
        self.assertEqual((root / "LICENSE").read_bytes(), self.updated_license)
        self.assertEqual((root / "source" / "README.md").read_bytes(), b"fixture v3\n")
        metadata = json.loads((root / "UPSTREAM.json").read_text(encoding="utf-8"))
        self.assertEqual(metadata["previousVersion"], self.first_commit)
        self.assertEqual(metadata["history"][-1]["licenseChanged"], True)

        rollback = self.run_cli(
            "rollback",
            "--id",
            self.component_id,
            "--to",
            self.first_commit,
        )
        self.assertEqual(rollback.returncode, 0, rollback.stderr)
        restored = json.loads(rollback.stdout)["component"]
        self.assertEqual(restored["currentCommit"], self.first_commit)
        self.assertEqual(restored["license"], "MIT")
        self.assertTrue(restored["source"]["matchesMetadata"])
        self.assertEqual((root / "LICENSE").read_bytes(), self.initial_license)
        self.assertEqual((root / "source" / "README.md").read_bytes(), b"fixture v1\n")
        registry = self.updater.load_registry(self.root)
        entry = self.updater._component_entry(registry, self.component_id)
        self.assertEqual(entry["currentCommit"], self.first_commit)
        self.assertEqual(entry["license"], "MIT")

    def test_update_replaces_the_whole_tree_and_archives_the_previous_commit(self):
        result = self.updater.update_component(
            self.root,
            self.component_id,
            self.file_update_commit,
            version="2.0.0",
        )
        self.assertEqual(result["currentCommit"], self.file_update_commit)
        self.assertTrue(result["source"]["matchesMetadata"])
        source = self.component_root() / "source"
        self.assertEqual((source / "README.md").read_bytes(), b"fixture v2\n")
        self.assertEqual((source / "keep.txt").read_bytes(), b"keep-v2\n")
        self.assertEqual((source / "nested" / "new.txt").read_bytes(), b"new-file\n")
        self.assertFalse((source / "obsolete.txt").exists())

        archive = (
            self.component_root()
            / "versions"
            / self.updater._version_key(self.first_commit)
        )
        self.assertEqual(
            (archive / "source" / "obsolete.txt").read_bytes(),
            b"remove-me\n",
        )
        version = json.loads((archive / "VERSION.json").read_text(encoding="utf-8"))
        self.assertEqual(version["commit"], self.first_commit)

    def test_registry_commit_failure_reverts_the_entire_snapshot_switch(self):
        before = self.state_snapshot()
        with mock.patch.object(
            self.updater,
            "_save_registry",
            side_effect=OSError("injected registry failure"),
        ):
            with self.assertRaisesRegex(OSError, "injected registry failure"):
                self.updater.update_component(
                    self.root,
                    self.component_id,
                    self.file_update_commit,
                )

        self.assertEqual(self.state_snapshot(), before)
        self.assertFalse((self.root / "components" / ".update.lock").exists())
        self.assertEqual(
            self.updater.component_status(self.root, self.component_id)["currentCommit"],
            self.first_commit,
        )

        recovered = self.updater.update_component(
            self.root,
            self.component_id,
            self.file_update_commit,
        )
        self.assertEqual(recovered["currentCommit"], self.file_update_commit)
        self.assertTrue(recovered["source"]["matchesMetadata"])

    def test_check_second_state_write_failure_restores_both_files_and_allows_retry(self):
        metadata_path = self.component_root() / "UPSTREAM.json"
        original_metadata = metadata_path.read_bytes()
        original_registry = self.registry_path.read_bytes()
        before = self.state_snapshot()
        write = self.updater._atomic_json_write
        writes = []

        def fail_second_write(path, value):
            writes.append(path)
            if len(writes) == 2:
                raise OSError("injected second check-state write failure")
            return write(path, value)

        with mock.patch.object(self.updater, "_atomic_json_write", side_effect=fail_second_write):
            with self.assertRaisesRegex(OSError, "injected second check-state write failure"):
                self.updater.check_component(self.root, self.component_id)

        self.assertEqual(writes, [metadata_path, self.registry_path])
        self.assertEqual(metadata_path.read_bytes(), original_metadata)
        self.assertEqual(self.registry_path.read_bytes(), original_registry)
        self.assertEqual(self.state_snapshot(), before)
        self.assertFalse((self.root / "components" / ".update.lock").exists())

        result = self.updater.check_component(self.root, self.component_id)
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        entry = self.updater._component_entry(self.updater.load_registry(self.root), self.component_id)
        for state in (metadata, entry):
            self.assertEqual(state["lastCheckedAt"], result["checkedAt"])
            self.assertEqual(state["lastRemoteCommit"], self.license_update_commit)
        expected_metadata = json.loads(original_metadata)
        expected_metadata.update(lastCheckedAt=result["checkedAt"], lastRemoteCommit=self.license_update_commit)
        expected_registry = json.loads(original_registry)
        expected_registry["components"][0].update(
            lastCheckedAt=result["checkedAt"], lastRemoteCommit=self.license_update_commit,
        )
        self.assertEqual(metadata, expected_metadata)
        self.assertEqual(self.updater.load_registry(self.root), expected_registry)
        self.assertFalse((self.root / "components" / ".update.lock").exists())

    def test_check_no_write_leaves_all_component_bytes_unchanged(self):
        before = self.state_snapshot()
        with mock.patch.object(self.updater, "_atomic_json_write") as write:
            with mock.patch.object(self.updater, "_component_lock") as lock:
                result = self.updater.check_component(self.root, self.component_id, write_state=False)
        self.assertTrue(result["updateAvailable"])
        self.assertEqual(result["latestCommit"], self.license_update_commit)
        write.assert_not_called()
        lock.assert_not_called()
        self.assertEqual(self.state_snapshot(), before)
        self.assertFalse((self.root / "components" / ".update.lock").exists())

    def test_transaction_preflights_every_file_before_writing(self):
        metadata_path = self.component_root() / "UPSTREAM.json"
        before = self.state_snapshot()
        original_read = Path.read_bytes
        original_info = self.updater._safe_file_info

        def fail_registry_read(path):
            if path == self.registry_path:
                raise PermissionError("injected second original read failure")
            return original_read(path)

        def fail_registry_validation(path):
            if path == self.registry_path:
                raise self.updater.ComponentError("injected second path validation failure")
            return original_info(path)

        for failure in ("read", "validation"):
            with self.subTest(failure=failure):
                patch = (
                    mock.patch.object(Path, "read_bytes", fail_registry_read)
                    if failure == "read"
                    else mock.patch.object(self.updater, "_safe_file_info", fail_registry_validation)
                )
                with patch, mock.patch.object(
                    self.updater, "_atomic_json_write", wraps=self.updater._atomic_json_write,
                ) as write:
                    with self.assertRaises((PermissionError, self.updater.ComponentError)):
                        self.updater._atomic_json_transaction([
                            (metadata_path, {"state": "after"}),
                            (self.registry_path, {"state": "after"}),
                        ])
                    write.assert_not_called()
                self.assertEqual(self.state_snapshot(), before)

    def test_preview_preserves_chinese_commit_metadata_and_paths_under_gbk_locale(self):
        author = "测试作者"
        subject = "修复中文路径"
        path = "文档/中文说明.md"
        environment = {**self.git_environment(), "GIT_AUTHOR_NAME": author, "GIT_COMMITTER_NAME": author}
        with mock.patch.object(self, "git_environment", return_value=environment):
            latest = self.commit_files(subject, {path: "中文内容\n".encode("utf-8")})
        # A repository preference and a non-UTF-8 platform default must not
        # change the transport encoding used by the updater.
        self.git("config", "i18n.logOutputEncoding", "GBK")
        self.git("config", "core.quotepath", "true")
        with mock.patch.object(subprocess, "_text_encoding", return_value="gbk"):
            direct = self.updater._diff_preview(self.upstream, self.first_commit, latest)
            checked = self.updater.check_component(self.root, self.component_id, write_state=False)
        for preview in (direct, checked["diff"]):
            self.assertIn(path, {item["path"] for item in preview["files"]})
            commit = next(item for item in preview["commits"] if item["sha"] == latest)
            self.assertEqual(commit["author"], author)
            self.assertEqual(commit["subject"], subject)

    def test_notice_only_change_requires_consent_and_rollback_restores_notice(self):
        self.git("checkout", "--quiet", "-B", "main", self.first_commit)
        original_notice = b"Original attribution.\n"
        updated_notice = b"Updated attribution.\n"
        notice_base = self.commit_files("add baseline notice", {"NOTICE": original_notice})
        self.updater.update_component(
            self.root, self.component_id, notice_base, allow_license_change=True,
        )

        # Old metadata may lack a NOTICE digest; compare the actual source tree.
        metadata_path = self.component_root() / "UPSTREAM.json"
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        metadata.pop("noticeSha256", None)
        metadata_path.write_text(json.dumps(metadata) + "\n", encoding="utf-8")
        unchanged = self.updater.check_component(self.root, self.component_id, write_state=False)
        self.assertFalse(unchanged["licenseChanged"])

        notice_update = self.commit_files("change notice only", {"NOTICE": updated_notice})
        before = self.state_snapshot()
        preview = self.updater.check_component(self.root, self.component_id, write_state=False)
        self.assertTrue(preview["licenseChanged"])
        current, latest = preview["licenseImpact"]["current"], preview["licenseImpact"]["latest"]
        self.assertEqual(current["licenseSha256"], latest["licenseSha256"])
        self.assertEqual(current["noticeFile"], "NOTICE")
        self.assertEqual(latest["noticeFile"], "NOTICE")
        self.assertEqual(current["noticeSha256"], hashlib.sha256(original_notice).hexdigest())
        self.assertEqual(latest["noticeSha256"], hashlib.sha256(updated_notice).hexdigest())

        with self.assertRaisesRegex(self.updater.ComponentError, "许可证变化"):
            self.updater.update_component(self.root, self.component_id, notice_update)
        self.assertEqual(self.state_snapshot(), before)

        result = self.updater.update_component(
            self.root, self.component_id, notice_update, allow_license_change=True,
        )
        self.assertTrue(result["licenseImpact"]["changed"])
        for notice in (self.component_root() / "NOTICE", self.component_root() / "source" / "NOTICE"):
            self.assertEqual(notice.read_bytes(), updated_notice)
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        self.assertEqual(metadata["noticeSha256"], hashlib.sha256(updated_notice).hexdigest())

        restored = self.updater.rollback_component(self.root, self.component_id, target=notice_base)
        self.assertEqual(restored["currentCommit"], notice_base)
        self.assertTrue(restored["source"]["matchesMetadata"])
        for notice in (self.component_root() / "NOTICE", self.component_root() / "source" / "NOTICE"):
            self.assertEqual(notice.read_bytes(), original_notice)

    def test_notice_addition_rename_and_removal_require_consent(self):
        self.git("checkout", "--quiet", "-B", "main", self.first_commit)
        notice = b"Preserved attribution.\n"
        changes = (
            ("NOTICE", {"NOTICE": notice}),
            ("NOTICE.md", {"NOTICE": None, "NOTICE.md": notice}),
            (None, {"NOTICE.md": None}),
        )
        for notice_name, files in changes:
            with self.subTest(notice_name=notice_name):
                target = self.commit_files("change notice presence or name", files)
                preview = self.updater.check_component(self.root, self.component_id, write_state=False)
                self.assertTrue(preview["licenseChanged"])
                self.assertEqual(preview["licenseImpact"]["latest"]["noticeFile"], notice_name)
                before = self.state_snapshot()
                with self.assertRaisesRegex(self.updater.ComponentError, "许可证变化"):
                    self.updater.update_component(self.root, self.component_id, target)
                self.assertEqual(self.state_snapshot(), before)
                result = self.updater.update_component(
                    self.root, self.component_id, target, allow_license_change=True,
                )
                self.assertEqual(result["currentCommit"], target)
                self.assertTrue(result["source"]["matchesMetadata"])
                legal = self.updater._legal_snapshot(self.component_root() / "source", self.registry["components"][0])
                self.assertEqual(legal["noticeFile"], notice_name)
                self.assertEqual(legal["noticeSha256"], hashlib.sha256(notice).hexdigest() if notice_name else None)

    def test_manual_and_auto_policy_boundaries_do_not_bypass_license_consent(self):
        before = self.state_snapshot()
        with self.assertRaisesRegex(
            self.updater.ComponentError,
            "未启用自动更新策略",
        ):
            self.updater.update_component(
                self.root,
                self.component_id,
                self.file_update_commit,
                auto=True,
            )
        self.assertEqual(self.state_snapshot(), before)

        self.updater.set_policy(self.root, self.component_id, "auto")
        before_license_attempt = self.state_snapshot()
        with self.assertRaisesRegex(self.updater.ComponentError, "许可证变化"):
            self.updater.update_component(
                self.root,
                self.component_id,
                self.license_update_commit,
                auto=True,
            )
        self.assertEqual(self.state_snapshot(), before_license_attempt)

        result = self.updater.update_component(
            self.root,
            self.component_id,
            self.license_update_commit,
            allow_license_change=True,
            auto=True,
        )
        self.assertEqual(result["currentCommit"], self.license_update_commit)
        self.assertEqual(result["updatePolicy"], "auto")
        self.assertTrue(result["licenseImpact"]["changed"])

    def test_ignored_commit_is_blocked_until_the_ignore_state_is_cleared(self):
        self.updater.set_policy(self.root, self.component_id, "auto")
        self.updater.ignore_version(
            self.root,
            self.component_id,
            self.file_update_commit,
        )
        before = self.state_snapshot()
        for auto in (False, True):
            with self.subTest(auto=auto):
                with self.assertRaisesRegex(self.updater.ComponentError, "已被忽略"):
                    self.updater.update_component(
                        self.root,
                        self.component_id,
                        self.file_update_commit,
                        auto=auto,
                    )
                self.assertEqual(self.state_snapshot(), before)

        self.updater.ignore_version(self.root, self.component_id, None)
        result = self.updater.update_component(
            self.root,
            self.component_id,
            self.file_update_commit,
            auto=True,
        )
        self.assertEqual(result["currentCommit"], self.file_update_commit)


if __name__ == "__main__":
    unittest.main()
