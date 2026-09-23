# Autonomous Patent Review System（基于 Codex 原生 custom agents 的自动化专利审查系统）

当前版本：v2.4.0（2026-08-12）

运行策略更新（2026-09-10）：**PatSnap 持续停用，后续不再调用。** 项目和角色 MCP 开关保持关闭，统一启动入口拒绝启动 PatSnap；下文 PatSnap 集成说明仅作历史记录。当前 contract-5 专利 gap 已迁移为直接 EPO Search/Screen v4：state round marker 为 `4`，Search 使用 `scripts/assemble_search_v4_draft.py`，raw evidence 使用 EPO `evidence_schema_version: 3`。历史 v2/v3 结果仍可只读验证，但不能作为当前 gap 选择；新请求到达历史 PatSnap 路径时在 checkpoint 报 `PATSNAP_RETIRED`，不得伪造 provider error、重试或重启。EPO novelty/common-knowledge、按公开号获取全文、回案既有文献复核不依赖 PatSnap。详见 [CN116127932A 链路排查](docs/CN116127932A-workflow-investigation.md)。

本项目是一个基于 **Codex custom agents** 的多 subagent 专利审查流水线，支持专利与论文检索、全文获取、特征比对、新颖性/创造性判断、正式报告，以及对既有审查意见的回案答复。流程以不可变 attempt、selected pointer 和机器校验支持断点恢复，案卷材料可限定为仅本地处理。

## 核心能力

