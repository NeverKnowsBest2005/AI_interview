"""interview_reporter：面试结束后汇总整场表现，生成最终面试报告。

报告必须包含：各考察维度的分数、综合总分、总体评价、优势、亟待提升的方面
和建议，并在结尾注明“由 AI 生成，仅供参考”。这几个部分是硬要求，所以：

- 综合总分由代码按各维度加权算出来，不采信模型自己写的总分，避免出现
  “分项都 60 多、总分写 88”这种自相矛盾；
- 等级按分数反推，和 evaluator 共用同一套五档标准；
- 免责声明是常量，直接拼在结构化结果和 Markdown 里，不依赖模型记得写。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from .common import as_int, as_items, as_text, as_texts, chat_json, clamp
from .interview_evaluator import LEVELS

NAME = "interview_reporter"

# 免责声明：报告面向候选人时这句必须在，且用常量保证每次输出完全一致
AI_DISCLAIMER = "此报告由AI生成，仅供参考，不代表企业最终意见。"

SYSTEM_PROMPT = """你是 AI 面试官的报告模块。面试已经结束，请根据面试计划、完整问答记录和逐题评价，生成一份面试报告。

评分要求：
1. 分项维度对齐面试计划里的考察维度和权重；相近的可以合并，但不要凭空新增计划里没有的能力项。权重写整数，总和 100；计划没写权重就按重要性分配。
2. 每个维度 0~100 分，comment 要落到问答记录里的具体表现，不要空泛；记录里没有证据的维度给低分，并说明“本次未考察到”。
3. overall_score 由各维度加权得出，不能和分项分数矛盾。
4. strengths（优势）和 improvements（亟待提升）各 2~4 条，每条都要对应到具体题目或回答；improvements 必须给出可执行的 action。
5. 只评价与岗位相关的知识、能力、经验；不评价性别、年龄、民族、宗教、婚育、家庭情况等与岗位无关的因素。
6. 客观、具体，不编造记录里没有的项目和数字；信息不足就写“信息不足，无法判断”。
7. 不给录用/淘汰结论，只给面试表现评价和后续建议，最终决定由企业做出。

只输出一个 JSON 对象，字段名不要改：
{
  "overall_score": 78,
  "summary": "2~4 句总体评价，先结论后依据",
  "dimensions": [
    {
      "name": "专业基础知识",
      "weight": 35,
      "score": 72,
      "comment": "具体表现说明",
      "evidence": ["来自问答记录的具体事实"],
      "missing": ["没有覆盖到的关键点"]
    }
  ],
  "strengths": [
    {"title": "优势名称", "detail": "具体表现", "evidence": "对应的题目或原话"}
  ],
  "improvements": [
    {"title": "待提升方面", "detail": "问题表现", "action": "可执行的改进建议"}
  ],
  "suggestions": ["给候选人的准备建议"],
  "next_round_advice": "后续面试或培养建议，不写录用结论"
}"""


def _build_user_prompt(
    position: str,
    interview_plan: str,
    interview_records: str,
    evaluations: str,
    candidate_info: str,
) -> str:
    return f"""请生成面试报告。

应聘岗位：{position or "（未填写）"}
候选人背景：{candidate_info.strip()[:1500] or "（未提供）"}

面试计划：
{interview_plan.strip()[:4000] or "（未提供，按通用维度考察）"}

完整问答记录：
{interview_records.strip()[:6000] or "（没有问答记录）"}

