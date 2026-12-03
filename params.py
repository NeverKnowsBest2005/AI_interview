"""面试参数：人工可增删、调权重的"评分维度"和"行为调节"。

两类参数职责不同：
- dimension（评分维度）：决定提问怎么分配时间、最后按什么权重算总分。
- behavior（行为调节）：不参与评分，只根据每一轮观察到的信号调节节奏，
  例如判断候选人耐心不足时适当延长面试时间、表达吃力时减少追问层数。

前端在"面试参数"面板里改；后端把启用项拼成一段提示词塞进 system prompt，
并用 apply_rules() 在每轮结束后算出这次面试的时长预算。
"""

from __future__ import annotations

import json
import re
from typing import Any, Iterable

PARAM_KINDS = ("dimension", "behavior")

# 单次面试时长的上下限（分钟），防止规则叠加出离谱的数字
MIN_MINUTES = 10
MAX_MINUTES = 90

# 判断"这个值算不算数"的默认阈值
DEFAULT_SIGNAL = 50


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _slugify(label: str) -> str:
    """中文标题生成 key 时不转拼音，直接用 custom-<随机后缀> 兜底。"""
    ascii_part = re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-")
    return ascii_part or ""


# ---------------------------------------------------------------- 默认参数

DEFAULT_PARAMS: list[dict[str, Any]] = [
    {
        "key": "fundamentals",
        "kind": "dimension",
        "label": "专业基础知识",
        "weight": 25,
        "description": "语言特性、数据结构、数据库/网络等计算机基础是否扎实，概念解释是否准确。",
        "config": {},
    },
    {
        "key": "project_depth",
        "kind": "dimension",
        "label": "项目经历深度",
        "weight": 25,
        "description": "能否讲清项目背景、自己负责的部分、关键技术取舍和量化结果，而不是只报流水账。",
        "config": {},
    },
    {
        "key": "engineering",
        "kind": "dimension",
        "label": "工程实践能力",
        "weight": 20,
        "description": "编码习惯、调试排查、测试与上线、性能与稳定性意识。",
        "config": {},
    },
    {
        "key": "communication",
        "kind": "dimension",
        "label": "沟通表达",
        "weight": 15,
        "description": "回答是否有结构、重点是否清楚，能否把复杂问题讲明白。",
        "config": {},
    },
    {
        "key": "learning",
        "kind": "dimension",
        "label": "学习潜力",
        "weight": 15,
        "description": "面对不会的问题时的思路、复盘习惯、最近在学什么以及怎么学。",
        "config": {},
    },
    {
        "key": "patience",
        "kind": "behavior",
        "label": "耐心",
        "weight": 0,
        "description": "候选人是否频繁犹豫、反复确认同一件事。耐心不足时适当延长面试时间，给出更多思考余地。",
        "config": {
            "metric": "patience",
            "rules": [
                {"below": 40, "delta_minutes": 5, "note": "多次犹豫、需要重复确认，延长 5 分钟"},
                {"below": 60, "delta_minutes": 2, "note": "偶尔停顿，延长 2 分钟"},
                {"above": 85, "delta_minutes": -3, "note": "回答干脆，压缩 3 分钟"},
            ],
        },
    },
    {
        "key": "clarity",
        "kind": "behavior",
        "label": "表达清晰度",
        "weight": 0,
        "description": "回答是否绕圈子。表达吃力时减少追问层数，避免连环追问把人问懵。",
        "config": {
            "metric": "clarity",
            "rules": [
                {"below": 45, "follow_up_delta": -1, "note": "表达吃力，少追问一层"},
                {"above": 85, "follow_up_delta": 1, "note": "表达清楚，可以多追一层"},
            ],
        },
    },
    {
        "key": "pace",
        "kind": "behavior",
        "label": "答题节奏",
        "weight": 0,
        "description": "单位问题的平均耗时。节奏偏慢时压缩总时长，避免后面问题来不及问。",
        "config": {
            "metric": "pace",
            "rules": [
                {"below": 40, "delta_minutes": -3, "note": "节奏偏慢，压缩 3 分钟"},
                {"above": 85, "delta_minutes": 2, "note": "节奏很快，加 2 分钟多聊项目"},
            ],
        },
    },
]


def defaults() -> list[dict[str, Any]]:
    """返回默认参数的深拷贝，调用方可以随便改。"""
    return json.loads(json.dumps(DEFAULT_PARAMS, ensure_ascii=False))


# ---------------------------------------------------------------- 校验与权重


class ParamError(ValueError):
    """参数不合法，main.py 里转成 400。"""


