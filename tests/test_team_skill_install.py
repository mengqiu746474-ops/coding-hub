import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


HUB = Path(__file__).resolve().parents[1]


@unittest.skipUnless(shutil.which("powershell.exe"), "Windows PowerShell unavailable")
class TeamSkillInstallTests(unittest.TestCase):
    def test_install_preserves_rules_and_is_idempotent(self):
        with tempfile.TemporaryDirectory(prefix="coding-team-install-") as temporary:
            target = Path(temporary) / "codex-data"
            target.mkdir()
            agents = target / "AGENTS.md"
            agents.write_text("# Existing project guidance\nKeep user changes.\n", encoding="utf-8")
            command = ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(HUB / "Install-TeamSkill.ps1"), "-CodexHome", str(target), "-BackupRoot", str(Path(temporary) / "backups")]
            first = subprocess.run(command, capture_output=True, timeout=30)
            self.assertEqual(first.returncode, 0, first.stderr.decode(errors="replace"))
            original_install = agents.read_text(encoding="utf-8")
            self.assertTrue(original_install.startswith("# Existing project guidance\nKeep user changes."))
            installed = target / "skills" / "coding-team-auto"
            location = json.loads((installed / "hub-location.json").read_text(encoding="utf-8-sig"))
            self.assertEqual(Path(location["hubRoot"]).resolve(), HUB)
            second = subprocess.run(command, capture_output=True, timeout=30)
            self.assertEqual(second.returncode, 0, second.stderr.decode(errors="replace"))
            self.assertEqual(agents.read_text(encoding="utf-8"), original_install)
            self.assertEqual(original_install.count("<!-- coding-hub-auto-team:start -->"), 1)
            self.assertTrue((installed / "scripts" / "team.py").is_file())

    def test_malformed_rules_do_not_change_existing_skill(self):
        with tempfile.TemporaryDirectory(prefix="coding-team-install-invalid-") as temporary:
            target = Path(temporary) / "codex-data"
            installed = target / "skills" / "coding-team-auto"
            installed.mkdir(parents=True)
            (installed / "SKILL.md").write_text("preserve original skill", encoding="utf-8")
            agents = target / "AGENTS.md"
            original_rules = "# Original\n<!-- coding-hub-auto-team:start -->\n"
            agents.write_text(original_rules, encoding="utf-8")
            backup = Path(temporary) / "backups"
            result = subprocess.run(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(HUB / "Install-TeamSkill.ps1"), "-CodexHome", str(target), "-BackupRoot", str(backup)], capture_output=True, timeout=30)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(agents.read_text(encoding="utf-8"), original_rules)
            self.assertEqual((installed / "SKILL.md").read_text(encoding="utf-8"), "preserve original skill")
            self.assertFalse((installed / "hub-location.json").exists())
            self.assertFalse(backup.exists())


if __name__ == "__main__":
    unittest.main()