- **语义化 subagent**：协调者按职责调用 `feature`、`search`、`screen`、`fetch`、`compare`、`judge`、`report`、`paper` 和 `pscreen`。
- **按职责固定路由**：每个角色固定请求 `patent.<role>` ccLoad 别名；别名是稳定业务合同，ccLoad 按配置的渠道优先级执行有意设计的跨模型、跨供应商降级。Agent 不替换角色别名，仓库不保存 provider 凭据。
- **可执行协调者配置**：主会话使用 `.codex/agents/coordinator.toml`，其余 12 个角色使用同目录自包含 TOML；根 `AGENTS.md` 只保留所有 agent 共享的不变量。
- **专用 Skill 隔离**：协调者按阶段加载 `patent-workflow`；`fetch` 只加载单文献 `fetch-document`，不把协调器状态机注入普通 subagent 上下文。
- **案件根与材料来源分离**：新审查默认使用当前 checkout 的 `workspace/<目标公开号>`，由协调者确定绝对 `workspace_root` 后传给各 subagent。用户提供的参考文件路径只作为导入来源，不能将其父目录当作案件根。协调者通过该根下的 `workflow_state.json` 和各 subagent 结果文件恢复进度。
- **直接 Fetch 启动路由**：新案先 Fetch 目标并生成 `task_info.json`，随后立即进入 root Feature 和既有来源优先级/检索主链；用户点名的公开号可另行登记 `comparative_docs` Fetch。用户公开号走 `user_publication_id`，只有用户明确给出的 exact 文件路径才走本地文件输入。协调者不得扫描报告父目录、`fulltexts/` 或兄弟文件，也不得按文件名把 `A` 文献替换成 `B` 文献。
- **明确初始化合同**：`fetch` 生成并选中目标正文和著录结果后，协调者运行 `python3 scripts/build_task_info.py --workspace-root "{workspace_root}"`，从 selected 全文原子创建含完整 claims、来源 SHA-256、`YYYYMMDD` 日期边界和 target Fetch 绑定的 `task_info.json`；helper/合同校验失败或 cutoff 未确认时停止检索。
- **严格 CDFA 轮次**：证据文献按各自主链完成 `fetch -> compare`；专利 `comparative_docs`、论文 `paper_doi`（含 `manual_fulltext_ocr` 恢复）和已选 `external_document` 只有在 selected Feature/`task_info.json` 就绪后才启动 Compare。Target、review-support 和 case-document 不属于该证据比对触发器；同轮任务可按现有并发规则交错，全部汇合后再决定是否补检。
- **直接 EPO gap v4**：当前 contract-5 patent gap 使用 state-owned `current_patent_gap_round_id` 和 marker `4`，Search 只调用 EPO 并将每条 `SearchOutput` 以 query/request/raw hash 绑定到 Search v4；Screen 只消费 selected EPO evidence，历史 v2/v3/PatSnap enrichment 继续保留为兼容读取。
- **受约束的全文获取**：`fetch` 每个 attempt 只处理一篇文献；用户提供的本地 PDF 只走 PaddleOCR-VL 和一次 DeepSeek-OCR-2 备用，在线文献按 Google Patents、其他公开来源、EPO fallback 的顺序获取，永不调用 PatSnap，CN 公开号不调用 EPO 全文。结果由机器生成模板并在选中前校验，所有路径都必须定位于绝对 `workspace_root` 内。
- **按缺口动态选择来源**：Feature 的整体建议控制 novelty/default 顺序；gap search 根据当时实际缺失特征判断更可能出现于论文还是专利，首选来源仍有缺口时自动切换后备来源。
- **claim-only 检索输入**：Search 只把 Feature 的英文翻译、同义词和机器翻译变体作为 retrieval-only 召回素材；Compare/Judge 不把这些扩展当法律特征。
- **论文证据命名空间**：论文逻辑 ID 使用 `NPL:{external_doc_id}`，文件名使用 `NPL_{external_doc_id}`，避免与专利文献冲突。
- **外部文献接入**：若 `prior_art_literature.json` 存在，`judge` 会按 cutoff 和证据层级重新核验。
- **CF 法律边界**：Feature 的英文翻译/同义词仅供 Search 召回；Compare 的 `feature_text` 必须逐字等于 `claim_quote`，Judge 只读取已验证 Compare 和逐项 `claim_results`，不把多文献特征并集自动等同创造性结论。
- **轻量可读报告输出**：`report` agent 按权利要求和 necessary F 在案件级 attempt 内直接生成中文 Markdown，逐项展示结论、逐字原文、忠实概括和无可定位原文；协调者在 running attempt 已登记 marker 且 attempt-local `report.json` 已准备后，运行 `scripts/prepare_report_manifest.py` 从 state 的 selected Judge 机械规范化绑定，再校验 attempt-local draft、manifest/evidence manifest 和 selected Judge 后，原子发布根 `report.md` / `report.json`，再选择该 report attempt。
- **最终报告后续检索建议**：协调者依据 selected claim-only Feature、Compare、Judge 和已完成的检索状态，使用固定的 `report.json.follow_up_search` 接口准备可选人工线索，再将同一 payload 传给 `report`；`report` 只在 `required=true` 时于检索历史后按目的展示中英文表达式，不自动执行建议。终局驳回或仅剩公知常识时省略；非驳回且没有可用 Compare（由 selected Judge 的 `no_prior_art`、逐项 `compare_doc_ids` 与 selected 输出共同确定，含 provisional/null 结论）时触发，普通技术缺口在补充检索后仍未填补时也触发；平行方法/装置/系统/载体项沿用现有 Feature 检索范围。
- **回案答复**：可选分支在本地不可变导入前次通知书、申请人意见和权利要求，按需复用或重审既有 D1/D2，不改变普通审查结果，也不自动启动完整审查。
- **主动补正一期**：独立于 `reply_rounds` 接收成对公开文本 PDF 与完整修改后权利要求；公开文本提供著录信息/说明书依据，修改后 claims 是主链唯一权利要求依据。输入、attempt、selected pointer 均按 SHA-256 绑定；一期明确记录 `article_33.status = "not_reviewed"`，不作超范围判断。

## Subagent 分工

