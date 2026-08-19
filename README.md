# Autonomous Patent Review System（基于 OpenCode + OMO Slim 的自动化专利审查系统）

当前版本：v2.4.0（2026-08-12）

本项目是一个基于 **OpenCode + OMO Slim** 的多 subagent 专利审查流水线，支持专利与论文检索、全文获取、特征比对、新颖性/创造性判断、正式报告，以及对既有审查意见的回案答复。流程以不可变 attempt、selected pointer 和机器校验支持断点恢复，案卷材料可限定为仅本地处理。

## 核心能力

- **语义化 subagent**：协调者按职责调用 `feature`、`search`、`screen`、`fetch`、`compare`、`judge`、`report`、`paper` 和 `pscreen`。
- **按职责固定模型**：OpenCode 继续使用 CC Switch 管理的 OMO Slim 模型链；Codex 的 Luna 档角色固定为 `gpt-5.6-luna`，K3 档角色固定为 `grok-4.6`。Agent 层不切换 model ID；CC Switch 只在提供同一精确 model ID 的供应商之间 failover，仓库不保存 provider 或凭据。
- **可执行协调者配置**：主会话使用 `.opencode/oh-my-opencode-slim/orchestrator.md`，界面显示为 `coordinator`、内部名称为 `orchestrator`；根 `AGENTS.md` 只保留所有 agent 共享的不变量。
- **专用 Skill 隔离**：协调者按阶段加载 `patent-workflow`；`fetch` 只加载单文献 `fetch-document`，不把协调器状态机注入普通 subagent 上下文。
- **文件驱动断点恢复**：每个任务写入 `workspace/{publication_number}/`，协调者通过 `workflow_state.json` 和各 subagent 结果文件恢复进度。
- **明确初始化合同**：`fetch` 生成并选中目标正文和著录结果后，协调者运行 `python3 scripts/build_task_info.py --workspace-root "{workspace_root}"`，从 selected 全文原子创建含完整 claims、来源 SHA-256、`YYYYMMDD` 日期边界和 target Fetch 绑定的 `task_info.json`；helper/合同校验失败或 cutoff 未确认时停止检索。
- **严格 CDFA 轮次**：专利检索按 `search -> screen -> fetch -> compare` 完成；单篇 `fetch` 校验成功后立即启动该篇 `compare`，同轮任务可交错并发，全部汇合后再决定是否补检。
- **受约束的全文获取**：`fetch` 每个 attempt 只处理一篇文献；用户提供的本地 PDF 只走 PaddleOCR-VL 和一次 DeepSeek-OCR-2 备用，在线文献按 Google Patents、其他公开来源、EPO fallback 的顺序获取，永不调用 PatSnap，CN 公开号不调用 EPO 全文。结果由机器生成模板并在选中前校验，所有路径都必须定位于绝对 `workspace_root` 内。
- **按缺口动态选择来源**：Feature 的整体建议控制 novelty/default 顺序；gap search 根据当时实际缺失特征判断更可能出现于论文还是专利，首选来源仍有缺口时自动切换后备来源。
- **claim-only 检索输入**：Search 只把 Feature 的英文翻译、同义词和机器翻译变体作为 retrieval-only 召回素材；Compare/Judge 不把这些扩展当法律特征。
- **论文证据命名空间**：论文逻辑 ID 使用 `NPL:{external_doc_id}`，文件名使用 `NPL_{external_doc_id}`，避免与专利文献冲突。
- **外部文献接入**：若 `prior_art_literature.json` 存在，`judge` 会按 cutoff 和证据层级重新核验。
- **CF 法律边界**：Feature 的英文翻译/同义词仅供 Search 召回；Compare 的 `feature_text` 必须逐字等于 `claim_quote`，Judge 只读取已验证 Compare 和逐项 `claim_results`，不把多文献特征并集自动等同创造性结论。
- **轻量可读报告输出**：协调者保留机器可读 `report.json`；`report` agent 按权利要求和 necessary F 直接生成中文 Markdown，逐项展示结论、逐字原文、忠实概括和无可定位原文。协调者原样写入 `report.md`，通过纯 Markdown 校验后才选择该 report attempt。
- **回案答复**：可选分支在本地不可变导入前次通知书、申请人意见和权利要求，按需复用或重审既有 D1/D2，不改变普通审查结果，也不自动启动完整审查。

## Subagent 分工