def normalize_weights(params: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """把启用中的评分维度归一化到合计 100，返回新的列表（不改原对象）。"""
    rows = [dict(item) for item in params]
    dimensions = [row for row in rows if row.get("kind") == "dimension" and row.get("enabled", 1)]
    total = sum(max(0, int(row.get("weight") or 0)) for row in dimensions)
    if not dimensions:
        return rows

    if total == 0:
        # 全被调成 0 时平均分，避免除零
        share = round(100 / len(dimensions))
        for row in dimensions:
            row["normalized"] = share
        dimensions[-1]["normalized"] = 100 - share * (len(dimensions) - 1)
        return rows

    # 最大余数法：先取整，再把剩下的百分点发给余数最大的
    exact = [(max(0, int(row.get("weight") or 0)) / total) * 100 for row in dimensions]
    floors = [int(value) for value in exact]
    remainder = 100 - sum(floors)
    order = sorted(range(len(dimensions)), key=lambda i: exact[i] - floors[i], reverse=True)
    for index in order[:remainder]:
        floors[index] += 1
    for row, value in zip(dimensions, floors):
        row["normalized"] = value
    return rows


def weight_total(params: Iterable[dict[str, Any]]) -> int:
    return sum(
        max(0, int(row.get("weight") or 0))
        for row in params
        if row.get("kind") == "dimension" and row.get("enabled", 1)
    )


def validate(payload: dict[str, Any], *, existing: Iterable[dict[str, Any]] = ()) -> dict[str, Any]:
    """校验新增/修改参数的入参，返回清洗后的字段。"""
    kind = str(payload.get("kind") or "dimension").strip()
    if kind not in PARAM_KINDS:
        raise ParamError("kind 只能是 dimension 或 behavior")

    label = " ".join(str(payload.get("label") or "").split())
    if not label:
        raise ParamError("label 不能为空")
    if len(label) > 30:
        raise ParamError("label 最多 30 个字")

    key = str(payload.get("key") or "").strip().lower()
    if key and not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,39}", key):
        raise ParamError("key 只能用小写字母、数字、_ 和 -，且以字母或数字开头")
    if key and any(str(row.get("key")) == key for row in existing):
        raise ParamError(f"key {key} 已存在")
    if not key:
        base = _slugify(label) or f"custom-{abs(hash(label)) % 100000:05d}"
        candidate, index = base, 2
        keys = {str(row.get("key")) for row in existing}
        while candidate in keys:
            candidate = f"{base}-{index}"
            index += 1
        key = candidate

    try:
        weight = int(payload.get("weight") or 0)
    except (TypeError, ValueError):
        raise ParamError("weight 必须是整数") from None
    if kind == "dimension":
        weight = int(_clamp(weight, 0, 100))
    else:
        weight = 0  # 行为参数不参与评分

    description = " ".join(str(payload.get("description") or "").split())[:300]

    config = payload.get("config") or {}
    if isinstance(config, str):
        try:
            config = json.loads(config)
        except json.JSONDecodeError:
            raise ParamError("config 不是合法 JSON") from None
    if kind == "behavior":
        config = _validate_behavior_config(config)

    return {
        "key": key,
        "kind": kind,
        "label": label,
        "weight": weight,
        "description": description,
        "config": config,
    }


def _validate_behavior_config(config: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(config, dict):
        raise ParamError("config 必须是对象")
    metric = str(config.get("metric") or "").strip().lower()
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,29}", metric):
        raise ParamError("config.metric 只能用小写字母、数字和下划线")
    rules = config.get("rules") or []
    if not isinstance(rules, list) or not rules:
        raise ParamError("config.rules 至少要有一条")

    cleaned: list[dict[str, Any]] = []
    for rule in rules:
        if not isinstance(rule, dict):
            raise ParamError("config.rules 的每一项必须是对象")
        item: dict[str, Any] = {}
        for field in ("below", "above"):
            if field in rule:
                try:
                    item[field] = int(_clamp(int(rule[field]), 0, 100))
                except (TypeError, ValueError):
                    raise ParamError(f"rules.{field} 必须是 0-100 的整数") from None
        if "below" not in item and "above" not in item:
            raise ParamError("每条规则至少要有 below 或 above")
        for field in ("delta_minutes", "follow_up_delta"):
            if field in rule:
                try:
                    item[field] = int(rule[field])
                except (TypeError, ValueError):
                    raise ParamError(f"rules.{field} 必须是整数") from None
        if "delta_minutes" not in item and "follow_up_delta" not in item:
            raise ParamError("每条规则至少要有 delta_minutes 或 follow_up_delta")
        item["note"] = " ".join(str(rule.get("note") or "").split())[:60]
        cleaned.append(item)
    return {"metric": metric, "rules": cleaned}


# ---------------------------------------------------------------- 规则计算


def signals_of(params: Iterable[dict[str, Any]]) -> list[str]:
    """需要模型每轮观察的信号名（去重、保持顺序）。"""
    metrics: list[str] = []
    for row in params:
        if row.get("kind") != "behavior" or not row.get("enabled", 1):
            continue
        metric = str((row.get("config") or {}).get("metric") or "").strip()
        if metric and metric not in metrics:
            metrics.append(metric)
    return metrics


