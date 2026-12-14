# Autonomous Patent Review System（基于 Codex 原生 custom agents 的自动化专利审查系统）

当前产品版本：v2.4.0（2026-08-12）。当前 workflow state protocol：schema 3、contract 7。九角色 root-review chain 的新 attempt 使用 contract 7；独立 Reply 与 proactive-amendment 路由仍明确使用 contract 6。

PatSnap 已退出在线工作流，不能重新启用或绕过禁用状态。当前 EPO patent-gap Search/Screen 使用直接 EPO v4 与 evidence schema 3；这些检索合同独立于顶层 state contract 7。历史 state 与 attempts 保留原版本，按其版本只读兼容。EPO novelty/common-knowledge 检索、按公开号 Fetch、论文检索和回案复核仍可使用。

本项目使用 Codex custom agents 完成专利与论文检索、全文获取、特征比对、新颖性/创造性判断、报告和回案答复。协调者对用户任务、进度、结果接受和交付负责；通常委派专业角色，也可使用同一业务角色方法亲自接管。接管记录执行者身份，不声称进行独立盲审。完整行为见 [Coordinator and agent contract v7](docs/design/coordinator-v7.md) 与 [shared agent contract](.agents/skills/patent-workflow/references/agent-contract-v7.md)。

## 核心能力

- **当前意图与义务**：协调者记录最新用户意图，把材料处置、检索、证据分析和交付变成可追踪义务。用户要求“全部处理”时逐项记录处置；任务完成和证据是否足以形成确定结论分开报告。
- **v7 状态操作**：新 root-review state 使用 `schema_version: 3`、`contract_version: 7`；九角色链的新 attempt 与 running marker 固定写 `contract_version: 7`。协调者通过 `scripts/coordinator_action.py` 的 `inspect`、`record-intent`、`register-material`、`register-candidate`、`start`、`accept`、`settle`、`intervene` 和受检 `migrate` 管理状态和结果。各 action 的真实字段与三种 provenance / 九角色入口示例见 [Coordinator Actions v7](.agents/skills/patent-workflow/references/coordinator-actions-v7.md)。
- **执行者与业务角色分开**：`executor.mode` 记录由 specialist 或 coordinator 执行；`task.agent` 保持业务角色。运行时 ID 只记录真实 Codex 执行，结束后的接管使用新 attempt。
- **九个主链角色**：`feature` 保持 claim-only；`search` 保留 provider raw receipt；`fetch` 核验文献身份、全文和公开日期；`compare` 以逐字引文和精确位置支撑比对；`judge` 作法律判断；`report` 忠实呈现 selected 证据和结论；`screen`、`paper`、`pscreen` 按各自方法提供候选筛选与论文检索。
- **材料来源、用途与身份分离**：同一份 exact 导入可有多种用途；引用候选保留来源 ID、精确位置、原摘录和独立身份核验。材料不会因被导入或被引用而自动成为 prior art、NPL、公知常识证据或 Compare 来源。
- **自主引用处置**：一般“可以参考”允许协调者按相关性筛选并说明处置；明确“全部”时每个输入项目都要有处置。歧义只阻塞对应项目，其他义务继续。
- **直接来源不伪装检索**：用户直接指定的 publication ID、材料引用和检索所得文献保留不同 provenance 与 purpose。直接 Fetch 不会生成虚假的 Search、Screen、PScreen 或 WebSearch 记录；新增材料权限也不跳过正常覆盖检索。
- **不可变结果与失效传播**：每个 attempt 固定合同版本；validator 通过后才接受和选择结果。新增全文分析会使依赖它的 Judge/Report 结果过期；迟到结果不覆盖较新的 selected 结果。
- **回案与主动补正**：既有答复分支和主动补正保留各自的法律任务方法，使用共享执行接口，不自动触发完整审查或混入普通审查结果。

已有 v7 案件的最小状态查询示例（新案先按 bootstrap reference 初始化 state）：

```sh
python3 scripts/coordinator_action.py \
  --state "/absolute/path/to/workspace/CN123456789A/workflow_state.json" inspect
python3 scripts/coordinator_action.py \
  --state "/absolute/path/to/workspace/CN123456789A/workflow_state.json" \
  record-intent --payload-json '{"instruction":"审查当前权利要求并报告检索结论"}'
```

动作顺序、payload 和返回 dispatch 见 [Coordinator Actions v7](.agents/skills/patent-workflow/references/coordinator-actions-v7.md)。
已实现的检索与论文干预包括 `record_retrieval_artifacts` / `record_paper_artifacts`、`register_gap_route`、`plan_screen_batches`、`close_round` / `close_paper_round`，以及 Web round 的登记、receipt 和关闭。`end_local_execution` 只保留经验证的失败官方结果/hash，不选择失败结果；成功必须走 `accept`。意图中显式 `requested_actions` 会替换对应范围的用户明确义务，省略时继承。Report dispatch 冻结当前材料、义务和证据上下文；这些内容在 dispatch 后或选中后变化都会使 Report 失效。