| 当前名称 | 旧代号 | 模型 | 职责 |
| --- | --- | --- | --- |
| `feature` | Agent E | `opus` | 按原文锚点拆解权利要求并生成 retrieval-only 检索素材 |
| `search` | Agent C | `sonnet` | 设计并执行 EPO CQL 或 selected patent-gap 的 PatSnap 检索，输出检索结果 |
| `screen` | Agent D | `sonnet` | 摘要初筛，判断 `need_fulltext` / `optional_fulltext` / `not_relevant` |
| `fetch` | Agent F | `haiku` | 获取目标专利、候选专利、论文 DOI 或外部文献全文 |
| `compare` | Agent A | `opus` | 基于全文做逐特征比对和 A 确认 |
| `judge` | Agent B | `opus` | 终审新颖性/创造性，必要时请求公知常识证据 |
| `report` | — | `haiku` | 汇集 selected feature、compare 和 judge，直接生成最终中文 Markdown |
| `paper` | Agent G | `sonnet` | AMiner 论文检索并补 DOI / `abstract_slice` |
| `pscreen` | Agent H | `sonnet` | 只读论文 enriched log 做摘要初筛 |
| `amendment-review` | — | `opus` | 回案权利要求权威性、第 33 条、清楚性/支持性和实质修改门 |
| `reply-review` | — | `opus` | 判断申请人主张及证据复用路线，给出 final outcome |
| `reply` | — | `haiku` | 将 selected 结论写为正式回案 Markdown |

## 规则文件

| 文件 | 用途 |
| --- | --- |
| `AGENTS.md` | 所有 agent 共享的 workspace、attempt 与 selected-pointer 不变量 |
| `.opencode/oh-my-opencode-slim/` | OMO Slim 的 `orchestrator` 和 12 个专业 Agent 项目提示词 |
| `.claude/skills/patent-workflow/` | 协调者按需加载的 state、attempt、专利轮次和论文分支合同；普通 subagent 不继承 |
| `.claude/skills/fetch-document/` | `fetch` 按文献类型加载的单文献获取合同、结果模板和校验器 |
| `.claude/skills/patent-evidence-output/` | 外部现有技术、公知常识与最终报告的显式 reference 路由 |
| `.claude/skills/patent-evidence-output/references/external-prior-art.md` | 外部 `prior_art_literature.json` 接入和过期处理 |
| `.claude/skills/patent-evidence-output/references/common-knowledge.md` | 公知常识证据补强循环 |
| `.claude/skills/patent-evidence-output/references/report-output.md` | `report.json`、report agent 直接成文和证据展示要求 |

## 工作目录

每个任务使用独立目录：

```text
workspace/{publication_number}/
  task_info.json
  workflow_state.json
  attempts/{task_key_fs}/{attempt_id}/result.json
  attempts/{task_key_fs}/{attempt_id}/artifacts/*
  prior_art_literature.json
  report.json
  report.md
  reply_rounds/oa_NN_reply/input_manifests/<sha256>.json  # 可选，回案分支的不可变版本
```

每次 subagent 调用都是不可变 attempt；`workflow_state.json` 记录 selected attempt，重做或中断恢复必须创建新 attempt，不能覆盖旧结果。历史固定路径仅作为 legacy input。

Codex 以 `CODEX_HOME=/Users/longskyli/.codex-patent-cli codex --profile patent` 启动。每个角色始终使用其固定 model ID；供应商切换只由 CC Switch 对同一 model ID 完成。若运行时失败最终到达 coordinator，该 attempt 终止；后续重试必须创建新 attempt，并继续使用同一角色和同一 model ID。业务、validator、路径/hash/provenance 或 MCP/tool 失败不触发 provider failover。

## MCP 配置

默认专利主线需要 EPO，并以 PaddleOCR-VL 为主 OCR、DeepSeek-OCR-2 为本地备用 OCR；论文分支需要 AMiner 和 Anna's Archive。

