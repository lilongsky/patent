# Codex Patent Runtime Map

本文件是当前仓库的 Codex runtime map。业务合同只有本文件列出的 Codex 原生路径；历史宿主文件不再参与启动、Skill 发现或结果验证。

## 启动与权威源

| 内容 | 当前唯一权威源 | 约束 |
| --- | --- | --- |
| 顶层会话 | `./scripts/start_patent_codex.sh` | 顶层角色固定为 `coordinator`；普通 checkout 保留 source `CODEX_HOME`，启动器选择按 checkout 生成的 runtime profile |
| 角色合同 | `.codex/agents/*.toml` | 13 个 TOML 必须可由 `tomllib` 解析；正文自包含 |
| profile | `.codex-cli/patent.config.toml` | 保存共享 profile 模板、agent 注册和 MCP tool approval；启动器按 checkout 派生运行 profile，不声明 MCP server 的 command/args/env/path |
| 业务 Skills | `.agents/skills/<skill>/` | 三项均为真实目录，不是软链接；每项只有一个 `SKILL.md` |
| 工作流事实 | `workspace_root/workflow_state.json` | 通过 selected pointers、attempt、路径和 SHA-256 连接上下游 |
| 模型路由 | 本机 ccLoad SQLite | profile 只请求 `patent.<role>`；部署与降级顺序不复制到本仓库 |
| MCP | `.codex/config.toml` | 唯一声明 server 的 command/args/env/path；真实凭据只来自被忽略的本地环境文件，profile 只补充 tool approval |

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

`patent.<role>` 是角色请求的精确路由别名。Agent 不做别名替换；ccLoad 可在同一别名内按配置的渠道优先级跨模型、跨供应商降级。一次路由最终失败保留为不可变 attempt，重试必须使用递增的新 attempt。

## 业务 Skill 路由

| Skill | 入口 | 参考资料 |
| --- | --- | --- |
| patent-workflow | `.agents/skills/patent-workflow/SKILL.md` | `workflow-state.md`、`attempt-recovery.md`、`patent-rounds.md`、`paper-branch.md`、`reply-office-action.md` |
| fetch-document | `.agents/skills/fetch-document/SKILL.md` | `patent-fulltext.md`、`paper-doi.md`、`external-document.md`、`case-document.md`、`result-contract.json` |
| patent-evidence-output | `.agents/skills/patent-evidence-output/SKILL.md` | `external-prior-art.md`、`common-knowledge.md`、`report-output.md` |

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
