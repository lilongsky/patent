# OpenCode Migration Map

This document records the earlier Claude contract split and its OpenCode/OMO Slim repository migration. It describes repository content only and intentionally does not contain local worktree paths.

## Integration

- Merge candidate: `codex/claude-contract-split-clean`
- Remote review branch: `origin/codex/claude-contract-split`
- Target branch: `main`
- The migration was merged into `main` as `09dd88a`. The v2.0.1 contract repairs add bootstrap ownership, NPL identity mapping, semantic state migration and deterministic paper-loop limits.

## Agent prompt map

| Old Claude file | OMO Slim prompt | OpenCode agent | Function |
| --- | --- | --- | --- |
| `.claude/agents/coordinator.md` | `.opencode/oh-my-opencode-slim/orchestrator.md` | `orchestrator` (`coordinator` display name) | 调度与恢复 |
| `.claude/agents/feature.md` | `.opencode/oh-my-opencode-slim/feature.md` | `feature` | 技术拆解 |
| `.claude/agents/search.md` | `.opencode/oh-my-opencode-slim/search.md` | `search` | 专利检索 |
| `.claude/agents/screen.md` | `.opencode/oh-my-opencode-slim/screen.md` | `screen` | 摘要筛选 |
| `.claude/agents/fetch.md` | `.opencode/oh-my-opencode-slim/fetch.md` | `fetch` | 全文获取 |
| `.claude/agents/compare.md` | `.opencode/oh-my-opencode-slim/compare.md` | `compare` | 特征比对 |
| `.claude/agents/judge.md` | `.opencode/oh-my-opencode-slim/judge.md` | `judge` | 最终判断 |
| `.claude/agents/report.md` | `.opencode/oh-my-opencode-slim/report.md` | `report` | 报告成文 |
| `.claude/agents/paper.md` | `.opencode/oh-my-opencode-slim/paper.md` | `paper` | 论文检索 |
| `.claude/agents/pscreen.md` | `.opencode/oh-my-opencode-slim/pscreen.md` | `pscreen` | 论文摘要初筛 |
| `.claude/agents/amendment-review.md` | `.opencode/oh-my-opencode-slim/amendment-review.md` | `amendment-review` | 修改审查 |
| `.claude/agents/reply-review.md` | `.opencode/oh-my-opencode-slim/reply-review.md` | `reply-review` | 意见复核 |
| `.claude/agents/reply.md` | `.opencode/oh-my-opencode-slim/reply.md` | `reply` | 回案成文 |

## Instruction split

| Contract | Location |
| --- | --- |
| Coordinator role, hard boundaries, main flow | `AGENTS.md` |
| Coordinator routing | `.claude/skills/patent-workflow/SKILL.md` |
| `workflow_state.json` control plane and resume logic | `.claude/skills/patent-workflow/references/workflow-state.md` |
| Immutable attempts and interrupted-agent recovery | `.claude/skills/patent-workflow/references/attempt-recovery.md` |
| Patent barriers, deduplication, gap search, novelty termination | `.claude/skills/patent-workflow/references/patent-rounds.md` |
| Paper retrieval branch | `.claude/skills/patent-workflow/references/paper-branch.md` |
| External `prior_art_literature.json` handling | `.claude/skills/patent-evidence-output/references/external-prior-art.md` |
| Common knowledge evidence loop | `.claude/skills/patent-evidence-output/references/common-knowledge.md` |
| `report.json` and `report.md` requirements | `.claude/skills/patent-evidence-output/references/report-output.md` |

## Review notes

- Before treating the migration as production-ready, run the contract validator and the real OpenCode entrypoint; confirm the coordinator reads the needed skill references before each stage.
- On 2026-07-10, an isolated `/tmp` dry run passed for initialization (`f_result.json` + target fulltext -> canonical `task_info.json` + schema 3 / contract 2 state) and for the synthetic paper handoff (`NPL:paper_001` -> `a_results/NPL_paper_001.json`). MCP, web search and production workspace writes were disabled.
- Contract 3 replaces writable fixed agent-result paths with immutable `attempts/{task_key_fs}/{attempt_id}/` outputs and state-selected pointers. Contract 2 files remain read-only legacy inputs until individually validated and registered as legacy attempts.
- The README merge overlap was resolved in favor of semantic subagent names while retaining the operational documentation.
- The merge retained the existing `main` updates to `mcp_servers_mac/pyproject.toml` and `mcp_servers_mac/uv.lock`.
- Coordinator-only contracts remain in `patent-workflow`; external input, common-knowledge, and report contracts are explicit references in `patent-evidence-output`.

