# Multi-host Patent Runtime Map

本文件记录当前 Codex runtime 的权威路径，以及 `main` 保留的 Claude Code / OpenCode 兼容配置。Codex 业务合同使用下列原生路径；兼容宿主继续使用各自目录，不与 Codex profile 或 MCP 配置混用。

## 启动与权威源

| 内容 | 当前唯一权威源 | 约束 |
| --- | --- | --- |
| 顶层会话 | `CODEX_HOME=/Users/longskyli/.codex-patent-cli codex --profile patent` | 顶层角色固定为 `coordinator` |
| 角色合同 | `.codex/agents/*.toml` | 13 个 TOML 必须可由 `tomllib` 解析；正文自包含 |
| profile | `.codex-cli/patent.config.toml` | 保存 profile、agent 注册和 MCP tool approval；不声明 MCP server 的 command/args/env/path |
| 业务 Skills | `.agents/skills/<skill>/` | 三项均为真实目录，不是软链接；每项只有一个 `SKILL.md` |
| 工作流事实 | `workspace_root/workflow_state.json` | 通过 selected pointers、attempt、路径和 SHA-256 连接上下游 |
| 模型路由 | 本机 LiteLLM PostgreSQL | profile 只请求 `patent.<role>`；部署与降级顺序不复制到本仓库 |
| MCP | `.codex/config.toml` | 唯一声明 server 的 command/args/env/path；真实凭据只来自被忽略的本地环境文件，profile 只补充 tool approval |

## Claude Code 兼容迁移记录

### Agent rename map

| Old file | New file | Claude Code subagent name | Function |
| --- | --- | --- | --- |
| `.claude/agents/agent-e.md` | `.claude/agents/feature.md` | `feature` | 技术拆解 |
| `.claude/agents/agent-c.md` | `.claude/agents/search.md` | `search` | 专利检索 |
| `.claude/agents/agent-d.md` | `.claude/agents/screen.md` | `screen` | 摘要筛选 |
| `.claude/agents/agent-f.md` | `.claude/agents/fetch.md` | `fetch` | 全文获取 |
| `.claude/agents/agent-a.md` | `.claude/agents/compare.md` | `compare` | 特征比对 |
| `.claude/agents/agent-b.md` | `.claude/agents/judge.md` | `judge` | 最终判断 |
| `.claude/agents/agent-g.md` | `.claude/agents/paper.md` | `paper` | 论文检索 |
| `.claude/agents/agent-h.md` | `.claude/agents/pscreen.md` | `pscreen` | 论文摘要初筛 |

All new filenames are 10 characters or fewer before `.md`.

## CLAUDE.md split

| Old CLAUDE.md content | New location |
| --- | --- |
| Coordinator role, hard boundaries, main flow | `CLAUDE.md` |
| Coordinator routing | `.claude/skills/patent-workflow/SKILL.md` |
| `workflow_state.json` control plane and resume logic | `.claude/skills/patent-workflow/references/workflow-state.md` |
| Immutable attempts and interrupted-agent recovery | `.claude/skills/patent-workflow/references/attempt-recovery.md` |
| Patent barriers, deduplication, gap search, novelty termination | `.claude/skills/patent-workflow/references/patent-rounds.md` |
| Paper retrieval branch | `.claude/skills/patent-workflow/references/paper-branch.md` |
| External `prior_art_literature.json` handling | `.claude/rules/external-prior-art.md` |
| Common knowledge evidence loop | `.claude/rules/common-knowledge.md` |
| `report.json` and `report.md` requirements | `.claude/rules/report-output.md` |

## 13 个 Codex 角色

| 角色 | TOML | 模型 | sandbox | 主要边界 |
| --- | --- | --- | --- | --- |
| coordinator | `.codex/agents/coordinator.toml` | `patent.coordinator` | workspace-write | 调度、状态、恢复、选择、最终报告 |
| feature | `.codex/agents/feature.toml` | `patent.feature` | workspace-write | claim-only 特征拆解与 retrieval-only 素材 |
| search | `.codex/agents/search.toml` | `patent.search` | workspace-write | EPO / PatSnap 分轮检索与 evidence pointer |
| screen | `.codex/agents/screen.toml` | `patent.screen` | workspace-write | 摘要层筛选和全文队列 |
| fetch | `.codex/agents/fetch.toml` | `patent.fetch` | workspace-write | 单文献获取、身份和全文正规化 |
| compare | `.codex/agents/compare.toml` | `patent.compare` | workspace-write | selected 全文与 selected Feature 的逐项比对 |
| judge | `.codex/agents/judge.toml` | `patent.judge` | workspace-write | 新颖性/创造性及证据可用性裁判 |
| report | `.codex/agents/report.toml` | `patent.report` | workspace-write | selected 证据到 attempt-local Markdown；不写根交付文件 |
| paper | `.codex/agents/paper.toml` | `patent.paper` | workspace-write | AMiner 论文检索和元数据补齐 |
| pscreen | `.codex/agents/pscreen.toml` | `patent.pscreen` | workspace-write | enriched log 论文摘要初筛 |
| amendment-review | `.codex/agents/amendment-review.toml` | `patent.amendment-review` | workspace-write | 回案修改的权利要求、依据与实质影响 |
| reply-review | `.codex/agents/reply-review.toml` | `patent.reply-review` | workspace-write | 申请人主张、证据链和复核路线 |
| reply | `.codex/agents/reply.toml` | `patent.reply` | read-only | selected 复核结论到正式回案 Markdown |