## Subagent 分工

| Codex 角色 | ccLoad 路由别名 | 职责 |
| --- | --- | --- |
| `coordinator` | `patent.coordinator` | 维护意图、调度和监督各阶段，接受结果并交付 |
| `feature` | `patent.feature` | 按权利要求原文拆分特征和检索素材 |
| `search` | `patent.search` | 执行专利检索并保留 raw receipt |
| `screen` | `patent.screen` | 按注册候选摘要进行专利初筛 |
| `fetch` | `patent.fetch` | 核验并获取单篇文献全文 |
| `compare` | `patent.compare` | 逐特征比对全文并提供可定位引用 |
| `judge` | `patent.judge` | 基于 selected Compare 与证据进行法律判断 |
| `report` | `patent.report` | 忠实写作 selected 结果 |
| `paper` | `patent.paper` | 检索论文并补齐筛选元数据 |
| `pscreen` | `patent.pscreen` | 对论文候选作摘要初筛 |
| `amendment-review` | `patent.amendment-review` | 审查回案修改与当前权利要求 |
| `reply-review` | `patent.reply-review` | 复核申请人主张与可复用证据路线 |
| `reply` | `patent.reply` | 根据 selected 回案结论起草正式答复 |

## 规则文件

| 文件 | 用途 |
| --- | --- |
| `AGENTS.md` | 仓库级共享不变量 |
| `.codex/agents/*.toml` | 各业务角色的方法、工具范围和结果 schema；路由 alias 保持稳定 |
| `.agents/skills/patent-workflow/SKILL.md` | 协调者的按需参考路由 |
| `.agents/skills/patent-workflow/references/agent-contract-v7.md` | 共享的 intent、权限、executor、attempt、证据和反馈合同 |
| `.agents/skills/patent-workflow/references/coordinator-actions-v7.md` | `coordinator_action.py` 参数和动作接口 |
| `.agents/skills/patent-workflow/references/direct-fetch-bootstrap.md` | 新案和直接材料候选的启动路由 |
| `.agents/skills/patent-workflow/references/material-intake-v7.md` | v7 exact material、citation、provenance 与用途的导入合同 |
| `.agents/skills/fetch-document/` | Fetch 身份、全文、日期、OCR 与结果合同 |
| `.agents/skills/patent-evidence-output/` | 外部文献、公知常识和最终报告合同 |
| `docs/design/coordinator-v7.md` | v7 状态模型和验收路径 |
| `docs/adr/0001-coordinator-and-executor-separation.md` | 协调职责与业务执行身份分离的决策 |

## 工作目录

每个任务使用独立目录：

```text
workspace_root/
  task_info.json
  workflow_state.json
  attempts/{task_key_fs}/{attempt_id}/result.json
  attempts/{task_key_fs}/{attempt_id}/artifacts/*
  prior_art_literature.json
  report.json
  report.md
  reply_rounds/oa_NN_reply/input_manifests/<sha256>.json  # 可选，回案分支的不可变版本
  proactive_amendments/inputs/{public_text,amended_claims}/<sha256>.*  # 可选，主动补正成对输入
  proactive_amendments/input_manifests/<sha256>.json
```

每次 subagent 调用都是不可变 attempt；`workflow_state.json` 记录 selected attempt，重做或中断恢复必须创建新 attempt，不能覆盖旧结果。历史固定路径仅作为 legacy input。

主动补正入口示例（公开文本 PDF 和修改后 claims 通常同时提供）：

```bash
python3 scripts/prepare_proactive_amendment_inputs.py \
  --workspace-root "{workspace_root}" --publication-number CN123456789012A \
  --public-text "/absolute/public.pdf" --amended-claims "/absolute/amended.md"
```

如果用户提供的是 claims-only PDF，且它本身没有公开号、申请号或标题，不能把它当作
`target_patent` 的 public PDF 失败后丢弃，也不能从文件名猜身份。若案件已经有
completed+selected 的目标 Fetch，且该 attempt 的 state 明确登记了唯一公开 PDF artifact/input，
用下面的显式配对入口；它只读取 selected target、复制不可变 pair，并返回可登记的
`review_basis`，不会自行修改 `workflow_state.json`：

```bash
python3 scripts/prepare_proactive_amendment_inputs.py \
  --workspace-root "{workspace_root}" \
  --application-number "{application_number}" \
  --publication-number "{publication_number}" \
  --reuse-selected-target-public-text \
  --amended-claims "/absolute/claims-only.pdf"
```