| 当前 Codex 角色 | ccLoad 路由别名 | 职责 |
| --- | --- | --- |
| `coordinator` | `patent.coordinator` | 调度、状态控制、断点恢复和最终报告 |
| `feature` | `patent.feature` | 按原文锚点拆解权利要求并生成 retrieval-only 检索素材 |
| `search` | `patent.search` | 设计并执行直接 EPO Search v4（历史 v2/v3 PatSnap evidence 只读兼容），输出检索结果 |
| `screen` | `patent.screen` | 摘要初筛，判断 `need_fulltext` / `optional_fulltext` / `not_relevant` |
| `fetch` | `patent.fetch` | 获取目标专利、候选专利、论文 DOI 或外部文献全文 |
| `compare` | `patent.compare` | 基于全文做逐特征比对和 A 确认 |
| `judge` | `patent.judge` | 终审新颖性/创造性，必要时请求公知常识证据 |
| `report` | `patent.report` | 汇集 selected feature、compare 和 judge，直接生成最终中文 Markdown |
| `paper` | `patent.paper` | AMiner 论文检索并补 DOI / `abstract_slice` |
| `pscreen` | `patent.pscreen` | 只读论文 enriched log 做摘要初筛 |
| `amendment-review` | `patent.amendment-review` | 回案权利要求权威性、第 33 条、清楚性/支持性和实质修改门 |
| `reply-review` | `patent.reply-review` | 判断申请人主张及证据复用路线，给出 final outcome |
| `reply` | `patent.reply` | 将 selected 结论写为正式回案 Markdown |

## 规则文件

| 文件 | 用途 |
| --- | --- |
| `AGENTS.md` | 所有 agent 共享的 workspace、attempt 与 selected-pointer 不变量 |
| `.codex/agents/` | coordinator 与 12 个专业 Codex custom agent 的自包含业务合同 |
| `.agents/skills/patent-workflow/` | 协调者按需加载的 state、attempt、专利轮次和论文分支合同；普通 subagent 不继承 |
| `.agents/skills/patent-workflow/references/direct-fetch-bootstrap.md` | 新案目标、用户直接公开号、明确本地文件与审查辅助材料的最小 Fetch 启动路由 |
| `.agents/skills/patent-workflow/references/web-search-fallback.md` | contract-6 MiniMax WebSearch 最后来源、receipt、Fetch/Compare 绑定和迁移规则 |
| `.agents/skills/fetch-document/` | `fetch` 按文献类型加载的单文献获取合同、结果模板和校验器 |
| `.agents/skills/patent-evidence-output/` | 外部现有技术、公知常识与最终报告的显式 reference 路由 |
| `.agents/skills/patent-evidence-output/references/external-prior-art.md` | 外部 `prior_art_literature.json` 接入和过期处理 |
| `.agents/skills/patent-evidence-output/references/common-knowledge.md` | 公知常识证据补强循环 |
| `.agents/skills/patent-evidence-output/references/report-output.md` | `report.json`、report agent 直接成文和证据展示要求 |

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

桌面双击 `启动ccLoad.command` 只启动 ccLoad。需要进入 patent 时，以 `./scripts/start_patent_codex.sh` 启动 Codex；在本项目目录内直接运行 `codex` 也使用同一入口。该入口加载独立的 `~/.config/patent-ccload/patent.env`（`CCLOAD_API_KEY`，权限 `600`）和项目 MCP 环境。客户端直接连接 `http://127.0.0.1:8080/v1`，使用 Responses 协议。启动器每次从 profile 中实际配置的 `model_catalog_json` 读取外部 catalog，按 `.codex/model-tool-policy.json` 生成被 Git 忽略的 `.local/runtime/patent-ccload-model-catalog.json`，再把该 checkout-local projection 传给 Codex；不会改写共享 profile catalog。普通 checkout 保留 source `CODEX_HOME` 及其会话历史，并在同一目录生成按 checkout 区分的 `patent-runtime-<hash>.config.toml`，将角色路径解析到当前 checkout；原有 `patent.config.toml` symlink 保持不变。worktree 使用 checkout-local 隔离 `CODEX_HOME`。ccLoad 停止时先运行 `/Users/longskyli/Desktop/ccLoad/start.sh`。每个角色始终请求自己的 `patent.<role>` 别名；ccLoad 在别名内部按配置的渠道优先级执行跨模型、跨供应商降级。Codex MCP 只由仓库内 `.codex/config.toml` 管理，CC Switch 中所有 Codex MCP 开关必须保持关闭。若路由最终失败并返回 coordinator，该 attempt 终止；后续重试必须创建新 attempt，并继续使用同一角色别名。业务、validator、路径/hash/provenance 或 MCP/tool 失败不触发模型路由降级。

