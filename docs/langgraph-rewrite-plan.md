# LangGraph 重构实施计划

状态：规划基线

规划日期：2026-08-05

需求来源：[`langgraph-rewrite-requirements.md`](langgraph-rewrite-requirements.md)

目标：在不污染原 `patent/main`、不双写旧状态的前提下，用 Python、LangGraph 和案件级 SQLite 完整替换 Claude Code 运行时。

## 1. 当前起点

- 当前分支：`codex/langgraph-rewrite-baseline`，基于 `main@5c0bab9`。
- 已有：九个 Claude Code Agent 合同、专利/论文流程规则、Fetch 脚本、结果校验器、EPO/AMiner/PDF/OCR MCP 服务及其部分测试。
- 尚无：根级 Python 包、LangGraph Runner、案件级 SQLite schema、模型路由实现、新 CLI。
- 旧 `workflow_state.json`、selected pointer、Claude Agent 配置只作为迁移参考，不作为新系统运行时依赖。

## 2. 复用与退出边界

| 现有内容 | 处理方式 | 退出条件 |
| --- | --- | --- |
| `mcp_servers_mac/` | 原地复用；只在工具合同不满足新 Runner 时做最小修补 | 不退出 |
| `fetch_google_patent.py`、Fetch 校验逻辑 | 提取为普通 Python 函数并保留现有测试样本 | 新 Fetch 纵向链路通过 |
| `.claude/agents/*.md` | 迁移业务方法和输出合同到 `agents/prompts/*.md` | 对应新 Agent 验收通过 |
| `.claude/skills/*/references/` | 作为检索轮次、barrier、恢复规则的迁移清单 | 对应新规则有代码和回归检查 |
| `scripts/update_workflow_state.py` | 不复用；由 SQLite 事务替代 | 最终切换时删除 |
| `scripts/validate_workflow_contract.py` | 拆出仍适用的业务校验，不保留 JSON 状态校验入口 | SQLite 验收器覆盖后删除 |
| `scripts/report_json_to_md.py` | 不进入新链路；报告由 Report Agent 直接成文 | 最终切换时删除 |
| `.claude/`、`CLAUDE.md` 的运行入口 | 实施期间只读保留，不双跑、不双写 | 所有最终验收门通过后删除 |

## 3. 最小目标结构

目录只随里程碑增加，不预建空模块：

```text
pyproject.toml
src/patent_review/
  cli.py
  db.py
  artifacts.py
  model_client.py
  runner.py
  graph.py
migrations/
  001_core.sql
agents/
  agents.toml
  prompts/
config/
  model-routing.toml
tests/
```

- `db.py` 使用 `sqlite3` 和显式 SQL，不增加 ORM/repository 层。
- `artifacts.py` 只负责受限路径、SHA-256、原子提交和登记。
- `model_client.py` 只适配三种已确认协议，不建设通用 provider 框架。
- `graph.py` 只保存外层技术断点；内部 Agent 图全部无 checkpoint。

## 4. 实施里程碑

### M0：工程壳与持久化可行性

交付：

- 根级 `pyproject.toml`、可安装的 `patent` CLI 和现有 `unittest` 发现入口。
- 最小 LangGraph 图接入案件 SQLite，验证业务表与 checkpoint 表可共存。
- TOML 配置读取、环境变量 secret 引用和启动时静态配置校验。

验收门：

- `patent --help` 可运行。
- 空数据库迁移可重复执行，migration checksum 变化会拒绝启动。
- 进程重启后可从只含技术字段的 checkpoint 恢复；checkpoint/state 中不含模型消息或用户对话正文。
- LangSmith 在代码层强制关闭。

### M1：SQLite 业务内核

交付：

- 首批表：`cases`、`case_aliases`、`tasks`、`attempts`、`task_selections`、`artifacts`、`model_calls`、`tool_calls`、路由快照。
- 每案件 advisory lock、WAL/FULL/foreign keys/busy timeout 配置。
- attempt 创建/终止、append-only selection、artifact 原子提交及同事务校验函数。
- 已确认 canonical case 的内部建案 primitive，以及 `case status` 的非模型路径；用户侧 `case create` 到 M2 才接通编号确认流程。

