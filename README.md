# Autonomous Patent Review System（Codex / Claude Code / OpenCode 多宿主自动化专利审查系统）

当前版本：v2.4.0（2026-08-12）

本项目是一个兼容 **Codex custom agents**、**Claude Code** 与 **OpenCode + OMO Slim** 的多 subagent 专利审查流水线，支持专利与论文检索、全文获取、特征比对、新颖性/创造性判断、正式报告，以及对既有审查意见的回案答复。流程以不可变 attempt、selected pointer 和机器校验支持断点恢复，案卷材料可限定为仅本地处理。

## 核心能力

- **语义化 subagent**：协调者按职责调用 `feature`、`search`、`screen`、`fetch`、`compare`、`judge`、`report`、`paper` 和 `pscreen`。
- **按职责固定路由**：每个 Codex 角色固定请求 `patent.<role>` LiteLLM 别名；别名是稳定业务合同，LiteLLM 按数据库顺序执行有意设计的跨模型、跨供应商降级。Agent 不替换角色别名，仓库不保存 provider 凭据。
- **兼容宿主路由**：Claude Code 使用 `.claude/agents/*.md`；OpenCode 的模型链、provider 和推理档位由 CC Switch 管理的用户级 OMO Slim 档案控制。仓库不提交项目级 provider 配置。
- **多宿主协调者配置**：Codex 使用 `.codex/agents/coordinator.toml`；Claude Code 使用 `.claude/agents/coordinator.md` 与根 `CLAUDE.md`；OpenCode 使用 `.opencode/oh-my-opencode-slim/orchestrator.md` 与根 `AGENTS.md`。
- **专用 Skill 隔离**：协调者按阶段加载 `patent-workflow`；`fetch` 只加载单文献 `fetch-document`，不把协调器状态机注入普通 subagent 上下文。
- **文件驱动断点恢复**：每个任务写入任务消息提供的绝对 `workspace_root`，协调者通过 `workflow_state.json` 和各 subagent 结果文件恢复进度。
- **明确初始化合同**：`fetch` 生成并选中目标正文和著录结果后，协调者运行 `python3 scripts/build_task_info.py --workspace-root "{workspace_root}"`，从 selected 全文原子创建含完整 claims、来源 SHA-256、`YYYYMMDD` 日期边界和 target Fetch 绑定的 `task_info.json`；helper/合同校验失败或 cutoff 未确认时停止检索。
- **严格 CDFA 轮次**：专利检索按 `search -> screen -> fetch -> compare` 完成；单篇 `fetch` 校验成功后立即启动该篇 `compare`，同轮任务可交错并发，全部汇合后再决定是否补检。
- **受约束的全文获取**：`fetch` 每个 attempt 只处理一篇文献；用户提供的本地 PDF 只走 PaddleOCR-VL 和一次 DeepSeek-OCR-2 备用，在线文献按 Google Patents、其他公开来源、EPO fallback 的顺序获取，永不调用 PatSnap，CN 公开号不调用 EPO 全文。结果由机器生成模板并在选中前校验，所有路径都必须定位于绝对 `workspace_root` 内。
- **按缺口动态选择来源**：Feature 的整体建议控制 novelty/default 顺序；gap search 根据当时实际缺失特征判断更可能出现于论文还是专利，首选来源仍有缺口时自动切换后备来源。
- **claim-only 检索输入**：Search 只把 Feature 的英文翻译、同义词和机器翻译变体作为 retrieval-only 召回素材；Compare/Judge 不把这些扩展当法律特征。
- **论文证据命名空间**：论文逻辑 ID 使用 `NPL:{external_doc_id}`，文件名使用 `NPL_{external_doc_id}`，避免与专利文献冲突。
- **外部文献接入**：若 `prior_art_literature.json` 存在，`judge` 会按 cutoff 和证据层级重新核验。
- **CF 法律边界**：Feature 的英文翻译/同义词仅供 Search 召回；Compare 的 `feature_text` 必须逐字等于 `claim_quote`，Judge 只读取已验证 Compare 和逐项 `claim_results`，不把多文献特征并集自动等同创造性结论。
- **轻量可读报告输出**：`report` agent 按权利要求和 necessary F 在案件级 attempt 内直接生成中文 Markdown，逐项展示结论、逐字原文、忠实概括和无可定位原文；协调者校验 attempt-local draft、`report.json`/evidence manifest 和 selected Judge 后，原子发布根 `report.md` / `report.json`，再选择该 report attempt。
- **最终报告后续检索建议**：协调者依据 selected claim-only Feature、Compare、Judge 和已完成的检索状态，使用固定的 `report.json.follow_up_search` 接口准备可选人工线索，再将同一 payload 传给 `report`；`report` 只在 `required=true` 时于检索历史后按目的展示中英文表达式，不自动执行建议。终局驳回或仅剩公知常识时省略；非驳回且没有可用 Compare（由 selected Judge 的 `no_prior_art`、逐项 `compare_doc_ids` 与 selected 输出共同确定，含 provisional/null 结论）时触发，普通技术缺口在补充检索后仍未填补时也触发；平行方法/装置/系统/载体项沿用现有 Feature 检索范围。
- **回案答复**：可选分支在本地不可变导入前次通知书、申请人意见和权利要求，按需复用或重审既有 D1/D2，不改变普通审查结果，也不自动启动完整审查。
- **主动补正一期**：独立于 `reply_rounds` 接收成对公开文本 PDF 与完整修改后权利要求；公开文本提供著录信息/说明书依据，修改后 claims 是主链唯一权利要求依据。输入、attempt、selected pointer 均按 SHA-256 绑定；一期明确记录 `article_33.status = "not_reviewed"`，不作超范围判断。

