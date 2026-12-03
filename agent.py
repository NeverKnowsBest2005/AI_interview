import asyncio
import os
from typing import AsyncIterator

import anyio
from openai import AsyncOpenAI
from dotenv import load_dotenv
from pydantic import BaseModel

from memory import (  # noqa: F401  兼容旧引用 agent.MAX_HISTORY_MESSAGES
    MAX_HISTORY_MESSAGES,
    MEMORY_KINDS,
    MEMORY_SCOPES,
    MemoryStore,
)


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

# 记忆相关开关，默认全开；测试里用环境变量关掉，免得每次都调模型提炼
MEMORY_CONTEXT_ENABLED = os.environ.get("MEMORY_CONTEXT", "1") not in {"0", "false", "False"}
MEMORY_AUTO_EXTRACT = os.environ.get("MEMORY_AUTO_EXTRACT", "1") not in {"0", "false", "False"}
MEMORY_WIKI_AUTO = os.environ.get("MEMORY_WIKI_AUTO", "1") not in {"0", "false", "False"}


_MEMORY_SYSTEM = """你是面试助手的记忆整理器。读一轮对话，提炼值得以后记住的信息。

只输出 JSON：
{"memories": [{"scope": "user|project",
               "kind": "fact|preference|profile|state|decision|todo|open_question",
               "content": "一句话",
               "tags": "逗号分隔的关键词",
               "importance": 1-5}],
 "wiki": [{"path": "topic/xxx", "kind": "topic|entity|decision|comparison|overview",
           "title": "标题", "description": "一两句摘要", "body": "正文"}]}

规则：
- user：跨会话稳定的信息（身份、偏好、目标、技能、做过的项目）；
  project：当前面试/项目里的进展（已确认的决定、待办、还没解决的问题）。
- 一条只说一件事，50 字以内；不记寒暄、不记助手自己的输出、不记临时的语气词。
- 没有值得记的内容就返回 {"memories": [], "wiki": []}；宁缺毋滥，memories 最多 5 条。
- 输入里会给出"已知记忆"。已经记过的内容不要换个说法重复输出；只有信息更新或补充了细节时才写新条目。
- wiki 只在出现"以后还能复用的结论/方法论/方案对比"时才写，最多 1 条，body 不超过 400 字；
  普通闲聊、单次问答不建页。path 用命名空间：topic/、entity/、decision/、comparison/、overview/。
"""


async def remember_turn(session_id: str, question: str, answer: str) -> None:
    """一轮结束后，让模型把值得记的部分整理成 L0/L1 条目（和可选的知识页）。"""
    from tools.common import as_int, as_items, as_text, chat_json  # 延迟导入，省掉不必要的 openai 初始化

    # 把已经记过的内容带上，否则模型会换个说法重复记一遍（例如“我叫张伟”和“用户叫张伟”）
    known: list[dict] = []
    for item in store.search_memories(question, limit=8) + store.list_memories(scope="user", limit=10):
        if not any(known_item["content"] == item["content"] for known_item in known):
            known.append(item)
    known_text = "\n".join(
        f"- [{item['scope']}/{item['kind']}] {item['content']}" for item in known[:12]
    ) or "（空）"

    data = await chat_json(
        _MEMORY_SYSTEM,
        f"已知记忆：\n{known_text}\n\n本轮对话：\n用户：{question}\n助手：{answer}",
        temperature=0.1,
    )

    for item in as_items(data.get("memories"))[:5]:
        scope = as_text(item.get("scope"))
        kind = as_text(item.get("kind"))
        content = as_text(item.get("content"))
        if scope not in MEMORY_SCOPES or kind not in MEMORY_KINDS or not content:
            continue
        if any(item["content"] == content for item in known):
            continue
        store.add_memory(
            scope,
            kind,
            content,
            tags=as_text(item.get("tags")),
            source="auto",
            importance=as_int(item.get("importance"), 3),
            session_id=session_id,
        )

    if MEMORY_WIKI_AUTO:
        for page in as_items(data.get("wiki"))[:1]:
            path = as_text(page.get("path"))
            body = as_text(page.get("body"))
            if not path or not body:
                continue
            store.upsert_wiki(
                path,
                kind=as_text(page.get("kind"), "topic"),
                title=as_text(page.get("title")),
                description=as_text(page.get("description")),
                body=body,
                source="auto",
            )


_client = None


async def _extract_memory(session_id: str, question: str, answer: str) -> None:
    """后台提炼的包装：失败只记日志不影响对话，也不让 asyncio 报 “never retrieved”。"""
    try:
        await remember_turn(session_id, question, answer)
    except Exception:
        pass

# 后台提炼任务：必须留引用，否则事件循环可能提前回收；同一会话的上一轮任务在下一轮开始时先等落地
_background_tasks: set[asyncio.Task] = set()
_pending_memory: dict[str, asyncio.Task] = {}


def _forget_task(task: asyncio.Task) -> None:
    _background_tasks.discard(task)
    for sid, pending in list(_pending_memory.items()):
        if pending is task:
            _pending_memory.pop(sid, None)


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
    # 上一轮的提炼如果还在后台跑，先等它落地：否则本轮 build_context 看不到刚聊过的内容
    pending = _pending_memory.pop(session_id, None)
    if pending is not None and not pending.done():
        try:
            await asyncio.shield(pending)
        except Exception:
            pass

    # 先按本轮问题检索记忆，把 L0/L1/知识页/L2 拼成一段，追在人设后面
    context = store.build_context(session_id, content) if MEMORY_CONTEXT_ENABLED else ""
    system_text = system_prompt
    if context:
        system_text = (
            f"{system_prompt}\n\n"
            "# 记忆上下文\n"
            "以下是服务端从长期记忆和知识页里检索到的内容，回答时参考；"
            "不要逐条复述，也不要提及“记忆库”这类内部机制。\n\n"
            f"{context}"
        )

    # 用户上传的简历/简介：整份太长，按预算截断后每轮都带上（不受 MEMORY_CONTEXT 开关影响）
    documents = store.documents_text(session_id)
    if documents:
        system_text = (
            f"{system_text}\n\n"
            "# 候选人上传的文档\n"
            "下面是候选人上传的材料，提问和评价要以它为依据；不要逐字念文档，"
            "也不要编造文档里没有的经历。\n\n"
            f"{documents}"
        )

    messages = [
        {"role": "system", "content": system_text},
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

        # 一轮结束后提炼记忆：放后台跑，别让 SSE 连接多挂一两秒等提炼完成；
        # 失败了不影响这轮对话，下次请求自然会补记
        if MEMORY_AUTO_EXTRACT and parts:
            task = asyncio.create_task(_extract_memory(session_id, content, "".join(parts)))
            _background_tasks.add(task)
            _pending_memory[session_id] = task
            task.add_done_callback(_forget_task)
