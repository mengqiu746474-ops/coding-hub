from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock


SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "task-model-routing" / "scripts"

THREAD_COLUMNS = [
    "id", "title", "name", "source", "thread_source", "model", "cwd", "project_id",
    "agent_role", "agent_path", "agent_nickname", "attached_thread_parent_id",
    "archived", "is_pinned", "recency_at_ms", "updated_at_ms", "created_at_ms",
    "preview", "first_user_message", "tokens_used", "rollout_path",
]


def load_metadata():
    spec = importlib.util.spec_from_file_location(
        "_codex_metadata_test", SCRIPTS / "codex_metadata.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def thread(**kwargs) -> dict:
    row = {c: None for c in THREAD_COLUMNS}
    row.update(kwargs)
    row.setdefault("archived", 0)
    return row


def subagent_source(parent_id: str) -> str:
    return json.dumps({
        "subagent": {"thread_spawn": {"parent_thread_id": parent_id}},
    })


class CodexMetadataTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.codex_home = self.root / "codex"
        self.codex_home.mkdir()
        self.state_db = self.codex_home / "state_5.sqlite"
        self.global_json = self.codex_home / ".codex-global-state.json"
        self.m = load_metadata()

    def _write_state(self, threads=(), projects=(), roots=(), spawn=()):
        con = sqlite3.connect(str(self.state_db))
        try:
            cur = con.cursor()
            cur.execute("CREATE TABLE threads (" + ", ".join(THREAD_COLUMNS) + ")")
            cur.execute(
                "CREATE TABLE projects (id TEXT, name TEXT, metadata TEXT, "
                "position INTEGER, created_at_ms INTEGER, updated_at_ms INTEGER)"
            )
            cur.execute("CREATE TABLE project_roots (project_id TEXT, position INTEGER, path TEXT)")
            cur.execute(
                "CREATE TABLE thread_spawn_edges "
                "(parent_thread_id TEXT, child_thread_id TEXT, status TEXT)"
            )
            for t in threads:
                cols = [c for c in THREAD_COLUMNS if c in t]
                ph = ",".join("?" for _ in cols)
                cur.execute(
                    f"INSERT INTO threads ({','.join(cols)}) VALUES ({ph})",
                    [t[c] for c in cols],
                )
            for p in projects:
                cur.execute("INSERT INTO projects (id, name) VALUES (?, ?)",
                            (p.get("id"), p.get("name")))
            for r in roots:
                cur.execute("INSERT INTO project_roots (project_id, path) VALUES (?, ?)",
                            (r.get("project_id"), r.get("path")))
            for s in spawn:
                cur.execute(
                    "INSERT INTO thread_spawn_edges (parent_thread_id, child_thread_id, status) "
                    "VALUES (?, ?, ?)",
                    (s.get("parent"), s.get("child"), s.get("status", "open")),
                )
            con.commit()
        finally:
            con.close()

    def _write_global(self, local_projects=None, assignments=None, bridge=None):
        data = {}
        if local_projects is not None:
            data["local-projects"] = local_projects
        if assignments is not None:
            data["thread-project-assignments"] = assignments
        if bridge is not None:
            data["app-server-project-id-by-legacy-project-id-by-host"] = bridge
        with open(self.global_json, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)

    def _build(self, **kwargs):
        metadata = self.m.read_codex_metadata(codex_home=self.codex_home, force=True)
        return self.m.build_project_tree(metadata=metadata, **kwargs)

    def _chat_by_id(self, tree, session_id):
        for project in tree:
            for chat in project["chats"]:
                if chat["sessionId"] == session_id:
                    return chat
        return None

    # ------------------------------------------------------------------

    def test_normalize_path_strips_verbatim_and_folds_case(self):
        a = self.m.normalize_path(r"\\?\C:\Foo\Bar")
        b = self.m.normalize_path(r"c:\foo\bar")
        self.assertIsNotNone(a)
        self.assertEqual(a, b)

    def test_real_parent_child_title_and_agent_name(self):
        self._write_state(
            threads=[
                thread(id="chat-1", title="聊天一", thread_source="user",
                       cwd=r"C:\proj\a", recency_at_ms=100),
                thread(id="sub-1", title="", thread_source="subagent",
                       agent_nickname="Volta", agent_role="coding_implementer",
                       agent_path="/root/x", model="gpt-6",
                       source=subagent_source("chat-1"),
                       attached_thread_parent_id="chat-1", recency_at_ms=50),
            ],
        )
        tree = self._build()["tree"]
        chat = self._chat_by_id(tree, "chat-1")
        self.assertIsNotNone(chat)
        self.assertEqual(chat["title"], "聊天一")
        self.assertEqual(len(chat["agents"]), 1)
        agent = chat["agents"][0]
        self.assertEqual(agent["agentName"], "Volta")
        self.assertEqual(agent["role"], "coding_implementer")
        self.assertEqual(agent["parentSessionId"], "chat-1")

    def test_ab_namespace_bridge_resolves_project_name(self):
        self._write_state(
            threads=[
                thread(id="chat-1", title="t", thread_source="user",
                       cwd=r"C:\proj\a", project_id="B-1", recency_at_ms=1),
            ],
            projects=[{"id": "B-1", "name": "旧库项目名"}],
            roots=[{"project_id": "B-1", "path": r"C:\proj\a"}],
        )
        self._write_global(
            local_projects={"A-1": {"name": "项目甲", "rootPaths": [r"C:\proj\a"]}},
            bridge={"local": {"A-1": "B-1"}},
        )
        tree = self._build()["tree"]
        self.assertEqual(len(tree), 1)
        self.assertEqual(tree[0]["id"], "A-1")
        self.assertEqual(tree[0]["name"], "项目甲")

    def test_custom_label_overrides_metadata_name(self):
        self._write_state(
            threads=[
                thread(id="chat-1", title="t", thread_source="user",
                       cwd=r"C:\proj\a", recency_at_ms=1),
            ],
        )
        self._write_global(
            local_projects={"A-1": {"name": "项目甲", "rootPaths": [r"C:\proj\a"]}},
        )
        key = self.m.normalize_path(r"C:\proj\a")
        tree = self._build(
            runtime_projects={key: {"path": r"C:\proj\a", "label": "自定义别名",
                                     "routes": ["team"]}}
        )["tree"]
        self.assertEqual(tree[0]["name"], "自定义别名")
        self.assertEqual(tree[0]["source"], "team")
        self.assertEqual(tree[0]["id"], "A-1")

    def test_history_does_not_increment_active(self):
        self._write_state(
            threads=[
                thread(id="chat-1", title="t1", thread_source="user",
                       cwd=r"C:\proj\a", recency_at_ms=10),
                thread(id="sub-1", title="", thread_source="subagent",
                       agent_nickname="n1", agent_role="coding_investigator",
                       source=subagent_source("chat-1"),
                       attached_thread_parent_id="chat-1", recency_at_ms=5),
            ],
        )
        tree = self._build(runtime_agents=[], runtime_turns=[])["tree"]
        chat = self._chat_by_id(tree, "chat-1")
        self.assertEqual(chat["status"], "unobserved")
        self.assertEqual(chat["stateSource"], "metadata-only")
        self.assertEqual(chat["agents"][0]["status"], "unobserved")

    def test_runtime_turn_marks_chat_and_sorts_active_first(self):
        self._write_state(
            threads=[
                thread(id="chat-a", title="旧项目聊天", thread_source="user",
                       cwd=r"C:\proj\a", recency_at_ms=999),
                thread(id="chat-b", title="当前聊天", thread_source="user",
                       cwd=r"C:\proj\b", recency_at_ms=1000),
            ],
        )
        tree = self._build(
            runtime_turns=[{"sessionId": "chat-b", "turnId": "turn-1",
                            "status": "working"}],
        )["tree"]
        # chat-b has a live turn, so its project sorts first.
        self.assertEqual(self._chat_by_id(tree, "chat-b")["status"], "working")
        self.assertEqual(self._chat_by_id(tree, "chat-b")["stateSource"], "runtime-lease")
        self.assertEqual(self._chat_by_id(tree, "chat-a")["status"], "unobserved")
        first_chat_ids = {c["sessionId"] for c in tree[0]["chats"]}
        self.assertIn("chat-b", first_chat_ids)

    def test_children_cap_and_honest_total(self):
        children = [
            thread(id=f"sub-{i}", title="", thread_source="subagent",
                   agent_nickname=f"n{i}", agent_role="coding_implementer",
                   source=subagent_source("chat-1"),
                   attached_thread_parent_id="chat-1", recency_at_ms=i)
            for i in range(25)
        ]
        self._write_state(
            threads=[thread(id="chat-1", title="t", thread_source="user",
                            cwd=r"C:\proj\a", recency_at_ms=100)] + children,
        )
        out = self._build()
        chat = self._chat_by_id(out["tree"], "chat-1")
        self.assertEqual(chat["totalAgents"], 25)
        self.assertTrue(chat["agentsTruncated"])
        self.assertEqual(len(chat["agents"]), 20)
        self.assertEqual(out["meta"]["maxChildrenPerParent"], 20)

    def test_assignment_overrides_cwd_and_multi_root_projects_merge(self):
        metadata = {
            "local_projects": {
                "old": {"name": "旧项目", "rootPaths": [str(self.root / "old")]},
                "new": {"name": "新项目", "rootPaths": [str(self.root / "new"), str(self.root / "extra")]},
            },
            "assignments": {"moved": "new"},
            "threads": [
                thread(id="moved", title="移动的聊天", cwd=str(self.root / "old")),
                thread(id="second", title="第二目录聊天", cwd=str(self.root / "extra")),
            ],
        }
        tree = self.m.build_project_tree(metadata=metadata)["tree"]
        self.assertEqual(len(tree), 1)
        self.assertEqual(tree[0]["id"], "new")
        self.assertEqual(tree[0]["name"], "新项目")
        self.assertEqual(len(tree[0]["chats"]), 2)
        self.assertEqual(tree[0]["path"], self.m.normalize_path(str(self.root / "new")))

    def test_runtime_only_records_survive_missing_metadata_and_group_by_task(self):
        for source in ("api", "team", "muse", "native"):
            with self.subTest(source=source):
                agents = [
                    {"source": source, "project": str(self.root), "taskId": "task", "agentId": name,
                     "status": "working", "model": "live-model", "selectionLabel": "指定"}
                    for name in ("first", "second")
                ]
                tree = self.m.build_project_tree(metadata={}, runtime_agents=agents)["tree"]
                self.assertEqual(len(tree), 1)
                self.assertEqual(len(tree[0]["chats"]), 1)
                chat = tree[0]["chats"][0]
                self.assertEqual(chat["totalAgents"], 2)
                self.assertEqual([a["source"] for a in chat["agents"]], [source, source])
                self.assertEqual(chat["agents"][0]["selectionLabel"], "指定")

    def test_verified_legacy_project_bridge_overrides_old_cwd(self):
        tree = self.m.build_project_tree(metadata={
            "local_projects": {
                "old": {"name": "旧项目", "rootPaths": [str(self.root / "old")]},
                "new": {"name": "新项目", "rootPaths": [str(self.root / "new")]},
            },
            "bridge_app_to_legacy": {"new": "B-new"},
            "threads": [thread(id="moved", cwd=str(self.root / "old"), project_id="B-new")],
        })["tree"]
        self.assertEqual(tree[0]["id"], "new")
        self.assertEqual(tree[0]["name"], "新项目")

    def test_native_path_lease_is_scoped_to_session_and_project(self):
        project = str(self.root)
        metadata = {"threads": [
            thread(id="p1", title="会话1", cwd=project),
            thread(id="p2", title="会话2", cwd=project),
            thread(id="c1", thread_source="subagent", agent_path="/root/worker", attached_thread_parent_id="p1", model="history"),
            thread(id="c2", thread_source="subagent", agent_path="/root/worker", attached_thread_parent_id="p2", model="history"),
        ]}
        runtime = {"source": "native", "agentId": "/root/worker", "project": project,
                   "sessionId": "p1", "turnId": "t1", "status": "working", "model": "live",
                   "actualModel": "actual", "requestedModel": "requested", "selectionLabel": "指定"}
        tree = self.m.build_project_tree(metadata=metadata, runtime_agents=[runtime])["tree"]
        first = self._chat_by_id(tree, "p1")["agents"]
        second = self._chat_by_id(tree, "p2")["agents"]
        self.assertEqual(len(first), 1)
        self.assertEqual(first[0]["status"], "working")
        self.assertEqual(first[0]["actualModel"], "actual")
        self.assertEqual(first[0]["selectionLabel"], "指定")
        self.assertEqual(second[0]["status"], "unobserved")

    def test_conflicting_runtime_session_or_turn_does_not_duplicate_historical_child(self):
        metadata = {"threads": [
            thread(id="p1", title="父聊天", cwd=str(self.root)),
            thread(id="c1", thread_source="subagent", attached_thread_parent_id="p1"),
        ]}
        runtime = {"source": "native", "agentId": "c1", "project": str(self.root),
                   "sessionId": "p2", "turnId": "old", "status": "working"}
        tree = self.m.build_project_tree(metadata=metadata, runtime_agents=[runtime])["tree"]
        historical = self._chat_by_id(tree, "p1")
        self.assertEqual(len(historical["agents"]), 1)
        self.assertEqual(historical["agents"][0]["status"], "unobserved")
        self.assertEqual(self._chat_by_id(tree, "p2")["agents"][0]["status"], "working")
        runtime["sessionId"] = "p1"
        tree = self.m.build_project_tree(
            metadata=metadata, runtime_agents=[runtime],
            runtime_turns=[{"sessionId": "p1", "turnId": "new", "status": "working"}],
        )["tree"]
        historical = self._chat_by_id(tree, "p1")
        self.assertEqual(len(historical["agents"]), 1)
        self.assertEqual(historical["agents"][0]["status"], "unobserved")
        separate_turn = self._chat_by_id(tree, "p1:turn:old")
        self.assertEqual(separate_turn["totalAgents"], 1)
        self.assertEqual(len(separate_turn["agents"]), 1)

    def test_runtime_turn_is_visible_without_db_and_completed_is_not_active(self):
        tree = self.m.build_project_tree(
            metadata={}, runtime_turns=[{"sessionId": "new", "project": str(self.root), "status": "working"}],
        )["tree"]
        self.assertEqual(tree[0]["chats"][0]["sessionId"], "new")
        self.assertEqual(tree[0]["chats"][0]["status"], "working")
        metadata = {"threads": [
            thread(id="recent", cwd=str(self.root / "recent"), recency_at_ms=99),
            thread(id="old", cwd=str(self.root / "old"), recency_at_ms=1),
        ]}
        tree = self.m.build_project_tree(
            metadata=metadata, runtime_agents=[{"source": "api", "project": str(self.root / "old"),
                                               "taskId": "done", "agentId": "done", "status": "completed"}],
        )["tree"]
        self.assertEqual(tree[0]["chats"][0]["sessionId"], "recent")

    def test_codex_home_environment_and_malformed_source(self):
        self._write_state(threads=[thread(id="env-chat", title="环境数据", cwd=str(self.root))])
        with mock.patch.dict(os.environ, CODEX_HOME=str(self.codex_home)):
            self.assertEqual(self.m.read_codex_metadata(force=True)["threads"][0]["id"], "env-chat")
        self.assertIsNone(self.m._parse_parent_thread('{"subagent": "invalid"}'))

    def test_missing_db_degrades_to_empty(self):
        meta = self.m.read_codex_metadata(codex_home=self.root / "nope", force=True)
        self.assertEqual(meta["threads"], [])
        out = self.m.build_project_tree(metadata=meta, runtime_agents=[], runtime_turns=[])
        self.assertEqual(out["tree"], [])
        self.assertEqual(out["meta"]["totalThreadsObserved"], 0)

    def test_sensitive_columns_are_not_queried(self):
        self._write_state(
            threads=[
                thread(id="chat-1", title="t", thread_source="user",
                       cwd=r"C:\proj\a", recency_at_ms=1,
                       preview="SECRET_PREVIEW", first_user_message="SECRET_PROMPT",
                       tokens_used=123, rollout_path=r"C:\rollout"),
            ],
        )
        accessed = []
        orig_connect = self.m._connect_ro

        def wrapped(path):
            conn = orig_connect(path)

            def authorizer(action, arg1, arg2, dbname, source):
                if action == sqlite3.SQLITE_READ and arg2:
                    accessed.append(arg2)
                return sqlite3.SQLITE_OK

            conn.set_authorizer(authorizer)
            return conn

        with mock.patch.object(self.m, "_connect_ro", side_effect=wrapped):
            meta = self.m.read_codex_metadata(codex_home=self.codex_home, force=True)

        self.assertEqual(len(meta["threads"]), 1)
        self.assertTrue(accessed)
        self.assertFalse(set(accessed) & set(self.m.SENSITIVE_COLUMNS))

    def test_namespace_isolation_legacy_never_maps_to_wrong_app_id(self):
        # A thread assigned via A-namespace assignments must not collide with a
        # same-looking legacy B id in the state projects table.
        self._write_state(
            threads=[
                thread(id="chat-1", title="t", thread_source="user",
                       cwd=r"C:\proj\a", project_id="B-1", recency_at_ms=1),
            ],
            projects=[{"id": "B-1", "name": "legacy-name"}],
            roots=[{"project_id": "B-1", "path": r"C:\proj\a"}],
        )
        self._write_global(
            local_projects={"A-9": {"name": "app-name", "rootPaths": [r"C:\proj\a"]}},
            bridge={"local": {"A-9": "B-1"}},
        )
        tree = self._build()["tree"]
        self.assertEqual(tree[0]["id"], "A-9")
        self.assertEqual(tree[0]["name"], "app-name")


if __name__ == "__main__":
    unittest.main()