| MCP | 用途 | 来源/运行方式 | 环境变量 |
| --- | --- | --- | --- |
| EPO OPS MCP | EPO OPS 检索、摘要、权利要求和配额查询 | Go 源码在 `mcp_servers_mac/epo-ops-mcp/`，由 `scripts/mcp_launcher.py` 启动 | `EPO_CLIENT_KEY`, `EPO_CLIENT_SECRET`; 文件工具另传 `workspace_root` |
| PaddleOCR-VL | PDF/扫描件 OCR 和布局提取 | Python 服务在 `mcp_servers_mac/paddleocr_direct/`，由 `scripts/mcp_launcher.py` 启动 | `PADDLEOCR_MCP_AISTUDIO_ACCESS_TOKEN`，或 `PADDLEOCR_SERVER_URL` + `PADDLEOCR_ACCESS_TOKEN`; 工具另传 `workspace_root` |
| DeepSeek-OCR-2 | PaddleOCR-VL 不可用时的本地 OCR | Python 服务在 `mcp_servers_mac/deepseek_ocr_lmstudio/`，调用 LM Studio 的 OpenAI 兼容接口 | `LMSTUDIO_OCR_BASE_URL`, `LMSTUDIO_OCR_MODEL_KEY` |
| AMiner MCP | 论文标题检索、DOI/摘要补齐 | Python 服务在 `mcp_servers_mac/aminer_mcp/`，论文分支条件触发 | `AMINER_API_KEY` 或 `AMINER_TOKEN` |
| Anna's Archive MCP | 按 DOI 下载 `pscreen` 放行论文全文 | 本仓库不提交平台二进制；由 `scripts/mcp_launcher.py` 注入调用者隔离的临时路径 | `ANNAS_SECRET_KEY`, `ANNAS_BASE_URL` |

### PatSnap Gap Search MCP（M2）

构建独立 Go stdio MCP：

```bash
go build -C /Users/longskyli/Desktop/Codex/patent/mcp_servers_mac/patsnap-search-mcp -o /Users/longskyli/Desktop/Codex/patent/mcp_servers_mac/patsnap-search-mcp/patsnap-search-mcp .
```

运行环境读取 `PATSNAP_API_KEY`、可选的 `PATSNAP_P002_CALL_CAP` 和工具参数 `workspace_root`。`workspace_root` 必须是调用者根下 `workspace/<case>/` 的绝对案件路径并含 `workflow_state.json`。API Key 唯一填写位置是 CC Switch / Claude 用户级 MCP JSON 中的 `patsnap-search-mcp.env.PATSNAP_API_KEY`；仓库 README、`.env` 和项目级 MCP 配置只保留占位符，不写入真实 key。

在 CC Switch 的用户级 MCP 中注册 stdio 服务（当前 checkout 可直接复制）：

```json
{
  "patsnap-search-mcp": {
    "type": "stdio",
    "command": "/opt/homebrew/bin/python3",
    "args": ["/Users/longskyli/Desktop/Codex/patent/scripts/mcp_launcher.py", "patsnap", "--", "/Users/longskyli/Desktop/Codex/patent/mcp_servers_mac/patsnap-search-mcp/patsnap-search-mcp"],
    "env": {
      "PATSNAP_API_KEY": "<user-managed-api-key>"
    }
  }
}
```

修改用户级 MCP JSON 后，必须在 CC Switch 对 `patsnap-search-mcp` 执行 Reload；没有 Reload 选项时重启 OpenCode/CC Switch。安全自检只启动本地二进制并请求 `initialize` / `tools/list`，不调用 provider：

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

本机 MCP 由 CC Switch 统一管理并同步到用户级 OpenCode 配置。仓库不得提交项目级 MCP 配置：同名配置会覆盖 CC Switch 设置，并可能把未展开的凭据占位符传给服务。本地二进制和私密 settings 仍被 `.gitignore` 忽略。公开示例请使用 `{publication_number}`、`{doc_id}` 等语义占位符。

### 检索边界（M5）

- 首轮、`novelty_search` 和 `common_knowledge_evidence` 固定使用 EPO；只有 `gap_search` 的 patent branch 才按中文 PatSnap → 英文 PatSnap → EPO fallback，论文优先 route 仍先走论文。
- PatSnap 技术内容只能使用 `TACD`；CPC/IPC 等分类和日期只能作辅助过滤。P002 live API 使用 `$W2` 连接声明的多词术语、使用 `$SEN` 连接特征组；多 feature query 的每组单独括号化，中文先行，中文查询不使用 wildcard。
- accepted PatSnap 路径才是：P002 的两种语言 calls 全部完成 → 独立 stdlib publication-number handoff → EPO `get_patent_abstracts` 内部分批 ≤100 → immutable v2 enriched log → Screen v3 → validator；无 accepted 或 error fallback 不生成 enriched log，改走 EPO v3。PatSnap 只保留 `search_patents`。
- 每个 `query_id` 默认上限 100；连续两次有效 `total > 100` probe 后才解锁 150。错误不计数也不 reset，`total=0` reset 为 100。

