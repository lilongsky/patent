# LangGraph 重构需求基线

状态：已确认

确认日期：2026-08-05

基线分支：`codex/langgraph-rewrite-baseline`
基线提交：`5c0bab92b73d22ce6fc6523b613c79932374c219`

本文是 `patent` 项目脱离 Claude Code、迁移到 Python + LangGraph 的最终需求基线。后续实现不得重新引入双写、兼容包装、provider 会话状态或第二套业务权威状态。

## 1. 范围与非目标

- 基于 `main` 完整重构，不做 Claude Code 兼容包装。
- 新系统为 Python 单一 Agent 后端；不保留 Python/TypeScript 双业务运行时。
- 首版覆盖当前专利审查流程；修改后权利要求和意见答复只保留自然扩展边界，暂不实现占位功能。
- Agent、Runner、SQLite 和 MCP 当前全部在本机运行；专利文件、证据链和状态允许发送给已配置的外部模型 API。
- 未来可将 Agent 迁移到远端、本机只保留前端，但首版不实现远程 Agent 服务。
- 首版只提供 CLI，不开发前端、本地 HTTP 服务、FastAPI 或 WebSocket。
- 旧案件 importer 暂不实现；新流程完成后再做单案件显式导入。

## 2. LangGraph 与 Agent 架构

### 2.1 外层工作流

- 外层使用 LangGraph 和 `AsyncSqliteSaver`。
- checkpoint 只保存节点位置、task/attempt ID、artifact 指针和等待输入类型。
- checkpoint state 不保存模型 messages 或用户对话正文。
- 协调 Agent 负责调度、selection、barrier、恢复、fallback 和用户中断。
- 协调 Agent 不得替专业 Agent 完成其专属工作，也不得调用其专属 MCP 兜底。
- 只有协调 Agent 可以触发用户中断；专业 Agent 只能返回结构化 `needs_decision`。

### 2.2 内部专业 Agent

- Feature、Search、Paper、Screen、PScreen、Fetch、Compare、Judge、Report 使用 LangChain `create_agent`。
- 所有内部 Agent 图均设置 `checkpointer=False`。
- 单次运行期间保留完整模型—工具循环，但不跨 attempt 保存内部对话。
- Paper 和 PScreen 保持独立 prompt、工具及结果合同；Paper 共享 Search 容量，PScreen 共享 Screen 容量。

### 2.3 崩溃恢复

- Runner 或 Agent 崩溃后，不续接旧 Agent 对话。
- 旧 attempt 终止为 `failed/runner_interrupted`，恢复时创建新 attempt。
- Runner 从 SQLite 读取旧 attempt 的 tool calls、回执、失败原因和 artifact 校验状态。
- 新 attempt 的初始 prompt 明确列出可复用 artifact 路径/哈希、已完成来源、失败原因及剩余目标。
- 专业 Agent 自行读取旧文件、复用已验证结果并重新完成剩余任务。
- 旧 tool call 不复制到新 attempt；新调用独立记录并重新计数。
- Runner 在选择新结果前重新校验路径、哈希和业务合同。

## 3. 模型协议、配置与路由

### 3.1 支持协议

- Anthropic SDK API：`ChatAnthropic`。
- OpenAI Responses API：`ChatOpenAI(use_responses_api=True)`。
- OpenAI-compatible Chat Completions：`ChatOpenAI(base_url=..., use_responses_api=False)`。
- 使用 LangChain 官方 adapter 和薄 `model_client.py`；不使用 LiteLLM，不自建通用 provider 框架。

### 3.2 配置

- Agent 配置：`agents/agents.toml`。
- 模型路由：`config/model-routing.toml`。
- Prompt：`agents/prompts/*.md`。
- Secrets 默认从 Git 忽略的 `config/secrets.local.toml` 读取，环境变量只作可选覆盖；CLI 可用 `--secrets-file` 指向其他只读本地文件。
- `model-routing.toml` 只保存全局 `provider_priority` 和 model catalog；每个 Agent 在 `agents.toml` 固定绑定 model alias 与 requested reasoning effort。
- 技术调用失败才按全局顺序换 provider；schema/validator/业务失败不换 provider，任何路径都不自动换 model。
- task 派发时冻结路由快照和配置哈希；运行中配置变化只影响新的 task execution version。
- 启动时进行静态 capability 校验，不调用 provider 做在线探针。
- Agent 的 `required_capabilities` 必须全部由其固定 model catalog 条目满足。
- 快照保存 Agent/model/requested effort、完整 configured priority 与 provider/protocol/model/transport；调用另存 applied effort 和 `api_parameter`/`model_tier_only`。