若 selected target 的公开号/申请号不匹配、没有成功的 public-PDF acquisition、没有唯一
登记的 PDF，入口 fail closed；此时必须补充同案公开文本，不能跨案配对。返回的
`review_basis` 仍须由 coordinator 按普通 state/attempt 协议登记，并为 manifest public_text
重新启动一次 local target Fetch，再启动 `proactive_amended_claims` Fetch。

随后按普通 `tasks`/`running_tasks`/`update_workflow_state.py` 协议登记并选择
`proactive_amended_claims` Fetch attempt；主动 pre-review 也复用普通
`amendment-review` task，不读取 OA 或申请人意见。普通审查和 reply 流程继续使用各自原有入口。

桌面双击 `启动ccLoad.command` 只启动 ccLoad。需要进入 patent 时，以 `./scripts/start_patent_codex.sh` 启动 Codex；在本项目目录内直接运行 `codex` 也使用同一入口。该入口加载独立的 `~/.config/patent-ccload/patent.env`（`CCLOAD_API_KEY`，权限 `600`）和项目 MCP 环境。客户端直接连接 `http://127.0.0.1:8080/v1`，使用 Responses 协议。启动器每次从 profile 中实际配置的 `model_catalog_json` 读取外部 catalog，按 `.codex/model-tool-policy.json` 生成被 Git 忽略的 `.local/runtime/patent-ccload-model-catalog.json`，再把该 checkout-local projection 传给 Codex；不会改写共享 profile catalog。普通 checkout 保留 source `CODEX_HOME` 及其会话历史，并在同一目录生成按 checkout 区分的 `patent-runtime-<hash>.config.toml`，将角色路径解析到当前 checkout；原有 `patent.config.toml` symlink 保持不变。worktree 使用 checkout-local 隔离 `CODEX_HOME`。ccLoad 停止时先运行 `/path/to/ccload/start.sh`。每个角色始终请求自己的 `patent.<role>` 别名；ccLoad 在别名内部按配置的渠道优先级执行跨模型、跨供应商降级。Codex MCP 只由仓库内 `.codex/config.toml` 管理，CC Switch 中所有 Codex MCP 开关必须保持关闭。若路由最终失败并返回 coordinator，该 attempt 终止；后续重试必须创建新 attempt，并继续使用同一角色别名。业务、validator、路径/hash/provenance 或 MCP/tool 失败不触发模型路由降级。

## MCP 配置

默认专利主线使用 EPO；PatSnap MCP 保持禁用且只保留历史合同说明。OCR 以 PaddleOCR-VL 为主、保留历史名称 `DeepSeek-OCR-2` 的本地 PaddleOCR-VL/LM Studio 服务为备用 OCR；论文分支需要 AMiner 和 Anna's Archive。这些服务登记在 `.codex/config.toml`。真实凭据只放在被 Git 忽略的 `.codex/mcp.local.env`，首次配置时复制 `.codex/mcp.local.env.example` 并执行 `chmod 600 .codex/mcp.local.env`。

| MCP | 用途 | 来源/运行方式 | 环境变量 |
| --- | --- | --- | --- |
| EPO OPS MCP | EPO OPS 检索、摘要、权利要求和配额查询 | Go 源码在 `mcp_servers_mac/epo-ops-mcp/`，由 `scripts/mcp_launcher.py` 启动 | `EPO_CLIENT_KEY`, `EPO_CLIENT_SECRET`; 文件工具另传 `workspace_root` |
| PaddleOCR-VL | PDF/扫描件 OCR 和布局提取 | Python 服务在 `mcp_servers_mac/paddleocr_direct/`，由 `scripts/mcp_launcher.py` 启动 | `PADDLEOCR_MCP_AISTUDIO_ACCESS_TOKEN`，或 `PADDLEOCR_SERVER_URL` + `PADDLEOCR_ACCESS_TOKEN`; 工具另传 `workspace_root` |
| DeepSeek-OCR-2 | PaddleOCR-VL 不可用时的本地 OCR（MCP 历史名称保持不变） | Python 服务在 `mcp_servers_mac/deepseek_ocr_lmstudio/`，调用 LM Studio 的 OpenAI 兼容接口；默认模型为 `paddleocr-vl-1.6-mlx` | `LMSTUDIO_OCR_BASE_URL`, `LMSTUDIO_OCR_MODEL_KEY`, `LMSTUDIO_OCR_CONTEXT_LENGTH` |
| AMiner MCP | 论文标题检索、DOI/摘要补齐 | Python 服务在 `mcp_servers_mac/aminer_mcp/`，论文分支条件触发 | `AMINER_API_KEY` 或 `AMINER_TOKEN` |
| Anna's Archive MCP | 按 DOI 下载 `pscreen` 放行论文全文 | 本仓库不提交平台二进制；由 `scripts/mcp_launcher.py` 注入调用者隔离的临时路径 | `ANNAS_SECRET_KEY`, `ANNAS_BASE_URL` |