## 网页候选兜底（contract 6）

专利与论文均已结束、全文获取和比对已汇合且仍有实际目标时，Search 才运行一次 MiniMax 网页候选检索。网页摘要只作线索；经过精确 URL Fetch、身份/公开日/完整正文核验后才能进入 Compare。成功零结果与 provider/transport/service failure 分别记录，历史 contract 4/5 保持可读。

Claude Code、Codex 和 OpenCode 共用适配器、状态合同与验证器；各宿主自行注册 MCP 并允许 Search 调用，接入方法见 [MiniMax 跨宿主说明](docs/minimax-websearch-integration.md)。本次不改宿主模型、启动配置或 PatSnap 策略。

## Subagent 分工

| 当前 Codex 角色 | LiteLLM 路由别名 | 职责 |
| --- | --- | --- |
| `coordinator` | `patent.coordinator` | 调度、状态控制、断点恢复和最终报告 |
| `feature` | `patent.feature` | 按原文锚点拆解权利要求并生成 retrieval-only 检索素材 |
| `search` | `patent.search` | 设计并执行 EPO CQL 或 selected patent-gap 的 PatSnap 检索，输出检索结果 |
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

Claude Code 与 OpenCode 使用相同的角色名称和职责边界；各自的模型与工具声明保留在对应宿主目录。

## 规则文件

| 文件 | 用途 |
| --- | --- |
| `CLAUDE.md` | Claude Code 共享的 workspace、attempt 与 selected-pointer 不变量 |
| `.claude/agents/` | Claude Code 的 coordinator 和 12 个专业 Agent 配置 |
| `.claude/rules/` | Claude Code 路径自动加载的外部证据、公知常识与报告规则 |
| `AGENTS.md` | 所有 agent 共享的 workspace、attempt 与 selected-pointer 不变量 |
| `.codex/agents/` | coordinator 与 12 个专业 Codex custom agent 的自包含业务合同 |
| `.agents/skills/patent-workflow/` | 协调者按需加载的 state、attempt、专利轮次和论文分支合同；普通 subagent 不继承 |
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