## 安装

依赖：

- OpenCode CLI 和 OMO Slim
- Python 3.10+ 和 `uv`
- Go 1.25+
- Git

初始化：

```bash
git clone https://github.com/lilongsky/patent.git
cd patent
```

在 CC Switch 的 MCP 管理中配置并启用 EPO、AMiner、Anna、PaddleOCR-VL 和 DeepSeek-OCR-2。全局 MCP 配置只保存静态启动命令和凭据，不保存当前 workspace；launcher 按 `CLAUDE_PROJECT_DIR`、显式 `MCP_CALLER_WORKSPACE_ROOT`、启动时原始 cwd 的顺序绑定调用者根，并仅在子进程中注入最终值。Agent 必须把 `./workspace/<case>` 解析成绝对 `workspace_root` 后传给文件工具。凭据只保存在 CC Switch 管理的用户级配置中。

首次使用或切换配置后运行 `opencode mcp list`。诊断结果不得出现缺失环境变量或冲突作用域；不得再以 project/local 作用域注册同名 MCP。

DeepSeek-OCR-2 MCP 与 PaddleOCR-VL 暴露相同的 `paddleocr_vl` 工具输入和输出契约，二者都必须接收绝对 `workspace_root`。其输出优先保留 LaTeX 公式和 HTML 表格，不保障普通图片解析。LM Studio 本地 API 服务只需启动一次；备用 MCP 不调用可能唤醒 GUI 的 `lms` daemon，只通过本地 REST 接口按需加载固定的 8bit 模型。MCP 不在每次 OCR 后停止服务或卸载模型；空闲模型回收由 LM Studio 的 Auto Unload 设置管理，以免连续页面反复加载或中断其他会话。

构建 EPO MCP：

```bash
cd mcp_servers_mac/epo-ops-mcp
go build -o epo-ops-mcp .
```

如启用论文分支，另行准备 Anna's Archive MCP 二进制并放到 settings 指定路径。

## 使用

在仓库根目录启动 OpenCode，并在界面选择 `coordinator`：

```bash
OPENCODE_EXPERIMENTAL_BACKGROUND_SUBAGENTS=true opencode
```

示例指令：

```text
启动专利分析流程，目标专利号为 {publication_number}，请严格按照 coordinator 工作流执行。
```

恢复中断任务：

```text
检查 workspace/{publication_number}/ 下的文件并继续断点恢复。
```

已有目录默认恢复，不会重新初始化。若明确要完整重跑，先确认没有 running attempt，再归档整个旧 run；helper 会保留全部历史文件并重建同名空 workspace：

```bash
python3 scripts/restart_task.py \
  --workspace-root "$PWD/workspace/{publication_number}" \
  --confirm-publication-number "{publication_number}"
```

旧 run 位于 `workspace/.history/{publication_number}/run_NNN/`。不得在原 state 中新增 `restart_epoch`，也不得手工覆盖 `task_info.json` 或删除历史 attempt。

若用户提供本地专利 PDF，先复制为 case 内不可变输入（论文人工全文改用 `--kind paper_fulltext`，其他外部文件用 `--kind external_document`）：

```bash
python3 scripts/prepare_manual_input.py \
  --workspace-root "$PWD/workspace/{publication_number}" \
  --kind patent_pdf --source "/absolute/path/to/document.pdf"
```

只把命令返回的 case-relative `input_file` / `sha256` 登记为 `local_pdf_path` / attempt input，且设置 `input_origin: "user_local_pdf"`；不得把原绝对路径交给 agent。该 attempt 只做本地文件校验和 OCR；若需改为在线获取，必须创建 `input_origin: "user_publication_id"` 且不含 `local_pdf_path` 的新 attempt。

若用户只给出要直接比对的专利公开号，不需要伪造 Search/Screen 结果；以 `input_origin: "user_publication_id"` 直接执行该篇 `fetch -> compare`，`batch_id` / `d_result_file` 均为 `null`。该直接证据不替代正常检索覆盖。Search/Screen 发现的普通候选必须使用 `input_origin: "screen_selected"` 和非空的两个来源字段。

若要加入外部非专利或网络检索结果，把文件写入：

```text
workspace/{publication_number}/prior_art_literature.json
```