### MiniMax WebSearch

当前 checkout 内置 repo-local MiniMax Token Plan WebSearch adapter，只向
`search` 角色开放 `mcp__minimax__web_search`；其他角色保持禁用，hosted
`web_search` 也保持禁用。九角色 v7 Web 使用 `scripts/workflow_v7_web.py`，attempt 版本为 7，独立的来源检索标记为 1。Web 何时运行由登记并冻结的 `source_order` 决定；协调者可说明理由后调整默认顺序。v7 Web 不替代正常专利或论文覆盖，网页片段也不是现有技术证据。contract-6 WebSearch 仍是在专利和论文来源之后运行的独立旧路线，见 [contract-6 WebSearch fallback](.agents/skills/patent-workflow/references/web-search-fallback.md)。

从当前 checkout 根目录启动：

```bash
./scripts/start_patent_codex.sh
```

首次配置时，在当前 checkout 使用被 Git 忽略的本地环境文件：

```bash
cp .codex/mcp.local.env.example .codex/mcp.local.env
chmod 600 .codex/mcp.local.env
```

在该文件中填写 `MINIMAX_API_KEY`；`MINIMAX_API_HOST` 默认使用
`https://api.minimax.cn`，`MINIMAX_WEBSEARCH_TIMEOUT` 可按需调整。真实值只放在这个
权限为 `600` 的本地文件中，不要提交它。

MiniMax 返回网页候选线索。v7 只有在成功选中的 Web 结果中出现、且与精确 result 路径/hash 绑定的 URL 才能登记为 `retrieval` 候选，再通过 `candidate_document` Fetch 和 Compare 核验。contract-6 案件按自己的 URL Fetch 路线继续。标题、snippet 或网页摘要不能直接作为 Fetch、Compare 或最终报告的证据。v7 actions 见 [Coordinator Actions v7](.agents/skills/patent-workflow/references/coordinator-actions-v7.md)，legacy receipt 和状态合同见 [contract-6 WebSearch fallback](.agents/skills/patent-workflow/references/web-search-fallback.md)。

### 直接 EPO Gap Search v4

当前 contract-5 patent `gap_search` 由 EPO Search v4 执行。round entry 必须由 `current_patent_gap_round_id` 指向并标记 `source: "patent"`、`search_goal: "gap_search"`、`retrieval_contract_version: 4`，同时绑定 selected Search/Screen task。Search agent 先在当前 attempt `evidence/` 中调用 `mcp__epo__search_patents` 写入工具生成的 `SearchOutput`，再运行：

```bash
python3 scripts/assemble_search_v4_draft.py \
  --task "{workspace_root}" \
  --attempt-dir "{absolute_attempt_dir}" \
  --feature "{absolute_feature_result_file}" \
  --semantic "{absolute_semantic_handoff}" \
  --task-key "{task_key}" \
  --attempt-id "{attempt_id}" \
  --output "{absolute_attempt_dir}/result.preflight.json"
python3 scripts/validate_workflow_contract.py --task "{workspace_root}" --search-attempt-draft "{absolute_attempt_dir}/result.preflight.json"
python3 scripts/validate_workflow_contract.py --task "{workspace_root}" --publish-search-attempt-draft "{absolute_attempt_dir}/result.preflight.json"
```

assembler 只接受 selected claim-only Feature v3、route 的非空 retrieval subset 和最多 6 个 EPO calls；它把 semantic `cql` 与工具 `request.normalized_cql` 一一绑定，写入 `search_queries.epo`、`epo_calls`、diagnostics 和 raw SHA-256。`evidence_schema_version: 3`、cutoff、output path、query/request hash、结果 rank/total/range 都来自工具 evidence。1–80 条结果才 accepted，合法 0 条或 typed provider/transport/service failure 不贡献候选；Screen v4 只保留 accepted raw results 的第一处 occurrence，并将空摘要候选放入 `unassessed`/unavailable exclusion。v4 不写 `patsnap_*`、`enrichment_manifest` 或 `fallback_reason`。

### 历史 PatSnap Gap Search MCP（M2）

PatSnap 已停用。本节只保留旧 evidence 的读取和离线测试说明；不得构建、启动、调用或重新启用该服务。

构建独立 Go stdio MCP：