### 3.3 统一合同

- 专利主流程仅依赖文本、工具调用和结构化结果。
- provider 专有能力只保留 capability 声明与隔离边界，不成为权威工作流或 fallback 的前提。
- provider 调用保持无状态；OpenAI Responses 使用 `store=false`。
- provider conversation、response ID 或远端状态均不得成为恢复权威。

## 4. Retry 与 fallback

### 4.1 可触发 fallback 的错误

- 网络错误、连接/读取超时。
- 429、可重试 5xx。
- 损坏或不兼容的协议 envelope。
- 401/403、模型不存在、参数不支持等配置错误。
- provider 明确返回的 context-length/configuration error。

### 4.2 执行顺序

- 瞬时错误：Primary attempt 1 → Primary attempt 2 → Fallback attempt 1。
- 确定性配置错误：跳过 Primary 重试，直接进入 Fallback attempt 1。
- 每一步都是新的 business attempt，显式记录 retry/fallback 关系。
- `Retry-After <= 30s` 时等待指定时间；大于 30 秒时跳过 Primary 重试并 fallback；没有 header 时等待 2 秒。
- provider SDK 隐藏重试关闭，`max_retries=0`。

### 4.3 不触发模型 fallback 的错误

- Runner、SQLite、artifact、本地文件或 MCP 错误。
- 完整模型结果未通过 schema 或业务 validator。
- 工具调用失败或业务/工具上限耗尽。
- 两条模型路由都失败后交回协调 Agent。

## 5. SQLite 权威状态

每个案件唯一权威文件：

```text
workspace/{case_id}/workflow.sqlite
```

- 同一 SQLite 同时保存业务表和 LangGraph checkpoint 表。
- 不再保留 `workflow_state.json`、selected pointer 文件或独立 validator 状态文件。
- SQLite 不可随意删除；单机项目不额外建立备份流程。
- artifact 继续以案件 workspace 内的不可变文件保存。
- SQLite 保存路径、状态、SHA-256、大小、校验结果和选择关系，不复制完整 Agent JSON。
- 所有业务表显式包含 `case_id`，使用 `(case_id, task_key, attempt_id)` 等复合键。
- 暂不使用 UUID、ORM、SQLAlchemy、repository 抽象或全局数据库服务。
- 未来全局数据库可按 `case_id` 合并；当前通过扫描各案件 SQLite 解析 aliases。
- Business tables 与 checkpoint 冲突时，business tables 优先。
- side-effect node 恢复时必须重新读取业务表并保持幂等。

### 5.1 SQLite 实现

- 使用标准库 `sqlite3` 和显式 SQL。
- 异步 Runner 通过 `asyncio.to_thread` 执行业务 SQL；连接在线程内部创建和关闭。
- PRAGMA：`journal_mode=WAL`、`synchronous=FULL`、`foreign_keys=ON`、`busy_timeout=30000`。
- 不自定义 WAL checkpoint。
- DB busy 属于本地基础设施错误，不触发模型 fallback。
- 每个案件使用本地 advisory lock，只允许一个活跃 Runner。
- migration 使用有顺序的 SQL 文件和 `schema_migrations(version, name, sha256, applied_at)`。
- 每个 migration 独立事务、只向前升级；checksum 不一致或数据库 schema 更新于程序时拒绝启动。
- 不使用 Alembic。

## 6. 案件状态、attempt 与 selection

### 6.1 案件状态

```text
cases.status = active | waiting_user | completed
cases.phase  = 沿用旧项目的流程概览
```

