"""memory.py 的单元测试：跑 `.venv\\Scripts\\python.exe -m unittest -v tests.test_memory`。"""

import os
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path

from memory import (
    MAX_HISTORY_MESSAGES,
    MEMORY_KINDS,
    SCHEMA_VERSION,
    MemoryStore,
    _V1_SCHEMA,
)


class StoreTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Path(self._tmp.name) / "memory.db"
        self.store = MemoryStore(self.db)

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()


class SessionTests(StoreTestCase):
    def test_append_and_read_history(self) -> None:
        self.store.append_turn("s1", "你好", "你好，我是面试官", reasoning="想一想")
        self.store.append_turn("s1", "我做过判题系统", "能具体讲讲队列吗")

        history = self.store.history("s1")
        self.assertEqual([item["role"] for item in history], ["user", "assistant", "user", "assistant"])
        self.assertEqual(history[0]["content"], "你好")
        self.assertEqual(self.store.count("s1"), 4)

        session = self.store.get_session("s1")
        self.assertEqual(session["turns"], 2)
        self.assertEqual(session["title"], "你好")

    def test_empty_assistant_is_not_recorded(self) -> None:
        self.store.append_turn("s1", "在吗", "")
        self.assertEqual(self.store.count("s1"), 0)

    def test_history_starts_with_user_and_respects_limit(self) -> None:
        for index in range(30):
            self.store.append_turn("s1", f"问题{index}", f"回答{index}")

        history = self.store.history("s1", limit=MAX_HISTORY_MESSAGES)
        self.assertEqual(len(history), MAX_HISTORY_MESSAGES)
        self.assertEqual(history[0]["role"], "user")
        self.assertEqual(history[-1]["content"], "回答29")

    def test_reset_removes_session(self) -> None:
        self.store.append_turn("s1", "你好", "你好")
        self.assertEqual(self.store.reset("s1"), 2)
        self.assertEqual(self.store.count("s1"), 0)
        self.assertIsNone(self.store.get_session("s1"))

    def test_resolve_db_path_prefers_env(self) -> None:
        old = os.environ.get("MEMORY_DB_PATH")
        os.environ["MEMORY_DB_PATH"] = str(self.db)
        other = MemoryStore()
        try:
            self.assertEqual(Path(other.path), self.db)
        finally:
            other.close()
            if old is None:
                os.environ.pop("MEMORY_DB_PATH", None)
            else:
                os.environ["MEMORY_DB_PATH"] = old


class MemoryItemTests(StoreTestCase):
    def test_add_dedupe_update_delete(self) -> None:
        first = self.store.add_memory("user", "preference", "用户要求用中文回答", importance=4)
        same = self.store.add_memory("user", "preference", "用户要求用中文回答", importance=2)
        self.assertEqual(first["id"], same["id"], "同 scope/kind/content 应该去重")
        self.assertEqual(self.store.list_memories()[0]["importance"], 4, "重要度取最大值")

        updated = self.store.update_memory(first["id"], content="用户要求用中文、简洁回答", importance=5)
        self.assertEqual(updated["content"], "用户要求用中文、简洁回答")
        self.assertEqual(updated["importance"], 5)

        self.assertTrue(self.store.delete_memory(first["id"]))
        self.assertFalse(self.store.delete_memory(first["id"]))
        self.assertEqual(self.store.list_memories(), [])

    def test_invalid_inputs_raise(self) -> None:
        with self.assertRaises(ValueError):
            self.store.add_memory("team", "fact", "x")
        with self.assertRaises(ValueError):
            self.store.add_memory("user", "gossip", "x")
        with self.assertRaises(ValueError):
            self.store.add_memory("user", "fact", "   ")

    def test_list_filters_and_stats(self) -> None:
        self.store.add_memory("user", "fact", "做过判题系统")
        self.store.add_memory("user", "preference", "喜欢中文")
        self.store.add_memory("project", "todo", "补压测数据")
        self.store.upsert_wiki("topic/redis", title="Redis 队列")

        self.assertEqual(len(self.store.list_memories(scope="user")), 2)
        self.assertEqual(len(self.store.list_memories(kind="todo")), 1)
        stats = self.store.stats()
        self.assertEqual(stats["memories"], 3)
        self.assertEqual(stats["wiki_visible"], 1)