```bash
go build -C /path/to/patent/mcp_servers_mac/patsnap-search-mcp -o /path/to/patent/mcp_servers_mac/patsnap-search-mcp/patsnap-search-mcp .
```

运行环境读取 `PATSNAP_API_KEY`、可选的 `PATSNAP_P002_CALL_CAP` 和工具参数 `workspace_root`。`workspace_root` 必须是调用者根下的绝对案件路径并含 `workflow_state.json`。API Key 唯一填写位置是 `.codex/mcp.local.env`；项目级 `.codex/config.toml` 只声明变量名，不保存真实 key。修改 MCP 配置或本地环境文件后重启 Codex 会话。安全自检只启动本地二进制并请求 `initialize` / `tools/list`，不调用 provider：

```bash
test -x /path/to/patent/mcp_servers_mac/patsnap-search-mcp/patsnap-search-mcp
test -d /path/to/patent/workspace
python3 - <<'PY'
import json
import os
import subprocess

binary = "/path/to/patent/mcp_servers_mac/patsnap-search-mcp/patsnap-search-mcp"
env = {**os.environ, "PATSNAP_API_KEY": "offline-placeholder", "MCP_CALLER_WORKSPACE_ROOT": "/path/to/patent"}
proc = subprocess.Popen([binary], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env)

def request(message):
    proc.stdin.write(json.dumps(message) + "\n")
    proc.stdin.flush()
    return json.loads(proc.stdout.readline())

try:
    initialize = request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2024-11-05",
        "capabilities": {},
        "clientInfo": {"name": "offline-mcp-check", "version": "1.0"},
    }})
    assert initialize["result"]["protocolVersion"] == "2024-11-05"
    proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}) + "\n")
    proc.stdin.flush()
    tools = request({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
    names = [tool["name"] for tool in tools["result"]["tools"]]
    assert names == ["search_patents"], names
    print(json.dumps(initialize["result"], ensure_ascii=False, sort_keys=True))
    print(*names, sep="\n")
finally:
    proc.stdin.close()
    proc.wait(timeout=5)
PY
```

PatSnap MCP 只提供一个工具：

- `search_patents`：P002 POST 检索；`query_text` 必须包含 `TACD`，支持 `probe`、1–150 的物化上限、`pub_date_before` 和工作区内的 `output_file`。返回总数/条数、最终查询哈希和证据路径。
- publication-number handoff 和 EPO 摘要不通过 PatSnap MCP；EPO 的 `get_patent_abstracts` 由独立服务提供，并在内部按 ≤100 条分批。

PatSnap 调用只返回精简摘要；完整成功或失败 provider 响应和不含密钥的请求元数据写入原子证据文件。M2 测试只使用 fake HTTP，不执行真实智慧芽请求。

Codex MCP 的 server command/args/env/path 只由仓库内 `.codex/config.toml` 管理，不接受 CC Switch 投影；`.codex-cli/patent.config.toml` 仅提供 profile、agent 注册和 tool approval，不重复声明 MCP server；本机 `~/.codex-patent-cli/config.toml` 定义 `ccload` provider，profile 固定选择它；角色目录为 `~/.codex-patent-cli/patent-ccload-model-catalog.json`。路由和跨供应商降级由 ccLoad 的 SQLite 渠道配置管理。CC Switch 中所有 Codex MCP 开关必须保持关闭。项目配置通过 `env_vars` 只转发运行 Codex 前已加载的变量；真实值位于被 `.gitignore` 忽略且权限为 `600` 的 `.codex/mcp.local.env`。本地二进制同样保持忽略。公开示例请使用 `{publication_number}`、`{doc_id}` 等语义占位符。

### 检索边界（M5）

- 首轮、`novelty_search` 和 `common_knowledge_evidence` 固定使用 EPO；当前 patent `gap_search` 直接使用 EPO v4，论文优先 route 仍先走论文。历史 selected v3 才按中文 PatSnap → 英文 PatSnap → EPO fallback 读取既有 evidence。
- PatSnap 技术内容只能使用 `TACD`；CPC/IPC 等分类和日期只能作辅助过滤。P002 live API 使用 `$W2` 连接声明的多词术语、使用 `$SEN` 连接特征组；多 feature query 的每组单独括号化，中文先行，中文查询不使用 wildcard。
- 历史 accepted PatSnap 路径是：P002 的两种语言 calls 全部完成 → 独立 stdlib publication-number handoff → EPO `get_patent_abstracts` 内部分批 ≤100 → immutable v2 enriched log → Screen v3 → validator；无 accepted 或 error fallback 不生成 enriched log，改走历史 EPO v3。当前 v4 不生成 enriched log 或 fallback 字段，PatSnap 只保留离线历史说明。
- 每个 `query_id` 默认上限 100；连续两次有效 `total > 100` probe 后才解锁 150。错误不计数也不 reset，`total=0` reset 为 100。

