"""interview_planner：岗位要求 + 简历 + 时长 -> 面试计划、考察维度、题目方向。"""

from __future__ import annotations

from typing import Any

from .common import as_int, as_items, as_text, as_texts, chat_json, clamp

NAME = "interview_planner"

# 岗位没有特殊要求时的通用维度，权重和 system_prompt.txt 的评分表保持一致
DEFAULT_DIMENSIONS = [
    ("专业基础知识", 20, "岗位要求里的核心知识点，是否真的理解而不是背概念"),
    ("项目实践能力", 30, "简历项目里的真实参与度和个人贡献，能否讲清自己做了什么"),
    ("技术深度与问题解决能力", 20, "能否讲清原理、排查过程和方案取舍"),
    ("逻辑思维能力", 15, "表达是否有结构、结论和依据是否对得上"),
    ("沟通表达能力", 10, "是否清晰、有条理、能抓住重点"),
    ("学习能力与发展潜力", 5, "面对没做过的问题时的思路和成长性"),
]

SYSTEM_PROMPT = """你是资深技术面试规划专家。任务：根据岗位名称、岗位要求、候选人简历和面试时长，制定一份可以直接执行的个性化面试计划。

计划必须做到：
1. 贴住简历：题目方向要指向简历里真实出现过的项目、技术栈、职责或成果，用来验证"这个人是不是真的做过、是不是真的理解"。
2. 贴住岗位：考察维度按岗位要求调整权重，岗位没要求的能力不要占大权重。
3. 由浅入深：先背景与动机，再专业基础，再项目深挖（重点），再场景与综合，最后候选人提问。
4. 时间可执行：各阶段的 minutes 之和必须等于面试时长。
5. 题目方向写"验证什么 + 大致怎么问"，一句话讲清楚，不要写成完整题目。
6. 缺少简历时，计划以岗位通用能力和场景题为主，并在阶段 goal 里注明需要现场确认简历信息。

参考阶段比例（按时长微调）：自我介绍与背景 10%、专业基础 25%、项目深挖 35%、场景与综合 20%、候选人提问 10%。

只输出一个 JSON 对象，字段名不要改，不要输出 JSON 之外的任何内容：
{
  "position": "岗位名称",
  "total_minutes": 30,
  "interview_plan": [
    {
      "stage": "阶段名",
      "minutes": 3,
      "goal": "这个阶段要确认什么",
      "question_directions": ["方向1", "方向2"]
    }
  ],
  "dimensions": [
    {"name": "专业基础知识", "weight": 20, "focus": "看什么、怎么判断"}
  ],
  "question_directions": [
    {"stage": "项目深度挖掘", "direction": "验证什么、怎么问", "why": "为什么值得问"}
  ]
}"""


def _build_user_prompt(
    position: str, job_requirements: str, resume: str, duration: int
) -> str:
    requirements = job_requirements.strip() or "（未提供，按该岗位的通用要求处理）"
    resume_text = resume.strip() or "（未提供，计划以岗位通用能力和场景题为主）"
    return f"""请为下面这场面试制定计划。

岗位名称：{position}
面试时长：{duration} 分钟

岗位要求：
{requirements[:6000]}

候选人简历：
{resume_text[:6000]}"""


async def run(
    position: str,
    job_requirements: str,
    resume: str,
    duration: int = 30,
) -> dict[str, Any]:
    """生成面试计划。返回 dict，可直接 JSON 序列化后作为工具结果交给模型。"""
    position = as_text(position) or "未指定岗位"
    duration = clamp(as_int(duration, 30), 10, 180)

    data = await chat_json(
        SYSTEM_PROMPT,
        _build_user_prompt(position, job_requirements or "", resume or "", duration),
    )
    return _normalize(data, position, duration)


def _normalize(data: dict[str, Any], position: str, duration: int) -> dict[str, Any]:
    stages = []
    for item in as_items(data.get("interview_plan")):
        stages.append(
            {
                "stage": as_text(item.get("stage") or item.get("name"))
                or f"阶段{len(stages) + 1}",
                "minutes": max(0, as_int(item.get("minutes"))),
                "goal": as_text(item.get("goal") or item.get("focus")),
                "question_directions": as_texts(
                    item.get("question_directions") or item.get("directions")
                ),
            }
        )
    if not stages:
        stages = _default_stages(duration)

    minutes = _balance([stage["minutes"] for stage in stages], duration)
    for stage, value in zip(stages, minutes):
        stage["minutes"] = value

    dimensions = []
    for item in as_items(data.get("dimensions")):
        dimensions.append(
            {
                "name": as_text(item.get("name") or item.get("dimension")),
                "weight": max(0, as_int(item.get("weight"))),
                "focus": as_text(item.get("focus") or item.get("description")),
            }
        )
    dimensions = [item for item in dimensions if item["name"]]
    if not dimensions:
        dimensions = [
            {"name": name, "weight": weight, "focus": focus}
            for name, weight, focus in DEFAULT_DIMENSIONS
        ]
    weights = _balance([item["weight"] for item in dimensions], 100)
    for item, value in zip(dimensions, weights):
        item["weight"] = value

    directions = []
    for item in data.get("question_directions") or []:
        if isinstance(item, str):
            direction, stage, why = as_text(item), "", ""
        else:
            direction = as_text(item.get("direction") or item.get("question"))
            stage = as_text(item.get("stage"))
            why = as_text(item.get("why") or item.get("reason"))
        if direction:
            directions.append({"stage": stage, "direction": direction, "why": why})

    return {
        "position": as_text(data.get("position")) or position,
        "total_minutes": duration,
        "interview_plan": stages,
        "dimensions": dimensions,
        "question_directions": directions[:12],
    }


def _default_stages(duration: int) -> list[dict[str, Any]]:
    """模型没给计划时的兜底阶段，比例来自参考流程。"""
    presets = [
        ("自我介绍与背景了解", 0.10, "确认技术方向、求职动机和岗位匹配度"),
        ("专业基础知识", 0.25, "验证岗位核心知识点的掌握程度"),
        ("项目深度挖掘", 0.35, "验证简历项目的真实性和个人贡献"),
        ("场景分析与综合能力", 0.20, "考察问题分析、方案取舍和应变"),
        ("候选人提问与收尾", 0.10, "回答候选人问题，确认是否还有补充"),
    ]
    return [
        {
            "stage": name,
            "minutes": round(duration * ratio),
            "goal": goal,
            "question_directions": [],
        }
        for name, ratio, goal in presets
    ]


def _balance(values: list[int], target: int) -> list[int]:
    """把一串整数按比例缩放到总和为 target，误差挪到最大的那项上。"""
    target = max(0, target)
    if not values:
        return []

    total = sum(values)
    if total <= 0:
        base, extra = divmod(target, len(values))
        return [base + (1 if index < extra else 0) for index in range(len(values))]
    if total == target:
        return values

    scaled = [max(0, round(value * target / total)) for value in values]
    diff = target - sum(scaled)
    if diff:
        index = max(range(len(scaled)), key=lambda i: scaled[i])
        scaled[index] = max(0, scaled[index] + diff)

    # 小 target 或取整误差的兜底：多退少补，每次改最大的那项
    while sum(scaled) > target:
        index = max(range(len(scaled)), key=lambda i: scaled[i])
        if scaled[index] <= 0:
            break
        scaled[index] -= 1
    while sum(scaled) < target:
        index = max(range(len(scaled)), key=lambda i: scaled[i])
        scaled[index] += 1

    return scaled