Codex 以 `CODEX_HOME=$HOME/.codex-patent-cli codex --profile patent` 启动。每个角色始终请求自己的 `patent.<role>` 别名；LiteLLM 在别名内部按数据库顺序执行跨模型、跨供应商降级。Codex MCP 只由仓库内 `.codex/config.toml` 管理，CC Switch 中所有 Codex MCP 开关必须保持关闭。若路由最终失败并返回 coordinator，该 attempt 终止；后续重试必须创建新 attempt，并继续使用同一角色别名。业务、validator、路径/hash/provenance 或 MCP/tool 失败不触发模型路由降级。

## MCP 配置

默认专利主线需要 EPO 和 PatSnap，并以 PaddleOCR-VL 为主 OCR、保留历史名称 `DeepSeek-OCR-2` 的本地 PaddleOCR-VL/LM Studio 服务为备用 OCR；论文分支需要 AMiner 和 Anna's Archive。这 6 个服务登记在 `.codex/config.toml`。真实凭据只放在被 Git 忽略的 `.codex/mcp.local.env`，首次配置时复制 `.codex/mcp.local.env.example` 并执行 `chmod 600 .codex/mcp.local.env`。

| MCP | 用途 | 来源/运行方式 | 环境变量 |
| --- | --- | --- | --- |
| EPO OPS MCP | EPO OPS 检索、摘要、权利要求和配额查询 | Go 源码在 `mcp_servers_mac/epo-ops-mcp/`，由 `scripts/mcp_launcher.py` 启动 | `EPO_CLIENT_KEY`, `EPO_CLIENT_SECRET`; 文件工具另传 `workspace_root` |
| PaddleOCR-VL | PDF/扫描件 OCR 和布局提取 | Python 服务在 `mcp_servers_mac/paddleocr_direct/`，由 `scripts/mcp_launcher.py` 启动 | `PADDLEOCR_MCP_AISTUDIO_ACCESS_TOKEN`，或 `PADDLEOCR_SERVER_URL` + `PADDLEOCR_ACCESS_TOKEN`; 工具另传 `workspace_root` |
| DeepSeek-OCR-2 | PaddleOCR-VL 不可用时的本地 OCR（MCP 历史名称保持不变） | Python 服务在 `mcp_servers_mac/deepseek_ocr_lmstudio/`，调用 LM Studio 的 OpenAI 兼容接口；默认模型为 `paddleocr-vl-1.6-mlx` | `LMSTUDIO_OCR_BASE_URL`, `LMSTUDIO_OCR_MODEL_KEY`, `LMSTUDIO_OCR_CONTEXT_LENGTH` |
| AMiner MCP | 论文标题检索、DOI/摘要补齐 | Python 服务在 `mcp_servers_mac/aminer_mcp/`，论文分支条件触发 | `AMINER_API_KEY` 或 `AMINER_TOKEN` |
| Anna's Archive MCP | 按 DOI 下载 `pscreen` 放行论文全文 | 本仓库不提交平台二进制；由 `scripts/mcp_launcher.py` 注入调用者隔离的临时路径 | `ANNAS_SECRET_KEY`, `ANNAS_BASE_URL` |

### PatSnap Gap Search MCP（M2）

构建独立 Go stdio MCP：

```bash
go build -C "$PWD/mcp_servers_mac/patsnap-search-mcp" -o "$PWD/mcp_servers_mac/patsnap-search-mcp/patsnap-search-mcp" .
```

运行环境读取 `PATSNAP_API_KEY`、可选的 `PATSNAP_P002_CALL_CAP` 和工具参数 `workspace_root`。`workspace_root` 必须是调用者根下 `workspace/<case>/` 的绝对案件路径并含 `workflow_state.json`。Codex 从被忽略的 `.codex/mcp.local.env` 加载 API Key；Claude Code 与 OpenCode 从 CC Switch 管理的用户级 MCP 配置加载。仓库 README 和已提交配置只保留占位符。

Claude Code / OpenCode 可在 CC Switch 的用户级 MCP 中注册 stdio 服务：