## 安装

依赖：

- Codex CLI
- Python 3.10+ 和 `uv`
- Go 1.25+
- Git

初始化：

```bash
git clone https://github.com/lilongsky/patent.git
cd patent
```

复制 `.codex/mcp.local.env.example` 为 `.codex/mcp.local.env`，填入 6 个 MCP 所需凭据并设置权限为 `600`。Patent 专用 zsh 启动器会在子 shell 中加载该文件，再启动 Codex；凭据不会留在父 shell。launcher 按显式 `MCP_CALLER_WORKSPACE_ROOT` 与启动时原始 cwd 的安全规则绑定调用者根，并仅在子进程中注入最终值。Agent 必须使用任务消息提供的绝对 `workspace_root` 传给文件工具。

首次使用或切换配置后，在 Codex 会话中核对 MCP 工具清单。诊断结果不得出现缺失环境变量或用户级同名 MCP；CC Switch 的 Codex MCP 开关必须全部为关闭状态。

DeepSeek-OCR-2 MCP 与 PaddleOCR-VL 暴露相同的 `paddleocr_vl` 工具输入和输出契约，二者都必须接收绝对 `workspace_root`。其输出优先保留 LaTeX 公式和 HTML 表格，不保障普通图片解析。LM Studio API 不可达时，备用 MCP 先用 LM Studio 0.4.21+2 支持的 `lms server start --port ... --bind 127.0.0.1` 启动本地服务；CLI 不可用时再尝试打开已安装的 LM Studio 应用，并轮询 API 就绪。默认上下文为 16384（可用 `LMSTUDIO_OCR_CONTEXT_LENGTH` 调整），`max_tokens` 保持 4096。已加载的目标模型实例直接复用；只有本次 MCP 自己加载的实例才在整份 OCR 完成后卸载，绝不卸载预先加载的实例。

启动器每次使用 Go 构建缓存，从当前 checkout 构建 EPO MCP 后再启动 Codex；首次克隆或切换分支后不会复用旧 checkout 的二进制。根配置与 specialist 的 EPO 注册都使用当前 checkout 的相对路径。也可以在仓库根目录单独检查构建：

```bash
./scripts/build_epo_mcp.sh
```

如启用论文分支，另行准备 Anna's Archive MCP 二进制并放到 settings 指定路径。

## 使用

在仓库根目录启动 Codex，并使用顶层 `coordinator`：

```bash
./scripts/start_patent_codex.sh
```

示例指令：

```text
启动专利分析流程，目标专利号为 {publication_number}，请严格按照 coordinator 工作流执行。
```

恢复中断任务：

```text
检查任务消息提供的 `workspace_root` 下的文件并继续断点恢复。
```

已有目录默认恢复，不会重新初始化。若明确要完整重跑，先确认没有 running attempt，再归档整个旧 run；helper 会保留全部历史文件并重建同名空 workspace：

```bash
python3 scripts/restart_task.py \
  --workspace-root "/absolute/path/to/workspace_root" \
  --confirm-publication-number "{publication_number}"
```

旧 run 位于 `workspace_root/.history/{publication_number}/run_NNN/`。不得在原 state 中新增 `restart_epoch`，也不得手工覆盖 `task_info.json` 或删除历史 attempt。

普通 CN A 审查先运行 `python3 scripts/start_workflow_case.py --publication-number "{publication_number}" --resolve-only` 获取当前 checkout 的 `workspace/<公开号>`。新案再用同一命令去掉 `--resolve-only` 初始化；已有案件保持该根并走恢复入口。仅在用户明确指定案件目录或续接既有根时传 `--workspace-root`，且目录必须直属当前 checkout 的 `workspace`。外部参考文件的父目录不用于此决定。

新案若同时给出直接对比公开号或审查辅助文件，先按
[Direct Fetch Bootstrap](.agents/skills/patent-workflow/references/direct-fetch-bootstrap.md)
路由：公开号是在线 `user_publication_id` 输入，不能据此寻找本地 PDF；本地文件必须是用户消息中明确给出的 exact path。目标 Fetch 成功并 selected、`task_info.json` 生成后，才启动 comparative Fetch。这个启动路径不读取 external-prior-art、common-knowledge 或 report reference。

`task_info.json` 生成后立即交回普通 root Feature；Feature selected 后按 state 的
`search_source_priority` 进入既有 `search -> screen -> fetch -> compare` 或
`paper -> pscreen -> fetch -> compare` 主链。直接 comparative Fetch 不替代该主链，且其
Compare 还须等待 selected Feature、`task_info.json` 和该篇 selected fulltext。