- `phase` 只用于显示和恢复定位，不作为调度依据。
- 实际调度检查 tasks、attempts、selections 和 barriers。
- 不新增严格 phase 转换状态机。
- 只有写入 `completed` 时执行完整的同事务案件验证。

### 6.2 Attempt 状态

- `running`、`completed`、`partial`、`failed`、`cancelled`。
- `running` 是唯一非终态；只在取得对应 semaphore 后创建。
- 终态不可修改。
- 不使用 `superseded`；替换由 selection 历史表达。
- `partial` 只用于合同明确允许的角色，主要是 Search。
- 复用表示为 `completed + execution_mode=reuse + source_attempt_id`。

### 6.3 Selection

- 使用 append-only `task_selections`。
- select 和 clear 都追加新记录，不修改历史。
- 当前 selection 由最大 `selection_seq` 得出。
- 只有协调 Agent 或用户可以选择。
- selection 事务重新检查 attempt 状态、角色、路径、实际 SHA-256 和前置条件。
- 所有“选择 attempt”“完成案件”等状态写入必须在同一个 SQLite 事务中运行验证函数；失败则整体回滚。

### 6.4 文件提交

1. 在 attempt 内写临时文件。
2. 原子 rename 为最终不可变路径。
3. SQLite 事务校验并登记。
4. 崩溃可留下 orphan 文件，但不得形成虚假 selection。

## 7. 案件编号与建案

### 7.1 支持范围

- 首版仅允许 CN 顶层案件。
- 接受 CN 公开号＋实际文献种类码，例如 `CN115600578A`。
- 接受 CN 申请号＋校验位，例如 `CN202211394832.7`。
- 对比文献可以来自任意司法辖区。

### 7.2 Canonical case ID

- 已有公开号时优先使用公开号＋实际种类码。
- 尚无公开号时使用规范化申请号。
- 另一编号作为 alias 存入同一案件 SQLite。
- `case_id` 创建后不可变，并保存用户原始输入。
- 用户输入任一 alias 都应打开同一 workspace。
- 不得机械补 `A`，不得给申请号附加文献种类码。

### 7.3 编号解析

编号由协调 Agent 负责解析，但模型自身知识不算证据。来源顺序：

```text
Google Patents
→ EPO 书目数据
→ 联网检索并打开实际来源
→ 用户上传 PDF
```

- 搜索结果摘要、博客或模型转述不能证明编号。
- 来源冲突、多个匹配或无法核实时交给用户。
- 编号成功前不创建正式 workspace。
- 新建前扫描现有案件 aliases；已存在则打开原案件。

### 7.4 用户 PDF bootstrap

- 当用户 PDF 是唯一编号证据时，Runner 将其只读复制到系统临时目录。
- 启动一次无 checkpoint 的 bootstrap Target Fetch，只做文件校验、文本提取和 OCR。
- 协调 Agent 根据 OCR 结果确定 `case_id` 和 aliases。
- 成功后创建正式 SQLite，并把 PDF、OCR、回执和 SHA-256 登记为首个 Target Fetch attempt。
- 失败或崩溃时不创建案件，使用原始 PDF 重跑。

## 8. 初始化流程与职责

```text
协调 Agent 确认编号
→ 创建 workspace/workflow.sqlite
→ 协调 Agent 登记 Target Fetch
→ Fetch Agent 获取文件并 OCR/正规化
→ Runner 校验并选择 Target Fetch
→ 协调 Agent 生成结构化 TaskInfoSchema
→ Runner 物化 task_info.json
→ 启动 Feature
```

- Fetch 只负责文件获取、PDF校验、OCR、正文正规化和预期编号一致性。
- Fetch 不判断申请日、优先权日、公开日，不计算 cutoff，不生成 `task_info.json`。
- 协调 Agent 从书目回执和全文提取 task info。
- Runner 负责 schema、来源、日期和文件完整性校验。
- selected target fulltext 与有效 `task_info.json` 是 Feature 的硬门槛。

## 9. `task_info.json`

案件根目录保留不可变 `task_info.json`。它是业务输入 artifact，不是工作流状态文件。

