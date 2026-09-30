# MiniMax WebSearch 最后来源

## Version boundary

The detailed `web_search_loops` / `web_search_rounds` state shape and legacy helper sequence in this reference describe the separately routed contract-6 Web fallback. Do not use those state mutations or attempt helpers for a v7 root-review case. The v7 Web entry is the `workflow_v7_web.py` adapter through [Coordinator Actions v7](coordinator-actions-v7.md): it registers a Web-specific round with `retrieval_contract_version: 1`, dispatches a Search attempt with `contract_version: 7`, and records raw Web receipts against the exact attempt. The business requirement that Web output is only a candidate lead still applies; only a selected, hash-bound URL candidate can proceed to Fetch. Follow the v7 adapter's recorded source order and retry policy rather than inferring them from this contract-6 state model.

For v7, an exact checked `end_prelaunch_execution` receipt permits a fresh execution ID on the same running Web round with its frozen inputs and strategy unchanged, no live/downstream work, and available retry/attempt/provider budgets. Preserve the interrupted attempt and its proof. A native interruption or genuine provider failure cannot use this no-launch exception; typed failed Web closure retains the existing changed-strategy/new-round policy and final readiness checks.

本文件是 contract 6 的网页候选来源合同。它只描述 `search` 角色使用
`mcp__minimax__web_search` 的最后检索来源；专利、论文、Fetch、Compare、Judge
和 Report 的主体合同仍分别见相应 reference。MiniMax 不加入
`search_source_priority` 的 `paper` / `patent` 二元顺序，也不替代 EPO 或论文分支。

## 适用范围和来源顺序

- 专利和论文仍按 `search_source_priority` 规定的顺序执行。两类来源尚未到达
  受控终态时，不得启动 WebSearch。
- 只有两类来源都已终止，且选定结果仍显示实际检索目标未满足时，协调者才可为
  `novelty_search` 或某个 `gap_search` route 登记一次 WebSearch round。已有完整覆盖
  的来源足以关闭该来源的 WebSearch，state 应写 `web: "not_needed"`，不得为了“再搜一遍”启动网页来源。
- WebSearch 不是新的专利轮次。它只返回网页候选线索；网页候选必须先进入现有
  `external_document` Fetch，再由 Compare 使用已获取的完整文本。标题、URL、snippet
  和网页摘要本身不证明公开日、权利要求特征、D1/D2、公知常识或法律结论。
- WebSearch 启动前不得有运行中的 Fetch/Compare attempt，也不得绕过
  `manual_fulltext` blocked barrier。WebSearch round 终止后，针对已接受候选的精确
  Fetch/Compare 可以运行；Judge/Report 必须等这些下游任务全部终止。

## Contract 6 state 和兼容迁移

新案件初始化为 `schema_version: 3`、`contract_version: 6`，并写入独立的
`web_search_loops` 和 `web_search_rounds`。最小形状如下；`provider_error`、
`outcome` 和 `termination_reason` 在尚未开始时可以为 `null`：

```json
{
  "web_search_loops": {
    "novelty_search": {
      "status": "not_started",
      "round_id": null,
      "provider_status": null,
      "provider_error": null,
      "outcome": null,
      "termination_reason": null
    }
  },
  "web_search_rounds": {},
  "gap_source_routes": {}
}
```

Contract 6 的每个 `gap_source_routes[route_id].source_progress` 必须恰好包含
`paper`、`patent`、`web` 三个来源。`web_round_id` 只在 `web` 已经
`running`、`completed`、`failed` 或 `blocked` 时出现。Novelty 的 web loop 与
gap route 的 web progress 分开记录；两者不能共享 round 或 pointer。

每个 gap route 的 `target_feature_ids` 是冻结的法律检索目标。协调者在选定新的
Fetch/Compare 后维护可选的 `remaining_feature_ids`，它只能是该冻结集合的明确子集：

- 有合法 `remaining_feature_ids` 时，WebSearch 只接收该非空子集；空数组表示该
  route 已无实际目标。
- 字段缺失时，仍使用原 `target_feature_ids`，不得从 Search、Screen、摘要或目录扫描
  推断已覆盖的特征。