验收门：

- alias 能稳定解析到同一 canonical case；模糊编号不能建案。
- 同一 `(case_id, task_key)` 不能出现两个 running attempts。
- 终态 attempt 不可修改；selection 清除和替换只追加历史。
- 路径逃逸、文件哈希篡改、非法 selection 会使整个事务回滚。
- SQLite、artifact 和日志中不出现 secret 值。

### M2：首条真实纵向链路

范围：

```text
Coordinator → Target Fetch → TaskInfo → Feature
```

交付：

- 编号确认与 CN canonical case ID/alias 逻辑。
- Target Fetch：同案复用 → Google PDF → 完整 HTML → 其他公开/官方来源 → 适用辖区 EPO → 请求 PDF。
- 用户 PDF bootstrap、不可变原始 PDF、OCR/规范化全文及身份校验。
- `TaskInfoSchema`、cutoff 确定性计算、claim 原文连续匹配校验。
- Feature Agent prompt、结构化结果合同和 selection。
- `case run`、`case resume`、`case provide-pdf` 首次可用。

验收门：

- 离线 fixture 能从建案跑到 selected Feature。
- 在线来源全部失败时只请求用户 PDF，不使用同族替代、不自动重复在线 Fetch。
- 用户 PDF attempt 不联网；同哈希文件可建立 reuse attempt且不重复 OCR。
- 没有 selected target fulltext 或有效 `task_info.json` 时 Feature 必须 fail closed。
- 一次受控真实 CN canary 通过后才进入 M3。

### M3：单文献检索纵向链路

范围：

```text
Search → Screen → Fetch → Compare
```

交付：

- EPO 搜索工具接入、调用前后 `tool_calls` 记录及 24 次上限。
- 单轮 Screen、单文献 Fetch/Compare 合同和 selected 输入 packet。
- Search/Screen/Fetch/Compare 容量组 semaphore；取得容量后才创建 attempt。
- 模型调用遥测、100 次紧急熔断和结构化错误分类。

验收门：

- 一个候选文献能从 Search 走到 selected Compare，所有引用路径和 SHA 可复核。
- Search 合法 partial 可进入 Screen，但不得关闭 coverage barrier。
- Fetch 无有效全文时不能启动 Compare。
- MCP/网络错误返回 Agent；路径、哈希、SQLite、submit validator 错误直接终止 attempt。

### M4：完整检索与论文分支

交付：

- 多轮专利检索、去重、gap source routing、coverage/round barriers。
- Paper 与 PScreen 独立 Agent，复用 Search/Screen 容量组。
- 论文轮数、停滞终止、人工全文 barrier 和公知常识证据分支。
- 同轮 Fetch/Compare 流水并发及全部汇合规则。

验收门：

- barrier 只由已验证并 selected 的结果关闭；scheduler/Agent 完成状态不能代替业务完成。
- 并发 10 个 Fetch 和 10 个 Compare 时仍满足同 task 单 running attempt。
- 同一文献不会因别名、大小写或格式差异重复进入正式链路。
- Paper MCP 不可用时按合同失败，不由 Coordinator 代做检索。

### M4.10：Paper exact-DOI public OA fallback

本切片只扩展 M4.9 的 Fetch source allowlist，不增加 scheduler、状态机或 Agent
工具。正式 Fetch 仍为 `deepseek_flash/high`、四个 Runner 工具
`read_file`/`fetch_source`/`submit_fetch`/`finish_fetch`，Compare 仍为
`deepseek_pro/max`。

- Fetch Agent 在 Anna exact DOI 无匹配、无可用 PDF 或技术性失败后，才可选择一次
  `public_doi`；Runner 只执行 source eligibility、调用预算、路径、身份、哈希和
  receipt 校验。
