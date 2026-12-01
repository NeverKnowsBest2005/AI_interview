import os
import threading
from typing import AsyncIterator

import anyio
from openai import AsyncOpenAI
from dotenv import load_dotenv
from pydantic import BaseModel


load_dotenv()

# 一次会话最多保留多少条历史消息（user 和 assistant 各算一条，40 条 = 20 轮）
MAX_HISTORY_MESSAGES = 40


class UserContent(BaseModel):
    content: str
    # 会话 id：前端生成并存在 localStorage 里；为空时后端会新发一个
    session_id: str | None = None


class ResetRequest(BaseModel):
    session_id: str


system_prompt_path = os.environ.get("SYSTEM_PROMPT_PATH", "system_prompt.txt")

with open(system_prompt_path, "r", encoding="UTF-8") as f:
    system_prompt = f.read()


class ConversationStore:
    """进程内的会话记忆：session_id -> 消息列表。

    这是最小可用实现，进程重启后历史会清空。要持久化的话，
    把这几个方法换成读写 SQLite / Redis 即可，上层代码不用动。
    """

    def __init__(self) -> None:
        # 请求可能被并发处理，读写都要加锁
        self._lock = threading.Lock()
        self._data: dict[str, list[dict]] = {}

    def history(self, session_id: str) -> list[dict]:
        """返回一份拷贝，避免调用方遍历时被别的请求改掉。"""
        with self._lock:
            return list(self._data.get(session_id, []))

    def append_turn(self, session_id: str, user_text: str, assistant_text: str) -> None:
        # 模型只吐了思考、没吐正文（比如刚连上就被打断），这一轮就不记
        if not assistant_text:
            return
        with self._lock:
            messages = self._data.setdefault(session_id, [])
            messages.append({"role": "user", "content": user_text})
            messages.append({"role": "assistant", "content": assistant_text})
            # 超出上限就从最旧的开始丢；一轮两条，所以成对丢，不会把 user/assistant 拆散
            overflow = len(messages) - MAX_HISTORY_MESSAGES
            if overflow > 0:
                del messages[:overflow]

    def reset(self, session_id: str) -> None:
        with self._lock:
            self._data.pop(session_id, None)


store = ConversationStore()


_client = None


def get_client() -> AsyncOpenAI:
    """延迟创建 client，避免 import 阶段因为缺 key 直接崩掉。"""
    global _client
    if _client is None:
        _client = AsyncOpenAI(
            api_key=os.environ.get("DEEPSEEK_API_KEY"),
            base_url=os.environ.get("BASE_URL"),
        )
    return _client


async def stream_answer(session_id: str, content: str) -> AsyncIterator[dict]:
    """把模型输出拆成一个个事件，交给上层编码成 SSE。

    每次请求都带上该会话的全部历史，模型才能“记得”前面聊过什么。

    事件格式：
        {"type": "reasoning", "text": "..."}  思考过程（思考模式下才有）
        {"type": "content",   "text": "..."}  正文增量
        {"type": "done",      "reason": "stop"} 结束标记
    """
    messages = [
        {"role": "system", "content": system_prompt},
        *store.history(session_id),
        {"role": "user", "content": content},
    ]

    response = await get_client().chat.completions.create(
        model="deepseek-flash",
        messages=messages,
        stream=True,
        reasoning_effort="high",
        extra_body={"thinking": {"type": "enabled"}},
    )

    parts: list[str] = []
    try:
        async for chunk in response:
            if not chunk.choices:
                continue

            choice = chunk.choices[0]
            delta = choice.delta

            reasoning = getattr(delta, "reasoning_content", None)
            if reasoning:
                yield {"type": "reasoning", "text": reasoning}

            if delta.content:
                parts.append(delta.content)
                yield {"type": "content", "text": delta.content}

            if choice.finish_reason:
                yield {"type": "done", "reason": choice.finish_reason}
    finally:
        # 无论是正常结束、上游报错，还是用户点了“停止”（客户端断开），都会走到这里：
        # 用异步生成器就是为了这一步——同步生成器卡在线程池的 next() 上时关不掉，
        # finally 永远不会执行，用户一停止这一轮对话就丢了。
        store.append_turn(session_id, content, "".join(parts))

        # 断开时上游连接也要关掉，别让计费继续跑；用 shield 保证取消过程中也能关
        with anyio.CancelScope(shield=True):
            try:
                await response.close()
            except Exception:
                pass
