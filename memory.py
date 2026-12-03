"""分层记忆：SQLite 持久化，供 agent 每次请求时装配上下文。

一张库里有四张表，分三层使用：

    L2  近期对话     messages       一轮一轮的原文（user / assistant / system）
    L1  项目状态     memory_store    当前面试/项目的进展：决定、待办、未解决问题
    L0  长期事实     memory_store    跨会话稳定的信息：身份、偏好、目标、技能
        知识页       wiki_pages      可复用的知识（方法论、结论、模板），按 path 索引

    sessions 只记录会话本身（标题、轮数、最后活跃时间）。

几条设计取舍：

- 消息只追加，不因为超过上限而删除；`history()` 每次只取最近
  MAX_HISTORY_MESSAGES 条交给模型，历史本身完整留在库里。
- 长期事实和项目状态进 `memory_store`，用 scope 区分（user / project），
  用 kind 区分语义（fact / preference / profile / state / decision / todo /
  open_question），检索时 scope 过滤、kind 只是标签。
- 写入做去重：同 scope、同 kind、同内容的记忆只更新时间和重要度，不重复记。
- wiki 页面用"新页取代旧页"的方式演进（superseded_by + visible=0），
  旧的还留在库里可追溯，检索和注入只看 visible=1 的。
- 检索是混合的：词法 BM25 + 字符三元组向量余弦，用 RRF 融合两个排名。
  中文没有空格，tokenizer 用字 + 二元组；向量用特征哈希，不引入额外依赖。
- 上下文按预算裁剪（默认 L0 2500 / L1 1500 / wiki 1200 / L2 1000 字符），
  每段单独截断，保证注入的 system prompt 不会无限膨胀。
- SQLite 单写多读：一个连接 + 进程内锁把写串行化，WAL 让读不阻塞写。
- 数据库默认落在 <项目根>/data/memory.db，可用环境变量 MEMORY_DB_PATH 覆盖。
"""

import json
import math
import os
import re
import sqlite3
import threading
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

# 一次会话最多把多少条历史交给模型（user / assistant 各算一条，40 条 = 20 轮）
MAX_HISTORY_MESSAGES = 40

# 表结构版本，存在 SQLite 的 PRAGMA user_version 里；改表结构时 +1 并加迁移
SCHEMA_VERSION = 4

# 各层注入 system prompt 的字符预算
CONTEXT_BUDGETS = {"L0": 2500, "L1": 1500, "wiki": 1200, "L2": 1000}

MEMORY_SCOPES = ("user", "project")
MEMORY_KINDS = ("fact", "preference", "profile", "state", "decision", "todo", "open_question")

_PROJECT_ROOT = Path(__file__).resolve().parent
DEFAULT_DB_PATH = _PROJECT_ROOT / "data" / "memory.db"