- Adapter 只调用固定官方 OpenAlex Work exact-DOI endpoint，消费明确返回的
  `best_oa_location`/`primary_location`/`locations` 中的 HTTPS `pdf_url`；不做标题、
  作者、关键词搜索，不抓取 HTML landing page，不路由 Crossref/Unpaywall。
- 下载只允许受限 HTTPS、有限 redirect、PDF content type、`%PDF-` magic 和 40 MiB
  上限；使用 attempt-local 原子文件和 stable-FD post-check。响应正文、真实 URL、
  DOI、title、authors、全文不进入 SQLite 或模型 telemetry。
- HTTP timeout/429/5xx 和 404/no-OA 只作为固定 tool result；identity、schema、URL、
  path、hash、receipt/tamper 失败不可由另一来源或人工 barrier 绕过。拿到 PDF 后仍
  必须经过现有 `mcp_pdf` → Paddle/DeepSeek OCR → normalization → submit → Compare。

本切片验收后仍暂缓自动下一 Paper 轮、停滞终止、gap merge、Judge/Report/M5 和真实
业务 canary。

### M4.11：全自动 Paper round_002 foundation

本 foundation 仅覆盖 round_001 已闭合、无人工等待、存在已验证 Compare 缺口证据时的
一次自动 Paper→PScreen→Fetch→Compare 纵向链。Paper/PScreen、M4.10 public DOI 和
per-document fan-out/aggregate 复用现有 contracts、selection、receipt、hash 与锁；
Runner 只从 validated selected Compare 按 Feature 顺序计算 coverage/gap，并将
round aggregate、selected Compare pointers、规范化 ID/DOI hash 和下一状态写入案件级
`barrier:paper-loop` snapshot。无 gap 直接 `coverage_confirmed`，round_002 不启动；
round_002 仍有 gap 保持 open，并明确 `paper_round_003_deferred_m4_12`。

本切片不改变 M4.9 的 manual PDF 等待语义；round_001/round_002 任一 manual waiting
均停止自动纵向链。round_003、连续停滞、novelty/gap 上限、自动路径完成后的 manual
barrier、用户放弃、gap route merge、公知常识、Judge/Report/M5 和真实 canary 均 deferred
到 M4.12 或后续切片。

### M4.12b1：deferred manual fulltext consolidation

`--m4-12b1` 复用 M4.11/M4.12a 的 loop、coverage、selection history 和 M4.8–M4.10
fan-out。自动 Fetch/OCR 仅在受控的人工补全文结果（identity 不可信、无法取得可比较全文或
needs_normalization）下写入 immutable per-document deferred receipt/attempt/candidate
指针；不创建旧 case-level manual barrier、不将案件置为 waiting_user，其他文献继续
Fetch→Compare。下一轮只由 validated selected Compare 的真实 gap 证据推进，PScreen 建议或
manual candidate 本身不能推进。

自动 Paper 路径在 coverage、max rounds、无相关候选或技术失败后终止，且没有 running
Paper/PScreen/Fetch/Compare 时，才按稳定顺序建立新的
`barrier:manual-paper-fulltext:m4-12b1`。该 barrier 只保存安全 external ID、selected H、
Fetch receipt、已有 Compare 指针以及 feature/order hash/count，不复制标题、DOI、query、
authors、全文、URL、path 或 provider body；空 barrier 保持案件 active，非空才进入
`waiting_user/manual_paper_pdf`。旧 M4.7/M4.9 barrier 与 M4.11/M4.12a selection 只读，
全历史 append-only，resume 从真实 state 重建并不得重放已完成副作用。

用户提交 PDF、manual abandonment、gap route merge/stagnation、公知常识、Judge/Report/M5
和真实 provider canary deferred 到 M4.12b2 或后续切片。

### M5：Judge、Report、中断与恢复

交付：

- Judge 输入 packet、公知常识补强回路和结构化法律结论。
- M5.2 公知常识补强的有界 Search→Screen→Fetch→Compare 回路、恢复与重判见
  `docs/m5-2-common-knowledge.md`。
