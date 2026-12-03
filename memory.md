# 分层记忆（LLM Wiki 风格）

`memory.py` 把记忆存进一个 SQLite 文件（默认 `data/memory.db`），按"越常用越靠前"分成四层，
每次请求只装配与本轮相关的一小段，避免把整本历史塞进 prompt。

```
L0 长期事实   memory_store(scope=user)     身份、偏好、目标、技能        跨会话
L1 项目状态   memory_store(scope=project)  决定、待办、未解决问题        当前面试/项目
  知识页      wiki_pages                   方法论、结论、模板、对比      跨会话、可检索
L2 近期对话   messages                     一轮一轮的原文                当前会话
```

## 表结构

| 表 | 关键字段 | 作用 |
| --- | --- | --- |
| `sessions` | `id, title, turns, updated_at` | 会话列表 |
| `messages` | `session_id, role, content, reasoning` | 原文，只追加 |
| `memory_store` | `scope, kind, content, tags, importance` | L0 / L1 条目 |
| `wiki_pages` | `path, kind, title, description, body, superseded_by, visible` | 知识页 |
| `documents` | `session_id, filename, chars, text` | 候选人上传的简历/简介（抽出的纯文本） |

`PRAGMA user_version` 记录结构版本，当前为 3；更老版本的库打开时自动补建新表。

## 写入规则

- **scope=user**：跨会话稳定的信息。例：`preference`「用户要求用中文回答」、
  `profile`「2024 届本科，求职 Python 后端」、`fact`「做过在线判题系统」。
- **scope=project**：只在当前面试/项目里成立的信息。例：`decision`「报告综合分由代码加权重算」、
  `todo`「补充并发压测经历」、`open_question`「RAG 评测集怎么搭」。
- **kind 取值**：`fact` / `preference` / `profile` / `state` / `decision` / `todo` / `open_question`。
  它只是标签，检索时不强过滤。
- 写入前先去重：同 `scope + kind + content` 只刷新 `updated_at` 和 `importance`。
- 一条只说一件事，控制在 100 字以内；不记寒暄、不复述模型自己的输出。
- `importance` 1~5，默认 3；L0 装配时按它排序。

## 知识页

只有"以后还会用到"的内容才建页：方法论、踩过的坑、方案对比、稳定结论。
原始对话留在 `messages`，wiki 是提炼后的索引。

- `path` 用斜杠命名空间：`topic/redis-queue`、`decision/hybrid-retrieval`、`entity/redis`。
- `kind`：`topic`（默认）、`entity`、`decision`、`comparison`、`overview`。
- `title` 一行；`description` 一两句，供检索和注入预览；`body` 写完整内容。
- 内容变化时不要原地改历史：用 `supersedes="旧 path"` 写新页，旧页 `visible=0`、
  `superseded_by` 指向新页，可追溯。
- 检索和注入只看 `visible=1`。

## 检索

混合检索，不依赖外部向量服务：

1. 词法：BM25（中文按字 + 二元组切分）。
2. 语义：token 特征哈希到 256 维后算余弦，近似"近义词也能碰上"。
3. 融合：两个排名做 RRF（`k=60`），分数不可比也没关系。

`MemoryStore.search_memories(query, scope=...)` 返回条目；`search_wiki(query)` 返回页面；
`build_context()` 把它们和 L2 历史拼成注入文本。

## 上下文装配

`build_context(session_id, query)` 输出四段，每段按字符预算裁剪（`CONTEXT_BUDGETS`）：

| 段 | 默认预算 | 内容 |
| --- | --- | --- |
| L0 长期事实 | 2500 | 与本轮相关、按 importance 排序 |
| L1 项目状态 | 1500 | 与本轮相关、按更新时间排序 |
| 知识页 | 1200 | 最多 4 页的标题 + 摘要 |
| L2 近期对话 | 1000 | 最近 6 条 |

`agent.py` 在组装 system prompt 时调用它，把结果追在人设后面；`MEMORY_CONTEXT=0` 可关闭。
轮次结束后由记忆整理器提炼 L0/L1（`MEMORY_AUTO_EXTRACT=0` 可关闭），整理器会把"已知记忆"
一起给它，避免换个说法重复记。

提炼放在后台任务里：SSE 的 `done` 先发出、连接立刻结束，整理器继续跑；同一会话的下一轮请求
开始时先 `await` 上一轮的提炼任务，所以"刚说过的事"下一轮一定能检索到，不用等用户多聊一句。

## 简历 / 简介文档（上传）

用户在前端点"上传简历"把 PDF、DOCX（或 TXT/Markdown）发给后端，`documents.py` 抽出纯文本后
存进 `documents` 表，按 `session_id` 归属。

- 支持后缀：`.pdf`、`.docx`、`.txt`、`.md`；单个文件上限 10MB，抽出文本上限 20 万字符。
- `.doc` 旧格式无法直接解析，会提示先另存为 `.docx` 或 PDF。
- PDF 若是扫描件（抽出文字 < 40 字符），接口会带一条 warning 提示换成可复制文字的版本。
- 同名文件重复上传会覆盖同一条记录；`reset` 新对话时该会话的文档一并删除。

每一轮对话，`agent.py` 会把该会话最近 3 份文档（每份最多 4000 字符、合计最多 12000 字符）
拼成 `# 候选人上传的文档` 段落放进 system prompt，并提示模型"提问和评价以它为依据，
不要编造文档里没有的经历"。这段注入不受 `MEMORY_CONTEXT` 开关影响。

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/api/memory?scope=&kind=&limit=` | 列出 L0/L1 条目（importance 倒序） |
| `GET` | `/api/memory/search?q=&scope=&limit=` | 混合检索 |
| `POST` | `/api/memory` | 手动写一条（非法 scope/kind 返回 400） |
| `DELETE` | `/api/memory/{memory_id}` | 删除，找不到返回 404 |
| `GET` | `/api/memory/stats` | 各层条数，`by_scope` 的键是 `scope/kind` |
| `GET` | `/api/wiki`、`/api/wiki/{path}` | 页面列表、单页 |
| `POST` | `/api/wiki` | 写页；`supersedes` 让旧页 `visible=0` |
| `POST` | `/api/documents` | 上传简历（multipart：`file` + `session_id`），返回摘要与 warnings |
| `GET` | `/api/documents/{session_id}` | 该会话的文件列表（含 preview，不含全文） |
| `GET` | `/api/documents/{session_id}/{document_id}` | 单份文件全文，session 不匹配返回 404 |
| `DELETE` | `/api/documents/{document_id}` | 删除一份文件（文件本身已不存在时返回 404） |

## 环境变量

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `MEMORY_DB_PATH` | `data/memory.db` | 数据库位置，测试时指到临时文件 |
| `MEMORY_CONTEXT` | `1` | 是否把记忆上下文注入 system prompt |
| `MEMORY_AUTO_EXTRACT` | `1` | 每轮结束后是否自动提炼记忆 |
| `MEMORY_WIKI_AUTO` | `1` | 整理器是否允许顺带写知识页 |

## 验证

```powershell
.\.venv\Scripts\python.exe -m unittest -v tests.test_memory tests.test_documents
```

真实链路：启动 uvicorn 后 POST /api 聊两轮，再 `GET /api/memory?scope=user` 看 L0 是否落库，
重启进程后同一会话追问，确认模型还能记得前面的事实。测试用的临时库建议用
`MEMORY_DB_PATH=.tmp/memory.db` 指走，别污染 `data/memory.db`。