## Codex CLI migration plan

### 迁移口径

- 迁移分支为 `runtime/codex`，起点是 `runtime/opencode@d3ccfbb8104de4bdda2fc8910c34fef95c3fae47`。
- 业务语义以当前 `.opencode/oh-my-opencode-slim/*.md` 为准；Claude Code `main@f8e07db1c5dc8a8c3d4fe7fbcb4f5e4986b0db48` 只用于恢复原生角色名、工具名、Skill 声明和权限意图。
- CC Switch 的 `patent` 项目统一管理 Patent CLI 的 Provider、MCP、路径、环境变量名、超时和项目成员关系。仓库三项 Patent Skills 继续通过 `.agents/skills` 软链接复用，不进入 CC Switch。
- Codex 自带的 system skills、插件、Browser、Computer Use 等 Codex 原生能力仍由 Codex 管理；不得塞入 CC Switch 后形成重复工具或覆盖系统目录。
- 保留 `workflow_state.json`、immutable attempts、selected pointers、业务脚本、校验器和报告格式；只迁移宿主层。
- 现实工期调整为 4 个工作日，合理范围 3–5 天，第 5 天仍未通过即停止增加兼容层。

### 当前实测状态（2026-08-19）

| 项目 | 当前状态 | 对计划的影响 |
| --- | --- | --- |
| CC Switch | `3.20.0` | 使用当前版本的 Projects、Codex 多账号和代理桥；不再按旧版 3.19.2 假设。 |
| 当前 Codex 项目 | `patent` | `current_profile_id_codex` 已指向它。项目切换会自动保存离开项目的状态，并以 best-effort 应用新快照，不能把“已点击切换”当成验收。 |
| Codex 配置目录 | `~/.cc-switch/settings.json` 的 `codexConfigDir` 已设为 `~/.codex-patent-cli` | 已通过 CC Switch 高级设置保存并重启；误改的应用支持目录 `app_paths.json` 已恢复为 `{}`。默认 `~/.codex/config.toml` 与迁移前备份 SHA-256 一致。 |
| `patent` Provider | 仅 `PackyCode GPT GS` 与 `PackyCode GPT GO` 同时声明精确支持 `gpt-5.6-luna`、`grok-4.6`；LLMHost、NubeCloud、OpenAI Official 不进入当前队列 | CC Switch 只切换供应商，不改写 Agent 请求的 model ID。两个活动配置属于 PackyCode 的不同渠道，不宣称跨厂商冗余。 |
| Codex 代理 | Codex 本地接管已启用并仅监听 `127.0.0.1:15721`；自动 failover 仅保留上述同模型 P1/P2 | 每次请求只使用一个供应商；默认 `~/.codex` 配置不作为 Patent CLI 投影目标。 |
| `patent` MCP | 已选 11 个 | 原 10 项加 `openaiDeveloperDocs`；`patent.mcp.codex`、CC Switch UI 与隔离投影三者一致。 |
| Codex 实际 MCP | 隔离 `config.toml` 正好 11 项，5 个 launcher MCP 都绑定显式 caller root | 默认 `~/.codex` 不再作为 Patent CLI 投影目标；MCP SSOT 已收敛到 CC Switch。 |
| `patent` Skills | `skills.codex` 为空 | 符合当前边界；Patent Skills 由仓库 `.agents/skills` 发现，不纳入 CC Switch 项目。 |
| 13 个 Codex roles | 顶层会话固定为 `coordinator`，其余 12 个角色注册为 custom agents；各角色只绑定一个 model ID，13/13 Agent TOML 可解析 | depth-1 custom agent 不暴露 multi-agent 工具，不能再套一层 coordinator；仓库不再注册模型 fallback runtime。 |
| CC Switch 严格配置 | CC Switch 3.20 投影仍生成 `disable_response_storage`，Codex CLI 0.147 的 `--strict-config` 拒绝该旧字段 | 普通 Codex 会忽略并可正常运行；在 CC Switch 修复前不手改派生配置，也不能把 strict-config 当当前发布门。 |

### 权威源与目标布局