- Report 确定性 packet、纯 Markdown 输出、不可变 `report_attempt_XXX.md` 及 selection。
- Coordinator 自然语言 interrupt；只持久化等待类型和关联 task/doc。
- Primary retry/fallback、route snapshot、崩溃恢复和 `runner_interrupted` 新 attempt。
- 显式 `--capture-model-io` 脱敏本地调试模式。

验收门：

- 注入瞬时错误时严格执行 Primary 1 → Primary 2 → Fallback 1；配置错误直接 fallback。
- 本地/MCP/schema/validator/业务上限错误不触发模型 fallback。
- 强制终止 Fetch/Compare 后，旧 attempt 正确终止，新 attempt 可复用已验证 artifact，但不复制旧 tool calls。
- Report 正文不被 Runner 改写；完成事务会复核全部依赖、barrier 和文件哈希。
- 正式模式不保存模型正文和用户互动正文。

### M6：整体验收与切换

按需求基线第 19 节逐项执行：

- 一个全新真实 CN 案件完整生成并选中最终报告。
- 同案至少两种协议；三种协议分别完成真实 smoke test。
- retry/fallback、崩溃恢复、用户 PDF、并发、复用、篡改检测、selection 回滚全部通过。
- 用户人工审核真实 Judge 结论、证据链和最终报告。

2026-08-20 检查点：`CN115563934A` 已在真实 provider/MCP 链路完成，案件状态为
`completed / m5_3_report_selected`；Judge 选中
`attempts/judge_m5-1/attempt_009/result.json`（SHA-256
`90d536c775aabec9019bc5049ad9e10b34fa0c450a1bd19e952de2821af31b2e`），最终报告选中
`report_attempt_001.md`（SHA-256
`1202186d5ee5ad143bae718f4cdf64158b6173feecc41d791641b155820558b0`），并已完成人工审核。
该检查点不代表 M6 完成：报告内容可接受但所用 Agent/MCP 基线已落后，须先对齐
`Codex/patent` 的现行合同，再完成多协议 smoke test 与整体验收门。

2026-08-20 当前基线协议 smoke：OpenAI-compatible Chat Completions 已分别用
`nubecloud/DeepSeek-V4-Flash` 和 `nubecloud/Kimi-K3` 返回预期标记；OpenAI Responses
已用 `packycode/grok-4.6` 返回预期标记。PackyCode Anthropic profile 尚未通过：
`kimi-k3` 不在当前凭据组覆盖范围，`grok-4.6` 又不支持 Messages 协议。因而当前只满足
“两种协议通过”，不满足“三种协议分别通过”；OMO 的 PackyCode 路由使用 OpenAI SDK，
不能充当 Anthropic 验收。正式路由未因本次 smoke 自动换模型。

随后在 `7b3f951` 基线上完成官方 `ChatAnthropic` 适配，并通过现有 Claude/CC Switch
Anthropic-compatible 路由调用 Haiku 别名（实际映射为 DeepSeek Flash）返回预期标记。
至此三种协议的独立真实 smoke 均通过；本机代理地址和凭据未写入仓库。PackyCode
Anthropic profile 的 Kimi 授权问题仍保留为该候选自身的配置问题，正式 Agent 路由未自动换模型。

2026-08-20 当前合同已对齐 `Codex/patent` 的 `runtime/codex@c0aad431`：13 个 Agent
与 5 个 Skill 的 aggregate SHA-256 为
`06d595373851f3123cdc04dc3165d140dedc1d0e8aa2a3c6a4b594d44b920f63`。相对 canary
所用合同，本次 source 变化仅补齐显式 `model_reasoning_effort`，未修改业务 prompt。PatSnap
正式客户端另以隔离 workspace 完成真实 P002 probe：`status=success`、`total_results=38625`，
query SHA-256 为 `3adb07fd6629d28ba258d2cbd67153a5fbc28ce1ea00976369e4fb1deaab1728`，
脱敏证据 SHA-256 为 `1c870b95ee69e359e1e249805f2a63cebd9beede3c36e7e457d3f96276fc2961`；
该 probe 未写入已完成案件。由此 M6 的非破坏性功能验收完成；删除旧 Claude Code 入口等最终
切换动作仍保持显式、独立处理。