```json
{
  "patsnap-search-mcp": {
    "type": "stdio",
    "command": "/opt/homebrew/bin/python3",
    "args": ["/absolute/path/to/patent/scripts/mcp_launcher.py", "patsnap", "--", "/absolute/path/to/patent/mcp_servers_mac/patsnap-search-mcp/patsnap-search-mcp"],
    "env": {
      "PATSNAP_API_KEY": "<user-managed-api-key>"
    }
  }
}
```

修改宿主 MCP 配置或本地环境文件后，重启对应会话。安全自检只启动本地二进制并请求 `initialize` / `tools/list`，不调用 provider：

```bash
test -x "$PWD/mcp_servers_mac/patsnap-search-mcp/patsnap-search-mcp"
test -d "$PWD/workspace"
python3 - <<'PY'
import json
import os
import subprocess
from pathlib import Path

root = Path.cwd().resolve()
binary = str(root / "mcp_servers_mac/patsnap-search-mcp/patsnap-search-mcp")
env = {**os.environ, "PATSNAP_API_KEY": "offline-placeholder", "MCP_CALLER_WORKSPACE_ROOT": str(root)}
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

Codex MCP 的 server command/args/env/path 只由仓库内 `.codex/config.toml` 管理；`.codex-cli/patent.config.toml` 仅提供 profile、agent 注册和 tool approval。Codex 的真实凭据位于被忽略且权限为 `600` 的 `.codex/mcp.local.env`，CC Switch 中所有 Codex MCP 开关保持关闭。Claude Code 与 OpenCode 的本机 MCP 由 CC Switch 用户级配置管理，不提交项目级同名配置。公开示例使用 `{publication_number}`、`{doc_id}` 等语义占位符。

### 检索边界（M5）

- 首轮、`novelty_search` 和 `common_knowledge_evidence` 固定使用 EPO；只有 `gap_search` 的 patent branch 才按中文 PatSnap → 英文 PatSnap → EPO fallback，论文优先 route 仍先走论文。
- PatSnap 技术内容只能使用 `TACD`；CPC/IPC 等分类和日期只能作辅助过滤。P002 live API 使用 `$W2` 连接声明的多词术语、使用 `$SEN` 连接特征组；多 feature query 的每组单独括号化，中文先行，中文查询不使用 wildcard。
- accepted PatSnap 路径才是：P002 的两种语言 calls 全部完成 → 独立 stdlib publication-number handoff → EPO `get_patent_abstracts` 内部分批 ≤100 → immutable v2 enriched log → Screen v3 → validator；无 accepted 或 error fallback 不生成 enriched log，改走 EPO v3。PatSnap 只保留 `search_patents`。
- 每个 `query_id` 默认上限 100；连续两次有效 `total > 100` probe 后才解锁 150。错误不计数也不 reset，`total=0` reset 为 100。

## 安装

依赖：

- Codex CLI
- Claude Code CLI 和/或 OpenCode CLI + OMO Slim（按所用兼容宿主安装）
- Python 3.10+ 和 `uv`
- Go 1.25+
- Git

初始化：

```bash
git clone https://github.com/lilongsky/patent.git
cd patent
```

Codex 用户复制 `.codex/mcp.local.env.example` 为 `.codex/mcp.local.env`，填入 6 个 MCP 所需凭据并设置权限为 `600`；随后在 Codex 会话中核对 MCP 工具清单，且保持 CC Switch 的 Codex MCP 开关关闭。Claude Code / OpenCode 用户在 CC Switch 的 MCP 管理中配置同一组服务，并分别运行 `claude mcp list` 或 `opencode mcp list` 核对。所有宿主都必须把任务消息中的案件目录解析为绝对 `workspace_root` 后传给文件工具。

DeepSeek-OCR-2 MCP 与 PaddleOCR-VL 暴露相同的 `paddleocr_vl` 工具输入和输出契约，二者都必须接收绝对 `workspace_root`。其输出优先保留 LaTeX 公式和 HTML 表格，不保障普通图片解析。LM Studio API 不可达时，备用 MCP 先用 LM Studio 0.4.21+2 支持的 `lms server start --port ... --bind 127.0.0.1` 启动本地服务；CLI 不可用时再尝试打开已安装的 LM Studio 应用，并轮询 API 就绪。默认上下文为 16384（可用 `LMSTUDIO_OCR_CONTEXT_LENGTH` 调整），`max_tokens` 保持 4096。已加载的目标模型实例直接复用；只有本次 MCP 自己加载的实例才在整份 OCR 完成后卸载，绝不卸载预先加载的实例。

构建 EPO MCP：

```bash
cd mcp_servers_mac/epo-ops-mcp
go build -o epo-ops-mcp .
```

如启用论文分支，另行准备 Anna's Archive MCP 二进制并放到 settings 指定路径。

## 使用

在仓库根目录选择任一宿主启动 `coordinator`：

```bash
# Codex
CODEX_HOME=$HOME/.codex-patent-cli codex --profile patent