| 内容 | 权威源 | 消费位置 | 禁止事项 |
| --- | --- | --- | --- |
| Provider、认证、代理、failover | CC Switch 数据库和 `patent` 项目 | `~/.codex-patent-cli/config.toml` / auth 投影 | 不手改投影文件，不从 OpenCode JSON 复制密钥。 |
| Patent 业务 Skills | 当前 `.claude/skills/{patent-workflow,patent-evidence-output,fetch-document}` | 仓库 `.agents/skills/*` 软链接 | 不复制 Skill 内容，不导入 CC Switch，不触碰 Codex system/plugin skills。 |
| MCP | CC Switch `mcp_servers` 与 `patent.mcp.codex` | 隔离 Codex 配置 | 不在 `.codex/config.toml` 或 Agent TOML 重复 command/env/cwd/timeout。 |
| 13 个角色正文 | 当前 OpenCode prompt | `.codex-cli/agents/*.toml` | 不迁移 OMO abort/replay、模型数组和内部 `task` 语法。 |
| 角色结构参考 | `main:.claude/agents/*.md` | Codex TOML 的 name/description/tool/skill 映射 | 不把 `opus/sonnet/haiku` 当作 Codex model id，不照抄 Claude frontmatter。 |
| 仓库规则 | 当前 `AGENTS.md`，并对照 `main:CLAUDE.md` | `AGENTS.md` | 不把 Provider/MCP/Skill 安装细节写成第二套 SSOT。 |
| Codex 原生/system/plugin 能力 | Codex 安装与插件清单 | 隔离 CODEX_HOME 的系统和插件目录 | CC Switch 不复制、不卸载、不覆盖 `.system` 或插件缓存。 |
| 工作流与证据 | `scripts/`、`tests/`、`workspace/*` | 原样保留 | 不改写历史 attempt，不用旧 attempt 做迁移试验。 |

```text
~/.codex/                           # 桌面 Codex：官方认证、官方模型、现有桌面状态

~/.cc-switch/
└── cc-switch.db                    # Provider / MCP / patent 项目 SSOT

~/.codex-patent-cli/                # CC Switch 设置中的 Codex 目录
├── config.toml                     # CC Switch 投影 + 保留的 Codex 原生配置
├── auth.json
├── sessions/
└── logs/

patent/
├── AGENTS.md
├── .agents/skills/                 # 软链接到现有 .claude/skills
├── .codex-cli/agents/              # 13 个业务 role TOML；每个角色固定一个 model ID
├── .claude/skills/                 # 三项 Patent 业务 Skill 的唯一内容源
├── .opencode/                      # 回退窗口内保留
└── scripts/, tests/, workspace/
```

启动 Patent CLI 时使用 `CODEX_HOME=/Users/longskyli/.codex-patent-cli codex --profile patent`。仓库 `.codex-cli/patent.config.toml` 通过 `$CODEX_HOME/patent.config.toml` 软链接把顶层会话设为 `coordinator`，并注册另外 12 个固定 model ID 的 specialist custom agents；同时必须在 CC Switch 的“Codex 目录”设置中填写同一路径。目录修改后重启 CC Switch，并用新 Codex 会话验收。

### Claude Code `main` 到 Codex 的兼容映射

| Claude Code 表达 | Codex 适配 | 兼容要求 |
| --- | --- | --- |
| `coordinator` | Codex 继续使用规范名 `coordinator`；OpenCode 的 `orchestrator` 仅作为源文件映射 | 删除 OMO 的 internal/display-name 双名制。 |
| YAML frontmatter | 独立 TOML role：`name`、`description`、`developer_instructions` | Prompt 正文取 OpenCode 当前版本，结构取 `main`。 |
| `model: opus/sonnet/haiku` | 收敛为两个固定 ID；Agent TOML 只写 `gpt-5.6-luna` 或 `grok-4.6` | `display_name` 不是 Agent alias；CC Switch 只能在支持同一精确 ID 的供应商之间切换，Agent 不改模型。 |
| `effortLevel: high` | Codex `model_reasoning_effort` | 每个模型只使用其支持的枚举，不能机械复制 `max`。 |
| `tools: [Read, Write, Bash, ...]` | Codex sandbox、approval 和 developer instructions；待 Codex 支持可合并的 role 级 MCP 覆盖后再加入机械 allowlist | 当前仅写 `enabled=false` 的 MCP 局部表无法独立解析；不得为此复制 CC Switch transport 配置。 |
| `skills: [...]` | 仓库 `.agents/skills` 负责发现；role 指令显式要求加载对应 Skill | 只建软链接，不复制 Skill 内容，不导入 CC Switch。 |
| `mcp__server__tool` | 使用 Codex 实际加载的同名工具 | OpenCode 的 `server_tool` 扁平名必须删除；以新会话 `/mcp`/工具清单为准。 |
| `CLAUDE_PROJECT_DIR` | 在 CC Switch `patent` MCP 记录中显式传 `MCP_CALLER_WORKSPACE_ROOT=/Users/longskyli/Desktop/Codex/patent` | 共享 launcher 增加该显式值作为 Claude 变量之后、process cwd 之前的兼容输入；不依赖不存在的 Codex 私有环境变量。 |
| `WebSearch` / `WebFetch` | Codex 原生 web search、Browser 或已批准 MCP | Patent Search 仍只走 EPO/PatSnap；其他角色按业务合同显式授权，不能让 MiniMax 自动替代。 |
| Claude `Agent(...)` | Codex custom agents/subagent threads | coordinator 必须把 Codex 返回的精确 agent/thread 身份绑定到预登记 attempt。 |