```json
{
  "schema_version": 1,
  "case_id": "CN115600578A",
  "publication_number": "CN115600578A",
  "application_number": "CN202211394832.7",
  "patent_title": "...",
  "abstract": "...",
  "ipc_classifications": ["G06F..."],
  "applicants": ["..."],
  "applicant_type": "enterprise",
  "claims": [
    {
      "claim_number": 1,
      "text": "..."
    }
  ],
  "priority_dates": ["20221108"],
  "filing_date": "20221108",
  "publication_date": "20230113",
  "prior_art_cutoff_date": "20221108"
}
```

- 未公开申请的 `publication_number` 和 `publication_date` 可以为 `null`。
- `applicant_type` 使用 `university | research_institute | enterprise | individual | unknown`。
- Runner 确定性计算 `prior_art_cutoff_date`：存在优先权时取最早 `priority_date`，否则取 `filing_date`。
- `publication_date` 不参与 cutoff。
- 协调 Agent 不得填入不同 cutoff。
- claims 只保存编号和原文；独立/从属、方法/装置等分类由 Feature 判断。
- selected target fulltext 是权利要求原文的权威来源。
- Runner 校验 claim 编号唯一递增、文本非空；Unicode/空白归一化后，每项 claim text 必须在全文中连续匹配。
- 不实现脆弱的通用 OCR claims 分区解析器。
- 未来修改后的权利要求使用新的任务输入 artifact，不覆盖原始 `task_info.json`。

## 10. Fetch 与全文

### 10.1 在线来源顺序

```text
同案已验证 artifact
→ Google Patents PDF
→ Google Patents 完整 HTML
→ 其他公开 PDF/官方全文
→ EPO fulltext（仅支持辖区，CN 跳过）
→ 请求用户上传 PDF
```

- 不获取、不接受、不推荐同族 WO/EP/US 文本替代目标 CN 文本。
- Google、EPO 适用场景和联网来源全部失败后，立即请求用户上传 PDF。
- 不自动再开一轮相同在线 Fetch。

### 10.2 HTML fallback

- 必须完整包含 abstract、全部 claims 和完整 description。
- 页面只有摘要、节选或缺少任一区域时不能成功。
- 成功后物化为规范化 Markdown，并记录 `source_format=html` 和 acquisition method。

### 10.3 用户上传 PDF

- 当前 attempt 只处理该本地 PDF，不联网。
- 文件损坏、正文不完整或编号不符时失败关闭。
- 在线重试必须由协调 Agent 创建不含本地 PDF 的新 attempt。
- Runner 将上传文件保存为 `attempts/{fetch_task}/{attempt_id}/inputs/original.pdf`。
- 原始 PDF、OCR文本和规范化全文均为不可变 artifact。
- 用户原始外部路径不写入 SQLite，也不作为恢复依据。
- 同一案件内相同哈希的已验证文件可建立 reuse attempt，避免重复复制/OCR。

### 10.4 身份规则

- Target Fetch 必须精确匹配案件已登记的 CN 公开号或申请号之一。
- Compare Fetch 必须精确匹配该 `doc_id`。
- 标题、申请人或摘要相似不能代替编号匹配。

## 11. Agent 文件与上下文权限

- 专业 Agent 可以只读访问整个案件 workspace。
- Prompt 明确当前 selected 指针和权威输入，但不限制 Agent 查看其他文件。
- 不建立必读文件 manifest，也不检查 Agent 是否读完全部文件。
- 读取旧文件不使其自动成为权威；最终输出必须引用当前有效 selection/path/hash。
- 写入只允许当前 attempt 目录；Report 根文件由 Runner 例外写入。
- Agent 不得直接访问 SQLite。
- Bash cwd 固定为案件 workspace，只允许运行批准脚本。
- 不默认把全文注入首个 prompt；Agent 通过文件工具按 prompt 引导完整读取。
- 正常路径不计算 token、不主动截断、不默认分块、不自动摘要、不使用 context compaction middleware。
- context-length error 记录为 `context_window_exceeded`，按模型路由规则处理。

默认输入：

- Feature：`task_info.json` + 目标专利全文。
- Compare：`task_info.json` + 完整 Feature 结果 + 单个对比文献全文 + 必要 Screen/PScreen 结果。
- Judge：全部 selected Compare 结果 + 其引用且实际存在的 selected fulltext artifacts。