逐题评价记录：
{evaluations.strip()[:3000] or "（没有逐题评价记录）"}"""


async def run(
    position: str,
    interview_plan: str,
    interview_records: str,
    evaluations: str = "",
    candidate_info: str = "",
) -> dict[str, Any]:
    """生成结构化面试报告，返回 dict（含 markdown 渲染版）。"""
    data = await chat_json(
        SYSTEM_PROMPT,
        _build_user_prompt(
            position or "",
            interview_plan or "",
            interview_records or "",
            evaluations or "",
            candidate_info or "",
        ),
    )
    return _normalize(data, position or "")


def _level(score: int) -> str:
    for threshold, label in LEVELS:
        if score >= threshold:
            return label
    return "不足"


def _plain_list(value: Any) -> list[str]:
    """把模型偶尔写成字符串数组的 strengths / improvements 兜底成列表。"""
    if isinstance(value, str):
        return as_texts(value)
    if isinstance(value, dict):
        value = [value]
    if isinstance(value, list):
        return [as_text(item) for item in value if not isinstance(item, dict)]
    return []


def _normalize(data: dict[str, Any], position: str) -> dict[str, Any]:
    model_overall = clamp(as_int(data.get("overall_score") or data.get("total_score")), 0, 100)

    dimensions: list[dict[str, Any]] = []
    for item in as_items(data.get("dimensions") or data.get("indicators") or data.get("scores")):
        name = as_text(item.get("name") or item.get("dimension") or item.get("indicator"))
        if not name:
            continue
        score = clamp(as_int(item.get("score")), 0, 100)
        dimensions.append(
            {
                "name": name,
                "score": score,
                "weight": max(0, as_int(item.get("weight"), 0)),
                "level": _level(score),
                "comment": as_text(item.get("comment") or item.get("evaluation")),
                "evidence": as_texts(item.get("evidence")),
                "missing": as_texts(item.get("missing") or item.get("gaps")),
            }
        )

    # 模型一个维度都没给：退化成单项，至少保证报告结构完整
    if not dimensions:
        dimensions = [
            {
                "name": "综合表现",
                "score": model_overall,
                "weight": 100,
                "level": _level(model_overall),
                "comment": as_text(data.get("summary")),
                "evidence": [],
                "missing": [],
            }
        ]

    _normalize_weights(dimensions)
    overall = clamp(
        round(sum(item["score"] * item["weight"] for item in dimensions) / 100), 0, 100
    )

    strengths = _entries(
        data.get("strengths") or data.get("advantages"),
        ("title", "detail", "evidence"),
    )
    improvements = _entries(
        data.get("improvements") or data.get("weaknesses") or data.get("gaps"),
        ("title", "detail", "action"),
    )

    report: dict[str, Any] = {
        "position": position,
        "overall_score": overall,
        "overall_level": _level(overall),
        "dimensions": dimensions,
        "summary": as_text(data.get("summary") or data.get("overall_evaluation")),
        "strengths": strengths,
        "improvements": improvements,
        "suggestions": as_texts(data.get("suggestions") or data.get("advice")),
        "next_round_advice": as_text(
            data.get("next_round_advice") or data.get("next_step")
        ),
        "disclaimer": AI_DISCLAIMER,
        "ai_generated": True,
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
    }
    report["markdown"] = _markdown(report)
    return report


def _normalize_weights(dimensions: list[dict[str, Any]]) -> None:
    """把权重对齐到总和 100：按比例取整，剩下的点给小数部分最大的几项。"""
    total = sum(item["weight"] for item in dimensions)
    if total <= 0:
        raw = [100 / len(dimensions)] * len(dimensions)
    else:
        raw = [item["weight"] * 100 / total for item in dimensions]

    base = [int(value) for value in raw]
    remainder = 100 - sum(base)
    order = sorted(range(len(raw)), key=lambda index: raw[index] - base[index], reverse=True)
    for index in order[:remainder]:
        base[index] += 1

    for item, weight in zip(dimensions, base):
        item["weight"] = weight


def _entries(value: Any, keys: tuple[str, str, str]) -> list[dict[str, str]]:
    """strengths / improvements 统一成 [{title, detail, <第三字段>}]。"""
    title_key, detail_key, extra_key = keys
    entries: list[dict[str, str]] = []
    for item in as_items(value):
        entry = {
            "title": as_text(item.get(title_key) or item.get("name") or item.get("aspect")),
            "detail": as_text(item.get(detail_key) or item.get("description")),
            extra_key: as_text(item.get(extra_key) or item.get("suggestion") or item.get("quote")),
        }
        if entry["title"] or entry["detail"]:
            entries.append(entry)

    # 模型有时把数组写成纯字符串（"表达有条理"），补在后面
    entries.extend(
        {"title": text, "detail": "", extra_key: ""} for text in _plain_list(value)
    )
    return entries


def _markdown(report: dict[str, Any]) -> str:
    """把结构化报告渲染成可直接展示的 Markdown，免责声明固定放在结尾。"""
    lines = [
        "# 面试报告",
        "",
        f"- **应聘岗位**：{report['position'] or '未填写'}",
        f"- **综合评分**：{report['overall_score']} / 100（{report['overall_level']}）",
        f"- **生成时间**：{report['generated_at']}",
        "",
        "## 分项指标",
        "",
        "| 考察维度 | 权重 | 得分 | 等级 | 评语 |",
        "| --- | ---: | ---: | --- | --- |",
    ]
    for item in report["dimensions"]:
        comment = (item["comment"] or "—").replace("|", "／").replace("\n", " ")
        lines.append(
            f"| {item['name']} | {item['weight']}% | {item['score']} | {item['level']} | {comment} |"
        )

    lines += [
        "",
        "## 综合总分",
        "",
        f"**{report['overall_score']} 分（{report['overall_level']}）**",
    ]

    if report["summary"]:
        lines += ["", "## 总体评价", "", report["summary"]]

    if report["strengths"]:
        lines += ["", "## 优势", ""]
        for index, item in enumerate(report["strengths"], 1):
            line = f"{index}. **{item['title'] or '优势'}**"
            if item["detail"]:
                line += f"：{item['detail']}"
            if item.get("evidence"):
                line += f"（依据：{item['evidence']}）"
            lines.append(line)
    else:
        lines += ["", "## 优势", "", "（本次记录不足，未能识别出明确优势）"]

    if report["improvements"]:
        lines += ["", "## 亟待提升", ""]
        for index, item in enumerate(report["improvements"], 1):
            line = f"{index}. **{item['title'] or '待提升'}**"
            if item["detail"]:
                line += f"：{item['detail']}"
            lines.append(line)
            if item.get("action"):
                lines.append(f"   - 改进建议：{item['action']}")
    else:
        lines += ["", "## 亟待提升", "", "（本次记录不足，未能识别出明确短板，建议增加题目进一步验证）"]

    if report["suggestions"]:
        lines += ["", "## 后续建议", ""]
        lines += [f"- {text}" for text in report["suggestions"]]
        if report["next_round_advice"]:
            lines.append(f"- {report['next_round_advice']}")
    elif report["next_round_advice"]:
        lines += ["", "## 后续建议", "", report["next_round_advice"]]

    lines += ["", "---", "", f"> {report['disclaimer']}"]
    return "\n".join(lines)
