"""会话记忆：用 SQLite 做持久化。

一次记忆由两张表组成：

    sessions                        messages
    id        会话 id（前端生成）     id         自增主键
    title     首轮问题截断后的标题     session_id 属于哪个会话
    created_at / updated_at         role       user / assistant / system
    turns     轮数（只增不减）         content    正文
                                    reasoning  思考过程（可选）
                                    created_at 写入时间

几条设计取舍：

- 消息只追加、不因为超过上限而删除；`history()` 每次只取最近
  MAX_HISTORY_MESSAGES 条交给模型快照，历史本身完整留在库里。
- 取出来的历史会去掉开头不完整的 assistant，保证交给模型的是
  “一整轮一整轮”的对话。
- SQLite 是单写多读：这里用一个连接 + 进程内锁把写串行化，
  再开 WAL 让读不阻塞写，够这个体量的应用用，也不必引入额外依赖。
- 数据库默认落在 <项目根>/data/memory.db，可用环境变量
  MEMORY_DB_PATH 覆盖（测试时指到临时文件就很方便）。
"""

import os
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

# 一次会话最多把多少条历史交给模型（user / assistant 各算一条，40 条 = 20 轮）
MAX_HISTORY_MESSAGES = 40

# 表结构版本，存在 SQLite 的 PRAGMA user_version 里；以后改表结构时 +1 并加迁移
SCHEMA_VERSION = 1

_PROJECT_ROOT = Path(__file__).resolve().parent
DEFAULT_DB_PATH = _PROJECT_ROOT / "data" / "memory.db"

_SCHEMA = """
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


class MemoryStore:
    """会话记忆的 SQLite 实现，接口和之前的内存版保持一致。"""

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
        with self._lock:
            version = self._conn.execute("PRAGMA user_version").fetchone()[0]
            if version >= SCHEMA_VERSION:
                return
            self._conn.executescript(_SCHEMA)
            # PRAGMA 不能参数化；SCHEMA_VERSION 是模块内常量，不存在注入
            self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            self._conn.commit()

    # ---------- 写 ----------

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
        """彻底忘掉一个会话，返回删掉的消息条数。"""
        with self._lock, self._conn:
            deleted = self._conn.execute(
                "DELETE FROM messages WHERE session_id = ?", (session_id,)
            ).rowcount
            self._conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
        return deleted

    # ---------- 读 ----------

    def history(self, session_id: str, limit: int = MAX_HISTORY_MESSAGES) -> list[dict]:
        """取最近若干条消息，按时间正序返回；保证从 user 开始、以 assistant 结束。"""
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

    # ---------- 生命周期 ----------

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> "MemoryStore":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()