## MCP 配置

默认专利主线使用 EPO；PatSnap MCP 保持禁用且只保留历史合同说明。OCR 以 PaddleOCR-VL 为主、保留历史名称 `DeepSeek-OCR-2` 的本地 PaddleOCR-VL/LM Studio 服务为备用 OCR；论文分支需要 AMiner 和 Anna's Archive。这些服务登记在 `.codex/config.toml`。真实凭据只放在被 Git 忽略的 `.codex/mcp.local.env`，首次配置时复制 `.codex/mcp.local.env.example` 并执行 `chmod 600 .codex/mcp.local.env`。

| MCP | 用途 | 来源/运行方式 | 环境变量 |
| --- | --- | --- | --- |
| EPO OPS MCP | EPO OPS 检索、摘要、权利要求和配额查询 | Go 源码在 `mcp_servers_mac/epo-ops-mcp/`，由 `scripts/mcp_launcher.py` 启动 | `EPO_CLIENT_KEY`, `EPO_CLIENT_SECRET`; 文件工具另传 `workspace_root` |
| PaddleOCR-VL | PDF/扫描件 OCR 和布局提取 | Python 服务在 `mcp_servers_mac/paddleocr_direct/`，由 `scripts/mcp_launcher.py` 启动 | `PADDLEOCR_MCP_AISTUDIO_ACCESS_TOKEN`，或 `PADDLEOCR_SERVER_URL` + `PADDLEOCR_ACCESS_TOKEN`; 工具另传 `workspace_root` |
| DeepSeek-OCR-2 | PaddleOCR-VL 不可用时的本地 OCR（MCP 历史名称保持不变） | Python 服务在 `mcp_servers_mac/deepseek_ocr_lmstudio/`，调用 LM Studio 的 OpenAI 兼容接口；默认模型为 `paddleocr-vl-1.6-mlx` | `LMSTUDIO_OCR_BASE_URL`, `LMSTUDIO_OCR_MODEL_KEY`, `LMSTUDIO_OCR_CONTEXT_LENGTH` |
| AMiner MCP | 论文标题检索、DOI/摘要补齐 | Python 服务在 `mcp_servers_mac/aminer_mcp/`，论文分支条件触发 | `AMINER_API_KEY` 或 `AMINER_TOKEN` |
| Anna's Archive MCP | 按 DOI 下载 `pscreen` 放行论文全文 | 本仓库不提交平台二进制；由 `scripts/mcp_launcher.py` 注入调用者隔离的临时路径 | `ANNAS_SECRET_KEY`, `ANNAS_BASE_URL` |

### MiniMax WebSearch 最后来源

当前 checkout 内置了 repo-local MiniMax Token Plan WebSearch MCP adapter。它只向
`search` 角色开放 `mcp__minimax__web_search`；其他角色保持禁用，hosted
`web_search` 也保持禁用。MiniMax 是专利和论文来源都完成、仍需公开网页线索时的最后检索来源，
不会替代 EPO 或论文检索，也不会自动把网页摘要当作现有技术证据。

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

MiniMax 返回的是网页候选线索。需要纳入证据链时，必须把候选的精确 URL 交给既有
`Fetch` 流程重新获取和核对，再由 `Compare` 进行逐特征比对；标题、snippet 或网页摘要本身
不能直接作为 Fetch、Compare 或最终报告的证据。状态、receipt、失败类型和迁移规则见
[WebSearch 最后来源流程合同](.agents/skills/patent-workflow/references/web-search-fallback.md)。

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
go build -C /Users/longskyli/Desktop/Codex/patent/mcp_servers_mac/patsnap-search-mcp -o /Users/longskyli/Desktop/Codex/patent/mcp_servers_mac/patsnap-search-mcp/patsnap-search-mcp .
```

运行环境读取 `PATSNAP_API_KEY`、可选的 `PATSNAP_P002_CALL_CAP` 和工具参数 `workspace_root`。`workspace_root` 必须是调用者根下的绝对案件路径并含 `workflow_state.json`。API Key 唯一填写位置是 `.codex/mcp.local.env`；项目级 `.codex/config.toml` 只声明变量名，不保存真实 key。修改 MCP 配置或本地环境文件后重启 Codex 会话。安全自检只启动本地二进制并请求 `initialize` / `tools/list`，不调用 provider：

```bash
test -x /Users/longskyli/Desktop/Codex/patent/mcp_servers_mac/patsnap-search-mcp/patsnap-search-mcp
test -d /Users/longskyli/Desktop/Codex/patent/workspace
python3 - <<'PY'
import json
import os
import subprocess

