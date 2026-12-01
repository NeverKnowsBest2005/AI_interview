"""interview_evaluator：单轮问答 -> 评分、评价、能力证据。"""

from __future__ import annotations

from typing import Any

from .common import as_int, as_items, as_text, as_texts, chat_json, clamp

NAME = "interview_evaluator"

# 和 system_prompt.txt 第五节的评分标准保持一致
LEVELS = [
    (90, "优秀"),
    (80, "良好"),
    (70, "合格"),
    (60, "较弱"),
    (0, "不足"),
]

SYSTEM_PROMPT = """你是 AI 面试官的评价模块。给定一道面试题、候选人的回答、追问记录和考察维度，给出结构化评价。

评分要求：
1. 0~100 分，对照标准：90~100 优秀（理解深入，能独立解决复杂问题）；80~89 良好（掌握扎实，有较强实践能力）；70~79 合格（掌握基本知识，能完成常规任务）；60~69 较弱（知识不完整，需要培养）；0~59 不足（关键知识明显缺失）。
2. 评分必须有证据：evidence 每条都要来自候选人的回答本身，quote 尽量引用原话或明确的事实；没有证据支撑的能力不能给高分。
3. 区分"不会"和"表达不清"：表达不清但思路正确不要重扣；概念错误要明确指出。
4. 回答为空、答非所问、只背模板无法展开 → 低分，并在 missing 里写清楚缺什么。
5. evaluation 用 2~4 句话，先说结论再说依据，不要空泛表扬。
6. 不评价性别、年龄、民族、宗教、家庭情况等与岗位无关的因素。

只输出一个 JSON 对象，字段名不要改：
{
  "dimension": "考察维度",
  "score": 72,
  "level": "合格",
  "evaluation": "结论 + 依据",
  "evidence": [
    {"claim": "候选人具备什么知识或能力", "quote": "回答中的原话或事实", "strength": "strong"}
  ],
  "missing": ["没有覆盖到的关键点"],
  "follow_up_hint": "如果要继续验证，可以问什么"
}
strength 只能是：strong、medium、weak。level 按 score 对照上面五档填写。"""


def _build_user_prompt(
    question: str,
    answer: str,
    follow_up_history: str,
    evaluation_dimension: str,
) -> str:
    answer_text = answer.strip() or "（候选人没有作答）"
    history = follow_up_history.strip() or "（没有追问记录）"
    return f"""请评价这次回答。

考察维度：{evaluation_dimension or "专业基础知识"}

面试问题：
{question or "（未提供问题）"}

候选人回答：
{answer_text[:3000]}

追问记录：
{history[:2000]}"""


async def run(
    question: str,
    answer: str,
    follow_up_history: str = "",
    evaluation_dimension: str = "专业基础知识",
) -> dict[str, Any]:
    """返回评分、评价和可追溯的能力证据。"""
    data = await chat_json(
        SYSTEM_PROMPT,
        _build_user_prompt(
            question or "",
            answer or "",
            follow_up_history or "",
            evaluation_dimension or "专业基础知识",
        ),
    )
    return _normalize(data, evaluation_dimension)


def _normalize(data: dict[str, Any], dimension: str) -> dict[str, Any]:
    score = clamp(as_int(data.get("score")), 0, 100)

    evidence = []
    for item in as_items(data.get("evidence")):
        claim = as_text(item.get("claim") or item.get("capability"))
        quote = as_text(item.get("quote") or item.get("answer_excerpt"))
        strength = as_text(item.get("strength")).lower()
        if strength not in {"strong", "medium", "weak"}:
            # 模型没写或者写了"强/中/弱"，按 claim 是否有原话粗略兜底
            strength = "medium" if quote else "weak"
        if claim or quote:
            evidence.append({"claim": claim, "quote": quote, "strength": strength})

    return {
        "dimension": as_text(data.get("dimension")) or dimension,
        "score": score,
        "level": _level(score),
        "evaluation": as_text(data.get("evaluation") or data.get("comment")),
        "evidence": evidence,
        "missing": as_texts(data.get("missing") or data.get("gaps")),
        "follow_up_hint": as_text(
            data.get("follow_up_hint") or data.get("follow_up")
        ),
    }


def _level(score: int) -> str:
    """等级以分数为准，避免模型分数和等级自相矛盾。"""
    for threshold, label in LEVELS:
        if score >= threshold:
            return label
    return "不足"