### Legacy contract-6 manual-input examples

The following `prepare_manual_input.py`, `input_origin`, `documents`, `review_support_documents`, and fixed registry instructions document existing contract-6/manual-helper paths. The nine-role v7 chain registers exact files and citations through `register-material`, records multiple purposes on one material, and starts `material_normalization` or `candidate_document` through the v7 dispatch; see [Material Intake v7](.agents/skills/patent-workflow/references/material-intake-v7.md) and [Coordinator Actions v7](.agents/skills/patent-workflow/references/coordinator-actions-v7.md).

state 建立后，只有用户明确给出本地专利 PDF 的 exact path 时，才复制为 case 内不可变输入并保留原文件，不经仓库根中转（论文人工全文改用 `--kind paper_fulltext`，外部现有技术用 `--kind external_document`，不作为现有技术的审查辅助材料用 `--kind review_support_document`）。公开号、报告路径或某个文件的父目录都不能授权发现其他 PDF；不要扫描 `fulltexts/` 或按文件名挑选同族文件：

```bash
python3 scripts/prepare_manual_input.py \
  --workspace-root "/absolute/path/to/workspace_root" \
  --kind patent_pdf --source "/absolute/path/to/document.pdf"
```

只把命令返回的 case-relative `input_file` / `sha256` 登记为 `local_pdf_path` / attempt input，且设置 `input_origin: "user_local_pdf"`；不得把原绝对路径交给 agent。该 attempt 只做本地文件校验和 OCR；若结果是 claims-only、身份不完整但同案已有可靠 selected target，则按上面的主动补正配对入口重新登记为 `amended_claims`，不得把它继续当作 public PDF。若需改为在线获取，必须创建 `input_origin: "user_publication_id"` 且不含 `local_pdf_path` 的新 attempt。

若用户只给出要直接比对的专利公开号，不需要伪造 Search/Screen 结果；以 `input_origin: "user_publication_id"` 直接登记该篇 Fetch，`batch_id` / `d_result_file` 均为 `null`。该文献的 Compare 仍须等待 selected Feature/`task_info.json` 和 selected fulltext，且不替代正常检索覆盖。Search/Screen 发现的普通候选必须使用 `input_origin: "screen_selected"` 和非空的两个来源字段。

在上述 legacy/manual-support 路由中，若用户提供有助于理解术语、技术背景、检索重点或审查争点，但**不主张为现有技术**的补充文件，使用独立的审查辅助材料分类：

```bash
python3 scripts/prepare_manual_input.py \
  --workspace-root "/absolute/path/to/workspace_root" \
  --kind review_support_document --source "/absolute/path/to/supporting-file.pdf"
```

协调器为每份材料创建单篇 `review_support_document` Fetch attempt，把 PDF、图片或文本正规化为 selected Markdown，并登记在 `workflow_state.json.review_support_documents`，不得放入 `documents` 或添加 `NPL:`。随后由协调器根据材料声明用途、内容与当前阶段的相关性，决定交给零个、一个或多个专业 agent 使用；消费者不固定，也不限于 Search/Judge/Report。接收者只能在自身职责内使用该材料，并以各阶段权威 selected 输入为准。它不能证明公开日、特征公开、D1/D2、公知常识或法律结论；如用户要把某份材料作为现有技术，必须按其真实的专利或 NPL 类别另建 Fetch/Compare attempt。

以下固定 `prior_art_literature.json` 的导入方式同属旧工作流路径。v7 检索候选须从 selected Search/Paper/Web dispatch 经受检的材料注册与 Fetch/Compare 流程进入，不通过该固定文件注入。

若要加入外部非专利或网络检索结果，把文件写入：

```text
workspace_root/prior_art_literature.json
```

协调者会在恢复、启动 `judge` 前和生成报告前重新计算该文件 SHA-256；内容变化会归档旧 `judge` 结果并重跑受影响的外部 `fetch`、`judge` 和报告步骤。

回案答复必须由用户明确指出已有前次通知书的材料轮次（`notice_round`，01–99）和申请号。`notice_round` 是被读取的已有 OA 轮次，不是下一目标轮次；需要一通答复后的二通辅助时，输入第一通通知书使用 `notice_round=1`，材料仍使用 `oa_01_reply` namespace，目标是下一工作轮次。先用本地导入器校验及复制输入；下面仅为格式示例，实际路径必须是用户提供的原文件：