class SearchTests(StoreTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.store.add_memory("user", "fact", "做过在线判题系统，用 Redis 的 list 做提交队列")
        self.store.add_memory("user", "preference", "希望用中文交流且回答简洁")
        self.store.add_memory("project", "decision", "报告的综合分由代码加权重算")
        self.store.add_memory("project", "todo", "补充并发压测和死信队列的经历")

    def test_relevant_memory_ranks_first(self) -> None:
        results = self.store.search_memories("Redis 队列怎么保证不丢任务")
        self.assertTrue(results)
        self.assertIn("Redis", results[0]["content"])
        self.assertIn("score", results[0])

    def test_scope_filter(self) -> None:
        results = self.store.search_memories("压测", scope="project")
        self.assertTrue(results)
        self.assertTrue(all(item["scope"] == "project" for item in results))

    def test_irrelevant_query_returns_empty(self) -> None:
        self.assertEqual(self.store.search_memories("quantum chromodynamics"), [])

    def test_english_query_matches_chinese_memory(self) -> None:
        results = self.store.search_memories("redis queue")
        self.assertTrue(results)
        self.assertIn("Redis", results[0]["content"])

    def test_wiki_search_and_supersede(self) -> None:
        self.store.upsert_wiki(
            "topic/retrieval",
            title="混合检索",
            description="BM25 与向量余弦用 RRF 融合",
            body="BM25 负责精确词，字符向量兜住近义表达。",
        )
        old = self.store.get_wiki("topic/retrieval")
        self.assertEqual(old["visible"], 1)

        self.store.upsert_wiki(
            "topic/retrieval-v2",
            title="混合检索（二版）",
            description="补充了预算裁剪",
            body="在 RRF 之后按字符预算裁剪每段。",
            supersedes="topic/retrieval",
        )
        old = self.store.get_wiki("topic/retrieval")
        self.assertEqual(old["visible"], 0)
        self.assertEqual(old["superseded_by"], "topic/retrieval-v2")

        visible = [page["path"] for page in self.store.list_wiki()]
        self.assertEqual(visible, ["topic/retrieval-v2"])
        self.assertEqual(self.store.search_wiki("预算")[0]["path"], "topic/retrieval-v2")


class ContextTests(StoreTestCase):
    def test_build_context_sections_and_budgets(self) -> None:
        self.store.add_memory("user", "profile", "2024 届本科，求职 Python 后端")
        self.store.add_memory("project", "todo", "补充并发压测经历")
        self.store.upsert_wiki("topic/redis", title="Redis 队列", description="list + brpop 的取舍")
        self.store.append_turn("s1", "我做过判题系统", "讲讲队列怎么设计的")

        context = self.store.build_context(
            "s1",
            "Redis 队列",
            budgets={"L0": 200, "L1": 200, "wiki": 200, "L2": 200},
        )
        for title in ("【L0 长期事实】", "【L1 项目状态】", "【知识页】", "【L2 近期对话】"):
            self.assertIn(title, context)
        self.assertIn("Python 后端", context)
        self.assertIn("topic/redis", context)

        sections = context.split("\n\n")
        for section in sections:
            lines = section.splitlines()
            body_length = sum(len(line) + 1 for line in lines[1:])
            self.assertLessEqual(body_length, 200, section[:40])

    def test_budget_truncates_long_lines(self) -> None:
        self.store.add_memory("user", "fact", "很长的记忆" * 100)
        context = self.store.build_context("s1", "记忆", budgets={"L0": 30, "L1": 10, "wiki": 10, "L2": 10})
        first = context.splitlines()[1]
        self.assertLessEqual(len(first), 30)
        self.assertTrue(first.endswith("…"))

    def test_empty_store_returns_empty_context(self) -> None:
        self.assertEqual(self.store.build_context("nobody", "你好"), "")


class MigrationTests(unittest.TestCase):
    def test_v1_database_is_migrated_in_place(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "old.db"
            conn = sqlite3.connect(str(path))
            conn.executescript(_V1_SCHEMA)
            conn.execute("PRAGMA user_version = 1")
            conn.execute(
                "INSERT INTO sessions (id, title, created_at, updated_at, turns) VALUES (?, ?, ?, ?, ?)",
                ("s1", "旧会话", "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z", 1),
            )
            conn.execute(
                "INSERT INTO messages (session_id, role, content, reasoning, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                ("s1", "user", "老消息", "", "2026-01-01T00:00:00Z"),
            )
            conn.commit()
            conn.close()

            store = MemoryStore(path)
            try:
                version = store._conn.execute("PRAGMA user_version").fetchone()[0]
                self.assertEqual(version, SCHEMA_VERSION)
                self.assertEqual(store.count("s1"), 1, "旧消息应该保留")
                self.assertEqual(store.add_memory("user", "fact", "迁移后能写记忆")["content"], "迁移后能写记忆")
                names = {
                    row[0]
                    for row in store._conn.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table'"
                    ).fetchall()
                }
                self.assertTrue({"memory_store", "wiki_pages"} <= names)
            finally:
                store.close()

    def test_data_survives_reopen(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "persist.db"
            store = MemoryStore(path)
            store.add_memory("project", "decision", "持久化测试")
            store.upsert_wiki("topic/persist", title="持久化")
            store.close()

            again = MemoryStore(path)
            try:
                self.assertEqual(again.list_memories()[0]["content"], "持久化测试")
                self.assertEqual(again.get_wiki("topic/persist")["title"], "持久化")
            finally:
                again.close()


class ConcurrencyTests(unittest.TestCase):
    def test_parallel_writes_are_serialized(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = MemoryStore(Path(tmp) / "concurrent.db")
            errors: list[BaseException] = []

            def worker(index: int) -> None:
                try:
                    for step in range(20):
                        store.add_memory("user", "fact", f"线程{index}-第{step}条")
                except BaseException as exc:  # pragma: no cover - 只在失败时触发
                    errors.append(exc)

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

            try:
                self.assertEqual(errors, [])
                self.assertEqual(len(store.list_memories(limit=1000)), 8 * 20)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