- 字段非法时必须让当前契约失败或保留完整冻结集合继续校验；不能把非法字段当作
  “已覆盖”。
- 第二来源覆盖全部目标时，可将 `remaining_feature_ids` 写为 `[]`，route 写
  `completion_reason: "both_sources_terminated"`、`web: "not_needed"`。若仍有目标，
  `both_sources_terminated` 不能掩盖尚未启动的 WebSearch；应先运行一次网页 round。
  Web round 终止后，route 才能用 `all_sources_terminated` 完成；优先来源已覆盖时使用
  `covered_by_preferred_source` 并将网页来源设为 `not_needed`。

已有 contract 4/5 的已完成、已跳过或仅供历史读取案件继续可读，不因新增网页合同
批量重写。只有恢复案件确实需要新的检索工作（包括新的 WebSearch round）时，才在
原子 state 交易中升级到 contract 6，初始化 web loop/round 字段和每个当前 route 的
`web` progress；旧 round、attempt、结果文件和 marker 保持不可变。没有新的检索工作
时不为历史案件补造 web round。

## 启动门和 capability gate

WebSearch task 必须登记为 `agent: "search"`，并使用
`search_source: "web"`（`"web_search"` 仅作为兼容别名）。Novelty task key 为
`web_search:novelty_search`；每个 gap route 使用唯一的
`web_search:gap_search:{gap_route_id}` task key，不能让多个 route 共享一个 task key，
后者的 round 必须带非空 `gap_route_id`。每个 novelty goal 或 gap route 最多一次网页 round；
新的尝试必须创建新的不可变 attempt，不能覆盖已发布结果。

在启动 `search` agent 前，coordinator 先只做登记、路径和 attempt 的 dispatch 检查，
不要把 coordinator 自己禁用的 MiniMax 填入其 `--available-tool`。`search` 子角色进入
自身运行上下文后，必须以该上下文实际可见的工具清单做只读 capability preflight：

```sh
python3 scripts/prepare_agent_dispatch.py \
  --state "{workspace_root}/workflow_state.json" \
  --workspace-root "{workspace_root}" \
  --task-key "{task_key}" \
  --attempt-id "{attempt_id}" \
  --required-tool "mcp__minimax__web_search" \
  --available-tool "<search role context tool>" \
  --no-record-capability
```

`<search role context tool>` 必须替换为该 Search 实例真实看到的工具名，不能凭配置
猜测，也不能由 coordinator 冒充可用能力。运行时若把 MiniMax 显示为
`mcp__minimax.web_search`，dispatch helper 只将这个明确登记的显示名映射到合同 ID
`mcp__minimax__web_search`；其他 dotted 名称不会被通用拆分或视为可用。返回 envelope
保留原始 `available_tools` 显示名，`required_tools` 和 `missing_tools` 始终使用合同 ID。
`--no-record-capability` 保证该只读门不修改 state；返回 `status: "ready"` 才可调用 MCP。缺失工具时 Search 将
`capability_unavailable` 和缺失工具返回 coordinator，由 coordinator 按现有 state
helper 记录 `barriers.capability_unavailable` 并保留 running checkpoint，不能改成
zero result、虚构 provider error 或重开案件。只有 `search` 角色打开 repo-local
MiniMax MCP；coordinator 和其他角色不直接调用它，hosted `web_search` 继续禁用，
PatSnap 继续禁用。

Search agent 先在登记的 attempt 下生成 `result.preflight.json`，再用现有 Search
专用校验/发布入口。两个命令必须使用同一个 draft 路径：

```sh
python3 scripts/validate_workflow_contract.py \
  --task "{workspace_root}" \
  --search-attempt-draft "{absolute_attempt_dir}/result.preflight.json"
python3 scripts/validate_workflow_contract.py \
  --task "{workspace_root}" \
  --publish-search-attempt-draft "{absolute_attempt_dir}/result.preflight.json"
```

正式 `result.json` 只能由发布门安装到登记的 `output_file`；coordinator 随后登记
真实 SHA、终态和 selected pointer。WebSearch 不使用其它 root JSON 的
`prepare_agent_result.py --publish` 入口，也不把 preflight 文件登记为 artifact 或
证据。

