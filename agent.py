import os
from typing import AsyncIterator

import anyio
from openai import AsyncOpenAI
from dotenv import load_dotenv
from pydantic import BaseModel

from memory import MAX_HISTORY_MESSAGES, MemoryStore  # noqa: F401  兼容旧引用 agent.MAX_HISTORY_MESSAGES


load_dotenv()


class UserContent(BaseModel):
    content: str
    # 会话 id：前端生成并存在 localStorage 里；为空时后端会新发一个
    session_id: str | None = None


class ResetRequest(BaseModel):
    session_id: str


system_prompt_path = os.environ.get("SYSTEM_PROMPT_PATH", "system_prompt.txt")

with open(system_prompt_path, "r", encoding="UTF-8") as f:
    system_prompt = f.read()


# 会话记忆：存在 SQLite 里（见 memory.py），进程重启后历史不会丢。
# 接口和之前的内存版一致：history / append_turn / reset。
store = MemoryStore()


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
    thoughts: list[str] = []
    try:
        async for chunk in response:
            if not chunk.choices:
                continue

            choice = chunk.choices[0]
            delta = choice.delta

            reasoning = getattr(delta, "reasoning_content", None)
            if reasoning:
                thoughts.append(reasoning)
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
        # 思考过程也一起存下来，排查“模型当时怎么想的”时有用
        store.append_turn(session_id, content, "".join(parts), reasoning="".join(thoughts))

        # 断开时上游连接也要关掉，别让计费继续跑；用 shield 保证取消过程中也能关
        with anyio.CancelScope(shield=True):
            try:
                await response.close()
            except Exception:
                pass
