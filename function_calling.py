"""把 tools_schema/ 里的函数定义接到 tools/ 下的实现上。

对外提供四样东西：
- TOOL_SCHEMAS     : 四个函数的 JSON Schema，直接塞进 chat.completions 的 tools 参数
- TOOL_REGISTRY    : 工具名 -> 实现函数
- call_tool()      : 执行一个工具，返回 {"ok": bool, ...}，永远不抛异常
- dispatch()       : 给模型看的工具结果，永远是一段 JSON 字符串
- chat_with_tools(): 带工具调用循环的一轮对话，模型要工具就执行并回填
"""

from __future__ import annotations

import inspect
import json
from pathlib import Path
from typing import Any, Awaitable, Callable

from tools.common import MODEL, get_client
from tools.interview_controller import run as controller_run
from tools.interview_evaluator import run as evaluator_run
from tools.interview_planner import run as planner_run
from tools.reporter_generator import run as reporter_run

SCHEMA_DIR = Path(__file__).resolve().parent / "tools_schema"

# 一次对话最多允许几轮工具调用，防止模型来回刷工具
MAX_TOOL_ROUNDS = 6


def load_tool_schemas() -> list[dict[str, Any]]:
    """从 tools_schema/*.json 读取函数定义，按文件名排序保证顺序稳定。"""
    schemas = []
    for path in sorted(SCHEMA_DIR.glob("*.json")):
        with path.open("r", encoding="utf-8") as file:
            schemas.append(json.load(file))
    return schemas


TOOL_SCHEMAS: list[dict[str, Any]] = load_tool_schemas()

TOOL_REGISTRY: dict[str, Callable[..., Awaitable[dict[str, Any]]]] = {
    "interview_planner": planner_run,
    "interview_controller": controller_run,
    "interview_evaluator": evaluator_run,
    "interview_reporter": reporter_run,
}


def tool_names() -> list[str]:
    return list(TOOL_REGISTRY)


def get_schema(name: str) -> dict[str, Any] | None:
    for schema in TOOL_SCHEMAS:
        if schema.get("function", {}).get("name") == name:
            return schema
    return None


async def call_tool(name: str, arguments: dict[str, Any] | str) -> dict[str, Any]:
    """执行一个工具。参数不对、模型输出非法 JSON、上游报错都转成结构化错误。

    返回：
        {"ok": True,  "tool": name, "result": {...}}
        {"ok": False, "tool": name, "error": "...", "expected": [...]}
    """
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments or "{}")
        except json.JSONDecodeError as exc:
            return {"ok": False, "tool": name, "error": f"arguments 不是合法 JSON：{exc}"}

    if not isinstance(arguments, dict):
        return {
            "ok": False,
            "tool": name,
            "error": "arguments 必须是一个 JSON 对象",
        }

    function = TOOL_REGISTRY.get(name)
    if function is None:
        return {
            "ok": False,
            "tool": name,
            "error": f"未知工具：{name}",
            "available": tool_names(),
        }

    # 先按参数名校验一次，参数缺失时给模型一个能自我修正的错误信息
    try:
        inspect.signature(function).bind(**arguments)
    except TypeError as exc:
        return {
            "ok": False,
            "tool": name,
            "error": f"参数不匹配：{exc}",
            "expected": list(inspect.signature(function).parameters),
        }

    try:
        result = await function(**arguments)
    except Exception as exc:  # 上游超时、模型输出异常等都交给调用方处理
        return {"ok": False, "tool": name, "error": f"{type(exc).__name__}: {exc}"}

    return {"ok": True, "tool": name, "result": result}


async def dispatch(name: str, arguments: dict[str, Any] | str) -> str:
    """工具执行结果转成字符串，作为 role="tool" 的消息内容交给模型。"""
    return json.dumps(await call_tool(name, arguments), ensure_ascii=False)


async def chat_with_tools(
    messages: list[dict[str, Any]],
    *,
    model: str | None = None,
    temperature: float = 0.3,
    max_rounds: int = MAX_TOOL_ROUNDS,
) -> dict[str, Any]:
    """带工具调用循环的一轮对话。

    模型要调用工具就执行、把结果追加成 role="tool" 消息，再继续问，
    直到模型直接给正文（或者达到 max_rounds，用 tool_choice="none" 收尾）。

    返回：
        {"content": 最终正文, "tool_calls": [{"name","arguments","ok"}...], "messages": 完整消息列表}
    """
    client = get_client()
    conversation = list(messages)
    executed: list[dict[str, Any]] = []
    total_rounds = max(0, max_rounds)

    for _ in range(total_rounds):
        response = await client.chat.completions.create(
            model=model or MODEL,
            messages=conversation,
            tools=TOOL_SCHEMAS,
            tool_choice="auto",
            temperature=temperature,
        )
        message = response.choices[0].message
        if not message.tool_calls:
            return {
                "content": message.content or "",
                "tool_calls": executed,
                "messages": conversation,
            }

        conversation.append(
            {
                "role": "assistant",
                "content": message.content or "",
                "tool_calls": [
                    call.model_dump(exclude_none=True) for call in message.tool_calls
                ],
            }
        )

        for call in message.tool_calls:
            outcome = await call_tool(call.function.name, call.function.arguments)
            executed.append(
                {
                    "name": call.function.name,
                    "arguments": call.function.arguments,
                    "ok": outcome["ok"],
                }
            )
            conversation.append(
                {
                    "role": "tool",
                    "tool_call_id": call.id,
                    "content": json.dumps(outcome, ensure_ascii=False),
                }
            )

    # 工具轮数用完了还没收尾：禁止再调工具，让它基于已有结果直接回答
    response = await client.chat.completions.create(
        model=model or MODEL,
        messages=conversation,
        tools=TOOL_SCHEMAS,
        tool_choice="none",
        temperature=temperature,
    )
    return {
        "content": response.choices[0].message.content or "",
        "tool_calls": executed,
        "messages": conversation,
    }