只有全部通过后：

- 删除 Claude Code 入口、旧状态写入器和旧报告转换器。
- 更新 README 为 Python/LangGraph 唯一运行方式。
- 旧案件 importer 仍不实现，另立后续任务。

### M7：回案审查与答复

不迁移旧 `workflow_state.json` 回复状态机；继续复用本项目的 SQLite task、immutable
attempt、artifact 和 selection。

- M7.0：`prepare-reply-inputs` 仅接收六类已规范化 UTF-8 文本，生成一轮 content-addressed
  输入 artifact 与 manifest selection；全程零模型、零 MCP。
- M7.1：只接入 `amendment-review` 的 selected manifest → structured result → gate，先支持
  `proceed`、`blocked_input` 和 `blocked_full_review`，不提前重跑检索。
- M7.2：在 selected amendment-review 上顺序加入 reply-review precheck/final；需要新证据或
  Feature/Compare/Judge 重跑的 route 继续显式停住。
- M7.3：仅在 selected final review 允许时生成并选择原始 Markdown reply。
- M7.4：对 M7.2 的非复用 route 仅由 Runner 持久化用户交接并进入 `waiting_user`；零模型、零 MCP，
  不创建 reply-review final 或 Markdown reply。

2026-08-20 M7.3 正式路由 canary：上游 M7.0–M7.2 使用隔离的合成 fixture，仅 Reply Agent
使用正式 provider。`openrouter/openai/gpt-5.6-luna-pro` 以 `max` 合同完成 3 次实际
模型调用，生成并选中 `attempt_001`；Markdown SHA-256 为
`10e3c5e6399013d6a16da2d53717c1e7ab17fc0d9f7e3fa1a5b2513566b36dbf`。同输入 resume 复用
同一 attempt，模型调用数保持 3，且 `reply_calls=0`。执行合同绑定当前 13 Agent + 5 Skill
aggregate `06d595373851f3123cdc04dc3165d140dedc1d0e8aa2a3c6a4b594d44b920f63`，全程无 MCP。
该结果只验收正式 Reply 模型/工具/持久化与恢复链，不代替基于用户六类实际回案输入的
专业内容验收。

三个新增 Agent 均不直接调用 MCP；专利、论文、PDF/OCR 能力只由已有检索/获取阶段按需调用。

## 5. 测试策略

- 延续标准库 `unittest`，不引入第二套测试框架。
- 每个不可变业务约束至少有一个能失败的回归检查；不按函数机械铺测试。
- 默认测试使用临时案件目录、fake model 和 fake MCP，不访问真实 provider。
- 真实联网/API 检查单独标记为 smoke/canary，不混入离线单元测试。
- 每个里程碑同时报告：自动测试、业务 validator、真实 canary，三者不能互相替代。

统一离线入口：

```bash
python3 -m unittest discover -s tests -p 'test_*.py'
```

## 6. 第一批实现任务

按以下顺序开始，前一项验收通过后再扩展：

1. 建立根级 Python 包、CLI 入口和依赖锁定。
2. 实现 migration runner 与最小案件 SQLite schema。
3. 实现案件锁、artifact 原子提交、哈希和 selection 事务。
4. 用 fake graph 验证 checkpoint 重启及正式模式隐私边界。
5. 实现 TOML 路由加载和薄 `model_client.py`，先用 fake clients 验证 retry/fallback。
6. 接入现有 Google Patents/OCR 能力，开始 M2 纵向链路。

## 7. 明确暂缓

- 前端、HTTP/WebSocket、远程 Agent 服务。
- ORM、Alembic、全局数据库、UUID、repository/factory 抽象。
- 旧案件 importer、修改后权利要求、意见答复。
- 自研 provider 框架、LiteLLM、LangSmith tracing、自动模型上限调参。
- 在最终验收前删除或修改旧 Claude Code 生产入口。
