import json
from contextlib import asynccontextmanager
from uuid import uuid4

import anyio
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from agent import ResetRequest, UserContent, store, stream_answer
import params as params_mod
from documents import MAX_UPLOAD_BYTES, DocumentError, extract_text


@asynccontextmanager
async def lifespan(_: FastAPI):
    yield
    # 退出时关掉 sqlite 连接，让 WAL 正常落盘、不加锁
    store.close()


app = FastAPI(lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
    # vite preview / 换端口调试时也放行本机任意端口
    allow_origin_regex=r"http://(localhost|127\.0\.0\.1):\d+",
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


# ---------------------------------------------------------------- 记忆（L0 / L1）


class MemoryItem(BaseModel):
    scope: str
    kind: str
    content: str
    tags: str = ""
    importance: int = 3
    session_id: str = ""


class WikiPage(BaseModel):
    path: str
    kind: str = "topic"
    title: str = ""
    description: str = ""
    body: str = ""
    source: str = ""
    supersedes: str = ""


@app.get("/api/memory")
def list_memories(scope: str | None = None, kind: str | None = None, limit: int = 100):
    """看某层记忆里有什么：scope=user 是长期事实，scope=project 是项目状态。"""
    return {"memories": store.list_memories(scope=scope, kind=kind, limit=limit)}


@app.get("/api/memory/search")
def search_memories(q: str, scope: str | None = None, limit: int = 10):
    """按问题检索：BM25 + 字符向量融合排序。"""
    return {"memories": store.search_memories(q, scope=scope, limit=limit)}


@app.get("/api/memory/stats")
def memory_stats():
    return store.stats()


@app.post("/api/memory")
def add_memory(item: MemoryItem):
    try:
        return store.add_memory(
            item.scope,
            item.kind,
            item.content,
            tags=item.tags,
            importance=item.importance,
            session_id=item.session_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/memory/{memory_id}")
def delete_memory(memory_id: int):
    if not store.delete_memory(memory_id):
        raise HTTPException(status_code=404, detail="memory not found")
    return {"ok": True}


# ---------------------------------------------------------------- 知识页（wiki）


@app.get("/api/wiki")
def list_wiki(kind: str | None = None, limit: int = 100):
    """只返回可见页；被取代的旧页留档用 /api/wiki/{path} 看。"""
    return {"pages": store.list_wiki(kind=kind, limit=limit)}


@app.get("/api/wiki/{path:path}")
def get_wiki(path: str):
    page = store.get_wiki(path)
    if page is None:
        raise HTTPException(status_code=404, detail="wiki page not found")
    return page


@app.post("/api/wiki")
def upsert_wiki(page: WikiPage):
    """写一页知识；传 supersedes 时旧页自动置为不可见。"""
    return store.upsert_wiki(
        page.path,
        kind=page.kind,
        title=page.title,
        description=page.description,
        body=page.body,
        source=page.source,
        supersedes=page.supersedes,
    )


# ---------------------------------------------------------------- 上传文档（简历 / 简介）


@app.post("/api/documents")
async def upload_document(file: UploadFile = File(...), session_id: str = Form("")):
    """接收 PDF、DOCX、TXT、Markdown，抽出文字挂到当前会话上，下一轮对话自动带上。"""
    if not session_id.strip():
        raise HTTPException(status_code=400, detail="缺少 session_id")

    # 多读一个字节就能判断是否超限，不用把超大文件整个读进内存
    data = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"文件超过 {MAX_UPLOAD_BYTES // 1024 // 1024}MB 上限",
        )

    try:
        parsed = extract_text(file.filename or "", data)
    except DocumentError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    document = store.add_document(session_id, parsed["filename"], parsed["text"])
    document["warnings"] = parsed["warnings"]
    return {"document": document}


@app.get("/api/documents/{session_id}")
def list_documents(session_id: str):
    """刷新页面后把已上传的简历列出来（只带预览，不带全文）。"""
    return {"documents": store.list_documents(session_id)}


@app.get("/api/documents/{session_id}/{document_id}")
def get_document(session_id: str, document_id: int):
    document = store.get_document(document_id)
    # 带上 session_id 校验，避免拿到别的会话的简历
    if document is None or document["session_id"] != session_id:
        raise HTTPException(status_code=404, detail="document not found")
    return document


@app.delete("/api/documents/{document_id}")
def delete_document(document_id: int):
    if not store.delete_document(document_id):
        raise HTTPException(status_code=404, detail="document not found")
    return {"ok": True}

# ---------------------------------------------------------------- 面试参数（人工可调）

class ParamIn(BaseModel):
    label: str
    kind: str = "dimension"
    key: str = ""
    description: str = ""
    weight: int = 0
    config: dict | None = None
    enabled: bool = True


class ParamPatch(BaseModel):
    label: str | None = None
    description: str | None = None
    weight: int | None = None
    config: dict | None = None
    enabled: bool | None = None


class WeightsIn(BaseModel):
    weights: dict[int, int]


class PreviewIn(BaseModel):
    base_minutes: int = 30
    signals: dict[str, float] = {}


def _params_view(rows: list[dict]) -> dict:
    normalized = params_mod.normalize_weights(rows)
    share = {row["id"]: row.get("normalized") for row in normalized if row["kind"] == "dimension"}
    view = []
    for row in rows:
        item = dict(row)
        item["normalized"] = share.get(row["id"])
        view.append(item)
    return {
        "params": view,
        "weight_total": params_mod.weight_total(rows),
        "signals": params_mod.signals_of(rows),
    }


@app.get("/api/params")
def list_params(kind: str | None = None):
    """面试参数列表：dimension 是评分维度，behavior 是行为调节。"""
    return _params_view(store.list_params(kind=kind))


@app.post("/api/params")
def create_param(item: ParamIn):
    try:
        fields = params_mod.validate(item.model_dump(), existing=store.list_params())
        return store.add_param(fields)
    except params_mod.ParamError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.patch("/api/params/{param_id}")
def update_param(param_id: int, item: ParamPatch):
    if store.get_param(param_id) is None:
        raise HTTPException(status_code=404, detail="param not found")
    payload = {key: value for key, value in item.model_dump().items() if value is not None}
    try:
        if "weight" in payload:
            payload["weight"] = max(0, min(100, int(payload["weight"])))
        if "label" in payload and not str(payload["label"]).strip():
            raise params_mod.ParamError("label 不能为空")
        if "config" in payload:
            payload["config"] = params_mod.validate(
                {"label": payload.get("label") or "x", "kind": "behavior", "config": payload["config"]},
                existing=[],
            )["config"]
        return store.update_param(param_id, payload)
    except (params_mod.ParamError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/params/{param_id}")
def delete_param(param_id: int):
    try:
        if not store.delete_param(param_id):
            raise HTTPException(status_code=404, detail="param not found")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True}


@app.put("/api/params/weights")
def save_weights(item: WeightsIn):
    """批量保存拖动的权重；只影响 dimension。"""
    return _params_view(store.set_weights(item.weights))


@app.post("/api/params/reset")
def reset_params():
    return _params_view(store.reset_params())


@app.post("/api/params/preview")
def preview_budget(item: PreviewIn):
    """给一组观察信号，算出这场面试的时长预算，前端用来解释规则效果。"""
    rows = store.list_params(enabled_only=True)
    result = params_mod.apply_rules(rows, item.signals, item.base_minutes)
    result["brief"] = params_mod.build_brief(rows, item.base_minutes)
    return result