Codex 专有能力优先采用原生实现：custom agents、每角色 sandbox/reasoning、MCP tool allowlist、插件工具和新会话可见性检查。Hooks 暂不加入首轮；现有 helper/validator 已能机械执行业务合同，只有出现无法靠现有入口封住的真实缺口才增加 Hook。

### Skills 兼容计划

1. 冻结三项当前业务 Skill 的文件清单和 SHA-256；dirty 内容也是受保护输入，不能退回 `main` 的旧副本。
2. 在 `.agents/skills/` 下分别创建指向 `.claude/skills/{patent-workflow,patent-evidence-output,fetch-document}` 的相对软链接。
3. 用一个全新 CLI 会话分别触发三个 Skill，确认每个 Skill 只出现一次且读取的是仓库当前内容。
4. 不修改 `$CODEX_HOME/skills`、`.system`、插件缓存或 CC Switch Skills 设置。

### MCP 路径与运行时兼容矩阵

| MCP | 迁移前问题 | `patent` 目标 |
| --- | --- | --- |
| `epo` | 当前 Codex 投影指向旧 `/Users/longskyli/Desktop/patent/...`，且绕过共享 launcher | 改为 `/Users/longskyli/Desktop/Codex/patent/scripts/mcp_launcher.py epo -- .../Codex/patent/mcp_servers_mac/epo-ops-mcp/epo-ops-mcp`，并显式传 caller root。 |
| `patsnap-search-mcp` | 指向旧 checkout，绕过 caller-root 绑定 | 使用 Codex checkout 的 launcher 和二进制；验证显式 `workspace_root`、输出路径和 caller root。 |
| `annas` | 指向旧 checkout，绕过 per-process 下载目录 | 使用 Codex checkout 的 launcher；确认下载目录只落在当前 caller root 的 `.tmp/annas-mcp/<pid>`。 |
| `aminer_mcp` | 指向旧 checkout | 改到 Codex checkout；它不写案件证据时可不加 launcher，但仍验证 import/runtime 和启动目录。 |
| `PaddleOCR-VL` | command 已指向 OpenCode launcher，但没有 Codex caller-root 输入；CC Switch `timeout=360000 ms` 未投影成 Codex tool timeout | 显式传 caller root，确认 Codex `tool_timeout_sec=360`，再做一个长于 60 秒的受控探针。 |
| `DeepSeek-OCR-2` | command 已指向 OpenCode launcher，但没有 Codex caller-root 输入；`1200000 ms` 未投影 | 显式传 caller root，确认 `tool_timeout_sec=1200`；服务端秒数与客户端毫秒/秒不得混用。 |
| `MiniMax` | 依赖 `uvx --with mcp<2`；不是 Patent 工作流必需工具 | 保留为项目辅助 MCP，但默认不授予业务 subagent；验证启动、工具清单和一次无敏感内容调用。 |
| `book-rag-readonly` | 外部仓库依赖，当前不对 OpenCode 启用但在 `patent` Codex 项目中 | 保留只读辅助用途；验证绝对脚本路径、环境键和固定调用预算，不纳入 Patent 证据自动链。 |
| `node_repl` | 依赖 ChatGPT.app 内置 runtime 路径 | 作为 Codex 专有辅助能力单独验收；应用升级后路径变化必须 fail closed，不得改用任意系统 Node。 |
| `computer-use` | 当前 command 为相对 `./Codex Computer Use.app/...` 且 `cwd="."`，从 Patent CLI 启动很可能失效；同时已安装 Codex Computer Use 插件 | 优先使用 Codex 插件提供的原生能力；若插件已提供同名工具，从 `patent` MCP 快照移除重复显式 server。只有拿到稳定绝对路径后才保留 CC Switch 版本。 |
| `openaiDeveloperDocs` | 存在于实际 Codex config，但不在 CC Switch 项目 | 明确为 Codex 原生例外并记录，或导入 CC Switch；不得继续做未登记漂移。 |