# Claude Code
claude --agent coordinator --effort high

# OpenCode + OMO Slim
OPENCODE_EXPERIMENTAL_BACKGROUND_SUBAGENTS=true opencode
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

若用户提供本地专利 PDF，先复制为 case 内不可变输入（论文人工全文改用 `--kind paper_fulltext`，外部现有技术用 `--kind external_document`，不作为现有技术的审查辅助材料用 `--kind review_support_document`）：

```bash
python3 scripts/prepare_manual_input.py \
  --workspace-root "/absolute/path/to/workspace_root" \
  --kind patent_pdf --source "/absolute/path/to/document.pdf"
```

只把命令返回的 case-relative `input_file` / `sha256` 登记为 `local_pdf_path` / attempt input，且设置 `input_origin: "user_local_pdf"`；不得把原绝对路径交给 agent。该 attempt 只做本地文件校验和 OCR；若结果是 claims-only、身份不完整但同案已有可靠 selected target，则按上面的主动补正配对入口重新登记为 `amended_claims`，不得把它继续当作 public PDF。若需改为在线获取，必须创建 `input_origin: "user_publication_id"` 且不含 `local_pdf_path` 的新 attempt。

若用户只给出要直接比对的专利公开号，不需要伪造 Search/Screen 结果；以 `input_origin: "user_publication_id"` 直接执行该篇 `fetch -> compare`，`batch_id` / `d_result_file` 均为 `null`。该直接证据不替代正常检索覆盖。Search/Screen 发现的普通候选必须使用 `input_origin: "screen_selected"` 和非空的两个来源字段。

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

“本次未修改”改为传入 `unchanged_declaration`，并以 `--registered-current-claims` 和 `--registered-current-claims-sha256` 指定已 completed+selected 的 `case_document/current_claims` 正规化 Markdown；不得把任意案卷内文件标为 case_verified，也不得从通知书或原始申请回退重构。导入后由 coordinator 按 `reply-office-action.md` 路由。生成正文前必须运行：

```bash
python3 scripts/validate_reply_round.py --task "/absolute/path/to/workspace_root"
python3 scripts/validate_workflow_contract.py --task "/absolute/path/to/workspace_root"
```

`negative` 正式答复和 `overcome` 分析必须脱离内部 JSON、特征表和任务状态独立阅读：用完整技术语言说明申请人争点、权利要求或对比文件依据、组合或公知常识理由及实体结论。`mixed` 输出固定为待人工处理的 `.draft.md`，其中的 `【复核注：……】` 是草稿标记，不属于正式正文。

## 流程约束