binary = "/Users/longskyli/Desktop/Codex/patent/mcp_servers_mac/patsnap-search-mcp/patsnap-search-mcp"
env = {**os.environ, "PATSNAP_API_KEY": "offline-placeholder", "MCP_CALLER_WORKSPACE_ROOT": "/Users/longskyli/Desktop/Codex/patent"}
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

state 建立后，只有用户明确给出本地专利 PDF 的 exact path 时，才复制为 case 内不可变输入并保留原文件，不经仓库根中转（论文人工全文改用 `--kind paper_fulltext`，外部现有技术用 `--kind external_document`，不作为现有技术的审查辅助材料用 `--kind review_support_document`）。公开号、报告路径或某个文件的父目录都不能授权发现其他 PDF；不要扫描 `fulltexts/` 或按文件名挑选同族文件：

```bash
python3 scripts/prepare_manual_input.py \
  --workspace-root "/absolute/path/to/workspace_root" \
  --kind patent_pdf --source "/absolute/path/to/document.pdf"
```

只把命令返回的 case-relative `input_file` / `sha256` 登记为 `local_pdf_path` / attempt input，且设置 `input_origin: "user_local_pdf"`；不得把原绝对路径交给 agent。该 attempt 只做本地文件校验和 OCR；若结果是 claims-only、身份不完整但同案已有可靠 selected target，则按上面的主动补正配对入口重新登记为 `amended_claims`，不得把它继续当作 public PDF。若需改为在线获取，必须创建 `input_origin: "user_publication_id"` 且不含 `local_pdf_path` 的新 attempt。

若用户只给出要直接比对的专利公开号，不需要伪造 Search/Screen 结果；以 `input_origin: "user_publication_id"` 直接登记该篇 Fetch，`batch_id` / `d_result_file` 均为 `null`。该文献的 Compare 仍须等待 selected Feature/`task_info.json` 和 selected fulltext，且不替代正常检索覆盖。Search/Screen 发现的普通候选必须使用 `input_origin: "screen_selected"` 和非空的两个来源字段。

若用户提供有助于理解术语、技术背景、检索重点或审查争点，但**不主张为现有技术**的补充文件，使用独立的审查辅助材料分类：

```bash
python3 scripts/prepare_manual_input.py \
  --workspace-root "/absolute/path/to/workspace_root" \
  --kind review_support_document --source "/absolute/path/to/supporting-file.pdf"
```

协调器为每份材料创建单篇 `review_support_document` Fetch attempt，把 PDF、图片或文本正规化为 selected Markdown，并登记在 `workflow_state.json.review_support_documents`，不得放入 `documents` 或添加 `NPL:`。随后由协调器根据材料声明用途、内容与当前阶段的相关性，决定交给零个、一个或多个专业 agent 使用；消费者不固定，也不限于 Search/Judge/Report。接收者只能在自身职责内使用该材料，并以各阶段权威 selected 输入为准。它不能证明公开日、特征公开、D1/D2、公知常识或法律结论；如用户要把某份材料作为现有技术，必须按其真实的专利或 NPL 类别另建 Fetch/Compare attempt。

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