`patent.<role>` 是角色请求的精确路由别名。Agent 不做别名替换；LiteLLM 可在同一别名内按数据库顺序跨模型、跨供应商降级。一次路由最终失败保留为不可变 attempt，重试必须使用递增的新 attempt。

## 业务 Skill 路由

| Skill | 入口 | 参考资料 |
| --- | --- | --- |
| patent-workflow | `.agents/skills/patent-workflow/SKILL.md` | `workflow-state.md`、`attempt-recovery.md`、`patent-rounds.md`、`paper-branch.md`、`reply-office-action.md` |
| fetch-document | `.agents/skills/fetch-document/SKILL.md` | `patent-fulltext.md`、`paper-doi.md`、`external-document.md`、`case-document.md`、`result-contract.json` |
| patent-evidence-output | `.agents/skills/patent-evidence-output/SKILL.md` | `external-prior-art.md`、`common-knowledge.md`、`report-output.md` |

### 既有兼容迁移说明

- Before treating v2 as production-ready, run the contract validator and a real Claude Code dry run against a small workspace; confirm the coordinator reads the needed contract files before each stage.
- On 2026-07-10, an isolated `/tmp` dry run passed for initialization (`f_result.json` + target fulltext -> canonical `task_info.json` + schema 3 / contract 2 state) and for the synthetic paper handoff (`NPL:paper_001` -> `a_results/NPL_paper_001.json`). MCP, web search and production workspace writes were disabled.
- Contract 3 replaces writable fixed agent-result paths with immutable `attempts/{task_key_fs}/{attempt_id}/` outputs and state-selected pointers. Contract 2 files remain read-only legacy inputs until individually validated and registered as legacy attempts.
- The README merge overlap was resolved in favor of semantic subagent names while retaining the operational documentation.
- The merge retained the existing `main` updates to `mcp_servers_mac/pyproject.toml` and `mcp_servers_mac/uv.lock`.
- Coordinator-only contracts use a skill so ordinary subagents do not inherit them. Path-scoped rules remain only for external input, common-knowledge, and report artifacts.

Skill 入口保持 progressive disclosure：先读 `SKILL.md`，再只读当前模式或阶段引用。所有相对脚本路径都从仓库根或显式 `workspace_root` 解析；禁止从进程 cwd、目录扫描或固定 legacy 文件名猜输入。

## 工作流与证据不变量

- 每个 specialist invocation 先登记 `task_key`、`attempt_id`、`attempt_dir`、`output_file` 和 `running_tasks`；结果通过 validator 后才能 selected。
- 旧 attempt 永不覆盖、重命名或删除。异常、取消、late artifact 和 provider wrapper 状态都必须与精确 output、runtime marker、路径、SHA-256 和 provenance 对账。
- `workflow_state.json` 的既有状态只由 `scripts/update_workflow_state.py` 原子更新；reply candidate 的选择只由 `scripts/validate_reply_candidate.py --apply` 执行。
- selected Feature 必须满足 `retrieval_contract_version: 3`、`feature_scope: "claim_only"` 和逐项 `claim_quote` 锚定；Search/Screen 的 v3 gap round 由 state 的 `current_patent_gap_round_id` 权威指向。
- Fetch、Search、Screen、Compare、Judge 和 Report 只消费 coordinator 传入的精确 pointer；不得用目录扫描或 mtime 选择结果。
- `report` attempt 只在自己的 attempt 目录准备 `report.md` 与对应的 `report.json`/evidence manifest；coordinator 校验 draft、manifest 和 selected Judge 后，才将它们原子发布为根 `report.md` / `report.json`。不得从 agent completion response 搬运正文，也不得让 report agent 直接写根交付文件。
- 保留业务 marker、immutable attempts、selected pointers、路径/hash/provenance、reply/fetch/search 合同。任何缺证、身份不明、路径逃逸或 hash 不一致均 fail closed。
- 外部文献、公知常识和最终报告必须按 `patent-evidence-output` 的显式 reference 路由；论文缺少 exact DOI/fulltext 时停在人工输入 barrier。

## MCP 边界

MCP 服务器、命令、环境变量、超时和 approval 由 `.codex/config.toml` 与本地私密环境文件管理；不要在 agent TOML 中复制注册。业务角色只使用合同中列出的 `mcp__server__tool` 名称，并始终将绝对 `workspace_root` 传给会写文件的工具。受保护的 MCP 兼容实现、launcher、测试与配置不作 Codex 专用改造。

## 离线验收

从仓库根运行：

```bash
python3 -B -m unittest tests.test_codex_agent_routing
python3 -B scripts/validate_workflow_contract.py
python3 -B -m unittest discover -s tests
git diff --check
```

三项 Skill 还必须分别运行其 `scripts/quick_validate.py`。这些检查只验证本地结构、合同和 immutable-workflow 机制，不调用 Provider、MCP、网络或真实案件。