## 12. 并发与业务上限

每案件、每协调运行的容量组：

| 容量组 | 最大并发 |
| --- | ---: |
| Feature | 1 |
| Search + Paper | 3 |
| Screen + PScreen | 3 |
| Fetch | 10 |
| Compare | 10 |
| Judge | 1 |
| Report | 1 |

- 理论专业 worker 总量为 29，协调 Agent 不计入。
- 不设置统一 worker 总 semaphore，也不设置跨案件全局并发上限。
- 同一 `(case_id, task_key)` 最多一个 `running` attempt。
- semaphore 等待不创建 attempt，也不建立持久队列。

业务/工具上限：

- Search：每个 attempt 最多 24 次实际 `epo_search`。
- Fetch：每个 attempt 最多 8 次实际来源调用。
- Screen/PScreen：每个 attempt 只处理一个 round，不限制候选数量。
- Compare：每个 attempt 只处理一个文献，不限制 feature 数量。
- Judge：每个公知常识请求最多 3 篇独立证据。
- Feature：不限制 feature 数量。
- Report：每次只处理一个 report packet。
- Paper：沿用旧项目的论文轮数、停滞条件、来源切换和人工全文 barrier。
- 失败调用和重复来源调用均计入实际工具上限。
- Search 达到上限但至少有一份有效查询回执时可以 `partial`，可进入 Screen，但不能关闭 coverage barrier。
- Fetch 未得到有效全文时为 failed，不能进入 Compare。
- 业务上限耗尽不触发模型 fallback。

## 13. 模型调用上限与 telemetry

- 首版不为各角色硬编码正式模型调用上限。
- 每个 business attempt 设置 100 次模型调用紧急熔断。
- 熔断错误为 `safety_circuit_breaker`，不触发 route fallback，也不计入正常 p95。
- telemetry 单位为 business attempt 的 `model_call_count`。
- 正常样本包括 validator 通过的 completed/合法 partial，包括 selected、未 selected 及成功 retry/fallback。
- route/config failure、崩溃、取消和 schema failure 分开统计。
- 每角色至少 30 个有效 attempts、覆盖至少 10 个案件，且当前活跃 route 必须有成功样本，才提出正式上限。
- 建议公式为 `max(ceil(valid_p95 * 1.25), valid_observed_max + 2)`，且不超过 100。
- 系统只提出建议；必须由用户确认后修改配置，不能自动调整。

## 14. Tool call 记录

`tool_calls` 至少保存：

- `case_id`、`task_key`、`attempt_id`、`call_seq`。
- `tool_call_id`、`tool_name`、`status`。
- 开始/结束时间。
- `args_json`、`result_summary_json`。
- artifact 路径与 SHA-256。
- `error_class`。

规则：

- 调用前插入 running，调用后更新终态。
- Runner 崩溃遗留 running tool call 标记 interrupted。
- 大结果留在 artifact，不写入 SQLite。
- `read_file` 只记录路径、哈希和字节数。
- MCP/网络/服务错误作为结构化 tool result 交给 Agent 判断是否换来源。
- 路径逃逸、哈希不符、SQLite 错误和 submit validator 失败直接终止 attempt。

## 15. Report 与最终结果

- 最终 Markdown 由 Report Agent 完整撰写。
- Runner 不生成、不改写、不润色正文，只做基础合同校验、原子写入、哈希和登记。
- 根目录报告文件使用 `report_attempt_001.md`、`report_attempt_002.md` 等不可变名称。
- selection 决定最终报告，旧报告文件保留。
- 不生成固定 `report.md`，也不生成根目录 `report.json`。
- 结构化法律结论以 selected Judge result 为准。
- Report attempt 目录不重复保存报告正文。
- Runner 为 Report 生成确定性输入 packet，包含 selected TaskInfo、Feature、全部 Compare、Judge、引用全文、检索轮次和失败 Fetch 摘要。
- Report Agent 仍可读取整个 workspace。
- 案件完成必须在同一事务中验证最终 Report selection、全部依赖和 barriers。