1. 协调者只调度、维护 `workflow_state.json` 和生成机器可读 `report.json`，不替 subagent 完成专属判断或工具调用；`report` agent 只写 attempt-local `report.md`，协调者校验 Markdown、manifest 和 selected Judge 后原子发布根 `report.md` / `report.json`。新报告 attempt 的目录由协调者登记并创建、写入完整 attempt-local `report.json`，并登记 matching `running_tasks` marker 后，运行 `python3 scripts/prepare_report_manifest.py --workspace-root "{workspace_root}" --attempt-id "{attempt_id}" --attempt-dir "attempts/report/{attempt_id}"`；helper 会从该文件和 state 的 selected Judge 机械同步 Judge 绑定并原子替换。retry/recovery 才用 `--base-manifest attempts/report/<previous-failed>/report.json`，且新目标必须为空；无 base 且目标不存在、stale 值、终态/旧 attempt 或 marker 缺失都会拒绝。
2. `task_info.json.prior_art_cutoff_date` 是日期边界唯一权威值；builder 通过受控 state helper 写入/校验 `workflow_state.json` 的同值镜像。`search` 只能在该值已核验后启动，不能用当前日期或目标专利公开日兜底。
3. EPO CQL 必须使用英文和 OPS 支持的语法；prox 写作 `ta=foo prox/distance<=3 ta=bar`。
4. `screen.need_fulltext` 非空时，每篇 selected F 校验成功后立即启动对应 `compare`，不等待同轮其余 `fetch`；必须等待本轮全部 `fetch` / `compare` 汇合后才能创建下一轮。
5. `search_gap_exists` 由 selected screen/pscreen/compare 的未检索、缺失或部分确认特征驱动，不依赖单篇文献的 `confirmed_partial`；每组实际 gap 必须先登记 `gap_source_routes`，按特征来源倾向选择论文或专利，仍有缺口时切换后备来源。
6. 若 `paper` 无法调用 AMiner MCP，协调者不得自行 AMiner 兜底；应将论文轮标记为 `failed_mcp_unavailable`。
7. `judge` 不自行 OCR 或转换全文，只读取 state 明确选择且已通过 validator 的 `fetch` 全文 artifacts 和结果指针；每个 Compare task 必须通过 `source_fetch_task_key` 绑定候选 Fetch。
8. 最终必须同时输出 `report.json` 和有效的纯 Markdown `report.md`；每个 selected F 在 compare 中恰好出现一次，Compare 还必须按权利要求输出由必要 F 机械派生的 `claim_results`，全局匹配列表只能由其稳定去重派生；只有 `direct_quote` 可称为逐字原文，`faithful_summary` 必须标为忠实概括，报告不得改变 compare 状态或 judge 结论。
9. 论文 `novelty_search` 最多 3 轮、论文 `gap_search` 最多 2 轮；连续 2 轮无新增价值时受控终止。
10. 报告 attempt 登记 running marker 后，先用 `scripts/prepare_report_manifest.py --follow-up-context` 做无文件写入的门控发现，再由 coordinator 独立构建中英文建议并写入 base manifest；随后运行通常的 manifest 准备命令做校验/规范化，并把其返回的 payload 传给 `report`。发现阶段的空 suggestions 不可发布；user-instruction skip 单独不证明补充检索已运行。schema-2 报告必须含 `follow_up_search`，已完成的 schema-1 报告可继续读取。
11. 新案件使用 contract 6；专利和论文都终止后仍有实际目标时，只有 `search` 角色可启动一次 MiniMax 最后来源。网页候选必须经过 exact URL Fetch 和 Compare，失败类型与 zero result 分开记录。旧 contract 4/5 完成案件继续可读，只有恢复新的检索工作时才迁移；详见 [WebSearch 最后来源流程合同](.agents/skills/patent-workflow/references/web-search-fallback.md)。

提交前可运行静态合同校验（用于检查 Codex agent 声明、关键合同标记和旧 workspace 记录，不代替真实 provider/MCP 验收）：

```bash
python3 scripts/validate_workflow_contract.py
python3 scripts/validate_workflow_contract.py --workspace
```

完整调度契约以 `AGENTS.md`、`.codex/config.toml`、`.codex/agents/`、`.agents/skills/` 和 `docs/migration-map.md` 为准；Codex MCP server 注册只以项目配置为准，profile 仅提供 tool approval。
