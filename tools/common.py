"""三个面试工具共用的模型客户端、JSON 解析和字段清洗。

三个工具都是"调一次模型 -> 拿结构化 JSON"的形态，区别只在提示词和输出的
字段，所以把重复的部分放在这里，各工具文件只写自己的提示词和规范化逻辑。
"""

from __future__ import annotations

import json
import os
import re
from typing import Any

from dotenv import load_dotenv
from openai import AsyncOpenAI

load_dotenv()

MODEL = os.environ.get("MODEL_NAME", "deepseek-flash")

_client: AsyncOpenAI | None = None

# 服务端若不支持 response_format={"type": "json_object"}，第一次失败后自动降级
_json_mode = True


class ToolError(RuntimeError):
    """工具内部可预期的失败，function_calling 会把它转成 {"ok": false, "error": ...}。"""


def get_client() -> AsyncOpenAI:
    """延迟创建 client：只 import 模块时不需要已经配置好 key。"""
    global _client
    if _client is None:
        _client = AsyncOpenAI(
            api_key=os.environ.get("DEEPSEEK_API_KEY"),
            base_url=os.environ.get("BASE_URL"),
            timeout=90.0,
            max_retries=1,
        )
    return _client


async def _create(messages: list[dict], temperature: float):
    global _json_mode
    kwargs = {"model": MODEL, "messages": messages, "temperature": temperature}
    if _json_mode:
        try:
            return await get_client().chat.completions.create(
                **kwargs, response_format={"type": "json_object"}
            )
        except Exception:
            # 少数兼容接口不认 response_format，降级成纯提示词约束
            _json_mode = False
    return await get_client().chat.completions.create(**kwargs)


async def chat_json(
    system: str, user: str, *, temperature: float = 0.2, attempts: int = 2
) -> dict[str, Any]:
    """调一次模型并要求它只输出 JSON 对象；解析失败会带着错误信息重问一次。"""
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]

    raw = ""
    for attempt in range(attempts):
        response = await _create(messages, temperature)
        raw = (response.choices[0].message.content or "").strip()

        try:
            return _extract_json(raw)
        except (ToolError, json.JSONDecodeError) as exc:
            if attempt == attempts - 1:
                raise ToolError(
                    f"模型连续 {attempts} 次没有返回合法 JSON：{raw[:200]}"
                ) from exc
            messages = [
                *messages[:2],
                {"role": "assistant", "content": raw},
                {
                    "role": "user",
                    "content": "上面的内容不是合法 JSON。请只输出一个 JSON 对象，不要代码块、不要任何解释。",
                },
            ]

    raise ToolError("模型没有返回合法 JSON")


def _extract_json(text: str) -> dict[str, Any]:
    """从模型输出里抠出第一个 JSON 对象，容忍 ```json 围栏和前后废话。"""
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)

    start = text.find("{")
    if start == -1:
        raise ToolError("输出里没有 JSON 对象")

    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue

        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return json.loads(text[start : index + 1])

    raise ToolError("JSON 没有闭合")


def as_text(value: Any, default: str = "") -> str:
    """把模型可能写歪的字段统一成非空字符串。"""
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip() or default
    if isinstance(value, (list, tuple)):
        return "；".join(item for item in (as_text(v) for v in value) if item) or default
    if isinstance(value, dict):
        # {"结论": "..."} 这种写法按值展开
        return as_text(list(value.values()), default)
    return str(value).strip() or default


def as_texts(value: Any) -> list[str]:
    """统一成字符串列表，兼容数组、换行/分号分隔的字符串和对象。"""
    if value is None:
        return []
    if isinstance(value, dict):
        value = list(value.values())
    if isinstance(value, str):
        return [line.strip() for line in re.split(r"[\n;；]", value) if line.strip()]
    if isinstance(value, (list, tuple)):
        return [text for text in (as_text(item) for item in value) if text]
    return [as_text(value)] if as_text(value) else []


def as_int(value: Any, default: int = 0) -> int:
    """兼容 "30"、"30 分钟"、30.0 这类写法。"""
    if isinstance(value, bool):
        return default
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        match = re.search(r"-?\d+", str(value))
        return int(match.group()) if match else default


def as_items(value: Any) -> list[dict]:
    """统一成 list[dict]：模型有时把数组写成单个对象。"""
    if isinstance(value, dict):
        return [value]
    if isinstance(value, list):
        return [item for item in value if isinstance(item, dict)]
    return []


def clamp(value: int, low: int, high: int) -> int:
    return max(low, min(high, value))
