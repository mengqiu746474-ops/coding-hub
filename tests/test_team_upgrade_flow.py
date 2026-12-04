import importlib.util
import contextlib
import io
import json
from pathlib import Path
import re
import sys
import tempfile
import unittest


path = Path(__file__).resolve().parents[1] / "skills/task-model-routing/scripts/team-runner.py"
spec = importlib.util.spec_from_file_location("team_upgrade_flow", path)
team = importlib.util.module_from_spec(spec)
spec.loader.exec_module(team)


class TeamUpgradeFlowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.project = Path(self.temp.name).resolve()
        (self.project / "requirements.md").write_text("VALUE must equal 2", encoding="utf-8")
        self.state = self.project / ".task/team/team.json"
        self.plan = {"schemaVersion": 1, "project": str(self.project), "taskId": "team", "tasks": [
            {"id": "build", "kind": "implement", "role": "fast_worker", "goal": "implement VALUE",
             "inputFiles": ["requirements.md"], "ownedFiles": ["feature.py"], "dependsOn": [],
             "checks": [[sys.executable, "-B", "-c", "import feature; assert feature.VALUE == 2"]]},
            {"id": "review", "kind": "review", "role": "fast_worker", "goal": "review VALUE",
             "inputFiles": ["feature.py"], "ownedFiles": [], "dependsOn": ["build"], "checks": []}
        ]}

    @staticmethod
    def reply(value):
        return {"status": "succeeded", "text": json.dumps(value), "attempts": [{"model": "fixture-model", "role": "fast_worker", "outcome": "succeeded", "usage": {"inputTokens": 11, "outputTokens": 2, "totalTokens": 13}}]}

    def approve(self, state):
        digest = state["tasks"]["build"]["proposalSha256"]
        return team.execute_team(self.plan, self.state, resume=True, approval=("build", digest))

    def test_real_file_rework_round_preserves_usage_and_artifact_versions(self):
        self.plan["tasks"][0]["checks"] = [[
            sys.executable, "-B", "-c",
            "import feature; assert feature.VALUE == 2, 'fix failing VALUE test'",
        ]]
        seen = []
        def invoke(task, prompt, *args):
            seen.append((task["id"], prompt))
            if task["kind"] == "review":
                current_hash = team.load_state(self.state)["files"]["feature.py"]["sha256"]
                self.assertIn(current_hash, prompt)
                self.assertIn('"round": 1', prompt)
                return self.reply({"approved": True, "findings": []})
            value = 2 if task.get("round") else 1
            if value == 2:
                self.assertIn("VALUE = 1", prompt)
                self.assertIn("fix failing VALUE test", prompt)
            return self.reply({"summary": "fixture implementation", "files": [{"path": "feature.py", "content": f"VALUE = {value}\n"}]})
        state = team.execute_team(self.plan, self.state, invoke=invoke, manual_review=True)
        self.assertEqual((state["status"], state["tasks"]["build"]["status"]),
                         ("paused", "awaiting_review"))
        old_digest = state["tasks"]["build"]["proposalSha256"]
        self.assertFalse((self.project / "feature.py").exists())
        self.approve(state)
        state = team.execute_team(self.plan, self.state, resume=True, invoke=invoke)
        self.assertEqual((state["status"], state["tasks"]["build"]["status"]),
                         ("paused", "awaiting_review"))
        self.assertEqual(state["qualityGate"], "manual")
        self.assertEqual(state["tasks"]["build"]["round"], 1)
        self.assertEqual(state["tasks"]["build"]["reworkCount"], 1)
        self.assertEqual(state["tasks"]["review"]["status"], "pending")
        self.assertEqual(state["requestsUsed"], 2)
        self.assertEqual((self.project / "feature.py").read_text(encoding="utf-8"), "VALUE = 1\n")
        self.assertNotEqual(old_digest, state["tasks"]["build"]["proposalSha256"])
        self.approve(state)
        state = team.execute_team(self.plan, self.state, resume=True, invoke=invoke)
        self.assertEqual(state["status"], "completed")
        self.assertEqual(state["qualityGate"], "manual")
        self.assertEqual([entry[0] for entry in seen], ["build", "build.r1", "review.r1"])
        self.assertEqual(state["requestsUsed"], 3)
        report = team.load_extension("usage").usage_report(state)
        self.assertEqual(report["totals"]["attempts"], 3)
        self.assertEqual(report["totals"]["totalTokens"], 39)
        self.assertTrue((self.state.parent / "team.json.artifacts/build-files/proposal.json").is_file())
        self.assertTrue((self.state.parent / "team.json.artifacts/build.r1-files/proposal.json").is_file())

    def test_health_accounting_and_unknown_probe_blocks_resume(self):
        def implement(task, *args):
            return self.reply({"summary": "code", "files": [{"path": "feature.py", "content": "VALUE = 2\n"}]})
        team.execute_team(self.plan, self.state, invoke=implement)
        def healthy(task, prompt, *args):
            marker = re.findall(r"[0-9a-f]{32}|[0-9a-f]{8}-[0-9a-f-]{27,}", prompt)[-1]
            return self.reply(marker) | {"text": marker}
        state = team.manage_saved_team(self.plan, self.state, action="health", invoke=healthy)
        self.assertEqual(state["requestsUsed"], 3)
        self.assertTrue(state["probes"][0]["healthy"])
        self.assertEqual(team.load_extension("usage").usage_report(state)["totals"]["attempts"], 3)
        def unknown(*args):
            raise TimeoutError()
        with self.assertRaisesRegex(team.TeamError, "结果未知"):
            team.manage_saved_team(self.plan, self.state, action="health", invoke=unknown)
        with self.assertRaisesRegex(team.TeamError, "中断"):
            team.execute_team(self.plan, self.state, resume=True, invoke=implement)

    def test_rejected_unapplied_proposal_has_file_hash_receipt(self):
        def first(task, *args):
            return self.reply({"summary": "draft", "files": [{"path": "feature.py", "content": "VALUE = 1\n"}]})
        state = team.execute_team(self.plan, self.state, invoke=first, manual_review=True)
        proposed_hash = state["tasks"]["build"]["proposalFiles"]["feature.py"]
        self.assertEqual((state["status"], state["qualityGate"]), ("paused", "manual"))
        self.assertFalse((self.project / "feature.py").exists())
        team.manage_saved_team(self.plan, self.state, action="rework", task_id="build", reason="reject bad draft")
        def repair(task, prompt, *args):
            self.assertIn(proposed_hash, prompt)
            self.assertIn("previousFiles", prompt)
            return self.reply({"summary": "fixed", "files": [{"path": "feature.py", "content": "VALUE = 2\n"}]})
        state = team.execute_team(
            self.plan, self.state, resume=True, invoke=repair, manual_review=True,
        )
        self.assertEqual(state["tasks"]["build"]["status"], "awaiting_review")
        self.assertEqual(state["qualityGate"], "manual")
        self.assertFalse((self.project / "feature.py").exists())

    def test_member_and_round_namespaces_do_not_collide(self):
        self.assertNotEqual(team.task_revision({"id": "build"}, {"round": 1})["id"],
                            team.task_revision({"id": "build-r1"}, {})["id"])

    def test_report_cannot_destroy_runtime_or_overwrite_without_opt_in(self):
        def first(task, *args):
            return self.reply({"summary": "draft", "files": [{"path": "feature.py", "content": "VALUE = 1\n"}]})
        team.execute_team(self.plan, self.state, invoke=first)
        original = self.state.read_bytes()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            code = team.main(["report", "--state", str(self.state), "--output", str(self.state), "--overwrite"])
        self.assertNotEqual(code, 0)
        self.assertEqual(self.state.read_bytes(), original)
        output = self.project / "report.json"
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(team.main(["report", "--state", str(self.state), "--output", str(output)]), 0)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertNotEqual(team.main(["report", "--state", str(self.state), "--output", str(output)]), 0)

    def test_unknown_receipt_keeps_probe_journal_and_incomplete_report(self):
        def first(task, *args):
            return self.reply({"summary": "draft", "files": [{"path": "feature.py", "content": "VALUE = 1\n"}]})
        team.execute_team(self.plan, self.state, invoke=first)
        with self.assertRaisesRegex(team.TeamError, "结果未知"):
            team.manage_saved_team(self.plan, self.state, action="health",
                                   invoke=lambda *args: {"status": "unknown", "attempts": []})
        saved = team.load_state(self.state)
        self.assertIn("pendingProbe", saved)
        report = json.loads(team.render_usage_report(saved))
        self.assertTrue(report["coverage"]["hasUnresolvedRequest"])
        self.assertFalse(report["totals"]["complete"])

    def test_repeated_health_probes_have_distinct_checkpoint_ids(self):
        def first(task, *args):
            return self.reply({"summary": "draft", "files": [{"path": "feature.py", "content": "VALUE = 1\n"}]})
        team.execute_team(self.plan, self.state, invoke=first)
        ids = []
        def healthy(task, prompt, *args):
            ids.append(task["id"])
            marker = re.findall(r"[0-9a-f]{32}|[0-9a-f]{8}-[0-9a-f-]{27,}", prompt)[-1]
            return self.reply(marker) | {"text": marker}
        for _ in range(2):
            state = team.manage_saved_team(self.plan, self.state, action="health", invoke=healthy)
        self.assertNotEqual(ids[0], ids[1])
        self.assertEqual(state["requestsUsed"], 4)
