from __future__ import annotations

import copy
import sys
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/task-model-routing/scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
from codex_metadata import build_project_tree
from host_runtime import merge_host_state


def base():
    return {"counts": dict(active=0, native=0, api=0, muse=0, waiting=0, unknown=0, activeProjects=0, activeTurns=0),
            "agents": [], "activeTurnDetails": [], "projects": [], "projectTree": [],
            "components": {"native": {}}, "coverage": {}}


def feed(harness="codex", status="connected"):
    return {"harness": harness, "status": status, "observedAt": "2026-12-03T05:00:00Z",
            "expiresAt": "2026-12-03T05:00:12Z", "complete": False, "scope": "recent", "omittedAgents": 0,
            "projects": [{"id": "P", "name": "侧栏项目名", "path": "C:/workspace/project"}],
            "threads": [{"id": "root", "projectId": "P", "title": "当前聊天", "status": "active", "model": "configured",
                         "modelSource": "persistent-metadata"},
                        {"id": "child", "projectId": "P", "parentThreadId": "root", "agentName": "实现成员",
                         "status": "active", "model": "worker"}]}


class HostRuntimeTest(unittest.TestCase):
    def test_no_feed_does_not_claim_connected_or_change_counts(self):
        data = base()
        self.assertEqual(merge_host_state(data, [])["nativeSync"]["status"], "unavailable")
        self.assertEqual(data["counts"]["activeProjects"], 0)

    def test_controller_project_survives_unrelated_host_count_recomputation(self):
        data = base()
        data["teamRuns"] = [{"taskId": "build", "project": "C:/team-project", "status": "working"}]
        result = merge_host_state(data, [feed(status="stale")])
        self.assertEqual(result["counts"]["activeProjects"], 1)
        self.assertEqual(result["counts"]["activeTurns"], 1)
        self.assertEqual(result["counts"]["active"], 0)
        team = next(project for project in result["projectTree"] if project.get("harness") == "coding-hub")
        self.assertEqual(team["chats"][0]["title"], "团队流程 · build")

    def test_controller_reuses_only_the_runtime_api_task_chat_on_a_shared_path(self):
        data = base()
        path, session_id = "C:/team-project", "task:build"
        api_agent = {"source": "api", "agentId": "implementer", "taskId": "build--implementer",
                     "project": path, "status": "working"}
        native_metadata = {"threads": [{"id": session_id, "title": "原生聊天", "cwd": path, "updated_at_ms": 100}]}
        data["projectTree"] = build_project_tree(metadata=native_metadata)["tree"]
        data["projectTree"].append({"id": "workbuddy:P", "name": "WorkBuddy 项目", "harness": "workbuddy",
                                    "source": "host", "path": path, "chats": [
                                        {"sessionId": session_id, "harness": "workbuddy", "source": "host",
                                         "title": "WorkBuddy 聊天", "agents": [], "totalAgents": 0}
                                    ]})
        data["projectTree"].extend(build_project_tree(metadata={}, runtime_agents=[api_agent])["tree"])
        data["agents"] = [api_agent]
        data["teamRuns"] = [{"taskId": "build", "project": path, "status": "working"}]

        result = merge_host_state(data, [])

        self.assertEqual(len(result["projectTree"]), 3)
        self.assertTrue(all(len(project["chats"]) == 1 for project in result["projectTree"]))
        chats = {project.get("harness", "codex"): project["chats"][0] for project in result["projectTree"]}
        self.assertEqual(chats["codex"]["title"], "原生聊天")
        self.assertEqual(chats["workbuddy"]["title"], "WorkBuddy 聊天")
        self.assertEqual(chats["coding-hub"]["title"], "团队流程 · build")
        self.assertEqual(chats["coding-hub"]["totalAgents"], 1)
        self.assertEqual([a["agentId"] for a in chats["coding-hub"]["agents"]], ["implementer"])
        self.assertEqual(result["counts"]["activeProjects"], 1)
        self.assertEqual(result["counts"]["activeTurns"], 1)

    def test_controller_with_an_api_task_has_one_project_chat_and_child(self):
        data = base()
        path = "C:/team-project"
        api_agent = {"source": "api", "agentId": "implementer", "taskId": "build--implementer",
                     "project": path, "status": "working"}
        data["projectTree"] = build_project_tree(metadata={}, runtime_agents=[api_agent])["tree"]
        data["agents"] = [api_agent]
        data["teamRuns"] = [{"taskId": "build", "project": path, "status": "working"}]

        result = merge_host_state(data, [])

        self.assertEqual(len(result["projectTree"]), 1)
        project = result["projectTree"][0]
        self.assertEqual(project["harness"], "coding-hub")
        self.assertEqual(len(project["chats"]), 1)
        chat = project["chats"][0]
        self.assertEqual(chat["sessionId"], "task:build")
        self.assertEqual([a["agentId"] for a in chat["agents"]], ["implementer"])
        self.assertEqual(result["counts"]["api"], 1)

    def test_controller_project_id_collision_does_not_use_the_codex_project(self):
        path = "C:/team-project"
        team_runs = [{"taskId": "build", "project": path, "status": "working"}]
        generated = merge_host_state({**base(), "teamRuns": team_runs}, [])
        project_id = generated["projectTree"][0]["id"]
        codex = feed()
        codex["projects"] = [{"id": project_id, "name": "Codex 项目", "path": path}]
        codex["threads"] = [{"id": "task:build", "projectId": project_id, "title": "Codex 聊天", "status": "idle"}]
        data = merge_host_state(base(), [codex])
        data["teamRuns"] = team_runs

        result = merge_host_state(data, [])

        projects = {project["harness"]: project for project in result["projectTree"]}
        self.assertEqual(set(projects), {"codex", "coding-hub"})
        self.assertEqual({project["id"] for project in projects.values()}, {project_id})
        self.assertEqual([c["title"] for c in projects["codex"]["chats"]], ["Codex 聊天"])
        self.assertEqual([c["title"] for c in projects["coding-hub"]["chats"]], ["团队流程 · build"])

    def test_active_root_and_child_names_models_and_separate_counts(self):
        data = merge_host_state(base(), [feed()])
        self.assertEqual(data["counts"]["activeProjects"], 1)
        self.assertEqual(data["counts"]["activeTurns"], 1)
        self.assertEqual(data["counts"]["active"], 1)
        self.assertEqual(data["counts"]["native"], 1)
        self.assertEqual(data["projectTree"][0]["name"], "侧栏项目名")
        chat = data["projectTree"][0]["chats"][0]
        self.assertEqual(chat["title"], "当前聊天")
        self.assertEqual(chat["modelSource"], "persistent-metadata")
        self.assertEqual(chat["agents"][0]["agentName"], "实现成员")
        self.assertEqual(chat["agents"][0]["harnessName"], "Codex")
        self.assertEqual(data["projects"][0]["activeTurns"], 1)

    def test_stale_and_idle_never_count_as_active(self):
        for state in ("stale", "connected"):
            with self.subTest(state=state):
                fixture = feed(status=state)
                if state == "connected":
                    for thread in fixture["threads"]:
                        thread["status"] = "idle"
                data = merge_host_state(base(), [fixture])
                self.assertEqual(data["counts"]["active"], 0)
                self.assertEqual(data["counts"]["activeProjects"], 0)
                self.assertEqual(data["counts"]["activeTurns"], 0)
                if state == "stale":
                    self.assertEqual(data["counts"]["unknown"], 1)
                    self.assertEqual(data["agents"][0]["status"], "unknown")

    def test_nonfresh_feeds_reuse_existing_chat_and_preserve_newer_event(self):
        for status in ("stale", "unavailable"):
            with self.subTest(status=status):
                heartbeat = "2026-12-03T05:00:10Z"
                data = base()
                data["agents"] = [
                    {"source": "native", "harness": "codex", "agentId": "child",
                     "sessionId": "chat", "taskId": "chat", "status": "working",
                     "project": "C:/new", "projectId": "NEW", "stateSource": "runtime-lease",
                     "heartbeatAt": heartbeat}
                ]
                data["activeTurnDetails"] = [
                    {"sessionId": "chat", "status": "working", "project": "C:/new",
                     "projectId": "NEW", "stateSource": "runtime-lease", "heartbeatAt": heartbeat}
                ]
                data["projectTree"] = [
                    {"id": "NEW", "name": "new", "path": "C:/new", "harness": "codex",
                     "chats": [
                         {"sessionId": "chat", "title": "new", "status": "working",
                          "stateSource": "runtime-lease", "heartbeatAt": heartbeat,
                          "agents": [
                              {"agentId": "child", "harness": "codex", "status": "working",
                               "stateSource": "runtime-lease", "heartbeatAt": heartbeat}
                          ], "totalAgents": 1}
                     ]}
                ]
                fixture = feed(status=status)
                if status == "unavailable":
                    fixture["availability"] = "not-running"
                fixture["projects"] = [{"id": "OLD", "name": "old", "path": "C:/old"}]
                fixture["threads"] = [
                    {"id": "chat", "projectId": "OLD", "status": "unknown"},
                    {"id": "child", "projectId": "OLD", "parentThreadId": "chat",
                     "status": "unknown"}
                ]

                result = merge_host_state(data, [fixture])
                matching_projects = [
                    project["id"] for project in result["projectTree"]
                    if any(chat["sessionId"] == "chat" for chat in project["chats"])
                ]
                self.assertEqual(matching_projects, ["NEW"])
                chat = next(
                    chat for project in result["projectTree"]
                    for chat in project["chats"] if chat["sessionId"] == "chat"
                )
                self.assertEqual(chat["title"], "new")
                self.assertEqual(chat["status"], "working")
                self.assertEqual(chat["agents"][0]["status"], "working")
                self.assertEqual(result["agents"][0]["status"], "working")
                self.assertEqual(result["agents"][0]["project"], "C:/new")
                self.assertEqual(result["agents"][0]["projectId"], "NEW")
                self.assertEqual(result["counts"]["active"], 1)
                self.assertEqual(result["counts"]["unknown"], 0)
                self.assertEqual(result["counts"]["activeProjects"], 1)
                self.assertEqual(result["counts"]["activeTurns"], 1)

    def test_nonfresh_child_does_not_reclassify_an_independent_chat_or_turn(self):
        for status in ("stale", "unavailable"):
            with self.subTest(status=status):
                data = base()
                path = "C:/workspace/project"
                lease = {"sessionId": "child", "status": "working", "stateSource": "runtime-lease",
                         "heartbeatAt": "2026-12-03T05:00:10Z"}
                data["activeTurnDetails"] = [{**lease, "project": path, "projectId": "P"}]
                data["projectTree"] = [{"id": "P", "name": "当前项目", "path": path, "harness": "codex",
                                        "chats": [{**lease, "title": "当前独立聊天", "agents": [], "totalAgents": 0}]}]
                fixture = feed(status=status)
                fixture["threads"] = [fixture["threads"][1]]

                result = merge_host_state(data, [fixture])

                chats = result["projectTree"][0]["chats"]
                self.assertEqual([(c["sessionId"], c["status"]) for c in chats], [("child", "working")])
                self.assertEqual(result["activeTurnDetails"], [{**lease, "project": path, "projectId": "P"}])
                self.assertEqual(result["agents"], [])

    def test_nonfresh_child_reuses_the_current_parent_and_runtime_association(self):
        for status in ("stale", "unavailable"):
            with self.subTest(status=status):
                data = base()
                path = "C:/current"
                lease = {"agentId": "child", "source": "native", "harness": "codex", "status": "working",
                         "stateSource": "runtime-lease", "heartbeatAt": "2026-12-03T05:00:10Z"}
                runtime = {**lease, "sessionId": "current-parent", "taskId": "current-parent", "project": path,
                           "projectId": "CURRENT"}
                data["agents"] = [runtime.copy()]
                data["projectTree"] = [{"id": "CURRENT", "name": "当前项目", "path": path, "harness": "codex",
                                        "chats": [{"sessionId": "current-parent", "title": "当前父聊天",
                                                   "agents": [{**lease, "parentSessionId": "current-parent"}],
                                                   "totalAgents": 1}]}]
                fixture = feed(status=status)
                fixture["threads"] = [fixture["threads"][1]]

                result = merge_host_state(data, [fixture])

                chats = [c for p in result["projectTree"] for c in p["chats"]]
                self.assertEqual([c["sessionId"] for c in chats], ["current-parent"])
                self.assertEqual(chats[0]["agents"], [{**lease, "parentSessionId": "current-parent"}])
                self.assertEqual(result["agents"], [runtime])
                self.assertEqual(result["counts"]["native"], 1)

    def test_nonfresh_child_reuses_a_known_parent_even_if_display_capped(self):
        data = base()
        parent = {"sessionId": "current-parent", "agents": [], "totalAgents": 5, "_knownAgentIds": ["child"]}
        data["projectTree"] = [{"id": "CURRENT", "name": "当前项目", "path": "C:/current", "chats": [parent]}]
        fixture = feed(status="stale")
        fixture["threads"] = [fixture["threads"][1]]

        result = merge_host_state(data, [fixture])

        self.assertEqual([c["sessionId"] for p in result["projectTree"] for c in p["chats"]], ["current-parent"])
        self.assertEqual(parent["totalAgents"], 5)
        self.assertEqual([(a["agentId"], a["status"]) for a in parent["agents"]], [("child", "unknown")])

    def test_nonfresh_child_with_runtime_only_does_not_build_an_old_parent(self):
        data = base()
        runtime = {"source": "native", "agentId": "child", "sessionId": "current-parent", "status": "working",
                   "heartbeatAt": "2026-12-03T05:00:10Z", "project": "C:/current"}
        data["agents"] = [runtime.copy()]
        fixture = feed(status="unavailable")
        fixture["threads"] = [fixture["threads"][1]]

        result = merge_host_state(data, [fixture])

        self.assertFalse(any(project["chats"] for project in result["projectTree"]))
        self.assertEqual(result["agents"], [runtime])
        self.assertEqual(result["counts"]["native"], 1)

    def test_native_idle_requires_complete_coverage_and_known_thread_status(self):
        for complete, omitted, root_status, child_status, expected in (
            (False, 2, "idle", "idle", "unknown"),
            (False, 0, "idle", "idle", "unknown"),
            (None, 0, "idle", "idle", "unknown"),
            (True, 0, "unknown", "idle", "unknown"),
            (True, 0, "idle", "unknown", "unknown"),
            (True, 0, "idle", "idle", "idle"),
            (False, 2, "active", "unknown", "running"),
            (False, 2, "idle", "active", "running"),
        ):
            with self.subTest(complete=complete, omitted=omitted, root=root_status, child=child_status):
                fixture = feed()
                if complete is None:
                    fixture.pop("complete")
                else:
                    fixture["complete"] = complete
                fixture["omittedAgents"] = omitted
                fixture["threads"][0]["status"] = root_status
                fixture["threads"][1]["status"] = child_status

                result = merge_host_state(base(), [fixture])

                self.assertEqual(result["components"]["native"]["runtimeStatus"], expected)

    def test_distinct_host_projects_with_same_path_keep_their_names(self):
        fixture = feed()
        fixture["projects"].append({"id": "P2", "name": "独立项目二", "path": fixture["projects"][0]["path"]})
        fixture["threads"].append({"id": "root2", "projectId": "P2", "title": "另一个聊天", "status": "active"})
        result = merge_host_state(base(), [fixture])
        self.assertEqual({p["id"] for p in result["projectTree"]}, {"P", "P2"})
        self.assertEqual({p["name"] for p in result["projectTree"]}, {"侧栏项目名", "独立项目二"})
        self.assertEqual(result["counts"]["activeProjects"], 1)

    def test_independent_harness_ids_and_project_names_are_not_mixed(self):
        codex, other = feed(), feed("workbuddy")
        other["projects"][0].update(name="另一个软件项目", path="C:/workspace/other")
        data = merge_host_state(base(), [codex, other])
        self.assertEqual(data["counts"]["activeProjects"], 2)
        self.assertEqual(data["counts"]["active"], 2)
        self.assertEqual({p["name"] for p in data["projectTree"]}, {"侧栏项目名", "另一个软件项目"})
        self.assertEqual(len(data["activeTurnDetails"]), 2)

    def test_metadata_chat_moves_with_explicit_host_assignment_and_cap_total_is_preserved(self):
        data = base()
        data["projectTree"] = [{"id": "old", "name": "旧项目", "path": "C:/old", "chats": [
            {"sessionId": "root", "title": "旧标题", "agents": [], "totalAgents": 25, "agentsTruncated": True,
             "_knownAgentIds": ["child"]}]}]
        merged = merge_host_state(data, [feed()])
        chats = [c for p in merged["projectTree"] for c in p["chats"] if c["sessionId"] == "root"]
        self.assertEqual(len(chats), 1)
        self.assertEqual(chats[0]["totalAgents"], 25)
        self.assertNotIn("_knownAgentIds", chats[0])

    def test_native_hook_path_and_host_uuid_are_counted_once(self):
        data = base()
        data["agents"] = [{"source": "native", "harness": "codex", "agentId": "/root/worker", "sessionId": "root",
                           "status": "working", "project": "C:/workspace/project", "actualModel": "event-model"}]
        data["projectTree"] = [{"id": "P", "name": "old", "path": "C:/workspace/project", "chats": [
            {"sessionId": "root", "title": "old", "totalAgents": 1, "agents": [
                {"agentId": "child", "agentPath": "/root/worker", "parentSessionId": "root", "source": "native"}]}]}]
        merged = merge_host_state(data, [feed()])
        self.assertEqual(merged["counts"]["active"], 1)
        self.assertEqual(len(merged["agents"]), 1)
        self.assertEqual(merged["agents"][0]["actualModel"], "event-model")

    def test_project_id_counts_without_directory_and_migration_updates_runtime(self):
        fixture = feed("workbuddy")
        fixture["projects"][0]["path"] = ""
        fixture["threads"][0]["status"] = "idle"
        result = merge_host_state(base(), [fixture])
        self.assertEqual(result["counts"]["activeProjects"], 1)
        self.assertEqual(result["agents"][0]["projectId"], "workbuddy:P")
        data = base()
        data["agents"] = [{"source": "native", "agentId": "child", "status": "working", "project": "C:/old"}]
        data["projectTree"] = [{"id": "P", "name": "old", "path": "C:/old", "chats": []}]
        result = merge_host_state(data, [feed()])
        self.assertEqual(result["counts"]["activeProjects"], 1)
        self.assertEqual(result["agents"][0]["project"], "C:/workspace/project")
        self.assertEqual(result["projectTree"][0]["path"], "C:/workspace/project")

    def test_host_status_replaces_all_older_turns_and_expires_them(self):
        for state, host_status, expected in (("connected", "active", 1), ("connected", "idle", 0), ("stale", "active", 0)):
            data = base()
            data["activeTurnDetails"] = [{"sessionId": "root", "turnId": turn, "status": "working", "project": "C:/old"}
                                         for turn in ("first", "second")]
            fixture = feed(status=state)
            fixture["threads"] = [dict(fixture["threads"][0], status=host_status)]
            self.assertEqual(merge_host_state(data, [fixture])["counts"]["activeTurns"], expected)

    def test_anonymous_path_fallback_is_claimed_once_and_orphans_are_not_projects(self):
        fixture = feed()
        fixture["projects"].append({"id": "P2", "name": "two", "path": fixture["projects"][0]["path"]})
        data = base()
        data["projectTree"] = [{"id": None, "name": "legacy", "path": fixture["projects"][0]["path"], "chats": []}]
        result = merge_host_state(data, [fixture])
        self.assertEqual({p["id"] for p in result["projectTree"]}, {"P", "P2"})
        fixture = feed("workbuddy")
        fixture["projects"] = []
        fixture["threads"] = [{"id": "orphan", "status": "active"}]
        result = merge_host_state(base(), [fixture])
        self.assertEqual(result["counts"]["activeProjects"], 0)
        self.assertEqual(result["counts"]["activeTurns"], 1)

    def test_stale_project_does_not_claim_anonymous_node_before_the_fresh_id(self):
        data = base()
        path = "C:/workspace/project"
        chat = {"sessionId": "root", "title": "当前聊天", "agents": [], "totalAgents": 0}
        anonymous = {"id": None, "name": "当前项目", "path": path, "chats": [chat]}
        data["projectTree"] = [anonymous]
        stale = feed(status="stale")
        stale["projects"] = [{"id": "A", "name": "旧项目", "path": path}]
        stale["threads"] = [dict(stale["threads"][0], projectId="A")]

        result = merge_host_state(data, [stale])

        self.assertIsNone(anonymous["id"])
        self.assertEqual(anonymous["chats"], [chat])
        recent = feed()
        recent["projects"] = [{"id": "B", "name": "当前项目", "path": path}]
        recent["threads"] = [dict(recent["threads"][0], projectId="B")]

        result = merge_host_state(result, [recent])

        self.assertEqual(anonymous["id"], "B")
        self.assertEqual([p["id"] for p in result["projectTree"] if p["chats"]], ["B"])
        self.assertIs(anonymous["chats"][0], chat)

    def test_child_reclassification_and_reparenting_remove_old_roles(self):
        data = base()
        old_agent = {"agentId": "child", "source": "native", "parentSessionId": "old"}
        data["projectTree"] = [{"id": "P", "name": "old", "path": "C:/old", "chats": [
            {"sessionId": "old", "title": "旧父", "agents": [old_agent], "totalAgents": 1},
            {"sessionId": "child", "title": "误作父聊天", "agents": [], "totalAgents": 0}]}]
        data["activeTurnDetails"] = [{"sessionId": "child", "status": "working"}]
        data["agents"] = [{"agentId": "child", "source": "native", "status": "working", "sessionId": "old", "taskId": "old"}]
        result = merge_host_state(data, [feed()])
        chats = [c for p in result["projectTree"] for c in p["chats"]]
        self.assertNotIn("child", {c["sessionId"] for c in chats})
        appearances = [(c["sessionId"], a) for c in chats for a in c["agents"] if a["agentId"] == "child"]
        self.assertEqual(len(appearances), 1)
        self.assertEqual(appearances[0][0], "root")
        self.assertEqual(result["agents"][0]["sessionId"], "root")
        self.assertEqual(result["counts"]["activeTurns"], 1)

    def test_root_promotion_retires_child_and_survives_stale_root_or_child(self):
        for stale_reports_child in (False, True):
            with self.subTest(stale_reports_child=stale_reports_child):
                initial = feed()
                data = merge_host_state(base(), [initial])
                fresh = feed()
                fresh["observedAt"] = "2026-12-03T05:00:05Z"
                fresh["threads"][0]["status"] = "idle"
                fresh["threads"][1].pop("parentThreadId")

                result = merge_host_state(data, [fresh])

                project = result["projectTree"][0]
                self.assertEqual(result["agents"], [])
                self.assertEqual({c["sessionId"]: c["totalAgents"] for c in project["chats"]}, {"root": 0, "child": 0})
                self.assertEqual([t["sessionId"] for t in result["activeTurnDetails"]], ["child"])
                stale = feed(status="stale")
                stale["threads"] = [stale["threads"][1]]
                if not stale_reports_child:
                    stale["threads"][0].pop("parentThreadId")

                result = merge_host_state(result, [stale])

                self.assertEqual(result["counts"]["activeTurns"], 1)
                self.assertEqual(result["counts"]["native"], 0)
                chats = {c["sessionId"]: c for c in project["chats"]}
                self.assertEqual(chats["root"]["agents"], [])
                self.assertEqual(chats["child"]["status"], "active")
                self.assertEqual(chats["child"]["stateSource"], "host-snapshot")

    def test_root_promotion_retires_old_alias_and_preserves_newer_root_turn(self):
        data = base()
        path = "C:/workspace/project"
        old = {"source": "native", "agentId": "/root/worker", "sessionId": "root", "status": "working",
               "heartbeatAt": "2026-12-03T04:59:55Z", "project": path}
        api = {"source": "api", "agentId": "child", "status": "working", "project": path}
        data["agents"] = [old, api]
        parent = {"sessionId": "root", "totalAgents": 9, "_knownAgentIds": ["child"], "agents": [
            {"agentId": "child", "agentPath": "/root/worker", "source": "native"}, api.copy(),
        ]}
        data["projectTree"] = [{"id": "P", "name": "原项目", "path": path, "chats": [parent]}]
        turn = {"sessionId": "child", "status": "working", "project": path,
                "heartbeatAt": "2026-12-03T05:00:10Z", "actualModel": "event-model"}
        data["activeTurnDetails"] = [turn]
        fresh = feed()
        fresh["threads"] = [dict(fresh["threads"][1], status="idle")]
        fresh["threads"][0].pop("parentThreadId")

        result = merge_host_state(data, [fresh])

        self.assertEqual(result["agents"], [api])
        self.assertEqual(result["activeTurnDetails"], [turn])
        self.assertEqual(parent["totalAgents"], 8)
        self.assertEqual(parent["agents"], [api])
        promoted = next(c for c in result["projectTree"][0]["chats"] if c["sessionId"] == "child")
        self.assertEqual(promoted["status"], "working")
        self.assertEqual(promoted["actualModel"], "event-model")

    def test_root_promotion_waits_for_a_newer_child_runtime_event(self):
        data = merge_host_state(base(), [feed()])
        child = data["agents"][0]
        child.update(status="working", stateSource="runtime-lease", heartbeatAt="2026-12-03T05:00:10Z")
        recent = feed()
        recent["observedAt"] = "2026-12-03T05:00:05Z"
        recent["threads"] = [dict(recent["threads"][1], status="active")]
        recent["threads"][0].pop("parentThreadId")

        result = merge_host_state(data, [recent])

        self.assertEqual([c["sessionId"] for c in result["projectTree"][0]["chats"]], ["root"])
        self.assertEqual(result["agents"], [child])
        self.assertEqual(child["sessionId"], "root")
        self.assertEqual([t["sessionId"] for t in result["activeTurnDetails"]], ["root"])

        recent["observedAt"] = "2026-12-03T05:00:11Z"
        result = merge_host_state(result, [recent])

        self.assertEqual(result["agents"], [])
        self.assertIn("child", [c["sessionId"] for c in result["projectTree"][0]["chats"]])

    def test_antigravity_turn_stays_under_antigravity_node_even_when_codex_shares_path(self):
        path = "C:/workspace/shared"
        native_metadata = {
            "local_projects": {"codex-proj": {"name": "Codex 项目", "rootPaths": [path]}},
            "threads": [{"id": "codex-old", "title": "Codex 旧聊天", "cwd": path, "updated_at_ms": 10}],
        }
        antigravity_turn = {
            "sessionId": "ag-conv-1234",
            "turnId": "ag-1",
            "project": path,
            "model": "gemini-4-hydrogen-xhigh",
            "actualModel": "gemini-4-hydrogen-xhigh",
            "routeSource": "antigravity-host",
            "harness": "antigravity",
            "harnessName": "Antigravity",
            "status": "working",
            "heartbeatAt": "2026-12-03T05:00:20Z",
        }
        data = base()
        data["projectTree"] = build_project_tree(metadata=native_metadata, runtime_turns=[antigravity_turn])["tree"]
        data["activeTurnDetails"] = [antigravity_turn]
        codex_feed = {
            "harness": "codex", "status": "stale",
            "observedAt": "2026-12-03T05:00:00Z", "expiresAt": "2026-12-03T05:00:12Z",
            "projects": [{"id": "codex-proj", "name": "Codex 项目", "path": path}],
            "threads": [{"id": "codex-old", "projectId": "codex-proj", "title": "Codex 旧聊天", "status": "idle"}],
        }
        ag_feed = {
            "harness": "antigravity", "status": "stale",
            "observedAt": "2026-12-03T05:00:00Z", "expiresAt": "2026-12-03T05:00:12Z",
            "projects": [{"id": "ag-proj", "name": "Antigravity 项目", "path": path}],
            "threads": [{"id": "ag-conv-1234", "projectId": "ag-proj", "title": "Antigravity ag-conv-", "status": "working"}],
        }

        result = merge_host_state(data, [codex_feed, ag_feed])

        by_harness = {p.get("harness"): p for p in result["projectTree"]}
        self.assertEqual(set(by_harness), {"codex", "antigravity"})
        self.assertEqual([c["sessionId"] for c in by_harness["codex"]["chats"]], ["codex-old"])
        self.assertNotIn("ag-conv-1234", [c["sessionId"] for c in by_harness["codex"]["chats"]])
        ag_node = by_harness["antigravity"]
        self.assertEqual(ag_node["id"], "antigravity:ag-proj")
        self.assertEqual(ag_node["harnessName"], "Antigravity")
        self.assertEqual(len(ag_node["chats"]), 1)
        self.assertEqual(ag_node["chats"][0]["status"], "working")
        self.assertEqual(ag_node["chats"][0]["harness"], "antigravity")


if __name__ == "__main__":
    unittest.main()
