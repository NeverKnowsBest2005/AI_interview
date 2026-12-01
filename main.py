import json
from contextlib import asynccontextmanager
from uuid import uuid4

import anyio
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse

from agent import ResetRequest, UserContent, store, stream_answer


@asynccontextmanager
async def lifespan(_: FastAPI):
    yield
    # 退出时关掉 sqlite 连接，让 WAL 正常落盘、不加锁
    store.close()


app = FastAPI(lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
    allow_methods=["*"], allow_headers=["*"],
)


def sse(event: dict) -> str:
    """按 SSE 规范编码一帧：data: <json> 加一个空行结尾。"""
    return f"data: {json.dumps(event, ensure_ascii=False)}\n\n"


@app.post("/api")
async def get_api(user_content: UserContent):
    # 前端第一次请求可能没带 id，后端生成一个并通过 session 事件告诉前端存起来
    session_id = user_content.session_id or uuid4().hex

    async def event_stream():
        # 先发一个注释帧，让浏览器立刻拿到响应头，进入“已连接”状态
        yield ": connected\n\n"
        yield sse({"type": "session", "session_id": session_id})

        agen = stream_answer(session_id, user_content.content)
        try:
            async for event in agen:
                yield sse(event)
        except Exception as exc:  # 上游报错也要以 SSE 形式告诉前端，否则前端只能看到连接中断
            yield sse({"type": "error", "message": str(exc)})
        finally:
            # 用户点“停止”时客户端断开，这里要把内层生成器关掉：
            # 它自己的 finally 负责保存已生成的内容和关闭上游连接。
            with anyio.CancelScope(shield=True):
                await agen.aclose()

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",  # 关掉 nginx 缓冲，否则 token 会被攒着一起发
        },
    )


@app.get("/api/history/{session_id}")
def get_history(session_id: str):
    """刷新页面后用它把聊天记录恢复出来。"""
    return {"session_id": session_id, "messages": store.history(session_id)}


@app.get("/api/sessions")
def list_sessions(limit: int = 50):
    """会话列表：记忆落到 SQLite 之后，重启进程也还能看到之前聊过什么。"""
    return {"sessions": store.list_sessions(limit=limit)}


@app.post("/api/reset")
def reset(req: ResetRequest):
    """开始新对话：丢掉这个 session 的历史。"""
    store.reset(req.session_id)
    return {"ok": True}
