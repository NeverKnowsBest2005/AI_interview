"""interview_controller：面试计划 + 当前问答 -> 下一步动作、追问方向、状态。"""

from __future__ import annotations

from typing import Any

from .common import as_int, as_text, chat_json, clamp

NAME = "interview_controller"

ACTIONS = {
    "follow_up": "就当前回答再挖一层",
    "switch_topic": "切换到下一个考察点",
    "lower_difficulty": "降低难度，给候选人台阶",
    "raise_difficulty": "提高难度，压深一层",
    "close_stage": "结束当前阶段，进入下一阶段",
    "end_interview": "结束面试，进入报告阶段",
}

SYSTEM_PROMPT = """你是 AI 面试官的决策模块。给定面试计划、当前阶段、当前问题、候选人的回答、已有问答记录和剩余时间，判断下一步该做什么。

判断原则：
1. 先判断回答质量：是否准确、是否完整、是否有具体细节、是否暴露逻辑漏洞或概念错误。
2. 回答含糊、缺少证据 → follow_up，追问具体细节（用了什么、怎么做的、为什么这么选、结果如何）。
3. 回答正确但浅 → raise_difficulty 或 follow_up，追问原理、边界条件、方案权衡。
4. 回答有明显错误 → 不要直接给答案，用 follow_up 提出疑点让候选人重新解释。
5. 候选人明确不会 → lower_difficulty 或 switch_topic，不要连续施压。
6. 当前考察点已经问透（原则上 1~3 次有效追问）→ close_stage 或 switch_topic。
7. 剩余时间不足以再问一个完整问题 → end_interview。
8. 不要重复 history 里已经问过的问题；面试过程中不要透露评分或结论。
9. next_question 是直接对候选人说的话：一次只问一个主要问题，口语化，不要出现"维度""评分""考察点"等内部用语。

只输出一个 JSON 对象，字段名不要改：
{
  "next_action": "follow_up",
  "follow_up_direction": "往哪个方向追问，一句话",
  "next_question": "直接问候选人的那句话",
  "state": {
    "stage": "当前阶段",
    "stage_progress": 40,
    "overall_progress": 35,
    "remaining_minutes": 18,
    "candidate_signal": "回答偏概括，缺少细节"
  },
  "reason": "为什么这么判断，一句话"
}
next_action 只能是：follow_up、switch_topic、lower_difficulty、raise_difficulty、close_stage、end_interview。stage_progress 和 overall_progress 取 0~100 的整数。"""


def _build_user_prompt(
    interview_plan: str,
    current_stage: str,
    current_question: str,
    candidate_answer: str,
    history: str,
    remaining_time: int,
) -> str:
    plan = interview_plan.strip() or "（未提供面试计划，请按通用流程判断）"
    answer = candidate_answer.strip() or "（候选人没有作答或回答为空）"
    records = history.strip() or "（还没有问答记录）"
    return f"""请判断下一步动作。

面试计划：
{plan[:3000]}

当前阶段：{current_stage or "未提供"}
剩余时间：{remaining_time} 分钟

当前问题：
{current_question or "（还没有提问）"}

候选人回答：
{answer[:2000]}

已有问答记录：
{records[:3000]}"""


async def run(
    interview_plan: str,
    current_stage: str,
    current_question: str,
    candidate_answer: str,
    history: str = "",
    remaining_time: int = 30,
) -> dict[str, Any]:
    """返回下一步动作、追问方向、状态和一句可直接提问的话。"""
    remaining_time = clamp(as_int(remaining_time, 30), 0, 600)

    data = await chat_json(
        SYSTEM_PROMPT,
        _build_user_prompt(
            interview_plan or "",
            current_stage or "",
            current_question or "",
            candidate_answer or "",
            history or "",
            remaining_time,
        ),
    )
    return _normalize(data, current_stage, remaining_time)


def _normalize(
    data: dict[str, Any], current_stage: str, remaining_time: int
) -> dict[str, Any]:
    action = as_text(data.get("next_action")).lower()
    if action not in ACTIONS:
        # 模型偶尔会写"追问""继续提问"这类中文，兜底成最保守的动作
        action = "follow_up"

    state = data.get("state") if isinstance(data.get("state"), dict) else {}
    return {
        "next_action": action,
        "follow_up_direction": as_text(
            data.get("follow_up_direction") or data.get("direction")
        ),
        "next_question": as_text(
            data.get("next_question") or data.get("question") or data.get("content")
        ),
        "state": {
            "stage": as_text(state.get("stage")) or current_stage,
            "stage_progress": clamp(as_int(state.get("stage_progress")), 0, 100),
            "overall_progress": clamp(as_int(state.get("overall_progress")), 0, 100),
            "remaining_minutes": clamp(
                as_int(state.get("remaining_minutes"), remaining_time), 0, 600
            ),
            "candidate_signal": as_text(
                state.get("candidate_signal") or state.get("signal")
            ),
        },
        "reason": as_text(data.get("reason") or data.get("rationale")),
    }
