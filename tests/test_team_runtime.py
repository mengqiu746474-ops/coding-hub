from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock


SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "task-model-routing" / "scripts"


def load_runtime():
    spec = importlib.util.spec_from_file_location("_coding_hub_runtime_test", SCRIPTS / "team_runtime.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_runner():
    spec = importlib.util.spec_from_file_location(
        "_coding_hub_team_runner_quality_gate_test", SCRIPTS / "team-runner.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TeamRuntimeTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.enterContext(mock.patch.dict(os.environ, CODING_HUB_STATE_DIR=str(self.root / "state"), CODEX_HOME=str(self.root / "codex-home")))
        self.runtime = load_runtime()
        self.enterContext(
            mock.patch.object(
                self.runtime.tempfile,
                "gettempdir",
                return_value=str(self.root / "system-temp"),
            )
        )
        self.project = self.root / "project"
        self.project.mkdir()

    def db(self):
        return sqlite3.connect(self.runtime.database_path())

    def test_register_project_requires_absolute_existing_directory(self):
        with self.assertRaises(ValueError):
            self.runtime.register_project("relative/path")
        with self.assertRaises(ValueError):
            self.runtime.register_project(self.root / "missing")

    def test_register_project_merges_routes_and_dedups_path(self):
        self.runtime.register_project(self.project, route="team")
        self.runtime.register_project(str(self.project), route="muse")
        self.runtime.register_project(self.project, route="team")
        snapshot = self.runtime.snapshot()
        self.assertEqual(len(snapshot["projects"]), 1)
        self.assertEqual(set(snapshot["projects"][0]["routes"]), {"team", "muse"})

    def test_terminal_activity_is_removed_unknown_is_kept(self):
        with self.runtime.activity(source="api", agent_id="a1", model="m", project=self.project, status="working"):
            pass
        self.assertEqual(self.runtime.snapshot()["counts"]["active"], 0)

        with self.runtime.activity(source="muse", agent_id="t1", project=self.project, status="waiting") as lease:
            lease.outcome = "unknown"
        state = self.runtime.snapshot()
        self.assertEqual(state["counts"]["unknown"], 1)
        self.assertEqual(state["counts"]["active"], 0)

    def test_component_readiness_does_not_imply_a_running_task(self):
        components = self.runtime.snapshot()["components"]
        self.assertEqual(components["team"]["capability"], "available")
        self.assertEqual(components["team"]["runtimeStatus"], "not-observed")
        with self.runtime.activity(source="team", agent_id="controller", project=self.project):
            state = self.runtime.snapshot()["components"]["team"]
            self.assertEqual((state["runtimeStatus"], state["activeAgents"]), ("running", 1))
        state = self.runtime.snapshot()["components"]["team"]
        self.assertEqual(state["runtimeStatus"], "idle")
        self.assertEqual(state["activeAgents"], 0)
        self.assertTrue(state["currentSession"])  # Recent telemetry is still observed.
        with self.runtime.activity(source="muse", agent_id="waiting-media", project=self.project, status="waiting") as lease:
            self.assertEqual(self.runtime.snapshot()["components"]["muse"]["runtimeStatus"], "waiting")
            lease.outcome = "unknown"
        self.assertEqual(self.runtime.snapshot()["components"]["muse"]["runtimeStatus"], "unknown")

    def test_controller_alone_is_an_active_project_without_a_child_agent(self):
        with self.runtime.activity(source="team", agent_id="flow", role="team-controller",
                                   task_id="flow-task", project=self.project):
            state = self.runtime.snapshot()
            self.assertEqual(state["counts"]["active"], 0)
            self.assertEqual(state["counts"]["activeProjects"], 1)
            self.assertEqual(state["counts"]["activeTurns"], 1)
            [project] = state["projectTree"]
            self.assertEqual(project["harness"], "coding-hub")
            self.assertEqual(project["chats"][0]["status"], "working")
            self.assertEqual(project["chats"][0]["agents"], [])

    def test_activity_records_failure_when_an_exception_leaves_the_context(self):
        with self.assertRaisesRegex(RuntimeError, "upstream request failed"):
            with self.runtime.activity(source="api", agent_id="failed-request", project=self.project):
                raise RuntimeError("upstream request failed")
        with self.runtime.activity(source="api", agent_id="successful-request", project=self.project):
            pass
        with closing(self.db()) as conn:
            rows = dict(conn.execute("SELECT agent_id,status FROM agents").fetchall())
            open_rows = conn.execute("SELECT COUNT(*) FROM agents WHERE ended_at IS NULL").fetchone()[0]
        self.assertEqual(rows, {"failed-request": "failed", "successful-request": "succeeded"})
        self.assertEqual(open_rows, 0)

    def test_activity_exception_preserves_an_explicit_outcome(self):
        for outcome in ("unknown", "interrupted", "cancelled"):
            with self.subTest(outcome=outcome):
                with self.assertRaisesRegex(RuntimeError, "request outcome uncertain"):
                    with self.runtime.activity(source="api", agent_id=outcome, project=self.project) as lease:
                        lease.outcome = outcome
                        raise RuntimeError("request outcome uncertain")
                with closing(self.db()) as conn:
                    row = conn.execute(
                        "SELECT status,ended_at FROM agents WHERE agent_id=?", (outcome,),
                    ).fetchone()
                self.assertEqual(row[0], outcome)
                self.assertEqual(row[1] is None, outcome == "unknown")

    def test_activity_route_updates_keep_request_model_and_whitelist_metadata(self):
        with self.runtime.activity(
            source="api", agent_id="served-route", model="requested-model", project=self.project,
            requestedModel="requested-model", routeSource="user-request", selectionLabel="user-specified",
        ) as lease:
            lease.update_route(actualModel="served-model", prompt="must-not-be-stored", token="secret")
            [current] = self.runtime.snapshot()["agents"]
            self.assertEqual(current["model"], "requested-model")
            self.assertEqual(current["requestedModel"], "requested-model")
            self.assertEqual(current["actualModel"], "served-model")
        with closing(self.db()) as conn:
            row = conn.execute(
                "SELECT model,status,metadata_json FROM agents WHERE agent_id='served-route'",
            ).fetchone()
        self.assertEqual(row[0:2], ("requested-model", "succeeded"))
        self.assertEqual(json.loads(row[2]), {
            "requestedModel": "requested-model", "actualModel": "served-model",
            "routeSource": "user-request", "selectionLabel": "user-specified",
        })

    def test_activity_route_update_database_failure_is_best_effort(self):
        with self.runtime.activity(source="api", agent_id="route-error", project=self.project) as lease:
            with mock.patch.object(self.runtime, "_connect", side_effect=OSError("telemetry unavailable")):
                lease.update_route(actualModel="served-model")
            self.assertEqual(lease.routing["actualModel"], "served-model")
        with closing(self.db()) as conn:
            status = conn.execute("SELECT status FROM agents WHERE agent_id='route-error'").fetchone()[0]
        self.assertEqual(status, "succeeded")

    def test_waiting_is_not_active_and_is_replaced_on_resume(self):
        first = self.runtime.activity(source="muse", agent_id="t1", project=self.project, status="waiting")
        with first as lease:
            lease.outcome = "unknown"
        self.assertEqual(self.runtime.snapshot()["counts"]["unknown"], 1)
        with self.runtime.activity(source="muse", agent_id="t1", project=self.project, status="waiting"):
            pass
        self.assertEqual(self.runtime.snapshot()["counts"]["unknown"], 0)

    def test_expired_lease_becomes_unknown_and_pid_reuse_is_not_active(self):
        with mock.patch.object(self.runtime, "DEFAULT_LEASE_SECONDS", 0.0):
            with self.runtime.activity(source="api", agent_id="a1", model="m", project=self.project):
                pass
        # Force an open row with a stale lease and a different process identity.
        conn = self.db()
        conn.execute(
            "UPDATE agents SET ended_at=NULL, expires_at=0, status='working' WHERE agent_id='a1'"
        )
        conn.commit()
        conn.close()
        state = self.runtime.snapshot()
        self.assertEqual(state["counts"]["active"], 0)
        self.assertEqual(state["counts"]["unknown"], 1)

    def test_native_events_track_subagent_project_and_model(self):
        self.runtime.native_event({
            "hook_event_name": "SubagentStart",
            "agent_id": "sub1",
            "model": "gpt-x",
            "cwd": str(self.project),
            "permission_mode": "workspace-write",
        })
        self.runtime.native_event({
            "hook_event_name": "PreModelRequest",
            "agent_id": "sub1",
            "model": "gpt-y",
            "cwd": str(self.project),
        })
        state = self.runtime.snapshot()
        self.assertEqual(state["counts"]["native"], 1)
        [agent] = state["agents"]
        self.assertEqual(agent["agentId"], "sub1")
        self.assertEqual(agent["model"], "gpt-y")
        self.assertEqual(agent["project"], str(self.project))
        self.assertEqual(state["projects"][0]["path"], str(self.project))
        self.assertTrue(state["coverage"]["native"])
        self.runtime.native_event({"hook_event_name": "SubagentStop", "agent_id": "sub1", "status": "completed"})
        self.assertEqual(self.runtime.snapshot()["counts"]["active"], 0)

    def test_native_top_level_request_registers_session_turn_and_project(self):
        self.runtime.native_event({
            "hook_event_name": "UserPromptSubmit",
            "session_id": "session-1",
            "turn_id": "turn-1",
            "model": "gpt-x",
            "cwd": str(self.project),
        })
        state = self.runtime.snapshot()
        self.assertEqual(state["activeProjects"], 1)
        self.assertEqual(state["activeTurns"], 1)
        self.assertEqual(state["counts"]["activeProjects"], 1)
        self.assertEqual(state["counts"]["activeTurns"], 1)
        self.assertEqual(state["counts"]["native"], 0)
        self.assertEqual(state["agents"], [])
        [turn] = state["activeTurnDetails"]
        self.assertEqual(turn["sessionId"], "session-1")
        self.assertEqual(turn["turnId"], "turn-1")
        self.assertEqual(turn["project"], str(self.project))
        self.assertEqual(state["projects"][0]["routes"], ["native"])
        self.assertTrue(state["coverage"]["native"])

    def test_native_invalid_cwd_does_not_create_turn_or_subagent(self):
        self.runtime.native_event({
            "hook_event_name": "PreModelRequest",
            "session_id": "session-2",
            "turn_id": "turn-2",
            "cwd": "relative/path",
        })
        state = self.runtime.snapshot()
        self.assertEqual(state["counts"]["native"], 0)
        self.assertEqual(state["activeTurns"], 0)
        self.assertEqual(state["projects"], [])

    def test_native_lifecycle_ends_turns_and_session_children(self):
        common = {
            "session_id": "session-life",
            "turn_id": "turn-life",
            "cwd": str(self.project),
        }
        self.runtime.native_event({"hook_event_name": "UserPromptSubmit", **common})
        self.assertEqual(self.runtime.snapshot()["activeTurns"], 1)
        self.runtime.native_event({"hook_event_name": "Stop", **common})
        self.assertEqual(self.runtime.snapshot()["activeTurns"], 0)

        common["turn_id"] = "turn-interrupt"
        self.runtime.native_event({"hook_event_name": "UserPromptSubmit", **common})
        self.runtime.native_event({"hook_event_name": "Interrupt", **common})
        self.assertEqual(self.runtime.snapshot()["activeTurns"], 0)

        common["turn_id"] = "turn-session-end"
        self.runtime.native_event({"hook_event_name": "UserPromptSubmit", **common})
        self.runtime.native_event({
            "hook_event_name": "SubagentStart",
            **common,
            "agent_id": "child-life",
            "model": "model-child",
            "cwd": str(self.project),
        })
        self.assertEqual(self.runtime.snapshot()["counts"]["native"], 1)
        self.runtime.native_event({"hook_event_name": "SessionEnd", "session_id": "session-life"})
        state = self.runtime.snapshot()
        self.assertEqual(state["activeTurns"], 0)
        self.assertEqual(state["counts"]["native"], 0)

    def test_session_end_ends_every_turn_even_when_payload_names_one(self):
        for turn in ("turn-1", "turn-2"):
            self.runtime.native_event({
                "hook_event_name": "UserPromptSubmit",
                "session_id": "session-all",
                "turn_id": turn,
                "cwd": str(self.project),
            })
        self.assertEqual(self.runtime.snapshot()["activeTurns"], 2)

        self.runtime.native_event({
            "hook_event_name": "SessionEnd",
            "session_id": "session-all",
            "turn_id": "turn-1",
            "cwd": str(self.project),
        })

        self.assertEqual(self.runtime.snapshot()["activeTurns"], 0)
        with closing(self.db()) as conn:
            rows = conn.execute(
                """SELECT turn_id,status FROM active_turns
                   WHERE session_id='session-all' ORDER BY turn_id"""
            ).fetchall()
        self.assertEqual(rows, [("turn-1", "ended"), ("turn-2", "ended")])

    def test_parent_stop_converges_same_turn_children_to_succeeded(self):
        common = {
            "session_id": "session-stop",
            "turn_id": "turn-stop",
            "cwd": str(self.project),
        }
        self.runtime.native_event({"hook_event_name": "UserPromptSubmit", **common})
        self.runtime.native_event({
            "hook_event_name": "SubagentStart",
            **common,
            "agent_id": "child-stop",
            "model": "model-child",
        })

        self.runtime.native_event({"hook_event_name": "Stop", **common})

        state = self.runtime.snapshot()
        self.assertEqual(state["activeTurns"], 0)
        self.assertEqual(state["counts"]["native"], 0)
        with closing(self.db()) as conn:
            status = conn.execute(
                "SELECT status FROM agents WHERE agent_id='child-stop'"
            ).fetchone()[0]
        self.assertEqual(status, "succeeded")

    def test_parent_interrupt_converges_same_turn_children_to_interrupted(self):
        common = {
            "session_id": "session-interrupt",
            "turn_id": "turn-interrupt",
            "cwd": str(self.project),
        }
        self.runtime.native_event({"hook_event_name": "UserPromptSubmit", **common})
        self.runtime.native_event({
            "hook_event_name": "SubagentStart",
            **common,
            "agent_id": "child-interrupt",
            "model": "model-child",
        })

        self.runtime.native_event({"hook_event_name": "Interrupt", **common})

        state = self.runtime.snapshot()
        self.assertEqual(state["activeTurns"], 0)
        self.assertEqual(state["counts"]["native"], 0)
        with closing(self.db()) as conn:
            status = conn.execute(
                "SELECT status FROM agents WHERE agent_id='child-interrupt'"
            ).fetchone()[0]
        self.assertEqual(status, "interrupted")

    def test_subagent_stop_preserves_every_terminal_status_and_unknown_is_not_success(self):
        cases = (
            ("completed", "completed"),
            ("succeeded", "succeeded"),
            ("failed", "failed"),
            ("cancelled", "cancelled"),
            ("interrupted", "interrupted"),
            ("unexpected-status", "unknown"),
        )
        for index, (reported, expected) in enumerate(cases):
            with self.subTest(reported=reported):
                agent_id = f"child-status-{index}"
                self.runtime.native_event({
                    "hook_event_name": "SubagentStart",
                    "session_id": "session-status",
                    "turn_id": "turn-status",
                    "agent_id": agent_id,
                    "cwd": str(self.project),
                })
                self.runtime.native_event({
                    "hook_event_name": "SubagentStop",
                    "session_id": "session-status",
                    "turn_id": "turn-status",
                    "agent_id": agent_id,
                    "status": reported,
                })
                with closing(self.db()) as conn:
                    status = conn.execute(
                        "SELECT status FROM agents WHERE agent_id=?", (agent_id,)
                    ).fetchone()[0]
                self.assertEqual(status, expected)
                self.assertEqual(self.runtime.snapshot()["counts"]["native"], 0)

    def test_parent_stop_and_interrupt_only_end_target_turn_children(self):
        cases = (
            ("Stop", "succeeded"),
            ("Interrupt", "interrupted"),
        )
        for index, (event, expected) in enumerate(cases):
            with self.subTest(event=event):
                before = self.runtime.snapshot()
                session = f"session-parent-{index}"
                other_session = f"session-other-{index}"
                target_turn = f"turn-target-{index}"
                other_turn = f"turn-other-{index}"
                turns = (
                    (session, target_turn),
                    (session, other_turn),
                    (other_session, target_turn),
                )
                children = (
                    (session, target_turn, f"child-target-{index}"),
                    (session, other_turn, f"child-other-turn-{index}"),
                    (other_session, target_turn, f"child-other-session-{index}"),
                )
                for item_session, turn in turns:
                    self.runtime.native_event({
                        "hook_event_name": "UserPromptSubmit",
                        "session_id": item_session,
                        "turn_id": turn,
                        "cwd": str(self.project),
                    })
                for item_session, turn, agent_id in children:
                    self.runtime.native_event({
                        "hook_event_name": "SubagentStart",
                        "session_id": item_session,
                        "turn_id": turn,
                        "agent_id": agent_id,
                        "model": "model-child",
                        "cwd": str(self.project),
                    })

                self.runtime.native_event({
                    "hook_event_name": event,
                    "session_id": session,
                    "turn_id": target_turn,
                    "cwd": str(self.project),
                })

                with closing(self.db()) as conn:
                    statuses = dict(conn.execute(
                        """SELECT agent_id,status FROM agents
                           WHERE agent_id IN (?,?,?)""",
                        tuple(agent_id for _, _, agent_id in children),
                    ).fetchall())
                self.assertEqual(statuses[children[0][2]], expected)
                self.assertEqual(statuses[children[1][2]], "working")
                self.assertEqual(statuses[children[2][2]], "working")
                state = self.runtime.snapshot()
                self.assertEqual(
                    state["counts"]["native"],
                    before["counts"]["native"] + 2,
                )
                self.assertEqual(
                    state["activeTurns"],
                    before["activeTurns"] + 2,
                )

    def test_session_end_only_ends_turns_and_children_in_named_session(self):
        sessions = ("session-ended", "session-retained")
        for session in sessions:
            self.runtime.native_event({
                "hook_event_name": "UserPromptSubmit",
                "session_id": session,
                "turn_id": f"turn-{session}",
                "cwd": str(self.project),
            })
            self.runtime.native_event({
                "hook_event_name": "SubagentStart",
                "session_id": session,
                "turn_id": f"turn-{session}",
                "agent_id": f"child-{session}",
                "model": "model-child",
                "cwd": str(self.project),
            })

        self.runtime.native_event({
            "hook_event_name": "SessionEnd",
            "session_id": "session-ended",
        })

        with closing(self.db()) as conn:
            turn_rows = dict(conn.execute(
                """SELECT session_id,status FROM active_turns
                   WHERE session_id IN ('session-ended','session-retained')"""
            ).fetchall())
            agent_rows = dict(conn.execute(
                """SELECT agent_id,status FROM agents
                   WHERE agent_id IN ('child-session-ended','child-session-retained')"""
            ).fetchall())
        self.assertEqual(turn_rows, {
            "session-ended": "ended",
            "session-retained": "working",
        })
        self.assertEqual(agent_rows, {
            "child-session-ended": "ended",
            "child-session-retained": "working",
        })
        state = self.runtime.snapshot()
        self.assertEqual(state["activeTurns"], 1)
        self.assertEqual(state["counts"]["native"], 1)
        [turn] = state["activeTurnDetails"]
        self.assertEqual(turn["sessionId"], "session-retained")
        [agent] = state["agents"]
        self.assertEqual(agent["agentId"], "child-session-retained")

    def test_parent_without_turn_leaves_ambiguous_turns_and_children_open(self):
        for session, turn in (("session-a", "turn-a"), ("session-a", "turn-b"),
                              ("session-b", "turn-a")):
            common = {"session_id": session, "turn_id": turn, "cwd": str(self.project)}
            self.runtime.native_event({"hook_event_name": "UserPromptSubmit", **common})
            self.runtime.native_event({
                "hook_event_name": "SubagentStart", "agent_id": f"{session}-{turn}", **common,
            })
        for event in ("Stop", "Interrupt"):
            with self.subTest(event=event):
                self.runtime.native_event({"hook_event_name": event, "session_id": "session-a"})
                state = self.runtime.snapshot()
                self.assertEqual(state["activeTurns"], 3)
                self.assertEqual(state["counts"]["native"], 3)

    def test_parent_without_turn_closes_only_uniquely_identified_turn(self):
        for event in ("Stop", "Interrupt"):
            with self.subTest(event=event):
                common = {"session_id": f"session-{event}", "turn_id": "only-turn",
                          "cwd": str(self.project)}
                self.runtime.native_event({"hook_event_name": "UserPromptSubmit", **common})
                self.runtime.native_event({
                    "hook_event_name": "SubagentStart", "agent_id": f"child-{event}", **common,
                })
                self.runtime.native_event({
                    "hook_event_name": event, "session_id": common["session_id"],
                })
                state = self.runtime.snapshot()
                self.assertEqual(state["activeTurns"], 0)
                self.assertEqual(state["counts"]["native"], 0)

    def test_late_explicit_child_result_corrects_parent_inference_once(self):
        for parent in ("Stop", "Interrupt", "SessionEnd"):
            for outcome in ("completed", "succeeded", "failed", "cancelled", "interrupted"):
                with self.subTest(parent=parent, outcome=outcome):
                    common = {"session_id": f"session-{parent}-{outcome}", "turn_id": "turn",
                              "cwd": str(self.project)}
                    agent_id = f"child-{parent}-{outcome}"
                    self.runtime.native_event({
                        "hook_event_name": "SubagentStart", "agent_id": agent_id, **common,
                    })
                    self.runtime.native_event({"hook_event_name": parent, **common})
                    with closing(self.db()) as conn:
                        ended_at = conn.execute(
                            "SELECT ended_at FROM agents WHERE agent_id=?", (agent_id,),
                        ).fetchone()[0]
                    terminal = {"hook_event_name": "SubagentStop", "agent_id": agent_id,
                                "status": outcome, **common}
                    self.runtime.native_event(terminal)
                    with closing(self.db()) as conn:
                        first = conn.execute(
                            "SELECT status,ended_at,heartbeat_at FROM agents WHERE agent_id=?",
                            (agent_id,),
                        ).fetchone()
                    self.assertEqual(first[0:2], (outcome, ended_at))
                    self.runtime.native_event(terminal)
                    with closing(self.db()) as conn:
                        repeated = conn.execute(
                            "SELECT status,ended_at,heartbeat_at FROM agents WHERE agent_id=?",
                            (agent_id,),
                        ).fetchone()
                    self.assertEqual(repeated, first)
        self.assertEqual(self.runtime.snapshot()["counts"]["native"], 0)

    def test_late_child_stop_does_not_end_reused_agent_in_another_turn_or_session(self):
        identities = (("session-a", "old-turn"), ("session-a", "new-turn"),
                      ("session-b", "old-turn"))
        for session, turn in identities:
            common = {"session_id": session, "turn_id": turn, "cwd": str(self.project)}
            self.runtime.native_event({
                "hook_event_name": "SubagentStart", "agent_id": "reused-agent", **common,
            })
            if (session, turn) == identities[0]:
                self.runtime.native_event({"hook_event_name": "Stop", **common})
        self.assertEqual(self.runtime.snapshot()["counts"]["native"], 2)
        self.runtime.native_event({
            "hook_event_name": "SubagentStop", "agent_id": "reused-agent", "status": "cancelled",
            "session_id": "session-a", "turn_id": "old-turn",
        })
        # An unscoped delayed result is ambiguous after agent ID reuse.
        self.runtime.native_event({
            "hook_event_name": "SubagentStop", "agent_id": "reused-agent", "status": "failed",
        })
        for event in ("PreModelRequest", "PostModelRequest"):
            self.runtime.native_event({
                "hook_event_name": event, "agent_id": "reused-agent", "turn_id": "old-turn",
                "model": "stale-model",
            })
            self.runtime.native_event({
                "hook_event_name": event, "agent_id": "reused-agent", "session_id": "session-a",
                "model": "stale-model",
            })
        for event in ("Stop", "Interrupt", "SessionEnd"):
            self.runtime.native_event({"hook_event_name": event, "turn_id": "new-turn"})
        with closing(self.db()) as conn:
            rows = conn.execute("SELECT status,metadata_json FROM agents").fetchall()
            models = conn.execute("SELECT model FROM agents WHERE ended_at IS NULL").fetchall()
        states = {(json.loads(metadata)["sessionId"], json.loads(metadata)["turnId"]): status
                  for status, metadata in rows}
        self.assertEqual(states, {
            identities[0]: "cancelled", identities[1]: "working", identities[2]: "working",
        })
        self.assertEqual(models, [(None,), (None,)])

    def test_duplicate_subagent_start_keeps_one_lease_for_the_same_identity(self):
        common = {"session_id": "session-duplicate", "turn_id": "turn-duplicate",
                  "cwd": str(self.project), "agent_id": "child-duplicate"}
        for _ in range(2):
            self.runtime.native_event({"hook_event_name": "SubagentStart", **common})
        state = self.runtime.snapshot()
        self.assertEqual(state["counts"]["native"], 1)
        self.runtime.native_event({"hook_event_name": "SubagentStop", "status": "completed", **common})
        self.runtime.native_event({"hook_event_name": "SubagentStart", **common})
        with closing(self.db()) as conn:
            rows = conn.execute(
                "SELECT status FROM agents WHERE agent_id='child-duplicate'",
            ).fetchall()
        self.assertEqual(rows, [("completed",)])
        self.assertEqual(self.runtime.snapshot()["counts"]["native"], 0)

    def test_delayed_model_and_start_hooks_do_not_reopen_closed_identity(self):
        common = {"session_id": "session-delayed", "turn_id": "closed-turn",
                  "cwd": str(self.project)}
        self.runtime.native_event({"hook_event_name": "UserPromptSubmit", **common})
        self.runtime.native_event({
            "hook_event_name": "SubagentStart", "agent_id": "reused-agent", **common,
        })
        self.runtime.native_event({"hook_event_name": "Stop", **common})
        self.runtime.native_event({
            "hook_event_name": "SubagentStart", "agent_id": "reused-agent",
            **{**common, "turn_id": "current-turn"},
        })
        for event in ("PreModelRequest", "PostModelRequest", "SubagentStart"):
            self.runtime.native_event({
                "hook_event_name": event, "agent_id": "reused-agent", "model": "stale-model",
                **common,
            })
        self.runtime.native_event({
            "hook_event_name": "SubagentStart", "agent_id": "reused-agent",
            "session_id": common["session_id"], "turn_id": common["turn_id"],
        })
        state = self.runtime.snapshot()
        self.assertEqual(state["activeTurns"], 0)
        self.assertEqual(state["counts"]["native"], 1)
        self.assertIsNone(state["agents"][0]["model"])

    def test_parent_events_do_not_override_explicit_child_terminal_result(self):
        common = {"session_id": "session-explicit", "turn_id": "turn",
                  "cwd": str(self.project), "agent_id": "child-explicit"}
        self.runtime.native_event({"hook_event_name": "SubagentStart", **common})
        self.runtime.native_event({"hook_event_name": "SubagentStop", "status": "failed", **common})
        for event in ("Stop", "Interrupt", "SessionEnd"):
            self.runtime.native_event({"hook_event_name": event, **common})
        with closing(self.db()) as conn:
            status = conn.execute("SELECT status FROM agents WHERE agent_id='child-explicit'").fetchone()[0]
        self.assertEqual(status, "failed")

    def test_child_model_requests_preserve_parent_model_and_routing(self):
        common = {"session_id": "session-models", "turn_id": "turn-models",
                  "cwd": str(self.project)}
        parent_route = {"requestedModel": "main-requested", "actualModel": "main-model",
                        "routeSource": "main-route", "selectionLabel": "main-selection"}
        self.runtime.native_event({
            "hook_event_name": "UserPromptSubmit", "model": "main-model", **parent_route, **common,
        })
        self.runtime.native_event({
            "hook_event_name": "SubagentStart", "agent_id": "worker", "model": "worker-initial",
            **common,
        })
        child_route = {"requestedModel": "worker-requested", "actualModel": "worker-model",
                       "routeSource": "user-request", "selectionLabel": "user-specified"}
        for event in ("PreModelRequest", "PostModelRequest"):
            self.runtime.native_event({
                "hook_event_name": event, "agent_id": "worker", "model": "worker-model",
                **child_route, **common,
            })
        state = self.runtime.snapshot()
        [turn] = state["activeTurnDetails"]
        self.assertEqual(turn["model"], "main-model")
        for key, value in parent_route.items():
            self.assertEqual(turn[key], value)
        [child] = state["agents"]
        self.assertEqual(child["model"], "worker-model")
        for key, value in child_route.items():
            self.assertEqual(child[key], value)
        self.assertEqual(state["projects"][0]["models"], {"main-model": 1, "worker-model": 1})

    def test_parent_model_request_with_unregistered_agent_id_updates_parent_only(self):
        common = {"session_id": "session-main", "turn_id": "turn-main",
                  "cwd": str(self.project), "agent_id": "main-agent"}
        self.runtime.native_event({"hook_event_name": "UserPromptSubmit", **common})
        for event in ("PreModelRequest", "PostModelRequest"):
            self.runtime.native_event({
                "hook_event_name": event, "model": "main-model", "actualModel": "main-model",
                "routeSource": "native-main", **common,
            })
        state = self.runtime.snapshot()
        self.assertEqual(state["counts"]["native"], 0)
        [turn] = state["activeTurnDetails"]
        self.assertEqual(turn["model"], "main-model")
        self.assertEqual(turn["actualModel"], "main-model")
        self.assertEqual(turn["routeSource"], "native-main")

    def test_child_model_requests_do_not_create_parent_turn_without_parent_event(self):
        common = {"session_id": "session-child-only", "turn_id": "turn-child-only",
                  "cwd": str(self.project), "agent_id": "only-child"}
        self.runtime.native_event({"hook_event_name": "SubagentStart", **common})
        for event in ("PreModelRequest", "PostModelRequest"):
            self.runtime.native_event({"hook_event_name": event, "model": "worker-model", **common})
        state = self.runtime.snapshot()
        self.assertEqual(state["activeTurns"], 0)
        self.assertEqual(state["counts"]["native"], 1)
        self.assertEqual(state["agents"][0]["model"], "worker-model")

    def test_late_closed_child_request_cannot_overwrite_live_parent(self):
        common = {"session_id": "session-closed-child", "turn_id": "turn-closed-child",
                  "cwd": str(self.project)}
        self.runtime.native_event({"hook_event_name": "UserPromptSubmit", "model": "main-model", **common})
        child = {**common, "agent_id": "closed-child"}
        self.runtime.native_event({"hook_event_name": "SubagentStart", "model": "worker-model", **child})
        self.runtime.native_event({"hook_event_name": "SubagentStop", "status": "completed", **child})
        for event in ("PreModelRequest", "PostModelRequest"):
            self.runtime.native_event({"hook_event_name": event, "model": "stale-worker", **child})
        state = self.runtime.snapshot()
        self.assertEqual(state["activeTurnDetails"][0]["model"], "main-model")
        self.assertEqual(state["counts"]["native"], 0)
        with closing(self.db()) as conn:
            row = conn.execute("SELECT model,status FROM agents WHERE agent_id='closed-child'").fetchone()
        self.assertEqual(row, ("worker-model", "completed"))

    def test_first_child_start_after_parent_terminal_cannot_create_live_lease(self):
        for terminal in ("Stop", "Interrupt"):
            for had_parent in (False, True):
                with self.subTest(terminal=terminal, had_parent=had_parent):
                    common = {"session_id": f"session-{terminal}-{had_parent}", "turn_id": "old-turn",
                              "cwd": str(self.project)}
                    if had_parent:
                        self.runtime.native_event({"hook_event_name": "UserPromptSubmit", **common})
                    self.runtime.native_event({"hook_event_name": terminal, **common})
                    self.runtime.native_event({
                        "hook_event_name": "SubagentStart", "agent_id": "late-first-child", **common,
                    })
                    self.runtime.native_event({"hook_event_name": "PostModelRequest", **common})
                    self.assertEqual(self.runtime.snapshot()["activeTurns"], 0)
                    self.assertEqual(self.runtime.snapshot()["counts"]["native"], 0)

    def test_session_end_persists_against_unseen_turn_and_first_child_events(self):
        self.runtime.native_event({
            "hook_event_name": "SessionEnd", "session_id": "closed-session", "turn_id": "named-closed-turn",
        })
        self.runtime = load_runtime()
        for event in ("PreModelRequest", "PostModelRequest", "SubagentStart"):
            for turn in (None, "never-observed-turn"):
                with self.subTest(event=event, turn=turn):
                    self.runtime.native_event({
                        "hook_event_name": event, "session_id": "closed-session", "turn_id": turn,
                        "agent_id": "never-observed-child", "model": "late-model", "cwd": str(self.project),
                    })
                    self.assertEqual(self.runtime.snapshot()["activeTurns"], 0)
                    self.assertEqual(self.runtime.snapshot()["counts"]["native"], 0)
        self.runtime.native_event({
            "hook_event_name": "UserPromptSubmit", "session_id": "closed-session",
            "turn_id": "named-closed-turn", "cwd": str(self.project),
        })
        self.assertEqual(self.runtime.snapshot()["activeTurns"], 0)

    def test_session_end_keeps_a_child_only_turn_closed_to_late_user_submission(self):
        common = {"session_id": "child-only-ended-session", "turn_id": "child-only-ended-turn",
                  "cwd": str(self.project)}
        self.runtime.native_event({"hook_event_name": "SubagentStart", "agent_id": "child-only", **common})
        self.runtime.native_event({"hook_event_name": "SessionEnd", "session_id": common["session_id"]})
        self.runtime.native_event({"hook_event_name": "UserPromptSubmit", **common})
        self.assertEqual(self.runtime.snapshot()["activeTurns"], 0)
        self.assertEqual(self.runtime.snapshot()["counts"]["native"], 0)

    def test_new_user_turn_after_session_end_allows_only_that_turn_to_work(self):
        common = {"session_id": "reused-session", "cwd": str(self.project)}
        self.runtime.native_event({"hook_event_name": "UserPromptSubmit", "turn_id": "old-turn", **common})
        self.runtime.native_event({"hook_event_name": "SessionEnd", **common})
        self.runtime.native_event({
            "hook_event_name": "UserPromptSubmit", "turn_id": "new-turn", "model": "main-model", **common,
        })
        self.runtime.native_event({
            "hook_event_name": "PostModelRequest", "turn_id": "new-turn", "model": "main-updated", **common,
        })
        self.runtime.native_event({
            "hook_event_name": "SubagentStart", "turn_id": "new-turn", "agent_id": "new-child", **common,
        })
        for turn in ("old-turn", "never-observed-turn"):
            for event in ("PreModelRequest", "PostModelRequest", "SubagentStart"):
                self.runtime.native_event({
                    "hook_event_name": event, "turn_id": turn, "agent_id": f"late-{turn}", **common,
                })
        self.runtime.native_event({"hook_event_name": "UserPromptSubmit", "turn_id": "old-turn", **common})
        state = self.runtime.snapshot()
        self.assertEqual(state["activeTurns"], 1)
        self.assertEqual(state["counts"]["native"], 1)
        self.assertEqual(state["activeTurnDetails"][0]["turnId"], "new-turn")
        self.assertEqual(state["activeTurnDetails"][0]["model"], "main-updated")
        self.assertEqual(state["agents"][0]["agentId"], "new-child")
        with closing(self.db()) as conn:
            old_status = conn.execute(
                "SELECT status FROM active_turns WHERE session_id='reused-session' AND turn_id='old-turn'",
            ).fetchone()[0]
        self.assertEqual(old_status, "ended")

    def test_terminal_scope_does_not_block_another_turn_or_session(self):
        common = {"cwd": str(self.project)}
        self.runtime.native_event({
            "hook_event_name": "Stop", "session_id": "turn-ended-session", "turn_id": "old-turn", **common,
        })
        self.runtime.native_event({"hook_event_name": "SessionEnd", "session_id": "ended-session"})
        for session, turn in (("turn-ended-session", "new-turn"), ("other-session", "old-turn")):
            self.runtime.native_event({
                "hook_event_name": "PostModelRequest", "session_id": session, "turn_id": turn, **common,
            })
            self.runtime.native_event({
                "hook_event_name": "SubagentStart", "session_id": session, "turn_id": turn,
                "agent_id": f"child-{session}", **common,
            })
        state = self.runtime.snapshot()
        self.assertEqual(state["activeTurns"], 2)
        self.assertEqual(state["counts"]["native"], 2)

    def test_child_stop_before_first_start_blocks_only_the_exact_child_identity(self):
        common = {"session_id": "stop-first-session", "turn_id": "stop-first-turn",
                  "agent_id": "reused-child", "cwd": str(self.project)}
        self.runtime.native_event({"hook_event_name": "SubagentStop", "status": "failed", **common})
        self.runtime = load_runtime()
        for event in ("SubagentStart", "PreModelRequest", "PostModelRequest"):
            self.runtime.native_event({"hook_event_name": event, **common})
        self.assertEqual(self.runtime.snapshot()["counts"]["native"], 0)
        self.assertEqual(self.runtime.snapshot()["activeTurns"], 0)
        for scope in ({"turn_id": "other-turn"}, {"session_id": "other-session"}):
            self.runtime.native_event({"hook_event_name": "SubagentStart", **{**common, **scope}})
        self.assertEqual(self.runtime.snapshot()["counts"]["native"], 2)
        with closing(self.db()) as conn:
            count = conn.execute("SELECT COUNT(*) FROM agents").fetchone()[0]
        self.assertEqual(count, 2)

    def test_incomplete_child_stop_does_not_guess_a_reused_identity(self):
        for partial in ({"session_id": "partial-session"}, {"turn_id": "partial-turn"}, {}):
            self.runtime.native_event({
                "hook_event_name": "SubagentStop", "agent_id": "partial-child", "status": "failed", **partial,
            })
        self.runtime.native_event({
            "hook_event_name": "SubagentStart", "session_id": "partial-session", "turn_id": "partial-turn",
            "agent_id": "partial-child", "cwd": str(self.project),
        })
        self.assertEqual(self.runtime.snapshot()["counts"]["native"], 1)

    def test_native_subagent_exposes_requested_model_route_and_user_label(self):
        self.runtime.native_event({"hook_event_name": "UserPromptSubmit", "session_id": "s", "turn_id": "t",
                                   "cwd": str(self.project)})
        self.runtime.native_event({
            "hook_event_name": "SubagentStart",
            "session_id": "s",
            "turn_id": "t",
            "agent_id": "user-selected-child",
            "cwd": str(self.project),
            "requestedModel": "deepseek-v4-pro",
            "actualModel": "gpt-6-luna",
            "routeSource": "user-request",
            "selectionLabel": "user-specified",
        })
        state = self.runtime.snapshot()
        [agent] = state["agents"]
        self.assertEqual(agent["requestedModel"], "deepseek-v4-pro")
        self.assertEqual(agent["actualModel"], "gpt-6-luna")
        self.assertEqual(agent["routeSource"], "user-request")
        self.assertEqual(agent["selectionLabel"], "user-specified")
        self.assertEqual(state["projects"][0]["models"], {"gpt-6-luna": 1})
        self.assertEqual(state["projects"][0]["routeSources"], {"user-request": 1})

    def test_snapshot_never_contains_prompt_or_credentials(self):
        self.runtime.register_project(self.project, route="team")
        with self.runtime.activity(source="api", agent_id="a1", model="m", project=self.project):
            pass
        self.runtime.record_event("api", "model_switch", agent_id="a1", model="m",
                                  project=self.project, task_id="T", metadata={"prompt": "secret"})
        snapshot = self.runtime.snapshot()
        self.assertNotIn("secret", json.dumps(snapshot, ensure_ascii=False))
        with closing(sqlite3.connect(self.runtime.database_path())) as conn:
            dump = "\n".join(conn.iterdump())
        self.assertNotIn("secret", dump)


class TeamRunnerQualityGateTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.enterContext(mock.patch.dict(os.environ, CODING_HUB_STATE_DIR=str(self.root / "state"), CODEX_HOME=str(self.root / "codex-home")))
        self.runner = load_runner()
        self.project = self.root / "project"
        self.project.mkdir()
        self.state_path = self.project / ".task" / "quality-gate" / "team.json"
        (self.project / "requirements.md").write_text("requirements", encoding="utf-8")
        self.plan = {
            "schemaVersion": 1,
            "project": str(self.project),
            "taskId": "quality-gate",
            "tasks": [
                {
                    "id": "build",
                    "kind": "implement",
                    "goal": "Build feature",
                    "dependsOn": [],
                    "inputFiles": ["requirements.md"],
                    "ownedFiles": ["feature.py"],
                    "checks": [[
                        "python", "-c",
                        "import feature; assert 1 <= feature.RESULT <= 3",
                    ]],
                },
                {
                    "id": "review",
                    "kind": "review",
                    "goal": "Review feature",
                    "dependsOn": ["build"],
                    "inputFiles": ["requirements.md", "feature.py"],
                },
            ],
        }

    @staticmethod
    def response(value):
        return {
            "attempts": [{"model": "test-model"}],
            "status": "succeeded",
            "text": json.dumps(value),
        }

    def implement_response(self, round_number=0):
        return self.response({
            "summary": "Implemented feature",
            "files": [{"path": "feature.py", "content": f"RESULT = {round_number + 1}\n"}],
        })

    def review_response(self, approved=True, findings=None):
        return self.response({"approved": approved, "findings": findings or []})

    def test_default_quality_gate_applies_checks_reviews_and_completes(self):
        calls = []

        def invoke(task, prompt, project, task_id, budget, timeout, token_cap):
            calls.append((task["kind"], task.get("round", 0)))
            return (self.review_response() if task["kind"] == "review"
                    else self.implement_response())

        result = self.runner.execute_team(
            self.plan, self.state_path, invoke=invoke, max_requests=4,
        )

        self.assertEqual(result["status"], "completed")
        self.assertEqual(calls, [("implement", 0), ("review", 0)])
        self.assertEqual(result["qualityGate"], "automatic")
        self.assertEqual(result["settings"]["qualityGate"], "automatic")
        self.assertEqual(result["tasks"]["build"]["approval"]["qualityGate"], "automatic")
        self.assertEqual(result["tasks"]["build"]["approval"]["qualityGateDeficiencies"], [])
        self.assertEqual(
            [event["type"] for event in result["events"]],
            ["automatic_approval"],
        )
        self.assertEqual((self.project / "feature.py").read_text(encoding="utf-8"), "RESULT = 1\n")
        self.assertTrue(all(record["status"] == "succeeded"
                            for record in result["tasks"].values()))

    def test_manual_review_pauses_then_existing_approval_and_resume_finish(self):
        calls = []

        def invoke(task, prompt, project, task_id, budget, timeout, token_cap):
            calls.append((task["kind"], task.get("round", 0)))
            return (self.review_response() if task["kind"] == "review"
                    else self.implement_response())

        paused = self.runner.execute_team(
            self.plan, self.state_path, invoke=invoke,
            max_requests=4, manual_review=True,
        )
        build = paused["tasks"]["build"]
        self.assertEqual((paused["status"], build["status"]), ("paused", "awaiting_review"))
        self.assertEqual(paused["qualityGate"], "manual")
        self.assertEqual(build["qualityGate"], "manual")
        self.assertFalse((self.project / "feature.py").exists())
        self.assertEqual(calls, [("implement", 0)])

        approved = self.runner.execute_team(
            self.plan, self.state_path, resume=True, approval=("build", build["proposalSha256"]),
        )
        approval = approved["tasks"]["build"]["approval"]
        self.assertEqual(approval["qualityGate"], "manual")
        self.assertEqual(approval["qualityGateDeficiencies"], ["manual-review-requested"])
        self.assertIn("manual_approval", [event["type"] for event in approved["events"]])
        self.assertFalse((self.project / "feature.py").exists())

        completed = self.runner.execute_team(
            self.plan, self.state_path, resume=True, invoke=invoke,
        )
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(calls, [("implement", 0), ("review", 0)])
        self.assertEqual(completed["qualityGate"], "manual")
        self.assertEqual((self.project / "feature.py").read_text(encoding="utf-8"), "RESULT = 1\n")

    def test_legacy_paused_state_resumes_as_manual_instead_of_auto_applying(self):
        calls = []

        def invoke(task, prompt, project, task_id, budget, timeout, token_cap):
            calls.append(task["kind"])
            return (self.review_response() if task["kind"] == "review"
                    else self.implement_response())

        paused = self.runner.execute_team(
            self.plan, self.state_path, invoke=invoke,
            max_requests=4, manual_review=True,
        )
        legacy = json.loads(self.state_path.read_text(encoding="utf-8"))
        legacy.pop("qualityGate")
        legacy["settings"].pop("qualityGate")
        self.runner.save_state(self.state_path, legacy)

        resumed = self.runner.execute_team(
            self.plan, self.state_path, resume=True, invoke=invoke,
        )
        self.assertEqual((resumed["status"], resumed["tasks"]["build"]["status"]),
                         ("paused", "awaiting_review"))
        self.assertEqual(resumed["qualityGate"], "manual")
        self.assertEqual(calls, ["implement"])
        self.assertFalse((self.project / "feature.py").exists())

        approved = self.runner.execute_team(
            self.plan, self.state_path, resume=True,
            approval=("build", paused["tasks"]["build"]["proposalSha256"]),
        )
        self.assertEqual(approved["tasks"]["build"]["approval"]["qualityGate"], "manual")
        self.assertNotIn(
            "automatic_approval",
            [event["type"] for event in resumed.get("events", [])],
        )

    def test_review_rejection_triggers_one_rework_in_the_same_run(self):
        calls = []

        def invoke(task, prompt, project, task_id, budget, timeout, token_cap):
            round_number = task.get("round", 0)
            calls.append((task["kind"], round_number))
            if task["kind"] == "review":
                return self.review_response(
                    approved=round_number == 1,
                    findings=[] if round_number else ["RESULT must be corrected"],
                )
            return self.implement_response(round_number)

        result = self.runner.execute_team(
            self.plan, self.state_path, invoke=invoke, max_requests=4,
        )

        self.assertEqual(result["status"], "completed")
        self.assertEqual(calls, [
            ("implement", 0), ("review", 0), ("implement", 1), ("review", 1),
        ])
        self.assertEqual(result["tasks"]["build"]["reworkCount"], 1)
        self.assertEqual(
            [event["type"] for event in result["events"] if event["type"] == "automatic_rework"],
            ["automatic_rework"],
        )
        self.assertEqual((self.project / "feature.py").read_text(encoding="utf-8"), "RESULT = 2\n")

    def test_manual_quality_gate_keeps_rework_proposal_unapplied_until_approved(self):
        calls = []

        def invoke(task, prompt, project, task_id, budget, timeout, token_cap):
            round_number = task.get("round", 0)
            calls.append((task["kind"], round_number))
            if task["kind"] == "review":
                return self.review_response(
                    approved=round_number == 1,
                    findings=[] if round_number else ["RESULT must be corrected"],
                )
            return self.implement_response(round_number)

        first = self.runner.execute_team(
            self.plan, self.state_path, invoke=invoke,
            max_requests=4, manual_review=True,
        )
        self.runner.execute_team(
            self.plan, self.state_path, resume=True,
            approval=("build", first["tasks"]["build"]["proposalSha256"]),
        )
        reworked = self.runner.execute_team(
            self.plan, self.state_path, resume=True, invoke=invoke,
        )

        build = reworked["tasks"]["build"]
        self.assertEqual((reworked["status"], build["status"]), ("paused", "awaiting_review"))
        self.assertEqual(build["round"], 1)
        self.assertEqual(calls, [("implement", 0), ("review", 0), ("implement", 1)])
        self.assertEqual((self.project / "feature.py").read_text(encoding="utf-8"), "RESULT = 1\n")

        self.runner.execute_team(
            self.plan, self.state_path, resume=True,
            approval=("build", build["proposalSha256"]),
        )
        completed = self.runner.execute_team(
            self.plan, self.state_path, resume=True, invoke=invoke,
        )
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(completed["qualityGate"], "manual")
        self.assertEqual(calls, [
            ("implement", 0), ("review", 0), ("implement", 1), ("review", 1),
        ])
        self.assertEqual((self.project / "feature.py").read_text(encoding="utf-8"), "RESULT = 2\n")

    def test_check_failure_triggers_one_rework_and_second_failure_stops(self):
        calls = []

        def invoke(task, prompt, project, task_id, budget, timeout, token_cap):
            round_number = task.get("round", 0)
            calls.append((task["kind"], round_number))
            if task["kind"] == "implement":
                return self.response({
                    "summary": "Broken feature",
                    "files": [{"path": "feature.py", "content": "RESULT = 0\n"}],
                })
            return self.review_response()

        result = self.runner.execute_team(
            self.plan, self.state_path, invoke=invoke, max_requests=4,
        )

        self.assertEqual(result["status"], "failed")
        self.assertEqual(calls, [("implement", 0), ("implement", 1)])
        self.assertEqual(result["tasks"]["build"]["reworkCount"], 1)
        event_types = [event["type"] for event in result["events"]]
        self.assertEqual(event_types.count("automatic_rework"), 1)
        self.assertEqual(event_types.count("automatic_rework_exhausted"), 1)
        automatic = next(event for event in result["events"]
                         if event["type"] == "automatic_rework")
        self.assertEqual(automatic["details"]["trigger"], "check_failed")

    def test_invalid_proposal_blocks_without_automatic_rework(self):
        calls = []

        def invoke(task, prompt, project, task_id, budget, timeout, token_cap):
            calls.append((task["kind"], task.get("round", 0)))
            return self.response({
                "summary": "Out of scope",
                "files": [{"path": "requirements.md", "content": "overwritten"}],
            })

        result = self.runner.execute_team(
            self.plan, self.state_path, invoke=invoke, max_requests=4,
        )

        self.assertEqual(result["status"], "blocked")
        self.assertEqual(calls, [("implement", 0)])
        self.assertEqual(result["tasks"]["build"]["status"], "failed")
        self.assertEqual(result["tasks"]["review"]["status"], "blocked")
        self.assertEqual(result["tasks"]["build"].get("reworkCount", 0), 0)
        self.assertNotIn("automatic_rework", [event["type"] for event in result.get("events", [])])
        self.assertEqual(
            (self.project / "requirements.md").read_text(encoding="utf-8"), "requirements",
        )
        self.assertFalse((self.project / "feature.py").exists())


if __name__ == "__main__":
    unittest.main()