## WebSearch round/result

一个 WebSearch round 的状态使用 `running`、`completed`、`failed` 或 `blocked`；
`not_needed` 只属于 loop 或 route progress。round 至少包含：

```json
{
  "source": "web",
  "search_goal": "novelty_search",
  "retrieval_contract_version": 1,
  "web_search_task_key": "web_search:novelty_search",
  "gap_route_id": null,
  "target_feature_ids": ["F2"],
  "result_file": "attempts/web_search/attempt_001/result.json",
  "status": "completed"
}
```

正式 result 的必备顶层字段为：

```json
{
  "retrieval_contract_version": 1,
  "task_key": "web_search:novelty_search",
  "attempt_id": "attempt_001",
  "round_id": "web_round_001",
  "source": "web",
  "search_goal": "novelty_search",
  "gap_route_id": null,
  "retrieval_target_feature_ids": ["F2"],
  "prior_art_cutoff_date": "20240201",
  "provider": "minimax",
  "tool": "mcp__minimax__web_search",
  "provider_status": "success",
  "status": "completed",
  "outcome": "accepted",
  "queries": []
}
```

`retrieval_target_feature_ids` 必须是 selected claim-only Feature 的唯一非空 ID
数组；gap round 还必须是 route 当前 remaining subset 的子集。`prior_art_cutoff_date`
必须是 `YYYYMMDD`，并与 state 和 selected `task_info.json` 一致。Novelty result 的
`gap_route_id` 必须为 `null`；gap result 必须绑定对应 route。

`queries` 有 1 至 6 项，每项必须有唯一 `query_id`、非空 `query`、`status`、
`outcome`、attempt-relative `receipt_file`、`receipt_sha256` 和 `candidates` 数组。
每个 candidate 只投影 receipt 的 `title`、`url`、`snippet`、`published_at`，并带唯一
`candidate_id`；`classification` 只能保留候选线索分类，`evidence_level` 只能是
摘要/候选级别，不能写 `verified` 或任何 claim/evidence/legal 字段。

查询执行规则是：成功的 `zero_results` 可以继续下一个 query；第一个
`accepted` query 立即停止该 round 并交给精确 Fetch；任何 typed failure 立即停止。
最多执行 6 个 query。最终 result 不使用 mixed 成功/失败结构：成功 result 的所有
query 都是成功且 `provider_status: "success"`，有候选时为 `accepted`、空候选时为
`zero_results`；失败 result 使用 `provider_status: "error"`、`status: "failed"`
或受控 `blocked`，保留 typed failure 且不暴露候选。先有 zero 后发生失败时，最终
result 仍是失败 result，不能将失败伪装成 zero 或把此前候选拼进失败结果。

### Outcome 枚举

| outcome | provider_status | 含义和终态 |
| --- | --- | --- |
| `accepted` | `success` | provider 返回一个或多个可解析网页候选，result 为 `completed` |
| `zero_results` | `success` | provider 成功且 `organic` 为 `[]`，result 为 `completed` |
| `provider_failure` | `error` | MiniMax HTTP/API/鉴权/配额等提供商失败；result 为 `failed` 或 `blocked` |
| `transport_failure` | `error` | 网络、DNS、连接或超时失败；result 为 `failed` 或 `blocked` |
| `service_failure` | `error` | 本地配置、参数、路径或响应结构无法由 adapter 使用；result 为 `failed` 或 `blocked` |

失败不是 zero result。失败状态必须携带脱敏的错误字符串；可取得的公开 HTTP
状态码和响应 body 保留在 `provider_raw`，不能保留 Authorization、API key 或请求
头中的凭据。

## MCP receipt

每次 MCP 调用都应在 task-local `output_file` 原子写入一个不可变 JSON receipt；
Search result 通过相对 `receipt_file` 和实际 `receipt_sha256` 引用它。稳定 receipt
字段如下：