协调者会在恢复、启动 `judge` 前和生成报告前重新计算该文件 SHA-256；内容变化会归档旧 `judge` 结果并重跑受影响的外部 `fetch`、`judge` 和报告步骤。

回案答复必须由用户明确指出所答复的通知书轮次（N > 1）和申请号。先用本地导入器校验及复制输入；下面仅为格式示例，实际路径必须是用户提供的原文件：

```bash
python3 scripts/prepare_reply_inputs.py \
  --workspace-root workspace/{publication_number} \
  --application-number {application_number} --notice-round 3 \
  --input previous_office_action=/absolute/path/to/previous-oa.pdf \
  --input applicant_statement=/absolute/path/to/statement.pdf \
  --input amended_claims=/absolute/path/to/amended-claims.pdf \
  --input original_publication=/absolute/path/to/original-publication.pdf
```

“本次未修改”改为传入 `unchanged_declaration`，并以 `--registered-current-claims` 和 `--registered-current-claims-sha256` 指定已 completed+selected 的 `case_document/current_claims` 正规化 Markdown；不得把任意案卷内文件标为 case_verified，也不得从通知书或原始申请回退重构。导入后由 coordinator 按 `reply-office-action.md` 路由。生成正文前必须运行：

```bash
python3 scripts/validate_reply_round.py --task workspace/{publication_number}
python3 scripts/validate_workflow_contract.py --task workspace/{publication_number}
```

`negative` 正式答复和 `overcome` 分析必须脱离内部 JSON、特征表和任务状态独立阅读：用完整技术语言说明申请人争点、权利要求或对比文件依据、组合或公知常识理由及实体结论。`mixed` 输出固定为待人工处理的 `.draft.md`，其中的 `【复核注：……】` 是草稿标记，不属于正式正文。

## 流程约束

1. 协调者只调度、维护 `workflow_state.json` 和生成机器可读 `report.json`，不替 subagent 完成专属判断或工具调用；`report` agent 返回完整 Markdown 后由协调者原样写入 `report.md`。
2. `task_info.json.prior_art_cutoff_date` 是日期边界唯一权威值；builder 通过受控 state helper 写入/校验 `workflow_state.json` 的同值镜像。`search` 只能在该值已核验后启动，不能用当前日期或目标专利公开日兜底。
3. EPO CQL 必须使用英文和 OPS 支持的语法；prox 写作 `ta=foo prox/distance<=3 ta=bar`。
4. `screen.need_fulltext` 非空时，每篇 selected F 校验成功后立即启动对应 `compare`，不等待同轮其余 `fetch`；必须等待本轮全部 `fetch` / `compare` 汇合后才能创建下一轮。
5. `search_gap_exists` 由 selected screen/pscreen/compare 的未检索、缺失或部分确认特征驱动，不依赖单篇文献的 `confirmed_partial`；每组实际 gap 必须先登记 `gap_source_routes`，按特征来源倾向选择论文或专利，仍有缺口时切换后备来源。
6. 若 `paper` 无法调用 AMiner MCP，协调者不得自行 AMiner 兜底；应将论文轮标记为 `failed_mcp_unavailable`。
7. `judge` 不自行 OCR 或转换全文，只读取 state 明确选择且已通过 validator 的 `fetch` 全文 artifacts 和结果指针；每个 Compare task 必须通过 `source_fetch_task_key` 绑定候选 Fetch。
8. 最终必须同时输出 `report.json` 和有效的纯 Markdown `report.md`；每个 selected F 在 compare 中恰好出现一次，Compare 还必须按权利要求输出由必要 F 机械派生的 `claim_results`，全局匹配列表只能由其稳定去重派生；只有 `direct_quote` 可称为逐字原文，`faithful_summary` 必须标为忠实概括，报告不得改变 compare 状态或 judge 结论。
9. 论文 `novelty_search` 最多 3 轮、论文 `gap_search` 最多 2 轮；连续 2 轮无新增价值时受控终止。

提交前可运行静态合同校验（用于检查 agent 声明、关键合同标记和旧 workspace 记录，不代替真实 OpenCode 入口验收）：

```bash
python3 scripts/validate_workflow_contract.py
python3 scripts/validate_workflow_contract.py --workspace
```

完整调度契约以 `AGENTS.md`、`.opencode/oh-my-opencode-slim/orchestrator.md`、`.claude/skills/` 和 `.claude/skills/patent-evidence-output/references/` 为准；迁移对应关系见 `docs/migration-map.md`。
