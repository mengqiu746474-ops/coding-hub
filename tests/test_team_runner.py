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
        self.runtime = Path(self.temp.name).resolve() / "runtime"
        self.enterContext(patch.dict(os.environ, CODING_HUB_STATE_DIR=str(self.runtime)))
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
        if not auto_approve and "manual_review" not in kwargs:
            kwargs["manual_review"] = True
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

    def test_rejects_implement_only_plan_without_review(self):
        self.plan["tasks"] = [self.build]
        with self.assertRaisesRegex(team.TeamError, "审查"):
            team.validate_plan(self.plan)

    def test_allows_review_only_plan(self):
        review_only = copy.deepcopy(self.review)
        review_only["dependsOn"] = []
        self.plan["tasks"] = [review_only]
        _, tasks, order, _ = team.validate_plan(self.plan)
        self.assertEqual(order, ["review"])
        self.assertEqual(tasks["review"]["kind"], "review")

    def test_rejects_implement_not_covered_by_review(self):
        other = copy.deepcopy(self.build)
        other.update(id="other", ownedFiles=["other.py"], dependsOn=[])
        self.plan["tasks"] = [self.review, self.build, other]
        with self.assertRaisesRegex(team.TeamError, "other"):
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
        first_run = self.run_team(model, resume=True, auto_approve=False)
        self.assertEqual([entry[0] for entry in prompts], ["implement", "review", "implement"])
        self.assertIn("审查规则", prompts[1][2])
        self.assertIn("只读审查", prompts[1][2])
        self.assertNotIn("实现规则", prompts[1][2])
        self.assertEqual((first_run["status"], first_run["tasks"]["build"]["status"]),
                         ("paused", "awaiting_review"))
        self.assertEqual(first_run["qualityGate"], "manual")
        self.assertEqual(first_run["tasks"]["build"]["reworkCount"], 1)
        self.assertEqual(first_run["tasks"]["build"]["round"], 1)
        self.assertEqual(first_run["tasks"]["review"]["status"], "pending")
        self.assertEqual(self.output.read_text(encoding="utf-8"), "RESULT = 1\n")

        rework_prompt = prompts[-1][2]
        self.assertEqual((prompts[-1][0], prompts[-1][1]), ("implement", 1))
        self.assertIn("你没有 shell 或仓库工具", rework_prompt)
        self.assertIn("Issue", rework_prompt)
        self.assertEqual(self.output.read_text(encoding="utf-8"), "RESULT = 1\n")
        self.approve("build", first_run["tasks"]["build"]["proposalSha256"])
        final = self.run_team(model, resume=True, auto_approve=False)
        self.assertEqual(final["status"], "completed")
        self.assertEqual(final["qualityGate"], "manual")
        self.assertEqual(self.output.read_text(encoding="utf-8"), "RESULT = 2\n")
        self.assertEqual(
            [event["type"] for event in final["events"]
             if event["type"].startswith("automatic_rework")],
            ["automatic_rework"],
        )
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
        calls = []
        def invoke(task, *args):
            calls.append((task["kind"], task.get("round", 0)))
            return self.model(task, *args)
        model = Mock(side_effect=invoke)
        result = self.run_team(model)
        self.assertEqual(calls, [("implement", 0), ("implement", 1)])
        self.assertTrue(self.output.exists())
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["tasks"]["build"]["reworkCount"], 1)
        self.assertEqual(result["tasks"]["build"]["checks"][0]["exitCode"], 7)
        self.assertIn("diagnostic", result["tasks"]["build"]["checks"][0]["output"])
        self.assertEqual(result["tasks"]["review"]["status"], "blocked")
        event_types = [event["type"] for event in result["events"]]
        self.assertEqual(event_types.count("automatic_rework"), 1)
        self.assertEqual(event_types.count("automatic_rework_exhausted"), 1)

    def test_review_rejection_blocks_later_task(self):
        final = copy.deepcopy(self.build)
        final.update(id="finish", dependsOn=["review"], ownedFiles=["final.py"])
        self.plan["tasks"].append(final)
        final_review = copy.deepcopy(self.review)
        final_review.update(
            id="final_review", dependsOn=["finish"],
            inputFiles=["requirements.md", "final.py"],
        )
        self.plan["tasks"].append(final_review)
        calls = []
        def reject(task, *args):
            calls.append((task["kind"], task.get("round", 0)))
            if task["kind"] == "review":
                return self.response({"approved": False, "findings": ["Issue"]})
            return self.model(task, *args)
        result = self.run_team(reject)
        self.assertEqual(calls, [
            ("implement", 0), ("review", 0), ("implement", 1), ("review", 1),
        ])
        self.assertEqual(result["tasks"]["build"]["reworkCount"], 1)
        self.assertEqual(result["tasks"]["review"]["status"], "rejected")
        self.assertEqual(result["tasks"]["finish"]["status"], "blocked")
        self.assertEqual(result["tasks"]["final_review"]["status"], "blocked")
        self.assertFalse((self.project / "final.py").exists())
        event_types = [event["type"] for event in result["events"]]
        self.assertEqual(event_types.count("automatic_rework"), 1)
        self.assertEqual(event_types.count("automatic_rework_exhausted"), 1)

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

    def test_router_invoker_passes_requested_model(self):
        router = Mock()
        artifacts = self.project / ".task"
        artifacts.mkdir()
        with patch.object(team, "load_router", return_value=router):
            invoke = team.RouterInvoker(artifacts)
            invoke(self.build | {"role": "fast_worker", "requestedModel": "deepseek-v4-pro"},
                   "hello", self.project, "one", 2, 14, 999)
            invoke(self.review | {"role": "coding_reviewer", "ownedFiles": []},
                   "review", self.project, "two", 1, 14, 888)
        first, second = [call.kwargs for call in router.execute_models.call_args_list]
        self.assertEqual(first["requested_model"], "deepseek-v4-pro")
        self.assertIsNone(second["requested_model"])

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
        review_result = self.response({"approved": True, "findings": []})
        def generate_model(*args, role_id, **kwargs):
            return generation_result if role_id == "fast_worker" else review_result
        with (
            patch.object(router, "load_api_settings"),
            patch.object(router, "load_catalog", return_value={}),
            patch.object(router, "fetch_live_models", side_effect=failures) as fetch,
            patch.object(router, "execute_models", side_effect=generate_model) as generate,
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
        self.assertEqual(
            [call.kwargs["role_id"] for call in generate.call_args_list],
            ["fast_worker", "coding_reviewer"],
        )
        self.assertEqual(recovered["status"], "completed")
        self.assertEqual(recovered["qualityGate"], "automatic")
        self.assertEqual(recovered["requestsUsed"], 2)
        self.assertTrue(all(record["status"] == "succeeded"
                            for record in recovered["tasks"].values()))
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
            completed = team.execute_team(self.plan, self.state)
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(completed["qualityGate"], "automatic")
        self.assertEqual(completed["requestsUsed"], 4)
        build = completed["tasks"]["build"]
        self.assertEqual(build["status"], "succeeded")
        self.assertEqual([attempt["model"] for attempt in build["attempts"]],
                         ["primary", "primary", "fallback"])
        self.assertEqual(completed["tasks"]["review"]["status"], "succeeded")
        self.assertEqual(request.call_count, 4)

    def test_final_review_uses_saved_manual_model_and_automatically_switches_on_timeout(self):
        team.load_extension("review_settings").save(self.runtime, {"mode": "manual", "model": "glm-preferred"})
        self.review["role"] = "coding_investigator"
        router = team.load_router()
        settings = router.ApiSettings("offline-test", "https://example.invalid/v1", "responses")
        models = router.normalize_model_items([
            {"id": "recommended", "context_window": 256000, "supports_tools": True, "input_modalities": ["text"]},
            {"id": "glm-preferred", "context_window": 256000, "supports_tools": True, "input_modalities": ["text"]},
            {"id": "too-small", "context_window": 8192, "supports_tools": True, "input_modalities": ["text"]},
        ], source="live")
        policy = {"defaults": {}, "negativePatterns": [], "roles": [
            {"id": role, "minimumContext": 200000, "requireTools": True,
             "preferredModels": ["too-small", "recommended", "glm-preferred"], "preferencePatterns": []}
            for role in ("fast_worker", "coding_investigator")
        ]}
        def generate(settings, route, *, payload, timeout):
            prompts = payload["input"]
            if payload["model"] == "glm-preferred":
                raise router.ApiRequestError("timeout", network_timeout=True)
            if "RESULT = 1" in prompts:
                self.assertTrue(self.output.exists())
                value = {"approved": True, "findings": []}
            else:
                value = {"summary": "Build", "files": [
                    {"path": "feature.py", "content": "RESULT = 1\n"},
                ]}
            return {"model": "recommended-served", "output_text": json.dumps(value),
                    "usage": {"input_tokens": 2, "output_tokens": 5, "total_tokens": 7}}
        with (
            patch.object(router, "load_api_settings", return_value=settings),
            patch.object(router, "load_catalog", return_value={}),
            patch.object(router, "fetch_live_models", return_value=models),
            patch.object(router, "load_policy", return_value=policy),
            patch.object(router, "request_json", side_effect=generate) as request,
        ):
            completed = team.execute_team(self.plan, self.state)
        self.assertEqual([call.kwargs["payload"]["model"] for call in request.call_args_list],
                         ["recommended", "glm-preferred", "glm-preferred", "recommended"])
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(completed["requestsUsed"], 4)
        self.assertEqual(completed["tasks"]["build"]["attempts"][0]["routeSource"], "automatic")
        review = completed["tasks"]["review"]
        self.assertEqual(review["reviewSettings"],
                         {"mode": "manual", "model": "glm-preferred", "source": "global"})
        self.assertEqual(review["status"], "succeeded")
        self.assertEqual([attempt["routeSource"] for attempt in review["attempts"]],
                         ["user-specified", "user-specified", "fallback"])
        self.assertEqual(review["selected"]["actualModel"], "recommended-served")
        self.assertEqual(review["selected"]["requestedModel"], "glm-preferred")
        self.assertIn("超时", review["selected"]["fallbackReason"])
        self.assertEqual(review["attempts"][-1]["usage"]["totalTokens"], 7)

    def test_final_review_prefers_a_different_model_from_transitive_implementation(self):
        first_review = copy.deepcopy(self.review)
        first_review.update(id="first-review", requestedModel="shared")
        self.review["dependsOn"] = [first_review["id"]]
        self.plan["tasks"].append(first_review)
        router = team.load_router()
        settings = router.ApiSettings("offline-test", "https://example.invalid/v1", "responses")
        models = router.normalize_model_items([
            {"id": name, "context_window": 256000, "supports_tools": True, "input_modalities": ["text"]}
            for name in ("shared", "shared-served", "independent")
        ], source="live")
        policy = {"roles": [
            {"id": "fast_worker", "preferredModels": ["shared"]},
            {"id": "coding_reviewer", "preferredModels": ["shared-served", "shared", "independent"]},
        ]}
        build_response = {"summary": "Build", "files": [{"path": "feature.py", "content": "RESULT = 1\n"}]}
        review_response = {"approved": True, "findings": []}
        with (
            patch.object(router, "load_api_settings", return_value=settings),
            patch.object(router, "load_catalog", return_value={}),
            patch.object(router, "fetch_live_models", return_value=models),
            patch.object(router, "load_policy", return_value=policy),
            patch.object(router, "request_json", side_effect=[
                {"model": "shared-served", "output_text": json.dumps(build_response)},
                {"output_text": json.dumps(review_response)},
                {"output_text": json.dumps(review_response)},
            ]) as request,
        ):
            partial = team.execute_team(self.plan, self.state, max_requests=2)
            self.assertEqual(partial["tasks"]["review"]["status"], "budget_exhausted")
            completed = team.execute_team(self.plan, self.state, resume=True, max_requests=3)

        self.assertEqual(completed["status"], "completed")
        self.assertEqual([call.kwargs["payload"]["model"] for call in request.call_args_list],
                         ["shared", "shared", "independent"])
        self.assertEqual(completed["tasks"]["first-review"]["selected"]["routeSource"], "user-specified")
        self.assertEqual(completed["tasks"]["review"]["selected"]["actualModel"], "independent")

    def test_review_only_uses_the_saved_auto_setting_after_resume(self):
        self.plan["tasks"] = [self.review]
        self.review.update(dependsOn=[], inputFiles=["requirements.md"])
        router = team.load_router()
        settings = router.ApiSettings("offline-test", "https://example.invalid/v1", "responses")
        models = router.normalize_model_items([
            {"id": "first-but-too-small", "context_window": 8192, "supports_tools": True, "input_modalities": ["text"]},
            {"id": "qualified-first", "context_window": 256000, "supports_tools": True, "input_modalities": ["text"]},
            {"id": "qualified-other", "context_window": 256000, "supports_tools": True, "input_modalities": ["text"]},
        ], source="live")
        policy = {"defaults": {}, "negativePatterns": [], "roles": [
            {"id": "coding_reviewer", "minimumContext": 200000, "requireTools": True,
             "preferredModels": list(models), "preferencePatterns": []},
        ]}
        preflight_responses = [router.ApiRequestError("timeout", network_timeout=True), models]
        with (
            patch.object(router, "load_api_settings", return_value=settings),
            patch.object(router, "load_catalog", return_value={}),
            patch.object(router, "fetch_live_models", side_effect=preflight_responses),
            patch.object(router, "load_policy", return_value=policy),
            patch.object(router, "request_json",
                         return_value={"output_text": '{"approved": true, "findings": []}'}) as request,
        ):
            blocked = team.execute_team(self.plan, self.state)
            self.assertEqual(blocked["status"], "blocked")
            self.assertEqual(blocked["reviewSettings"], {"mode": "auto", "model": None})
            team.load_extension("review_settings").save(self.runtime, {"mode": "manual", "model": "qualified-other"})
            completed = team.execute_team(self.plan, self.state, resume=True)
        self.assertEqual(request.call_args.kwargs["payload"]["model"], "qualified-first")
        self.assertEqual(completed["status"], "completed")
        review = completed["tasks"]["review"]
        self.assertEqual(review["reviewSettings"], {"mode": "auto", "model": None, "source": "global"})
        self.assertEqual(review["selected"]["routeSource"], "automatic")

    def test_plan_review_settings_are_overridden_by_explicit_task_model(self):
        team.load_extension("review_settings").save(self.runtime, {"mode": "manual", "model": "global-model"})
        self.plan["reviewSettings"] = {"mode": "manual", "model": "plan-model"}
        first = {**self.review, "id": "first", "dependsOn": [], "inputFiles": ["requirements.md"]}
        second = {**first, "id": "second", "requestedModel": "task-model"}
        self.plan["tasks"] = [first, second]
        selected = {}
        def model(task, *args):
            selected[task["id"]] = task["requestedModel"]
            return self.response({"approved": True, "findings": []})
        completed = self.run_team(model)
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(selected, {"first": "plan-model", "second": "task-model"})
        self.assertEqual(completed["tasks"]["second"]["reviewSettings"]["source"], "task")

    def _council_invoker(self, handler, *, primary_ids=None, backups=None, healthy_fn=None):
        primaries = list(primary_ids or ["c-api-1", "c-local-1", "c-api-2"])
        backup_list = list(backups or ["b-local-1"])
        down = set()

        class Invoker:
            def __call__(self_inner, task, prompt, project, task_id, budget, timeout, token_cap):
                return handler(task, prompt, project, task_id, budget, timeout, token_cap, down)

            def council_candidates(self_inner, *, avoid_models=None, seat_count=3):
                avoid = set(avoid_models or ())
                all_ids = [cid for cid in primaries + backup_list if cid not in avoid]
                rows = [
                    {"id": cid, "pool": "custom" if "api" in cid else "local", "eligible": True}
                    for cid in all_ids
                ]
                return {
                    "selected": rows[:seat_count],
                    "backups": rows[seat_count:],
                    "candidates": rows,
                    "pools": {
                        "hasCustomPool": any(r["pool"] == "custom" for r in rows),
                        "customEligible": sum(r["pool"] == "custom" for r in rows),
                        "localEligible": sum(r["pool"] == "local" for r in rows),
                    },
                    "fallbackApplied": not any(r["pool"] == "custom" for r in rows),
                }

            def model_healthy(self_inner, model_id, *, avoid_models=None):
                if healthy_fn is not None:
                    return healthy_fn(model_id, down)
                if model_id in down:
                    return False, "模拟宕机冷却"
                if model_id in set(avoid_models or ()):
                    return False, "避让同模型"
                return True, None

            def record_seat_failure(self_inner, model_id, reason="unavailable"):
                down.add(model_id)

        inv = Invoker()
        inv.down = down
        return inv

    def test_council_disabled_immediate_majority_and_unanimous_rework(self):
        # 1. Switch off -> exact existing single-reviewer rework flow
        team.load_extension("review_settings").save(self.runtime, {
            "mode": "auto", "model": None,
            "council": {"enabled": False, "selectionMode": "auto", "seatCount": 3, "trigger": "immediate", "passRule": "majority", "seats": []},
        })
        seen_ids = []
        def off_invoke(task, *args):
            seen_ids.append(task["id"])
            if task["kind"] == "implement":
                return self.response({"summary": "Impl", "files": [{"path": "feature.py", "content": "RESULT = 1\n"}]})
            return self.response({"approved": len(seen_ids) > 2, "findings": ["Need fix"] if len(seen_ids) <= 2 else []})

        off_res = self.run_team(off_invoke, max_requests=6)
        self.assertEqual(off_res["status"], "completed")
        self.assertEqual(off_res["requestsUsed"], 4)
        self.assertFalse(any(ev["type"].startswith("council_") for ev in off_res.get("events", [])))

        # 2. Switch on (immediate + majority): 2/3 approve overrides reviewer false-positive
        self.output.unlink(missing_ok=True)
        state2 = self.project / ".task" / "council-pass" / "team.json"
        plan2 = copy.deepcopy(self.plan)
        plan2["taskId"] = "council-pass"
        team.load_extension("review_settings").save(self.runtime, {
            "mode": "auto", "model": None,
            "council": {"enabled": True, "selectionMode": "auto", "seatCount": 3, "trigger": "immediate", "passRule": "majority", "seats": []},
        })
        calls = []
        def pass_handler(task, prompt, *_args):
            calls.append((task["id"], task.get("requestedModel")))
            if task["kind"] == "implement":
                return self.response({"summary": "Impl", "files": [{"path": "feature.py", "content": "RESULT = 1\n"}]})
            if ".council." in task["id"]:
                slot = int(task["id"].rsplit(".", 1)[1])
                vote = (
                    {"approve": True, "reason": "Tests pass and code matches goal", "suggestions": []}
                    if slot < 2 else
                    {"approve": False, "reason": "Minor style concern", "suggestions": ["Add comment"]}
                )
                return {"attempts": [{"model": task["requestedModel"], "outcome": "succeeded"}], "status": "succeeded", "text": json.dumps(vote)}
            return {"attempts": [{"model": "orig-reviewer", "outcome": "succeeded"}], "selected": {"model": "orig-reviewer"}, "status": "succeeded", "text": json.dumps({"approved": False, "findings": ["False positive veto"]})}

        res2 = team.execute_team(plan2, state2, invoke=self._council_invoker(pass_handler), max_requests=6)
        self.assertEqual(res2["status"], "completed")
        self.assertEqual(res2["requestsUsed"], 5)  # 1 impl + 1 review + 3 council
        council = res2["tasks"]["review"]["council"]
        self.assertEqual(council["verdict"], "approved")
        self.assertEqual(council["tally"], {"approve": 2, "revise": 1, "voted": 3, "reduced": 0, "totalSlots": 3})
        self.assertEqual(council["initialReview"]["findings"], ["False positive veto"])
        self.assertIn("议会多数通过放行", res2["tasks"]["review"]["result"]["findings"][0])

        # 3. Unanimous gate rejects 2/3 and feeds synthesized suggestions into rework prompt
        self.output.unlink(missing_ok=True)
        state3 = self.project / ".task" / "council-unanimous" / "team.json"
        plan3 = copy.deepcopy(self.plan)
        plan3["taskId"] = "council-unanimous"
        team.load_extension("review_settings").save(self.runtime, {
            "mode": "auto", "model": None,
            "council": {"enabled": True, "selectionMode": "auto", "seatCount": 3, "trigger": "immediate", "passRule": "unanimous", "seats": []},
        })
        rework_prompts = []
        def unanimous_handler(task, prompt, *_args):
            if task["kind"] == "implement":
                if task["round"]:
                    rework_prompts.append(prompt)
                return self.response({"summary": f"Impl r{task['round']}", "files": [{"path": "feature.py", "content": "RESULT = 1\n"}]})
            if ".council." in task["id"]:
                slot = int(task["id"].rsplit(".", 1)[1])
                vote = (
                    {"approve": True, "reason": "Looks fine", "suggestions": []}
                    if slot < 2 else
                    {"approve": False, "reason": "Boundary check missing", "suggestions": ["Guard empty input"]}
                )
                return {"attempts": [{"model": task["requestedModel"], "outcome": "succeeded"}], "status": "succeeded", "text": json.dumps(vote)}
            return self.response({"approved": task["round"] > 0, "findings": ["Reviewer veto"] if task["round"] == 0 else []})

        res3 = team.execute_team(plan3, state3, invoke=self._council_invoker(unanimous_handler), max_requests=10)
        self.assertEqual(res3["status"], "completed")
        self.assertEqual(res3["tasks"]["build"]["reworkCount"], 1)
        self.assertTrue(rework_prompts and "Guard empty input" in rework_prompts[0])
        self.assertTrue(any(ev["type"] == "council_rejected" for ev in res3["events"]))

    def test_council_after_rework_trigger_and_seat_failover_recovery_reduction_resume(self):
        # 1. trigger = after_rework skips round 0 rejection, rescues round 1 rejection
        state_after = self.project / ".task" / "council-after" / "team.json"
        plan_after = copy.deepcopy(self.plan)
        plan_after["taskId"] = "council-after"
        team.load_extension("review_settings").save(self.runtime, {
            "mode": "auto", "model": None,
            "council": {"enabled": True, "selectionMode": "manual", "seatCount": 3, "trigger": "after_rework", "passRule": "majority", "seats": ["c1", "c2", "c3"]},
        })
        council_rounds = []
        def after_handler(task, *_args):
            if task["kind"] == "implement":
                return self.response({"summary": "Impl", "files": [{"path": "feature.py", "content": "RESULT = 1\n"}]})
            if ".council." in task["id"]:
                council_rounds.append(task["round"])
                return {"attempts": [{"model": task["requestedModel"], "outcome": "succeeded"}], "status": "succeeded", "text": json.dumps({"approve": True, "reason": "Verified OK", "suggestions": []})}
            return self.response({"approved": False, "findings": ["Still reject"]})

        res_after = team.execute_team(plan_after, state_after, invoke=self._council_invoker(after_handler, primary_ids=["c1", "c2", "c3"]), max_requests=10)
        self.assertEqual(res_after["status"], "completed")
        self.assertEqual(res_after["tasks"]["build"]["reworkCount"], 1)
        self.assertEqual(council_rounds, [1, 1, 1])

        # 2. Failover + seat reduction + recovery back + shared budget resume
        self.output.unlink(missing_ok=True)
        state_resilience = self.project / ".task" / "council-resilience" / "team.json"
        plan_resilience = copy.deepcopy(self.plan)
        plan_resilience["taskId"] = "council-resilience"
        team.load_extension("review_settings").save(self.runtime, {
            "mode": "auto", "model": None,
            "council": {"enabled": True, "selectionMode": "auto", "seatCount": 3, "trigger": "immediate", "passRule": "majority", "seats": []},
        })
        voted_models = []
        def resilience_handler(task, prompt, _p, _tid, _b, _t, _cap, down):
            if task["kind"] == "implement":
                return self.response({"summary": "Impl", "files": [{"path": "feature.py", "content": "RESULT = 1\n"}]})
            if ".council." in task["id"]:
                m = task["requestedModel"]
                if m in {"c-api-1", "c-api-2"} and m in down:
                    return {"attempts": [], "status": "model_unavailable"}
                if m == "c-api-1" and task["round"] == 0:
                    return {"attempts": [{"model": m, "outcome": "failed"}], "status": "failed"}
                if m == "c-api-2":
                    return {"attempts": [{"model": m, "outcome": "failed"}], "status": "failed"}
                voted_models.append((task["round"], m))
                vote = {"approve": False, "reason": f"{m} wants rework r{task['round']}", "suggestions": ["Adjust detail"]} if task["round"] == 0 else {"approve": True, "reason": f"{m} approves after rework", "suggestions": []}
                return {"attempts": [{"model": m, "outcome": "succeeded"}], "selected": {"model": m}, "status": "succeeded", "text": json.dumps(vote)}
            return self.response({"approved": False, "findings": ["Check again"]})

        # Give tight budget first to pause mid-vote after c-api-1 fails -> b-local-1 substitutes -> pause before c-local-1
        inv = self._council_invoker(resilience_handler, primary_ids=["c-api-1", "c-local-1", "c-api-2"], backups=["b-local-1"])
        paused = team.execute_team(plan_resilience, state_resilience, invoke=inv, max_requests=4)
        self.assertEqual(paused["status"], "paused")
        self.assertEqual(paused["tasks"]["review"]["status"], "budget_exhausted")
        self.assertEqual(paused["requestsUsed"], 4)

        # Raise shared budget: c-local-1 votes, c-api-2 fails with no remaining backup -> seat reduced -> remaining 2 vote revise -> rework round 1!
        # Discard c-api-1 from down so on round 1 council vote it automatically recovers back to primary!
        inv.down.discard("c-api-1")
        completed = team.execute_team(plan_resilience, state_resilience, invoke=inv, resume=True, max_requests=12)
        self.assertEqual(completed["status"], "completed")
        self.assertIn("council_seat_substituted", [ev["type"] for ev in completed["events"]])
        self.assertIn("council_seat_reduced", [ev["type"] for ev in completed["events"]])
        self.assertIn("council_seat_recovered", [ev["type"] for ev in completed["events"]])
        self.assertIn((0, "b-local-1"), voted_models)
        self.assertIn((1, "c-api-1"), voted_models)
        round0_council = completed["tasks"]["review"]["history"][0]["council"]
        self.assertEqual(round0_council["tally"], {"approve": 0, "revise": 2, "voted": 2, "reduced": 1, "totalSlots": 3})
        # Once c-api-1 recovers in round 1, b-local-1 is freed to substitute for still-down c-api-2!
        self.assertEqual(completed["tasks"]["review"]["council"]["tally"], {"approve": 3, "revise": 0, "voted": 3, "reduced": 0, "totalSlots": 3})

    def test_council_resume_preserves_voted_slot_and_real_invoker_cooldown_recovery(self):
        # Verify Defect #1 fix: resuming mid-council never re-evaluates/reduces already-voted Slot 0 or lets backup vote twice.
        state_resume = self.project / ".task" / "council-resume-slot0" / "team.json"
        plan_resume = copy.deepcopy(self.plan)
        plan_resume["taskId"] = "council-resume-slot0"
        self.output.unlink(missing_ok=True)
        team.load_extension("review_settings").save(self.runtime, {
            "mode": "auto", "model": None,
            "council": {"enabled": True, "selectionMode": "auto", "seatCount": 3, "trigger": "immediate", "passRule": "majority", "seats": []},
        })
        seen_votes = []
        def slot0_handler(task, prompt, _p, _tid, _b, _t, _cap, down):
            if task["kind"] == "implement":
                return self.response({"summary": "Impl", "files": [{"path": "feature.py", "content": "RESULT = 1\n"}]})
            if ".council." in task["id"]:
                m = task["requestedModel"]
                if m == "c-api-1":
                    return {"attempts": [{"model": m, "outcome": "failed"}], "status": "failed"}
                seen_votes.append((task["id"], m))
                return {"attempts": [{"model": m, "outcome": "succeeded"}], "selected": {"model": m}, "status": "succeeded", "text": json.dumps({"approve": True, "reason": f"{m} ok", "suggestions": []})}
            return {"attempts": [{"model": "orig-reviewer", "outcome": "succeeded"}], "status": "succeeded", "text": json.dumps({"approved": False, "findings": ["Initial veto"]})}

        # c-api-1 fails on slot 0 -> b-local-1 substitutes & votes on slot 0 -> hits budget=4!
        inv = self._council_invoker(slot0_handler, primary_ids=["c-api-1", "c-local-1", "c-api-2"], backups=["b-local-1"])
        paused = team.execute_team(plan_resume, state_resume, invoke=inv, max_requests=4)
        self.assertEqual(paused["tasks"]["review"]["status"], "budget_exhausted")
        self.assertEqual(len(paused["tasks"]["review"]["council"]["votes"]), 1)
        # Even if c-api-1 clears cooldown before resume, Slot 0 must remain untouched and b-local-1 must not vote again.
        inv.down.discard("c-api-1")
        resumed = team.execute_team(plan_resume, state_resume, invoke=inv, resume=True, max_requests=8)
        self.assertEqual(resumed["status"], "completed")
        tally = resumed["tasks"]["review"]["council"]["tally"]
        self.assertEqual(tally["voted"] + tally["reduced"], tally["totalSlots"])
        self.assertEqual(tally, {"approve": 3, "revise": 0, "voted": 3, "reduced": 0, "totalSlots": 3})
        voted_models = [v["model"] for v in resumed["tasks"]["review"]["council"]["votes"]]
        self.assertEqual(len(voted_models), len(set(voted_models)))
        self.assertEqual(voted_models[0], "b-local-1")

        # Verify Defect #2/#3/#5: real RouterInvoker + real health.json tracks invalid JSON cooldown -> backup -> recovery!
        router = team.load_router()
        config_dir = self.runtime / "codex-home"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "config.toml").write_text('model_provider = "local"\n', encoding="utf-8")
        policy = {
            "roles": [
                {"id": "fast_worker", "minimumContext": 64000, "requireText": True, "requireTools": True, "preferredModels": ["impl-a"]},
                {"id": "coding_reviewer", "minimumContext": 64000, "requireText": True, "requireTools": True, "preferredModels": ["rev-a", "seat-a", "seat-b", "seat-c", "seat-backup"]},
            ],
            "negativePatterns": [],
        }
        models_raw = router.normalize_model_items([
            {"id": name, "context_window": 256000, "supports_tools": True, "input_modalities": ["text"]}
            for name in ("impl-a", "rev-a", "seat-a", "seat-b", "seat-c", "seat-backup")
        ], source="live")
        settings_obj = router.ApiSettings(provider="local", base_url="http://localhost:1/v1", wire_api="responses")
        self.output.unlink(missing_ok=True)
        state_real = self.project / ".task" / "council-real" / "team.json"
        plan_real = copy.deepcopy(self.plan)
        plan_real["taskId"] = "council-real"
        team.load_extension("review_settings").save(self.runtime, {
            "mode": "auto", "model": None,
            "council": {"enabled": True, "selectionMode": "auto", "seatCount": 3, "trigger": "immediate", "passRule": "majority", "seats": []},
        })

        seen_calls = []
        round_zero_seat_a_failed = [False]
        def fake_request_json(cfg, path, *, payload=None, timeout=120):
            model_name = payload["model"]
            seen_calls.append(model_name)
            if model_name == "impl-a":
                return {"model": model_name, "output_text": json.dumps({"summary": "Impl", "files": [{"path": "feature.py", "content": "RESULT = 1\n"}]})}
            if model_name == "rev-a":
                return {"model": model_name, "output_text": json.dumps({"approved": False, "findings": ["Reject r"]})}
            if model_name == "seat-a" and not round_zero_seat_a_failed[0]:
                round_zero_seat_a_failed[0] = True
                return {"model": model_name, "output_text": "NOT_JSON_BROKEN"}  # triggers record_seat_failure over active "healthy"
            if model_name == "seat-c":
                return {"model": model_name, "output_text": json.dumps({"approve": False, "reason": "Need rework once", "suggestions": ["Polish"]})}
            return {"model": model_name, "output_text": json.dumps({"approve": True, "reason": "Looks good", "suggestions": []})}

        def expire_health_cooldown(artifacts_dir):
            hp = artifacts_dir / "health.json"
            data = json.loads(hp.read_text(encoding="utf-8"))
            for p_entry in data.get("providers", {}).values():
                for m_entry in (p_entry.get("models") or {}).values():
                    if m_entry.get("state") != "healthy":
                        m_entry["expiresAt"] = "2020-01-01T00:00:00Z"
            hp.write_text(json.dumps(data), encoding="utf-8")

        import datetime
        base_now = router.utc_now()
        clock = [base_now]
        with (
            patch.object(router, "find_default_config", return_value=config_dir / "config.toml"),
            patch.object(router, "load_api_settings", return_value=settings_obj),
            patch.object(router, "load_catalog", return_value={}),
            patch.object(router, "fetch_live_models", return_value=models_raw),
            patch.object(router, "load_policy", return_value=policy),
            patch.object(router, "utc_now", side_effect=lambda: clock[0]),
            patch.object(router, "request_json", side_effect=fake_request_json),
        ):
            # Force round 0 seat-b to also vote false so round 0 rejects and runs rework -> then advance clock past cooldown -> round 1 recovers seat-a!
            original_fake = fake_request_json
            round_ref = [0]
            def fake_with_round(cfg, path, *, payload=None, timeout=120):
                model_name = payload["model"]
                if model_name == "seat-b" and round_ref[0] == 0:
                    round_ref[0] += 1
                    seen_calls.append(model_name)
                    return {"model": model_name, "output_text": json.dumps({"approve": False, "reason": "Rework once", "suggestions": ["Fix"]})}
                if model_name == "impl-a" and round_ref[0] >= 1:
                    clock[0] = base_now + datetime.timedelta(seconds=180)
                return original_fake(cfg, path, payload=payload, timeout=timeout)

            with patch.object(router, "request_json", side_effect=fake_with_round):
                final_real = team.execute_team(plan_real, state_real, max_requests=14)
        self.assertEqual(final_real["status"], "completed")
        self.assertIn("council_seat_substituted", [ev["type"] for ev in final_real["events"]])
        self.assertIn("council_seat_recovered", [ev["type"] for ev in final_real["events"]])
        self.assertIn("seat-backup", seen_calls)
        # Round 1 used recovered seat-a cleanly without silent fallback masking!
        self.assertIn("seat-a", [v["model"] for v in final_real["tasks"]["review"]["council"]["votes"]])

    def test_parallel_disjoint_tasks_and_council_seats_run_concurrently(self):
        import threading

        team.load_extension("review_settings").save(self.runtime, {
            "mode": "auto", "model": None,
            "council": {"enabled": True, "selectionMode": "auto", "seatCount": 3, "trigger": "immediate", "passRule": "majority", "seats": []},
        })
        plan_par = {
            "schemaVersion": 1,
            "project": str(self.project),
            "taskId": "parallel-disjoint",
            "goal": "Parallel implementation and parallel council",
            "tasks": [
                {
                    "id": "impl_a", "kind": "implement", "role": "coding_implementer",
                    "goal": "Update a.py", "dependsOn": [], "inputFiles": ["requirements.md"],
                    "ownedFiles": ["a.py"], "checks": [[sys.executable, "-c", "print('ok-a')"]],
                },
                {
                    "id": "impl_b", "kind": "implement", "role": "coding_implementer",
                    "goal": "Update b.py", "dependsOn": [], "inputFiles": ["requirements.md"],
                    "ownedFiles": ["b.py"], "checks": [[sys.executable, "-c", "print('ok-b')"]],
                },
                {
                    "id": "review", "kind": "review", "role": "coding_reviewer",
                    "goal": "Review a and b", "dependsOn": ["impl_a", "impl_b"],
                    "inputFiles": ["a.py", "b.py"], "ownedFiles": [], "checks": [],
                },
            ],
        }
        state_par = self.project / ".task" / "parallel-disjoint" / "team.json"
        impl_barrier = threading.Barrier(2, timeout=3)
        council_barrier = threading.Barrier(3, timeout=3)

        def parallel_handler(task, prompt, _p, _tid, _b, _t, _cap, down):
            if task["id"] == "impl_a":
                impl_barrier.wait()
                return self.response({"summary": "A", "files": [{"path": "a.py", "content": "A = 1\n"}]})
            if task["id"] == "impl_b":
                impl_barrier.wait()
                return self.response({"summary": "B", "files": [{"path": "b.py", "content": "B = 2\n"}]})
            if ".council." in task["id"]:
                council_barrier.wait()
                m = task["requestedModel"]
                return {"attempts": [{"model": m, "outcome": "succeeded"}], "selected": {"model": m}, "status": "succeeded", "text": json.dumps({"approve": True, "reason": "parallel ok", "suggestions": []})}
            return {"attempts": [{"model": "orig-rev", "outcome": "succeeded"}], "status": "succeeded", "text": json.dumps({"approved": False, "findings": ["Trigger council"]})}

        inv = self._council_invoker(parallel_handler, primary_ids=["c-1", "c-2", "c-3"], backups=["b-1"])
        result = team.execute_team(plan_par, state_par, invoke=inv, max_requests=8, max_workers=3)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["settings"]["maxWorkers"], 3)
        self.assertEqual((self.project / "a.py").read_text(encoding="utf-8"), "A = 1\n")
        self.assertEqual((self.project / "b.py").read_text(encoding="utf-8"), "B = 2\n")
        self.assertEqual(result["tasks"]["review"]["council"]["tally"]["approve"], 3)

    def test_overlapping_owned_files_tasks_stay_serialized(self):
        import threading

        (self.project / "shared.py").write_text("S = 0\n", encoding="utf-8")
        plan_overlap = {
            "schemaVersion": 1,
            "project": str(self.project),
            "taskId": "overlap-serial",
            "goal": "Serialize overlapping input/owned files",
            "tasks": [
                {
                    "id": "impl_1", "kind": "implement", "role": "coding_implementer",
                    "goal": "First edit", "dependsOn": [], "inputFiles": ["requirements.md", "shared.py"],
                    "ownedFiles": ["shared.py"], "checks": [[sys.executable, "-c", "print('ok1')"]],
                },
                {
                    "id": "impl_2", "kind": "implement", "role": "coding_implementer",
                    "goal": "Second edit reading shared.py", "dependsOn": [], "inputFiles": ["requirements.md", "shared.py"],
                    "ownedFiles": ["other.py"], "checks": [[sys.executable, "-c", "print('ok2')"]],
                },
                {
                    "id": "review", "kind": "review", "role": "coding_reviewer",
                    "goal": "Review shared and other", "dependsOn": ["impl_1", "impl_2"],
                    "inputFiles": ["shared.py", "other.py"], "ownedFiles": [], "checks": [],
                },
            ],
        }
        state_overlap = self.project / ".task" / "overlap-serial" / "team.json"
        lock = threading.Lock()
        active_now = 0
        max_seen = 0

        def serial_check_handler(task, prompt, _p, _tid, _b, _t, _cap):
            nonlocal active_now, max_seen
            if task["kind"] == "review":
                return {"attempts": [{"model": "rev-1", "outcome": "succeeded"}], "status": "succeeded", "text": json.dumps({"approved": True, "findings": []})}
            with lock:
                active_now += 1
                max_seen = max(max_seen, active_now)
            try:
                if task["id"] == "impl_1":
                    return self.response({"summary": task["id"], "files": [{"path": "shared.py", "content": "S = 1\n"}]})
                return self.response({"summary": task["id"], "files": [{"path": "other.py", "content": "O = 2\n"}]})
            finally:
                with lock:
                    active_now -= 1

        res = team.execute_team(plan_overlap, state_overlap, invoke=serial_check_handler, max_requests=6, max_workers=3)
        self.assertEqual(res["status"], "completed")
        self.assertEqual(max_seen, 1)

    def test_manual_reviewer_auto_fallbacks_when_unresponsive(self):
        self.output.unlink(missing_ok=True)
        team.load_extension("review_settings").save(self.runtime, {
            "mode": "manual", "model": "manual-dead",
            "council": {"enabled": False, "selectionMode": "auto", "seatCount": 3, "trigger": "immediate", "passRule": "majority", "seats": []},
        })
        router = team.load_router()
        config_dir = self.runtime / "codex-home"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "config.toml").write_text('model_provider = "local"\n', encoding="utf-8")
        policy = {
            "roles": [
                {"id": "fast_worker", "minimumContext": 64000, "requireText": True, "requireTools": True, "preferredModels": ["impl-a"]},
                {"id": "coding_reviewer", "minimumContext": 64000, "requireText": True, "requireTools": True, "preferredModels": ["manual-dead", "backup-reviewer"]},
            ],
            "negativePatterns": [],
        }
        models_raw = router.normalize_model_items([
            {"id": name, "context_window": 256000, "supports_tools": True, "input_modalities": ["text"]}
            for name in ("impl-a", "manual-dead", "backup-reviewer")
        ], source="local")
        settings_obj = router.ApiSettings(provider="local", base_url="http://127.0.0.1:1/v1", wire_api="responses")

        def fake_req(cfg, path, *, payload=None, timeout=120):
            m = payload["model"]
            if m == "impl-a":
                return {"model": m, "output_text": json.dumps({"summary": "ok", "files": [{"path": "feature.py", "content": "RESULT = 1\n"}]})}
            if m == "manual-dead":
                raise router.ApiRequestError("timed out", status=None, network_timeout=True)
            if m == "backup-reviewer":
                return {"model": m, "output_text": json.dumps({"approved": True, "findings": []})}
            raise AssertionError(f"unexpected model: {m}")

        plan_manual = copy.deepcopy(self.plan)
        plan_manual["taskId"] = "manual-rev-fallback"
        state_manual = self.project / ".task" / "manual-rev-fallback" / "team.json"
        with (
            patch.object(router, "load_api_settings", return_value=settings_obj),
            patch.object(router, "load_catalog", return_value=models_raw),
            patch.object(router, "fetch_live_models", return_value=models_raw),
            patch.object(router, "load_policy", return_value=policy),
            patch.object(router, "request_json", side_effect=fake_req),
        ):
            res = team.execute_team(plan_manual, state_manual, max_requests=8)
        self.assertEqual(res["status"], "completed")
        rev = res["tasks"]["review"]
        self.assertEqual(rev["selected"]["model"], "backup-reviewer")
        self.assertEqual(rev["selected"]["selectionLabel"], "指定·降级")
        self.assertEqual([a["model"] for a in rev["attempts"]], ["manual-dead", "manual-dead", "backup-reviewer"])


if __name__ == "__main__":
    unittest.main()