```json
{
  "schema_version": 1,
  "evidence_schema_version": 1,
  "provider": "minimax",
  "tool": "mcp__minimax__web_search",
  "recorded_at": "2026-09-15T00:00:00Z",
  "query": "public query text",
  "query_sha256": "<sha256(query)>",
  "provider_status": "success",
  "outcome": "accepted",
  "organic": [{
    "title": "Public title",
    "url": "https://example.test/item",
    "snippet": "Public snippet",
    "published_at": null
  }],
  "provider_raw": {}
}
```

成功 receipt 的 `organic` 是数组：非空对应 `accepted`，空数组对应
`zero_results`。失败 receipt 的 `organic` 必须是空数组，且必须有 typed failure
和不含凭据的 `error`。每个 organic 项要求非空 title、绝对 HTTP 或 HTTPS URL、
字符串 snippet（缺失或 `null` 规范化为 `""`）以及字符串或 `null` 的
`published_at`。URL 会去除首尾空格；公开 provider 的其它字段保持在
`provider_raw`，不改写为法律结论。`base_resp.status_code` 为数值 0 即表示成功，
即使 provider 没有返回 `status_msg`；具体 provider 字段仍以 raw receipt 为准。

Receipt 只保存来源和调用 provenance，不是 evidence artifact。Receipt 文件必须位于
当前 WebSearch attempt、是唯一普通文件且发布后不可覆盖；validator 同时检查内容、
query hash、result 引用、organic 投影和 provider raw 的一致性。

## Accepted candidate 到 Fetch/Compare

只有 `provider_status: "success"` 且 `outcome: "accepted"` 的 selected WebSearch
result 可以产生 Fetch task。coordinator 为每个候选建立正常的
`external_document` Fetch，绑定精确 URL 和 selected WebSearch result：

```json
{
  "task_key": "fetch_NPL_web_q1_0",
  "mode": "external_document",
  "doc_id": "NPL:web_q1_0",
  "external_doc_id": "web_q1_0",
  "source_type": "web_search",
  "method": "exact_url|exact_url_pdf_ocr",
  "source_path": "https://example.test/item",
  "web_search_binding": {
    "result_file": "attempts/web_search/attempt_001/result.json",
    "result_sha256": "<sha256>",
    "round_id": "web_round_001",
    "candidate_id": "web:q1:0",
    "url": "https://example.test/item"
  }
}
```

绑定对象只能包含 `result_file`、`result_sha256`、`round_id`、`candidate_id`、`url`
五个字段；URL 必须与候选逐字匹配，HTTP 和 HTTPS 均可。Fetch 仍必须按其自身
合同建立文献身份、公开日可采性和完整可读正文；候选的 snippet、标题或
`published_at` 不能代替 Fetch 的 identity/date evidence。只有 selected Fetch 的
完整文本才能交给 `compare`，Compare 仍使用现有 NPL namespace 和正常逐特征
`feature_matrix` / `claim_results` 合同。WebSearch result 不能直接作为 Compare 输入，
失败或 zero-result round 不能创建 Fetch。

## 终止、报告和审查边界

- Novelty WebSearch loop 一旦 `completed`、`failed`、`blocked` 或 `not_needed`，不得
  再启第二个 novelty web round。Gap route 的 `web` progress 也只能终止一次；失败
  只说明网页来源失败，不得改写 patent/paper 的原始结果。
- coordinator 必须向最终报告传入每个 started web goal/route 的 result pointer、
  outcome 和失败原因。`accepted` 只表示候选线索已取得；`zero_results` 表示成功
 但没有候选；三类 failure 要分别披露为 provider、transport 或 service failure。
- 在 Judge 或 Report 前，所有相关 Fetch/Compare task 和 attempt 必须达到终态，且
  `manual_fulltext` barrier 已解决或按既有合同明确处理。报告中不得把未 Fetch 的
  URL、摘要或 snippet 写成 evidence；报告输出细则见
  [report-output.md](../../patent-evidence-output/references/report-output.md)。
- 仍按既有专利公开号和论文 DOI identity chain 处理文献；MiniMax 不改变专利/论文
  证据类别，也不启用 PatSnap 或运行时 `patent.*` 模型替换。