def apply_rules(
    params: Iterable[dict[str, Any]],
    signals: dict[str, Any] | None,
    base_minutes: int = 30,
) -> dict[str, Any]:
    """按观察信号算时长预算和追问层数调整。

    返回 {"base_minutes", "budget_minutes", "delta_minutes", "follow_up_delta", "applied"}，
    applied 里每一项都写清"哪个参数、观察到多少、改了多少、为什么"，方便报告里解释。
    """
    signals = signals or {}
    base = int(_clamp(int(base_minutes or 30), MIN_MINUTES, MAX_MINUTES))
    delta_minutes = 0
    follow_up_delta = 0
    applied: list[dict[str, Any]] = []

    for row in params:
        if row.get("kind") != "behavior" or not row.get("enabled", 1):
            continue
        config = row.get("config") or {}
        metric = str(config.get("metric") or "")
        if not metric:
            continue

        raw = signals.get(metric)
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        value = int(_clamp(value, 0, 100))

        for rule in config.get("rules") or []:
            if "below" in rule and value >= int(rule["below"]):
                continue
            if "above" in rule and value <= int(rule["above"]):
                continue
            minutes = int(rule.get("delta_minutes") or 0)
            depth = int(rule.get("follow_up_delta") or 0)
            delta_minutes += minutes
            follow_up_delta += depth
            applied.append(
                {
                    "key": row.get("key"),
                    "label": row.get("label"),
                    "metric": metric,
                    "signal": value,
                    "delta_minutes": minutes,
                    "follow_up_delta": depth,
                    "note": rule.get("note") or "",
                }
            )
            break  # 每条参数只命中第一条匹配的规则

    budget = int(_clamp(base + delta_minutes, MIN_MINUTES, MAX_MINUTES))
    # 预算被上下限截住时，增量也要跟着修正，否则报告里会自相矛盾
    delta_minutes = budget - base
    return {
        "base_minutes": base,
        "budget_minutes": budget,
        "delta_minutes": delta_minutes,
        "follow_up_delta": follow_up_delta,
        "applied": applied,
    }


# ---------------------------------------------------------------- 提示词


def build_brief(params: Iterable[dict[str, Any]], base_minutes: int = 30) -> str:
    """把启用中的参数拼成一段给主模型看的说明；没有参数时返回空串。"""
    rows = [row for row in params if row.get("enabled", 1)]
    dimensions = [row for row in rows if row.get("kind") == "dimension"]
    behaviors = [row for row in rows if row.get("kind") == "behavior"]
    if not dimensions and not behaviors:
        return ""

    lines: list[str] = [
        "# 面试参数（人工配置）",
        "以下参数由面试官在后台设置，优先级高于你的默认习惯。",
    ]

    if dimensions:
        normalized = normalize_weights(rows)
        share = {row.get("key"): row.get("normalized", 0) for row in normalized}
        lines.append("")
        lines.append(f"## 评分维度（合计权重 {weight_total(rows)}，按比例分配提问时间）")
        for index, row in enumerate(dimensions, start=1):
            percent = share.get(row.get("key"), 0)
            detail = row.get("description") or "按你的判断"
            lines.append(f"{index}. {row.get('label')}（占 {percent}%）：{detail}")
        lines.append(
            "提问和追问要覆盖这些维度，时间大致按权重分配；环节结束时按维度在心里打分，"
            "最终报告也按这个权重合计。"
        )

    if behaviors:
        lines.append("")
        lines.append("## 行为调节（不进入评分，只影响节奏，由服务端按观察信号执行）")
        for row in behaviors:
            config = row.get("config") or {}
            metric = config.get("metric") or "信号"
            rules_text = "；".join(_rule_text(rule) for rule in config.get("rules") or [])
            lines.append(f"- {row.get('label')}（观察 {metric} 0-100）：{rules_text}")
        lines.append(
            "每轮结束时按这些指标观察候选人并在后台记录；你不需要自己改时长，"
            "服务端会把调整后的剩余时间告诉你。"
        )

    lines.append("")
    lines.append(f"本次面试基准时长 {base_minutes} 分钟，实际时长会按行为调节参数微调。")
    return "\n".join(lines)


def _rule_text(rule: dict[str, Any]) -> str:
    if "below" in rule:
        condition = f"低于 {rule['below']}"
    else:
        condition = f"高于 {rule['above']}"
    effects = []
    if rule.get("delta_minutes"):
        effects.append(f"时长 {rule['delta_minutes']:+d} 分钟")
    if rule.get("follow_up_delta"):
        effects.append(f"追问 {rule['follow_up_delta']:+d} 层")
    note = f"（{rule['note']}）" if rule.get("note") else ""
    return f"{condition} → {'、'.join(effects)}{note}"
