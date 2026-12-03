# 面试参数系统

> `params.py`（规则与默认值）+ `memory.py` v4（`interview_params` / `session_budget` 两张表）+ `main.py`（`/api/params*`）+ `agent.py`（注入提示词、按信号调节时长）+ `frontend/src/components/ParamsPanel.vue`（人工入口）。

## 两类参数

| kind | 作用 | 是否参与评分 |
| --- | --- | --- |
| `dimension` | 评分维度：权重 + 描述 + 考察点，决定提问时间分配、最终加权总分 | 是（权重归一化到 100） |
| `behavior` | 行为调节：根据每轮观察信号调时长、追问深度 | 否（默认权重 0） |

设计取舍：

- **时长由服务端确定性计算，不交给模型**。模型只负责"观察并打分"（信号 0–100），时长、追问深度按面板里配置的规则算，避免模型自己把面试拖长或提前结束。
- **信号不额外多调一次模型**。每轮结束本来就有一次记忆提炼的 LLM 调用，让它顺带输出 `signals` 字段（只有存在启用的行为参数时才要求），成本几乎为 0。
- **权重用最大余数法归一化**。接口里的 `weight_total` 是**原始权重之和**（可能是 130、60 等任意值），面板顶部显示「归一化 100%」，原始合计放在括号里；真正影响提问时间分配与最终加权总分的是归一化后的百分比。

## 默认参数

维度（合计 100）：

| key | 名称 | 权重 |
| --- | --- | --- |
| `fundamentals` | 专业基础知识 | 25 |
| `project_depth` | 项目经历深度 | 25 |
| `engineering` | 工程实践能力 | 20 |
| `communication` | 沟通表达 | 15 |
| `learning` | 学习潜力 | 15 |

行为调节：

| key | 名称 | 信号 | 规则 |
| --- | --- | --- | --- |
| `patience` | 耐心 | 回答拖沓、需要反复引导 → 低分 | `<40 → +5 分钟`，`<60 → +2 分钟`，`>85 → -3 分钟` |
| `clarity` | 表达清晰度 | 绕圈子、抓不住重点 → 低分 | `<45 → 追问少一层`，`>85 → 追问深一层` |
| `pace` | 答题节奏 | 节奏明显偏慢 → 低分 | `<40 → -3 分钟`，`>85 → +2 分钟` |

每条参数只命中**第一条**满足的规则；所有规则的时长增减累加后夹取到 `[10, 90]` 分钟。

## 人工入口

页面右上角「面试参数」：

- 维度：拖动滑块或直接输入权重，实时显示归一化百分比与权重合计；
- 行为：查看规则文本，可启用/停用、改描述；
- 自定义：新增参数（维度填权重，行为填"信号名 + 规则"），自定义参数可以删除，内置参数只能停用；
- 「恢复默认」重建全部默认参数，并清掉自定义参数。

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/params` | 列表 + 归一化权重 + 原始权重合计 + 信号列表 |
| POST | `/api/params` | 新增（`label` 必填，行为参数需 `config.metric` 与至少一条规则） |
| PATCH | `/api/params/{id}` | 部分更新（`label/description/weight/enabled/config`） |
| DELETE | `/api/params/{id}` | 删除自定义参数；内置参数返回 400 |
| PUT | `/api/params/weights` | 按 `{id: weight}` 批量改权重 |
| POST | `/api/params/reset` | 恢复默认 |
| POST | `/api/params/preview` | 不调模型，返回 `budget_minutes`、`applied` 与提示词 `brief` |

## 融入面试的链路

1. `POST /api` 开始一轮时，`agent.stream_answer()` 读全部启用参数：
   - `params_mod.build_brief(...)` 生成"# 面试参数"段（维度 + 权重 + 考察点 + 行为规则 + 基准时长）；
   - `_progress_text(session_id)` 生成"本场计划约 X 分钟，已进行 Y 分钟，剩余约 Z 分钟"，剩余不到 15% 时提示收尾。
2. 每轮结束的 `remember_turn()` 里，若存在启用的行为参数，把"观察这些信号"的要求拼进提炼提示词，模型返回 `signals`。
3. `_apply_signals()` 用 `params_mod.apply_rules()` 算出新的 `budget_minutes`，写入 `session_budget`；该表在 `reset()` 时清空，所以"新对话"从基准时长重新开始。

## 扩展点

- 新增行为信号：在 `DEFAULT_PARAMS` 加一条 `behavior` 参数，或在面板里自定义；不用改代码即可调规则。
- 新增维度：面板里新增，或改 `DEFAULT_PARAMS` 后 "恢复默认"。
- 若将来要"面到一半人工改参数立即生效"：`budget` 是每轮重算的，下一个问题就会用到新的 brief；已进行的分钟数按 `messages` 时间戳计算。

## 验证

```powershell
.\.venv\Scripts\python.exe -m unittest -v tests.test_memory tests.test_params tests.test_documents
```

手工验证：起后端与 `npm run dev`，点「面试参数」→ 只留一个维度给 100% → 保存 → 在对话里问"现在面试参数是什么"，模型应复述该维度与时长预算；或直接 `curl` 预览：

```powershell
curl.exe -s -X POST http://127.0.0.1:8000/api/params/preview -H "Content-Type: application/json" --data-binary "@-" <<< '{"base_minutes":30,"signals":{"patience":20}}'
```