```bash
python3 scripts/prepare_reply_inputs.py \
  --workspace-root "/absolute/path/to/workspace_root" \
  --application-number {application_number} --notice-round 3 \
  --input previous_office_action=/absolute/path/to/previous-oa.pdf \
  --input applicant_statement=/absolute/path/to/statement.pdf \
  --input amended_claims=/absolute/path/to/amended-claims.pdf \
  --input original_publication=/absolute/path/to/original-publication.pdf
```

如果 PDF 已在本案 workspace 对应文件夹，且用户此前已经用文件重命名或说明文字明确指出材料类型和本案归属，coordinator 必须在同一次导入中直接记录已有说明，不得重复索要确认或要求补印申请号；只有依据不足时才一次询问缺失类型/归属：

```bash
--user-identity-assertion 'previous_office_action={"basis_type":"prior_user_explanation","document_type":"previous_office_action","case_association":"same_case_workspace","statement":"用户此前已说明该 PDF 是本案前次通知书。"}'
```

`basis_type` 只能是 `renamed_filename`、`prior_user_explanation` 或 `renamed_filename_and_prior_user_explanation`。导入器、attempt helper 和 Fetch result 会把 assertion 绑定到 staged PDF 的路径/hash、角色、回案轮次、申请号及新 attempt；缺失/不可读申请号的成功结果使用 `identity_basis: "user_assertion"`、`observed_application_number: null` 和 `application_number_observation: "not_present"` 或 `"unreadable"`。如果 PDF 实际读到相符申请号，则使用普通 observed identity，已有说明仍保留为 provenance；如果实际读到不同申请号，必须报告冲突并失败/阻断，不能改成 `not_present`。selected case-document pointer 继续只记录现有结果和 Markdown 文件绑定字段；申请号跨 manifest、round 和 result 的比较统一处理 `CN` 前缀、末尾 `A` 后缀及 Unicode/分隔符格式。

“本次未修改”改为传入 `unchanged_declaration`，并以 `--registered-current-claims` 和 `--registered-current-claims-sha256` 指定已 completed+selected 的 `case_document/current_claims` 正规化 Markdown；不得把任意案卷内文件标为 case_verified，也不得从通知书或原始申请回退重构。导入后由 coordinator 按 `reply-office-action.md` 路由。生成正文前必须运行：

```bash
python3 scripts/validate_reply_round.py --task "/absolute/path/to/workspace_root"
python3 scripts/validate_workflow_contract.py --task "/absolute/path/to/workspace_root"
```

`negative` 正式答复和 `overcome` 分析必须脱离内部 JSON、特征表和任务状态独立阅读：用完整技术语言说明申请人争点、权利要求或对比文件依据、组合或公知常识理由及实体结论。`mixed` 输出固定为待人工处理的 `.draft.md`，其中的 `【复核注：……】` 是草稿标记，不属于正式正文。

## 流程约束

- 九角色 root-review 工作由 coordinator 读取当前 state 和用户意图后，通过 `scripts/coordinator_action.py` 执行注册、派发、接受、结算或干预。Reply 与 proactive-amendment 使用各自显式 routed 的 contract-6 helpers。
- 九角色 root-review chain 的每个新 attempt 和 running marker 固定记录 `contract_version: 7`；Reply/proactive attempt 保持其记录的 contract 6，旧 attempt 保持原值。Coordinator takeover 使用原业务角色方法和校验，终止 runtime 后建立新 attempt。
- 有关轮次、来源顺序、材料导入、候选身份解析、全文、比对、Judge 和 Report 的细节只维护在 `patent-workflow` 与各角色 routed references 中，不在 README 或每个角色 TOML 重复定义。
- 角色自检只能依赖当前 assignment 指定的精确路径、输入和工具。协调者可读取必要的 selected 证据和任务日志用于监督与验收。不要扫描未授权文件，也不要通过修改运行中脚本绕过工程缺陷。
- 静态 TOML/提示合同检查不得加载 provider 凭据、启动 MCP/provider，也不得读取全局 Codex/ccLoad 配置。

## License & Commercial Use

本项目（`main` 分支）基于 [PolyForm Noncommercial License 1.0.0](LICENSE) 发布，仅免费供**非商业用途**使用；第三方依赖与归属说明见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

商业授权请联系作者 Changtian Li (@lilongsky)：

- GitHub 主页：https://github.com/lilongsky
- 授权咨询：请在项目仓库提交标题带有 `[Commercial License]` 的 Issue（https://github.com/lilongsky/patent/issues），或通过作者 GitHub 主页提供的联系方式直接联系。

- 可选的 `annas-mcp` 为未随仓库打包的外部二进制文件；如启用，用户须自行确保遵守适用的法律法规与相关服务条款。
- 已归档的实验分支 `codex/langgraph-rewrite-baseline` 不属于 `main` 发布版本（仍包含对 `pymupdf` 的历史引用）。