每个 CC Switch MCP 修改后都要完成三层验收：

1. SSOT：数据库记录中的 command/args/cwd/timeout/env key 正确，绝不输出 env value。
2. 投影：重启并重新应用 `patent` 后，隔离 `config.toml` 的路径、`startup_timeout_sec`、`tool_timeout_sec` 仍正确，默认 `~/.codex` 未变化。
3. 运行：对实际投影命令执行 `initialize → response → notifications/initialized → tools/list`；业务 MCP 再做一次最小真实调用。仅 exit 0 或仅 `tools/list` 不算业务验收。

### 角色与最小权限

13 个 Codex role 保留以下业务边界：

- `search`：仅 `epo`、`patsnap-search-mcp`。
- `fetch`：仅 `epo`、`annas`、`PaddleOCR-VL`、`DeepSeek-OCR-2`。
- `paper`：仅 `aminer_mcp`。
- `coordinator`：只调度、读写状态和运行 helper，不直接调用专业角色 MCP。
- `feature`、`screen`、`compare`、`judge`、`pscreen`、`amendment-review`、`reply-review`、`reply`、`report`：默认无外部 MCP；需要 Codex 原生 web/browser 的角色必须在业务合同中明确列出。

CC Switch 负责服务器是否存在和是否属于 `patent`；Codex role 负责消费侧 least privilege。当前 Codex role 配置层不能单独解析只有 `enabled` 的不完整 MCP transport，因此首轮用 developer instructions 约束消费面；不得复制 command/env/cwd/timeout 来伪造机械隔离。待 Codex 提供可合并的 role 级开关后再替换为强制 allowlist。

### 实施阶段与验收门

#### Phase 0 — 冻结双侧状态（0.25 天）

1. 冻结 `runtime/codex` root/HEAD/status、dirty allowlist 和所有受保护路径。
2. 冻结 `main@f8e07db` 的 13 Agent、`CLAUDE.md`、settings 和 Skill 结构作为只读参考。
3. 为 CC Switch 数据库、设备级 `settings.json`、默认 `~/.codex` 的结构/hash 和 `patent` payload 建立脱敏快照；写操作前创建 mode-600 数据库备份并做 integrity check。Skills 只冻结仓库内容和软链接目标。

Exit：仓库、CC Switch、桌面 Codex 三个边界都可独立回滚和对账。

#### Phase 1 — 隔离目录与 `patent` 项目（0.5 天）

1. 创建 `~/.codex-patent-cli`，在 CC Switch 设置中把 Codex 目录指向它，重启 CC Switch。
2. 用相同 `CODEX_HOME` 启动 Patent CLI；不做全局 export。
3. 重新应用 `patent`，确认项目切换没有修改默认 `~/.codex`。
4. 验证项目的 provider/MCP/提示词槽位和接管状态；因项目应用是 best-effort，逐项核对而非信任 UI 成功提示。

Exit：桌面默认目录 hash 不变，Patent CLI 只读取隔离目录。

#### Phase 2 — CC Switch 项目收敛（0.5–1 天）

1. 选择一个 Codex Provider 写入 `patent.providers.codex`；完成 Responses 文本、工具调用、最终响应探针。
2. 按上面的兼容矩阵整理 11 个项目 MCP，并处理 Computer Use 的原生例外/重复项。
3. 应用项目后重新启用所需的 Codex 代理接管和请求级 failover；不要实现 OMO session abort/replay。

Exit：项目快照不再是 provider 空槽，MCP 重复或无人负责的能力为零。

#### Phase 3 — MCP 路径、超时和协议（0.5–1 天）

1. 把业务 MCP 统一到 `/Users/longskyli/Desktop/Codex/patent`；通过 CC Switch 显式传 caller root，并在共享 launcher 中加入一个最小兼容分支。只有不写案件文件的服务才允许单独依赖 `cwd`。
2. 验证 CC Switch 的毫秒 timeout 能稳定投影为 Codex 秒级 timeout；重新应用项目和重启后不得丢失。
3. 完成每个项目 MCP 的实际投影命令 handshake；对六个业务 MCP 做最小业务调用或复用等价且新鲜的已验收 artifact。
4. 从仓库根和用户 home 做一次受控启动对照：两者都只能绑定显式的 Codex Patent 根；缺失、home、旧 checkout 或逃逸的 caller-root 值必须 fail closed。