1. 协调者只调度、维护 `workflow_state.json` 和生成机器可读 `report.json`，不替 subagent 完成专属判断或工具调用；`report` agent 只写 attempt-local `report.md`，协调者校验 Markdown、manifest 和 selected Judge 后原子发布根 `report.md` / `report.json`。
2. `task_info.json.prior_art_cutoff_date` 是日期边界唯一权威值；builder 通过受控 state helper 写入/校验 `workflow_state.json` 的同值镜像。`search` 只能在该值已核验后启动，不能用当前日期或目标专利公开日兜底。
3. EPO CQL 必须使用英文和 OPS 支持的语法；prox 写作 `ta=foo prox/distance<=3 ta=bar`。
4. `screen.need_fulltext` 非空时，每篇 selected F 校验成功后立即启动对应 `compare`，不等待同轮其余 `fetch`；必须等待本轮全部 `fetch` / `compare` 汇合后才能创建下一轮。
5. `search_gap_exists` 由 selected screen/pscreen/compare 的未检索、缺失或部分确认特征驱动，不依赖单篇文献的 `confirmed_partial`；每组实际 gap 必须先登记 `gap_source_routes`，按特征来源倾向选择论文或专利，仍有缺口时切换后备来源。
6. 若 `paper` 无法调用 AMiner MCP，协调者不得自行 AMiner 兜底；应将论文轮标记为 `failed_mcp_unavailable`。
7. `judge` 不自行 OCR 或转换全文，只读取 state 明确选择且已通过 validator 的 `fetch` 全文 artifacts 和结果指针；每个 Compare task 必须通过 `source_fetch_task_key` 绑定候选 Fetch。
8. 最终必须同时输出 `report.json` 和有效的纯 Markdown `report.md`；每个 selected F 在 compare 中恰好出现一次，Compare 还必须按权利要求输出由必要 F 机械派生的 `claim_results`，全局匹配列表只能由其稳定去重派生；只有 `direct_quote` 可称为逐字原文，`faithful_summary` 必须标为忠实概括，报告不得改变 compare 状态或 judge 结论。
9. 论文 `novelty_search` 最多 3 轮、论文 `gap_search` 最多 2 轮；连续 2 轮无新增价值时受控终止。

10. 报告 attempt 登记 running marker 后，先用 `scripts/prepare_report_manifest.py --follow-up-context` 做无文件写入的门控发现，再由 coordinator 独立构建中英文建议并写入 base manifest；随后运行通常的 manifest 准备命令做校验/规范化，并把其返回的 payload 传给 `report`。发现阶段的空 suggestions 不可发布；user-instruction skip 单独不证明补充检索已运行。schema-2 报告必须含 `follow_up_search`，已完成的 schema-1 报告可继续读取。

报告准备、门控和校验均为 Python 标准库脚本；Claude Code、Codex 和 OpenCode 使用同一 `follow_up_search` 接口及报告模板，宿主各自的模型、工具和正文交付方式由原配置管理。

提交前可运行静态合同校验（用于检查 Codex agent 声明、关键合同标记和旧 workspace 记录，不代替真实 provider/MCP 验收）：

```bash
python3 scripts/validate_workflow_contract.py
python3 scripts/validate_workflow_contract.py --workspace
```

完整调度契约以 `AGENTS.md`、`.codex/config.toml`、`.codex/agents/`、`.agents/skills/` 和 `docs/migration-map.md` 为准；Codex MCP server 注册只以项目配置为准，profile 仅提供 tool approval。

## License & Commercial Use

本项目（`main` 与 `runtime/claudecode` 分支）在 **[PolyForm Noncommercial License 1.0.0](LICENSE)** 下提供非商业用途免费使用，详见 [LICENSE](LICENSE)。

商业授权请联系作者 Changtian Li (@lilongsky)：

- GitHub 主页：https://github.com/lilongsky
- 授权咨询：请在项目仓库提交标题带有 `[Commercial License]` 的 Issue（https://github.com/lilongsky/patent/issues），或通过作者 GitHub 主页提供的联系方式直接联系。

第三方项目与依赖声明见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。其中 `annas-mcp` 为可选外部二进制组件，**未随本仓库打包分发**；若用户自行安装或启用，须自行确保遵守所有适用法律法规及第三方服务条款。
