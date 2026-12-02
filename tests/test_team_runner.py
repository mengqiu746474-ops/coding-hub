import copy
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch


SCRIPT = Path(__file__).resolve().parents[1] / "skills/task-model-routing/scripts/team-runner.py"
SPEC = importlib.util.spec_from_file_location("team_runner", SCRIPT)
team = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(team)


class TeamRunnerTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.project = Path(self.temp.name).resolve() / "project"
        self.project.mkdir()
        self.state = self.project / ".task" / "test" / "team.json"
        self.request = self.project / "requirements.md"
        self.request.write_text("requirements", encoding="utf-8")
        self.output = self.project / "feature.py"
        self.build = {
            "id": "build", "kind": "implement", "goal": "Build feature",
            "dependsOn": [], "inputFiles": ["requirements.md"], "ownedFiles": ["feature.py"],
            "checks": [[sys.executable, "-c", "import feature; assert feature.RESULT == 1"]],
        }
        self.review = {
            "id": "review", "kind": "review", "goal": "Review feature",
            "dependsOn": ["build"], "inputFiles": ["requirements.md", "feature.py"],
        }
        self.plan = {"schemaVersion": 1, "project": str(self.project), "taskId": "test",
                     "tasks": [self.review, self.build]}

    def run_team(self, invoke=None, *, auto_approve=True, **kwargs):
        invoker = invoke or self.model
        state = team.execute_team(self.plan, self.state, invoke=invoker, **kwargs)
        while auto_approve:
            pending = next(((key, rec["proposalSha256"]) for key, rec in state["tasks"].items()
                            if rec["status"] == "awaiting_review"), None)
            if pending is None:
                break
            self.approve(*pending)
            state = team.execute_team(self.plan, self.state, invoke=invoker, resume=True)
        return state

    def approve(self, key, digest):
        return team.execute_team(self.plan, self.state, resume=True, approval=(key, digest))

    @staticmethod
    def response(value, attempts=1):
        return {"attempts": [{"model": f"test-{index}"} for index in range(attempts)],
                "status": "succeeded", "text": json.dumps(value)}

    def model(self, task, prompt, project, task_id, budget, timeout, token_cap):
        if task["kind"] == "review":
            self.assertIn("RESULT = 1", prompt)
            self.assertIn("Implemented feature", prompt)
            return self.response({"approved": True, "findings": []})
        return self.response({"summary": "Implemented feature",
                              "files": [{"path": "feature.py", "content": "RESULT = 1\n"}]})

    def test_plan_order_missing_dependencies_and_cycles(self):
        _, tasks, order, _ = team.validate_plan(self.plan)
        self.assertEqual(order, ["build", "review"])
        self.assertEqual(tasks["build"]["role"], "fast_worker")
        self.assertEqual(tasks["review"]["role"], "coding_reviewer")
        self.build["dependsOn"] = ["review"]
        with self.assertRaisesRegex(team.TeamError, "循环"):
            team.validate_plan(self.plan)
        self.build["dependsOn"] = ["absent"]
        with self.assertRaisesRegex(team.TeamError, "未知"):
            team.validate_plan(self.plan)

    def test_rejects_outside_protected_and_sensitive_files(self):
        for name in ("../outside", r"C:\outside", "/outside", ".git/config", ".task/run",
                     ".env.production", "auth.json", "foo/credentials.txt", "keys/public.txt",
                     "file.txt:stream", "con.txt"):
            with self.subTest(name=name), self.assertRaises(team.TeamError):
                self.build["ownedFiles"] = [name]
                team.validate_plan(self.plan)

    def test_rejects_case_insensitive_duplicate_ownership(self):
        other = copy.deepcopy(self.build)
        other.update(id="other", ownedFiles=["FEATURE.py"])
        self.plan["tasks"].append(other)
        with self.assertRaisesRegex(team.TeamError, "写入权限"):
            team.validate_plan(self.plan)

    def test_rejects_reparse_path_components(self):
        linked = self.project / "linked"
        outside = self.project.parent / "outside"
        outside.mkdir()
        try:
            linked.symlink_to(outside, target_is_directory=True)
        except OSError:
            if os.name != "nt":
                raise
            subprocess.run(
                ["cmd", "/d", "/c", "mklink", "/J", "linked", str(outside)],
                cwd=self.project, check=True, capture_output=True,
            )
        self.build["ownedFiles"] = ["linked/feature.py"]
        with self.assertRaisesRegex(team.TeamError, "重解析点"):
            team.validate_plan(self.plan)

    def test_rejects_hard_links(self):
        os.link(self.request, self.output)
        self.build["inputFiles"].append("feature.py")
        with self.assertRaisesRegex(team.TeamError, "硬链接"):
            self.run_team()

    def test_existing_owned_file_must_be_selected_as_input(self):
        self.output.write_text("RESULT = 0\n", encoding="utf-8")
        with self.assertRaisesRegex(team.TeamError, "inputFiles"):
            team.validate_plan(self.plan)
        self.build["inputFiles"].append("feature.py")
        team.validate_plan(self.plan)

    def test_one_project_lock_serializes_distinct_state_files(self):
        other_state = self.state.with_name("other.json")
        with team.team_locks(self.project, self.state):
            with self.assertRaisesRegex(team.TeamError, "已锁定"):
                team.execute_team(self.plan, other_state, invoke=self.model)
        self.assertFalse(other_state.exists())

    def test_approval_required_before_writes_checks_and_execution(self):
        witness = self.project / "check-witness"
        generated = "from pathlib import Path\nPath('check-witness').write_text('check ran')\nRESULT = 1\n"
        result = self.response({"summary": "Reviewed code fixture",
                                "files": [{"path": "feature.py", "content": generated}]})
        def invoke(task, *args):
            return result if task["kind"] == "implement" else self.response({"approved": True, "findings": []})
        model = Mock(side_effect=invoke)
        paused = self.run_team(model, auto_approve=False)
        record = paused["tasks"]["build"]
        self.assertEqual((paused["status"], record["status"]), ("paused", "awaiting_review"))
        self.assertFalse(self.output.exists())
        self.assertFalse(witness.exists())
        self.assertEqual(self.run_team(model, resume=True, auto_approve=False)["status"], "paused")
        with self.assertRaisesRegex(team.TeamError, "不匹配"):
            self.approve("build", "0" * 64)
        receipt = self.approve("build", record["proposalSha256"])["tasks"]["build"]
        self.assertEqual(receipt["status"], "approved")
        self.assertFalse(self.output.exists())
        self.assertFalse(witness.exists())
        self.assertEqual(model.call_count, 1)
        self.assertEqual(self.run_team(model, resume=True)["status"], "completed")
        self.assertEqual(witness.read_text(encoding="utf-8"), "check ran")
        self.assertEqual(model.call_count, 2)

    def test_staged_tampering_blocks_approval_and_apply(self):
        paused = self.run_team(auto_approve=False)
        record = paused["tasks"]["build"]
        staged = Path(record["proposalManifest"]).with_name("0.after")
        staged.write_text("different code", encoding="utf-8")
        with self.assertRaisesRegex(team.TeamError, "摘要已变更"):
            self.approve("build", record["proposalSha256"])
        staged.write_bytes(b"RESULT = 1\n")
        self.approve("build", record["proposalSha256"])
        staged.write_text("different code", encoding="utf-8")
        with self.assertRaisesRegex(team.TeamError, "摘要已变更"):
            self.run_team(resume=True)
        self.assertFalse(self.output.exists())

    def test_checks_filter_sensitive_env_and_save_drift_output(self):
        self.build["checks"] = [[sys.executable, "-c",
                                 "import os; from pathlib import Path; "
                                 "assert 'EXAMPLE_API_KEY' not in os.environ; "
                                 "print('before drift'); Path('requirements.md').write_text('drift')"]]
        with patch.dict(os.environ, {"EXAMPLE_API_KEY": "test-fixture"}):
            with self.assertRaisesRegex(team.TeamError, "文件已变动"):
                self.run_team()
        record = team.json_read(self.state)["tasks"]["build"]
        self.assertEqual(record["status"], "checking")
        self.assertEqual(record["checks"][0]["exitCode"], 0)
        self.assertIn("before drift", record["checks"][0]["output"])

    def test_prompt_rules_and_staged_approval_rework_flow(self):
        prompts = []
        self.build["checks"] = [[sys.executable, "-c",
                                 "import feature; assert feature.RESULT in (1, 2)"]]
        def invoke(task, prompt, *args):
            prompts.append((task["kind"], task.get("round", 0), prompt))
            if task["kind"] == "review":
                return self.response({"approved": bool(task.get("round")),
                                      "findings": [] if task.get("round") else ["Issue"]})
            value = 2 if task.get("round") else 1
            return self.response({"summary": "Implemented feature",
                                  "files": [{"path": "feature.py", "content": f"RESULT = {value}\n"}]})

        model = Mock(side_effect=invoke)
        paused = self.run_team(model, auto_approve=False)
        self.assertEqual([entry[0] for entry in prompts], ["implement"])
        self.assertIn("实现规则", prompts[0][2])
        self.assertNotIn("审查规则", prompts[0][2])
        self.assertIn("你没有 shell 或仓库工具", prompts[0][2])
        self.assertIn("requirements", prompts[0][2])
        self.assertEqual((paused["status"], paused["tasks"]["build"]["status"]),
                         ("paused", "awaiting_review"))
        self.assertTrue(self.state.exists())
        self.assertFalse(self.output.exists())
        record = paused["tasks"]["build"]
        self.assertTrue(Path(record["proposalManifest"]).is_file())
        receipt = self.approve("build", record["proposalSha256"])["tasks"]["build"]
        self.assertEqual(receipt["status"], "approved")
        self.assertFalse(self.output.exists())
        first_run = self.run_team(model, resume=True)
        self.assertEqual([entry[0] for entry in prompts], ["implement", "review"])
        self.assertIn("审查规则", prompts[1][2])
        self.assertIn("只读审查", prompts[1][2])
        self.assertNotIn("实现规则", prompts[1][2])
        self.assertEqual(first_run["status"], "failed")
        self.assertEqual(self.output.read_text(encoding="utf-8"), "RESULT = 1\n")

        team.manage_saved_team(self.plan, self.state, action="rework",
                               task_id="build", reason="Issue")
        rework = self.run_team(model, resume=True, auto_approve=False)
        rework_prompt = prompts[-1][2]
        self.assertEqual((prompts[-1][0], prompts[-1][1]), ("implement", 1))
        self.assertIn("你没有 shell 或仓库工具", rework_prompt)
        self.assertIn("Issue", rework_prompt)
        self.assertEqual((rework["status"], rework["tasks"]["build"]["status"]),
                         ("paused", "awaiting_review"))
        self.assertEqual(self.output.read_text(encoding="utf-8"), "RESULT = 1\n")
        self.approve("build", rework["tasks"]["build"]["proposalSha256"])
        final = self.run_team(model, resume=True)
        self.assertEqual(final["status"], "completed")
        self.assertEqual(self.output.read_text(encoding="utf-8"), "RESULT = 2\n")
        self.assertEqual([call.args[0]["kind"] for call in model.call_args_list],
                         ["implement", "review", "implement", "review"])

    def test_check_timeout_blocks_replay(self):
        self.build["checks"] = [[sys.executable, "-c", "import time; time.sleep(5)"]]
        with self.assertRaisesRegex(team.TeamError, "检查超时"):
            self.run_team(timeout=0.1)
        record = team.json_read(self.state)["tasks"]["build"]
        self.assertEqual(record["checks"][0]["error"], "timeout")
        self.assertEqual(record["status"], "checking")
        with self.assertRaisesRegex(team.TeamError, "中断"):
            self.run_team(resume=True)

    def test_proposal_is_validated_before_any_project_write(self):
        reply = self.response({"summary": "invalid proposal", "files": [
            {"path": "feature.py", "content": "RESULT = 1\n"},
            {"path": "requirements.md", "content": "overwrite"},
        ]})
        result = self.run_team(lambda *args: reply)
        self.assertFalse(self.output.exists())
        self.assertEqual(self.request.read_text(encoding="utf-8"), "requirements")
        self.assertEqual(result["tasks"]["build"]["status"], "failed")
        self.assertEqual(result["tasks"]["review"]["status"], "blocked")

    def test_external_change_during_model_call_prevents_write(self):
        def drift(*args):
            self.request.write_text("user edit", encoding="utf-8")
            return self.model(*args)
        result = self.run_team(drift)
        self.assertIn("文件已变动", result["tasks"]["build"]["error"])
        self.assertFalse(self.output.exists())
        self.assertEqual(self.request.read_text(encoding="utf-8"), "user edit")

    def test_check_failure_preserves_written_file_and_blocks_review(self):
        self.build["checks"] = [[sys.executable, "-c", "print('diagnostic'); raise SystemExit(7)"]]
        model = Mock(side_effect=self.model)
        result = self.run_team(model)
        self.assertEqual(model.call_count, 1)
        self.assertTrue(self.output.exists())
        self.assertEqual(result["tasks"]["build"]["checks"][0]["exitCode"], 7)
        self.assertIn("diagnostic", result["tasks"]["build"]["checks"][0]["output"])
        self.assertEqual(result["tasks"]["review"]["status"], "blocked")

    def test_review_rejection_blocks_later_task(self):
        final = copy.deepcopy(self.build)
        final.update(id="finish", dependsOn=["review"], ownedFiles=["final.py"])
        self.plan["tasks"].append(final)
        def reject(task, *args):
            if task["kind"] == "review":
                return self.response({"approved": False, "findings": ["Issue"]})
            return self.model(task, *args)
        result = self.run_team(reject)
        self.assertEqual(result["tasks"]["review"]["status"], "rejected")
        self.assertEqual(result["tasks"]["finish"]["status"], "blocked")
        self.assertFalse((self.project / "final.py").exists())

    def test_resume_preserves_completed_jobs_and_cumulative_budget(self):
        model = Mock(side_effect=self.model)
        with patch.object(team, "run_check", wraps=team.run_check) as checks:
            paused = self.run_team(model, max_requests=1, token_cap=1111, timeout=5)
            self.assertEqual(paused["status"], "paused")
            self.assertEqual(paused["tasks"]["review"]["status"], "budget_exhausted")
            self.assertEqual(model.call_args.args[-3:], (1, 5, 1111))
            resumed = self.run_team(model, resume=True, max_requests=2)
        self.assertEqual(resumed["status"], "completed")
        self.assertEqual(resumed["requestsUsed"], 2)
        self.assertEqual([args.args[0]["id"] for args in model.call_args_list], ["build", "review"])
        self.assertEqual(checks.call_count, 1)

    def test_resume_refuses_stale_manifest_hashes_and_active_states(self):
        self.run_team(max_requests=1)
        self.review["goal"] += " changed"
        with self.assertRaisesRegex(team.TeamError, "计划已变更"):
            self.run_team(resume=True)
        self.review["goal"] = "Review feature"
        saved = team.json_read(self.state)
        for status in ("running", "applying", "checking"):
            saved["tasks"]["review"]["status"] = status
            team.save_state(self.state, saved)
            with self.subTest(status=status), self.assertRaisesRegex(team.TeamError, "中断"):
                self.run_team(resume=True)
        saved["tasks"]["review"]["status"] = "pending"
        team.save_state(self.state, saved)
        self.output.write_text("RESULT = 9\n", encoding="utf-8")
        with self.assertRaisesRegex(team.TeamError, "文件已变动"):
            self.run_team(resume=True)

    def test_router_invoker_shares_catalog_health_and_enforces_caps(self):
        router = Mock()
        artifacts = self.project / ".task"
        artifacts.mkdir()
        with patch.object(team, "load_router", return_value=router):
            invoke = team.RouterInvoker(artifacts)
            invoke(self.build | {"role": "fast_worker"}, "hello", self.project, "one", 2, 14, 999)
            invoke(self.review | {"role": "coding_reviewer", "ownedFiles": []}, "review", self.project, "two", 1, 14, 888)
        router.fetch_live_models.assert_called_once()
        router.load_health_state.assert_called_once_with(artifacts / "health.json")
        first, second = [call.kwargs for call in router.execute_models.call_args_list]
        self.assertEqual((first["max_attempts"], first["max_output_tokens_cap"]), (2, 999))
        self.assertEqual((second["max_attempts"], second["max_output_tokens_cap"]), (1, 888))
        self.assertFalse(first["allow_muse"])
        self.assertEqual(first["checkpoint_path"], artifacts / "build-checkpoint.json")
        self.assertEqual(first["modified_files"], ["requirements.md", "feature.py"])
        self.assertIs(first["health_state"], second["health_state"])

    def test_catalog_timeout_and_401_are_retryable_without_generation(self):
        router = team.load_router()
        failures = [
            router.ApiRequestError("mock URL and token fixture", network_timeout=True),
            router.ApiRequestError("mock authorization fixture", status=401),
            {},
        ]
        generation_result = self.response({"summary": "Build", "files": [
            {"path": "feature.py", "content": "RESULT = 1\n"},
        ]})
        with (
            patch.object(router, "load_api_settings"),
            patch.object(router, "load_catalog", return_value={}),
            patch.object(router, "fetch_live_models", side_effect=failures) as fetch,
            patch.object(router, "execute_models", return_value=generation_result) as generate,
        ):
            for resume, expected in ((False, "网络超时"), (True, "HTTP 401")):
                state = team.execute_team(self.plan, self.state, resume=resume)
                self.assertEqual(state["status"], "blocked")
                self.assertEqual(state["tasks"]["build"]["status"], "pending")
                self.assertEqual(state["requestsUsed"], 0)
                self.assertIn(expected, state["preflightError"])
                self.assertNotIn("fixture", self.state.read_text(encoding="utf-8"))
                self.assertFalse(self.output.exists())
                generate.assert_not_called()
            recovered = team.execute_team(self.plan, self.state, resume=True)
        self.assertEqual(fetch.call_count, 3)
        generate.assert_called_once()
        self.assertEqual(recovered["tasks"]["build"]["status"], "awaiting_review")
        self.assertEqual(recovered["requestsUsed"], 1)
        self.assertNotIn("preflightError", recovered)

    def test_repeated_timeout_can_fail_over_within_task_and_team_budgets(self):
        router = team.load_router()
        settings = router.ApiSettings("offline-test", "https://example.invalid/v1", "responses")
        models = {
            name: router.ModelInfo(
                name, 64000, 64000, None, 4096, ("text",), ("text",), None,
                False, ("low",), "list", "", True, "live", "advertised",
            )
            for name in ("primary", "fallback")
        }
        policy = {"defaults": {}, "negativePatterns": [], "roles": [
            {"id": "fast_worker", "minimumContext": 8000, "requireTools": False,
             "preferredModels": ["primary", "fallback"], "preferencePatterns": []},
            {"id": "coding_reviewer", "minimumContext": 8000, "requireTools": False,
             "preferredModels": ["primary", "fallback"], "preferencePatterns": []},
        ]}
        def response(value):
            return {"output": [{"content": [{"type": "output_text", "text": json.dumps(value)}]}]}
        model_answers = [
            router.ApiRequestError("timeout", network_timeout=True),
            router.ApiRequestError("timeout", network_timeout=True),
            response({"summary": "Build", "files": [{"path": "feature.py", "content": "RESULT = 1\n"}]}),
            response({"approved": True, "findings": []}),
        ]
        with (
            patch.object(router, "load_api_settings", return_value=settings),
            patch.object(router, "load_catalog", return_value={}),
            patch.object(router, "fetch_live_models", return_value=models),
            patch.object(router, "load_policy", return_value=policy),
            patch.object(router, "request_json", side_effect=model_answers) as request,
        ):
            paused = team.execute_team(self.plan, self.state)
            self.assertEqual(paused["requestsUsed"], 3)
            build = paused["tasks"]["build"]
            self.assertEqual(build["status"], "awaiting_review")
            self.assertEqual([attempt["model"] for attempt in build["attempts"]],
                             ["primary", "primary", "fallback"])
            self.approve("build", build["proposalSha256"])
            completed = team.execute_team(self.plan, self.state, resume=True)
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(completed["requestsUsed"], 4)
        self.assertEqual(request.call_count, 4)


if __name__ == "__main__":
    unittest.main()