_V1_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id         TEXT PRIMARY KEY,
    title      TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    turns      INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS messages (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    role       TEXT NOT NULL CHECK (role IN ('user', 'assistant', 'system')),
    content    TEXT NOT NULL,
    reasoning  TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_messages_session ON messages (session_id, id);
"""

_V2_SCHEMA = """
CREATE TABLE IF NOT EXISTS memory_store (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    scope      TEXT NOT NULL CHECK (scope IN ('user', 'project')),
    kind       TEXT NOT NULL,
    content    TEXT NOT NULL,
    tags       TEXT NOT NULL DEFAULT '',
    source     TEXT NOT NULL DEFAULT '',
    importance INTEGER NOT NULL DEFAULT 3,
    session_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_memory_scope ON memory_store (scope, updated_at);
CREATE UNIQUE INDEX IF NOT EXISTS idx_memory_dedupe ON memory_store (scope, kind, content);

CREATE TABLE IF NOT EXISTS wiki_pages (
    path          TEXT PRIMARY KEY,
    kind          TEXT NOT NULL DEFAULT 'topic',
    title         TEXT NOT NULL DEFAULT '',
    description   TEXT NOT NULL DEFAULT '',
    body          TEXT NOT NULL DEFAULT '',
    source        TEXT NOT NULL DEFAULT '',
    superseded_by TEXT NOT NULL DEFAULT '',
    visible       INTEGER NOT NULL DEFAULT 1,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_wiki_kind ON wiki_pages (kind, visible);
"""

_V3_SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    filename   TEXT NOT NULL,
    chars      INTEGER NOT NULL DEFAULT 0,
    text       TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_documents_session ON documents (session_id, updated_at);
-- 同一会话同名文件视为“重新上传”，覆盖旧版本
CREATE UNIQUE INDEX IF NOT EXISTS idx_documents_name ON documents (session_id, filename);
"""

# v4：面试参数（评分维度 / 行为调节）与每场面试的时长预算
_V4_SCHEMA = """
CREATE TABLE IF NOT EXISTS interview_params (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    key         TEXT NOT NULL UNIQUE,
    kind        TEXT NOT NULL CHECK (kind IN ('dimension', 'behavior')),
    label       TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    weight      INTEGER NOT NULL DEFAULT 0,
    config      TEXT NOT NULL DEFAULT '{}',
    enabled     INTEGER NOT NULL DEFAULT 1,
    builtin     INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_params_kind ON interview_params (kind, enabled);

CREATE TABLE IF NOT EXISTS session_budget (
    session_id     TEXT PRIMARY KEY,
    base_minutes   INTEGER NOT NULL DEFAULT 30,
    budget_minutes INTEGER NOT NULL DEFAULT 30,
    applied        TEXT NOT NULL DEFAULT '[]',
    updated_at     TEXT NOT NULL
);
"""


def resolve_db_path(path: str | os.PathLike[str] | None = None) -> Path:
    """优先用显式传入的路径，其次环境变量，最后落到项目下的 data/memory.db。"""
    if path is not None:
        return Path(path)
    env_path = os.environ.get("MEMORY_DB_PATH")
    return Path(env_path) if env_path else DEFAULT_DB_PATH


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _short_title(text: str, length: int = 30) -> str:
    """拿首轮问题当会话标题，太长就截断，方便 /api/sessions 列表展示。"""
    title = " ".join(text.split())
    return title if len(title) <= length else title[: length - 1] + "…"


def _clean(text: Any, limit: int = 2000) -> str:
    """记忆正文压成一行、去掉多余空白，超长截断。"""
    value = " ".join(str(text or "").split())
    return value if len(value) <= limit else value[: limit - 1] + "…"


def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _json_loads(text: str) -> Any:
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        raise ValueError("invalid json") from None


# ---------------------------------------------------------------- 检索基础


_LATIN = re.compile(r"[a-z0-9_+#./-]+|[一-鿿]+")


def tokenize(text: str) -> list[str]:
    """英文按词、中文按字 + 二元组切分，够 BM25 用了。"""
    lowered = (text or "").lower()
    tokens: list[str] = []
    for match in _LATIN.finditer(lowered):
        chunk = match.group(0)
        if chunk[0].isascii():
            tokens.append(chunk)
        else:
            tokens.extend(chunk)
            tokens.extend(chunk[i : i + 2] for i in range(len(chunk) - 1))
    return tokens


_VEC_DIM = 256


def _vectorize(text: str) -> list[float]:
    """特征哈希：把 token 映射到 256 维，自带归一化。"""
    vec = [0.0] * _VEC_DIM
    for token in tokenize(text):
        vec[zlib.crc32(token.encode("utf-8")) % _VEC_DIM] += 1.0
    norm = math.sqrt(sum(value * value for value in vec))
    return [value / norm for value in vec] if norm else vec


def _cosine(left: list[float], right: list[float]) -> float:
    return sum(a * b for a, b in zip(left, right))


class _BM25:
    """极简 BM25，语料是几条到几千条记忆，直接算就行。"""

    def __init__(self, docs: list[list[str]], k1: float = 1.5, b: float = 0.75) -> None:
        self.docs = docs
        self.k1, self.b = k1, b
        self.total = len(docs)
        self.avgdl = sum(len(doc) for doc in docs) / self.total if self.total else 0.0
        df: dict[str, int] = {}
        for doc in docs:
            for token in set(doc):
                df[token] = df.get(token, 0) + 1
        self.idf = {
            token: math.log(1 + (self.total - count + 0.5) / (count + 0.5))
            for token, count in df.items()
        }

    def scores(self, query: str) -> list[float]:
        tokens = tokenize(query)
        result = []
        for doc in self.docs:
            length = len(doc)
            counts: dict[str, int] = {}
            for token in doc:
                counts[token] = counts.get(token, 0) + 1
            score = 0.0
            for token in tokens:
                tf = counts.get(token, 0)
                if not tf:
                    continue
                denom = tf + self.k1 * (1 - self.b + self.b * length / (self.avgdl or 1))
                score += self.idf.get(token, 0.0) * tf * (self.k1 + 1) / denom
            result.append(score)
        return result


def _rrf(rankings: Iterable[list[int]], *, k: int = 60) -> dict[int, float]:
    """Reciprocal Rank Fusion：多个排名融合成一个分数，不依赖分值量纲。"""
    fused: dict[int, float] = {}
    for ranking in rankings:
        for rank, index in enumerate(ranking, start=1):
            fused[index] = fused.get(index, 0.0) + 1.0 / (k + rank)
    return fused


def _rank(scores: list[float]) -> list[int]:
    order = sorted(range(len(scores)), key=lambda i: scores[i], reverse=True)
    # 只保留有信号（分数 > 0）的，避免把不相关的东西也排进来
    return [index for index in order if scores[index] > 0]


# ---------------------------------------------------------------- 存储


class MemoryStore:
    """分层记忆的 SQLite 实现。会话历史接口与 v1 保持一致。"""

    def __init__(self, path: str | os.PathLike[str] | None = None) -> None:
        self.path = resolve_db_path(path)
        # ":memory:" 是 sqlite 的特殊值，不能当文件路径去建父目录
        if str(self.path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)

        # 请求可能被并发处理：一个连接 + 锁，避免跨线程用连接时踩 sqlite 的坑
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.execute("PRAGMA synchronous = NORMAL")
        self._conn.execute("PRAGMA busy_timeout = 5000")
        self._migrate()

    # ---------- 建表 / 迁移 ----------

    def _migrate(self) -> None:
        """确保所有版本的建表语句都跑过。

        以前用 user_version 做“跳过已迁移版本”的优化，结果一旦某次建表中途失败、
        version 又被提前写成新值，库就会永久缺表。这些语句都是 IF NOT EXISTS，
        每次都执行一遍最省心（5 张表，毫秒级）。
        """
        with self._lock:
            self._conn.executescript(_V1_SCHEMA)
            self._conn.executescript(_V2_SCHEMA)
            self._conn.executescript(_V3_SCHEMA)
            self._conn.executescript(_V4_SCHEMA)
            self._seed_params()
            # PRAGMA 不能参数化；SCHEMA_VERSION 是模块内常量，不存在注入
            self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            self._conn.commit()

    # ---------- 面试参数 ----------

    def _seed_params(self) -> None:
        """首次建库时写入内置参数；用户删掉的默认项不会被重复塞回来。"""
        from params import DEFAULT_PARAMS  # 局部导入：params 不依赖 memory，避免循环引用

        now = _now()
        for item in DEFAULT_PARAMS:
            self._conn.execute(
                "INSERT OR IGNORE INTO interview_params "
                "(key, kind, label, description, weight, config, enabled, builtin, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 1, 1, ?, ?)",
                (
                    item["key"],
                    item["kind"],
                    item["label"],
                    item["description"],
                    item["weight"],
                    _json_dumps(item["config"]),
                    now,
                    now,
                ),
            )

    @staticmethod
    def _param_row(row: sqlite3.Row | None) -> dict | None:
        if row is None:
            return None
        item = dict(row)
        try:
            item["config"] = _json_loads(item.get("config") or "{}")
        except ValueError:
            item["config"] = {}
        item["enabled"] = bool(item.get("enabled", 1))
        item["builtin"] = bool(item.get("builtin", 0))
        return item

    def list_params(self, kind: str | None = None, *, enabled_only: bool = False) -> list[dict]:
        sql = "SELECT * FROM interview_params"
        clauses: list[str] = []
        args: list[Any] = []
        if kind:
            clauses.append("kind = ?")
            args.append(kind)
        if enabled_only:
            clauses.append("enabled = 1")
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY kind = 'dimension' DESC, id ASC"
        with self._lock:
            rows = self._conn.execute(sql, args).fetchall()
        return [self._param_row(row) for row in rows]

    def get_param(self, param_id: int) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM interview_params WHERE id = ?", (param_id,)
            ).fetchone()
        return self._param_row(row)

    def add_param(self, fields: dict) -> dict:
        now = _now()
        with self._lock, self._conn:
            cursor = self._conn.execute(
                "INSERT INTO interview_params "
                "(key, kind, label, description, weight, config, enabled, builtin, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?)",
                (
                    fields["key"],
                    fields["kind"],
                    fields["label"],
                    fields.get("description", ""),
                    int(fields.get("weight") or 0),
                    _json_dumps(fields.get("config") or {}),
                    1 if fields.get("enabled", True) else 0,
                    now,
                    now,
                ),
            )
            param_id = int(cursor.lastrowid)
        return self.get_param(param_id)  # type: ignore[return-value]

    def update_param(self, param_id: int, fields: dict) -> dict | None:
        allowed = {"label", "description", "weight", "config", "enabled"}
        updates = {key: value for key, value in fields.items() if key in allowed}
        if not updates:
            return self.get_param(param_id)
        if "config" in updates:
            updates["config"] = _json_dumps(updates["config"] or {})
        if "enabled" in updates:
            updates["enabled"] = 1 if updates["enabled"] else 0
        updates["updated_at"] = _now()

        columns = ", ".join(f"{key} = ?" for key in updates)
        with self._lock, self._conn:
            self._conn.execute(
                f"UPDATE interview_params SET {columns} WHERE id = ?",
                (*updates.values(), param_id),
            )
        return self.get_param(param_id)

    def delete_param(self, param_id: int) -> bool:
        """删除自定义参数；内置参数只允许停用，删了会让默认配置变形。"""
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT builtin FROM interview_params WHERE id = ?", (param_id,)
            ).fetchone()
            if row is None:
                return False
            if row["builtin"]:
                raise ValueError("内置参数不能删除，可以停用")
            self._conn.execute("DELETE FROM interview_params WHERE id = ?", (param_id,))
        return True

    def set_weights(self, weights: dict[int, int]) -> list[dict]:
        """批量改权重，前端拖动滑杆后一次性提交。"""
        now = _now()
        with self._lock, self._conn:
            for param_id, weight in weights.items():
                self._conn.execute(
                    "UPDATE interview_params SET weight = ?, updated_at = ? "
                    "WHERE id = ? AND kind = 'dimension'",
                    (max(0, min(100, int(weight))), now, int(param_id)),
                )
        return self.list_params()

    def reset_params(self) -> list[dict]:
        """删除全部参数并恢复内置默认值。"""
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM interview_params")
            self._seed_params()
        return self.list_params()

    # ---------- 面试时长预算 ----------

    def get_budget(self, session_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM session_budget WHERE session_id = ?", (session_id,)
            ).fetchone()
        if row is None:
            return None
        item = dict(row)
        try:
            item["applied"] = _json_loads(item.get("applied") or "[]")
        except ValueError:
            item["applied"] = []
        return item

    def set_budget(
        self,
        session_id: str,
        base_minutes: int,
        budget_minutes: int,
        applied: list[dict] | None = None,
    ) -> dict:
        now = _now()
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO session_budget (session_id, base_minutes, budget_minutes, applied, updated_at) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(session_id) DO UPDATE SET "
                "  base_minutes = excluded.base_minutes, "
                "  budget_minutes = excluded.budget_minutes, "
                "  applied = excluded.applied, "
                "  updated_at = excluded.updated_at",
                (session_id, int(base_minutes), int(budget_minutes), _json_dumps(applied or []), now),
            )
        return self.get_budget(session_id)  # type: ignore[return-value]

    # ---------- 会话：写 ----------

    def _ensure_session(self, session_id: str, title: str, now: str) -> None:
        self._conn.execute(
            "INSERT OR IGNORE INTO sessions (id, title, created_at, updated_at) VALUES (?, ?, ?, ?)",
            (session_id, title, now, now),
        )

    def append_turn(self, session_id: str, user_text: str, assistant_text: str, *, reasoning: str = "") -> None:
        """记下一轮问答。

        模型只吐了思考、没吐正文（比如刚连上就被打断）时这一轮不记，
        免得历史里留下一个空的 assistant 消息。
        """
        if not assistant_text:
            return

        now = _now()
        title = _short_title(user_text)
        with self._lock, self._conn:
            self._ensure_session(session_id, title, now)
            self._conn.execute(
                "INSERT INTO messages (session_id, role, content, reasoning, created_at) "
                "VALUES (?, 'user', ?, '', ?)",
                (session_id, user_text, now),
            )
            self._conn.execute(
                "INSERT INTO messages (session_id, role, content, reasoning, created_at) "
                "VALUES (?, 'assistant', ?, ?, ?)",
                (session_id, assistant_text, reasoning, now),
            )
            self._conn.execute(
                "UPDATE sessions SET updated_at = ?, turns = turns + 1, "
                "title = CASE WHEN title = '' THEN ? ELSE title END WHERE id = ?",
                (now, title, session_id),
            )

    def reset(self, session_id: str) -> int:
        """彻底忘掉一个会话，返回删掉的消息条数。

        上传的简历也跟着这个会话一起删；用户点“新对话”本来就换了一个 session_id，
        旧文档不会泄漏到新会话里。
        """
        with self._lock, self._conn:
            deleted = self._conn.execute(
                "DELETE FROM messages WHERE session_id = ?", (session_id,)
            ).rowcount
            self._conn.execute("DELETE FROM documents WHERE session_id = ?", (session_id,))
            self._conn.execute("DELETE FROM session_budget WHERE session_id = ?", (session_id,))
            self._conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
        return deleted

    # ---------- 会话：读 ----------

    def history(self, session_id: str, limit: int = MAX_HISTORY_MESSAGES) -> list[dict]:
        """取最近若干条消息，按时间正序返回；保证从 user 开始。"""
        limit = max(2, int(limit))
        with self._lock:
            rows = self._conn.execute(
                "SELECT role, content FROM messages WHERE session_id = ? ORDER BY id DESC LIMIT ?",
                (session_id, limit),
            ).fetchall()

        messages = [{"role": row["role"], "content": row["content"]} for row in rows]
        messages.reverse()
        while messages and messages[0]["role"] != "user":
            messages.pop(0)
        return messages

    def count(self, session_id: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM messages WHERE session_id = ?", (session_id,)
            ).fetchone()
        return int(row[0])

    def get_session(self, session_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT s.id, s.title, s.created_at, s.updated_at, s.turns, "
                "       (SELECT COUNT(*) FROM messages m WHERE m.session_id = s.id) AS messages "
                "  FROM sessions s WHERE s.id = ?",
                (session_id,),
            ).fetchone()
        return dict(row) if row else None

    def list_sessions(self, limit: int = 50) -> list[dict]:
        """按最后活跃时间倒序列出会话，够前端做个历史列表了。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT s.id, s.title, s.created_at, s.updated_at, s.turns, "
                "       (SELECT COUNT(*) FROM messages m WHERE m.session_id = s.id) AS messages "
                "  FROM sessions s ORDER BY s.updated_at DESC, s.id DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
        return [dict(row) for row in rows]

    # ---------- L0 / L1：记忆条目 ----------

    def add_memory(
        self,
        scope: str,
        kind: str,
        content: str,
        *,
        tags: str = "",
        source: str = "",
        importance: int = 3,
        session_id: str = "",
    ) -> dict:
        """新增一条记忆；同 scope + kind + 内容视为同一条，只刷新时间。"""
        if scope not in MEMORY_SCOPES:
            raise ValueError(f"unknown scope: {scope}")
        if kind not in MEMORY_KINDS:
            raise ValueError(f"unknown kind: {kind}")
        text = _clean(content, 500)
        if not text:
            raise ValueError("content is empty")

        now = _now()
        importance = max(1, min(5, int(importance or 3)))
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT id FROM memory_store WHERE scope = ? AND kind = ? AND content = ?",
                (scope, kind, text),
            ).fetchone()
            if row:
                self._conn.execute(
                    "UPDATE memory_store SET updated_at = ?, importance = MAX(importance, ?) WHERE id = ?",
                    (now, importance, row["id"]),
                )
                memory_id = row["id"]
            else:
                cursor = self._conn.execute(
                    "INSERT INTO memory_store "
                    "(scope, kind, content, tags, source, importance, session_id, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (scope, kind, text, _clean(tags, 200), _clean(source, 100), importance, session_id, now, now),
                )
                memory_id = int(cursor.lastrowid)
        return self.get_memory(memory_id)  # type: ignore[return-value]

    def get_memory(self, memory_id: int) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM memory_store WHERE id = ?", (int(memory_id),)
            ).fetchone()
        return dict(row) if row else None

    def update_memory(
        self,
        memory_id: int,
        *,
        content: str | None = None,
        tags: str | None = None,
        importance: int | None = None,
    ) -> dict | None:
        fields: list[str] = []
        values: list[Any] = []
        if content is not None:
            text = _clean(content, 500)
            if not text:
                raise ValueError("content is empty")
            fields.append("content = ?")
            values.append(text)
        if tags is not None:
            fields.append("tags = ?")
            values.append(_clean(tags, 200))
        if importance is not None:
            fields.append("importance = ?")
            values.append(max(1, min(5, int(importance))))
        if not fields:
            return self.get_memory(memory_id)

        fields.append("updated_at = ?")
        values.append(_now())
        values.append(int(memory_id))
        with self._lock, self._conn:
            cursor = self._conn.execute(
                f"UPDATE memory_store SET {', '.join(fields)} WHERE id = ?", values
            )
            if cursor.rowcount == 0:
                return None
        return self.get_memory(memory_id)

    def delete_memory(self, memory_id: int) -> bool:
        with self._lock, self._conn:
            cursor = self._conn.execute("DELETE FROM memory_store WHERE id = ?", (int(memory_id),))
        return cursor.rowcount > 0

    def list_memories(
        self,
        scope: str | None = None,
        kind: str | None = None,
        limit: int = 100,
    ) -> list[dict]:
        sql = "SELECT * FROM memory_store"
        clauses: list[str] = []
        params: list[Any] = []
        if scope:
            clauses.append("scope = ?")
            params.append(scope)
        if kind:
            clauses.append("kind = ?")
            params.append(kind)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY importance DESC, updated_at DESC, id DESC LIMIT ?"
        params.append(max(1, int(limit)))
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    def stats(self) -> dict:
        """各层条数，测试和 /api/memory/stats 用。"""
        with self._lock:
            memories = self._conn.execute(
                "SELECT scope, kind, COUNT(*) AS n FROM memory_store GROUP BY scope, kind"
            ).fetchall()
            wiki = self._conn.execute(
                "SELECT COUNT(*) AS n FROM wiki_pages WHERE visible = 1"
            ).fetchone()["n"]
            total = self._conn.execute("SELECT COUNT(*) AS n FROM memory_store").fetchone()["n"]
            sessions = self._conn.execute("SELECT COUNT(*) AS n FROM sessions").fetchone()["n"]
            messages = self._conn.execute("SELECT COUNT(*) AS n FROM messages").fetchone()["n"]
            documents = self._conn.execute("SELECT COUNT(*) AS n FROM documents").fetchone()["n"]
            params = self._conn.execute("SELECT COUNT(*) AS n FROM interview_params").fetchone()["n"]
        return {
            "sessions": sessions,
            "messages": messages,
            "memories": total,
            "wiki_visible": wiki,
            "documents": documents,
            "params": params,
            # JSON 的 key 只能是字符串，元组键会让 FastAPI 序列化时炸 unhashable list
            "by_scope": {f"{row['scope']}/{row['kind']}": row["n"] for row in memories},
        }

    # ---------- 知识页 ----------

    def upsert_wiki(
        self,
        path: str,
        *,
        kind: str = "topic",
        title: str = "",
        description: str = "",
        body: str = "",
        source: str = "",
        supersedes: str = "",
    ) -> dict:
        """写一页 wiki；传 supersedes 时把旧页标成不可见并指向新页。"""
        key = _clean(path, 200)
        if not key:
            raise ValueError("wiki path is empty")

        now = _now()
        with self._lock, self._conn:
            if supersedes:
                self._conn.execute(
                    "UPDATE wiki_pages SET visible = 0, superseded_by = ?, updated_at = ? "
                    "WHERE path = ? AND path != ?",
                    (key, now, _clean(supersedes, 200), key),
                )
            self._conn.execute(
                "INSERT INTO wiki_pages "
                "(path, kind, title, description, body, source, superseded_by, visible, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, '', 1, ?, ?) "
                "ON CONFLICT(path) DO UPDATE SET "
                "  kind = excluded.kind, title = excluded.title, description = excluded.description, "
                "  body = excluded.body, source = excluded.source, visible = 1, "
                "  superseded_by = '', updated_at = excluded.updated_at",
                (
                    key,
                    _clean(kind, 40) or "topic",
                    _clean(title, 120),
                    _clean(description, 300),
                    str(body or ""),
                    _clean(source, 100),
                    now,
                    now,
                ),
            )
        return self.get_wiki(key)  # type: ignore[return-value]

    def get_wiki(self, path: str) -> dict | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM wiki_pages WHERE path = ?", (path,)).fetchone()
        return dict(row) if row else None

    def list_wiki(self, kind: str | None = None, visible_only: bool = True, limit: int = 100) -> list[dict]:
        sql = "SELECT * FROM wiki_pages"
        clauses: list[str] = []
        params: list[Any] = []
        if visible_only:
            clauses.append("visible = 1")
        if kind:
            clauses.append("kind = ?")
            params.append(kind)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY updated_at DESC, path LIMIT ?"
        params.append(max(1, int(limit)))
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    # ---------- 上传文档 ----------

    def add_document(self, session_id: str, filename: str, text: str) -> dict:
        """存一份解析好的文档；同一会话同名文件视为重新上传，直接覆盖。

        返回不含全文的摘要（列表接口长这样），全文只在注入和详情接口里用。
        """
        key = _clean(filename, 200) or "document"
        body = str(text or "").strip()
        if not body:
            raise ValueError("document text is empty")

        now = _now()
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO documents (session_id, filename, chars, text, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(session_id, filename) DO UPDATE SET "
                "  chars = excluded.chars, text = excluded.text, updated_at = excluded.updated_at",
                (session_id, key, len(body), body, now, now),
            )
            row = self._conn.execute(
                "SELECT id FROM documents WHERE session_id = ? AND filename = ?",
                (session_id, key),
            ).fetchone()
            return self._document_summary(int(row["id"]))

    def _document_summary(self, document_id: int) -> dict:
        row = self._conn.execute(
            "SELECT id, session_id, filename, chars, created_at, updated_at, "
            "substr(text, 1, 160) AS preview FROM documents WHERE id = ?",
            (document_id,),
        ).fetchone()
        return dict(row)

    def list_documents(self, session_id: str, limit: int = 20) -> list[dict]:
        """只返回摘要和 preview，简历全文有几十 KB，列表接口没必要带。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, session_id, filename, chars, created_at, updated_at, "
                "substr(text, 1, 160) AS preview FROM documents "
                "WHERE session_id = ? ORDER BY updated_at DESC, id DESC LIMIT ?",
                (session_id, max(1, int(limit))),
            ).fetchall()
        return [dict(row) for row in rows]

    def get_document(self, document_id: int) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM documents WHERE id = ?", (document_id,)
            ).fetchone()
        return dict(row) if row else None

    def delete_document(self, document_id: int) -> bool:
        with self._lock, self._conn:
            deleted = self._conn.execute(
                "DELETE FROM documents WHERE id = ?", (document_id,)
            ).rowcount
        return deleted > 0

    def documents_text(
        self, session_id: str, *, limit: int = 3, per_doc: int = 4000, total: int = 12000
    ) -> str:
        """拼出注入 system prompt 的文档正文：最近的几份、每份截断、总量再截断。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT filename, text FROM documents WHERE session_id = ? "
                "ORDER BY updated_at DESC, id DESC LIMIT ?",
                (session_id, max(1, int(limit))),
            ).fetchall()
        blocks = [f"【{row['filename']}】\n{row['text'][:per_doc]}" for row in rows]
        return "\n\n".join(blocks)[:total]

    # ---------- 检索 ----------

    def search_memories(self, query: str, *, scope: str | None = None, limit: int = 10) -> list[dict]:
        rows = self.list_memories(scope=scope, limit=1000)
        if not rows:
            return []
        texts = [f"{row['kind']} {row['tags']} {row['content']}" for row in rows]
        bm25 = _BM25([tokenize(text) for text in texts]).scores(query)
        dense = [_cosine(_vectorize(query), _vectorize(text)) for text in texts]
        fused = _rrf([_rank(bm25), _rank(dense)])
        ordered = sorted(fused.items(), key=lambda pair: pair[1], reverse=True)[: max(1, limit)]
        results = []
        for index, score in ordered:
            item = dict(rows[index])
            item["score"] = round(score, 6)
            results.append(item)
        return results

    def search_wiki(self, query: str, *, limit: int = 6) -> list[dict]:
        rows = self.list_wiki(visible_only=True, limit=1000)
        if not rows:
            return []
        texts = [f"{row['path']} {row['title']} {row['description']} {row['body']}" for row in rows]
        bm25 = _BM25([tokenize(text) for text in texts]).scores(query)
        dense = [_cosine(_vectorize(query), _vectorize(text)) for text in texts]
        fused = _rrf([_rank(bm25), _rank(dense)])
        ordered = sorted(fused.items(), key=lambda pair: pair[1], reverse=True)[: max(1, limit)]
        results = []
        for index, score in ordered:
            item = dict(rows[index])
            item["score"] = round(score, 6)
            results.append(item)
        return results

    # ---------- 装配上下文 ----------

    @staticmethod
    def _fit(lines: list[str], budget: int) -> list[str]:
        """按字符预算裁剪一段，单行超长就硬截断。"""
        kept: list[str] = []
        used = 0
        for line in lines:
            line = line.strip()
            if not line:
                continue
            cost = len(line) + 1
            if used + cost > budget:
                if not kept:
                    kept.append(line[: max(0, budget - 1)] + "…")
                break
            kept.append(line)
            used += cost
        return kept

    def build_context(
        self,
        session_id: str,
        query: str,
        *,
        budgets: dict[str, int] | None = None,
        recent: int = 6,
    ) -> str:
        """按 L0 / L1 / wiki / L2 的顺序装配注入用的上下文；没有内容时返回空串。"""
        limits = dict(CONTEXT_BUDGETS)
        if budgets:
            limits.update(budgets)

        query = (query or "").strip()
        searches = self.search_memories(query, limit=30) if query else self.list_memories(limit=30)
        by_scope: dict[str, list[dict]] = {"user": [], "project": []}
        for item in searches:
            by_scope.setdefault(item["scope"], []).append(item)

        def combine(scope: str, key) -> list[dict]:
            """检索命中的排前面，预算没用完再按重要度/时间补最近的条目。"""
            seen: set[int] = set()
            items: list[dict] = []
            for item in by_scope.get(scope, []):
                if item["id"] not in seen:
                    items.append(item)
                    seen.add(item["id"])
            for item in sorted(self.list_memories(scope=scope, limit=100), key=key, reverse=True):
                if item["id"] not in seen:
                    items.append(item)
                    seen.add(item["id"])
            return items

        sections: list[str] = []

        # L0：跨会话稳定的长期事实，按重要度优先
        l0_lines = [f"- [{row['kind']}] {row['content']}" for row in combine("user", lambda row: row["importance"])]
        l0 = self._fit(l0_lines, limits["L0"])
        if l0:
            sections.append("【L0 长期事实】\n" + "\n".join(l0))

        # L1：当前项目/面试的进展
        l1_lines = [f"- [{row['kind']}] {row['content']}" for row in combine("project", lambda row: row["updated_at"])]
        l1 = self._fit(l1_lines, limits["L1"])
        if l1:
            sections.append("【L1 项目状态】\n" + "\n".join(l1))

        # 知识页：可复用的结论/方法论，先给标题和摘要
        wiki = self.search_wiki(query, limit=4) if query else self.list_wiki(limit=4)
        wiki_lines = []
        for page in wiki:
            head = page["title"] or page["path"]
            desc = page["description"] or _clean(page["body"], 120)
            wiki_lines.append(f"- 【{page['path']}】{head}：{desc}")
        wiki_fit = self._fit(wiki_lines, limits["wiki"])
        if wiki_fit:
            sections.append("【知识页】\n" + "\n".join(wiki_fit))

        # L2：最近几轮对话，保证上下文连贯
        l2_lines = [
            f"- {item['role']}: {_clean(item['content'], 300)}"
            for item in self.history(session_id, limit=recent)
        ]
        l2 = self._fit(l2_lines, limits["L2"])
        if l2:
            sections.append("【L2 近期对话】\n" + "\n".join(l2))

        return "\n\n".join(sections)

    # ---------- 生命周期 ----------

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> "MemoryStore":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