## 16. 正式模式隐私与调试

### 16.1 正式模式

- 默认不保存模型 request/response 正文。
- 不单独保存用户与协调 Agent 的中间互动。
- 外层 checkpoint 只保存恢复所需技术断点。
- 最终提交的用户文件作为正式 artifact 保存。

`model_calls` 只保存：

- provider、protocol、model。
- task/attempt/call 序号。
- 状态、耗时、token 数。
- primary/retry/fallback 标记。
- 错误分类和脱敏错误码。
- prompt/config 版本哈希。

### 16.2 测试/调试模式

- 仅显式传入 `--capture-model-io` 时，为新的模型调用保存完整且脱敏的 request/response。
- 不追溯补录，不改变业务 selection。
- 调试文件可包含专利内容和用户互动；只有显式开启时生成。

### 16.3 LangSmith

- 所有首版运行均通过 `tracing_context(enabled=False)` 强制禁用 LangSmith tracing。
- `--capture-model-io` 只启用本地 capture，不开启 LangSmith。
- 环境中的 `LANGSMITH_TRACING=true` 不得绕过该边界。

永久保留的业务证据包括：输入文献、原始 PDF、工具回执、OCR/规范化全文、Agent 最终 `result.json`、selection 历史、SHA-256 和最终报告。

## 17. 用户中断与 CLI

首版 CLI：

```text
patent case create <公开号或申请号>
patent case run <case_id>
patent case resume <case_id>
patent case status <case_id>
patent case provide-pdf <case_id> <file>
```

- `run/resume` 只依赖本地 SQLite，不使用模型会话 ID。
- 协调 Agent 使用自然语言询问；用户自然语言回答原样返回协调 Agent。
- 不要求选项、推荐项、利弊或 `DecisionRequest` schema。
- 不建立 interaction/question/answer 表。
- 等待文件时只保存节点、输入类型及关联 task/doc 的技术断点。
- 文件提交后先成为不可变 artifact，再恢复协调流程。

## 18. 迁移顺序

纵向分阶段完成，但最终整体替换：

1. SQLite、配置、provider、MCP 和 CLI 基础。
2. Coordinator → Target Fetch → TaskInfo → Feature。
3. 单文献 Search/Screen/Fetch/Compare 纵向链路。
4. 专利及论文检索、Paper/PScreen 和 barriers。
5. Judge、Report、interrupt 和恢复。
6. 全部验收通过后移除 Claude Code 入口及旧状态文件。

- 不双写。
- 不做长期兼容层。
- importer 必须把旧目录显式映射到 canonical `case_id`，不得猜测。

## 19. 最终验收门槛

正式切换前必须完成：

1. 一个全新真实 CN 案件从编号输入完整运行到 `report_attempt_XXX.md`。
2. 同一案件实际使用至少两种不同模型协议。
3. Anthropic、OpenAI Responses、OpenAI-compatible 分别完成一次真实模型调用 smoke test。
4. 注入 Primary 技术失败，验证 Primary retry → fallback 及完整记录。
5. 在 Fetch/Compare 运行中强制中断 Runner，验证旧 attempt 为 `runner_interrupted`、新 attempt 恢复且不重复选择。
6. 使用一份用户 PDF 验证 bootstrap Fetch、编号解析、不可变原始 PDF 和 OCR artifact；无需完整运行第二份报告。
7. 验证并发、同案文件复用、SHA-256 篡改检测及 selection 事务回滚。
8. 自动验证通过后，由用户人工审核一个真实案件的 Judge 结论、证据链和最终报告。
9. 全部通过后才删除 Claude Code 入口；不保留双写或兼容包装。

## 20. 实现约束总结

- SQLite 是唯一权威状态文件；artifact 是不可变业务证据。
- 外层持久化，内部 Agent 无 checkpoint。
- 协调者只协调，专业 Agent 不互相接管。
- Provider 只负责模型传输，不能拥有业务恢复状态。
- 正式模式不保存模型正文，调试 capture 必须显式开启。
- 先完成可验证的纵向链路，再逐步替换旧系统；最终不留下双运行时技术债。