Exit：路径、cwd、timeout、工具名和写入边界均通过；不存在旧 `/Users/longskyli/Desktop/patent` 业务路径残留。

#### Phase 4 — 顶层 coordinator + 12 个 Codex custom agents（1 天）

1. 建立三个 `.agents/skills` 相对软链接并验证唯一发现。
2. 以 OpenCode 当前正文 + Claude `main` 结构生成最小 TOML；规范名使用 `coordinator`。
3. 删除 OMO 专属的模型数组、abort/replay fallback、internal/display 双名和 OpenCode 扁平 MCP 名。
4. 每个角色只绑定 `gpt-5.6-luna` 或 `grok-4.6`；删除 Agent 级 fallback runtime。CC Switch 只能在同一精确 model ID 的供应商间切换；运行时失败到达 coordinator 后终止当前 attempt，后续重试仍使用同一角色和 model ID。
5. 由隔离 Codex 配置引用仓库 role 文件，并做一次“重新应用 CC Switch 项目后引用仍存在”的保持性检查。

Exit：顶层 coordinator 能定向委派 12 个 specialist；13 个业务角色的固定 model ID 与权限边界符合预期，且 CC Switch 重投影不删除 Agent 配置或引入跨模型路由。

#### Phase 5 — 工作流验收与切换（1 天）

1. 运行 `python3 scripts/validate_workflow_contract.py`、受影响的 focused tests 和既有 full test gate。
2. 使用新案件或 synthetic workspace 创建全新的已登记 attempt；不得复活历史 attempt。
3. 跑一条 coordinator → custom agent → CC Switch MCP → immutable result → validator → selected pointer → report 的代表链。
4. 验证 provider failover 后没有 `Task cancelled`、session replay、重复 attempt、结果失联或状态对账差异。
5. 最后再次核对默认 `~/.codex`、CC Switch `patent` payload、隔离投影、仓库 Skill 软链接/hash 和 MCP 路径。

2026-08-19 只读 canary 已通过：顶层 coordinator 仅创建一个 `search` specialist（Halley，`01a01908-e90f-7c91-a2a3-30c468338a1d`），由它调用 `epo.get_usage_stats` 恰好一次并返回 `13/08/2026~19/08/2026` 的真实结果；顶层任务 `01a01907-a5ae-7cf3-9d82-b95e52f9bee0` 正常完成，全程未写文件、未调用其他 MCP。该证据关闭 custom-agent 定向委派和真实 CC Switch MCP 调用门，不替代第 2–5 项的 immutable attempt、validator、selected pointer、report 与 failover 验收。

同日历史 Provider canary 曾验证 NubeCloud `DeepSeek-V4-Flash`、LLMHost `deepseek-v4-pro` 与 PackyCode 路线；这些跨模型线路不再属于当前 Codex failover。当前队列只保留同时声明 `gpt-5.6-luna`、`grok-4.6` 的 PackyCode GPT GS/GO；尚未执行故障注入下的同模型切换验收。

Exit：代表业务链、工作流合同和隔离门同时通过，才声明 `runtime/codex` 可用。`runtime/opencode` 在观察期内保持可回退。

### 停止条件与非目标

出现以下任一情况时停止，不增加新路由器或兼容框架：

- CC Switch 不能稳定把 `patent` 应用到隔离 Codex 目录，或仍会修改桌面 `~/.codex`。
- 仓库 Skill 软链接失效、重复发现，或任何操作污染 `$CODEX_HOME/skills`、`.system` 或插件缓存。
- MCP 的 `cwd`/timeout 经 CC Switch round-trip 后丢失，导致错误 checkout、home 启动或 60 秒截断。
- Provider 无法完成 Responses streaming、工具调用和最终响应的同会话闭环。
- Codex custom agent 的身份、结果或权限无法与 immutable attempt 可靠绑定。

首轮不做：OMO 全量兼容、Agent 级模型 fallback、CC Switch provider-scoped model alias 的本地重实现、自建代理/配置生成器、历史会话迁移、历史 attempt 改写、重复安装 Codex system/plugin skills、为尚未出现的缺口增加 Hooks。
