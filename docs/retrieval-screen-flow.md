# 检索到摘要筛选的使用说明

本文说明带有 `epo_candidate_policy: "screen_batches_320_v1"` 标记的现代 v2/v4 Search → Screen 流程。入口是已选中的 claim-only Feature v3；`novelty_search` 仍可使用现代 v2，contract-5 patent `gap_search` 使用直接 EPO v4。现代 v2 `novelty_search` / `common_knowledge_evidence` 只能通过显式来源指针作为后续 v4 provider-gap route 的起点，历史 artifact 保持不可变。没有该 policy 标记的历史 v2/v3 结果继续按各自合同只读兼容，不在本流程中迁移。

## 固定边界

- Search 首批最多请求 160 条，整轮按公开号稳定去重后最多保留 320 条；一轮最多 6 次实际 provider range 请求。需要扩量时，Search 必须给出技术覆盖或检索方向理由，并在发布前完成扩量；仅 `provider total` 较大不能自动扩量。
- 单次 160 条窗口可能由 provider 的 `100 + 60` 两次 range 取得。这是 provider 取数方式，不是 Screen 分批方式。Screen 只在 Search 发布并选中后按稳定去重顺序每批最多 80 条切分。
- provider 的 `total_results`、本次实际返回数、`retrieved_through` 和跨 query 去重后的候选数是不同事实。尚未读取的范围记为 `unknown`；不能因为 `total_results` 大就丢弃查询或判定结果无效。
- OPS 明确标记不可用的记录由 raw `unavailable_positions` 保留绝对位置，同页可用文献继续进入候选。不可用位置不生成公开号、不占 Screen 分批名额，但必须保留证据覆盖缺口。位置由脚本按 query 绑定到 `query_diagnostics.unavailable_positions`，再传入本批 `search_diagnostics`；modern v2/v4 的 Screen 均须保留 `coverage_gap_exists=true`，不能声明 `coverage_complete=true`；全占位的 v4 `unavailable_results` 不是零命中。
- Screen 最多四个并行批次。批次由候选并集决定：1–80 条为 1 批，81–160 为 2 批，161–240 为 3 批，241–320 为 4 批；0 条不启动空 Screen，保留零结果、不可用结果或失败 checkpoint。

## 主流程

```mermaid
flowchart TD
    F[已选 Feature v3<br/>claim_only] --> Q[Search 生成有依据的 EPO CQL<br/>绑定 route 与 retrieval target]
    Q --> E{是否需要扩量或新方向?}
    E -- 否 --> R[收齐 raw evidence 与 semantic handoff]
    E -- 是且有理由 --> X[在 160/320 总预算内续取<br/>最多 6 次 provider range]
    X --> Q
    R --> P[按登记版本构建 Search 草稿]
    P --> V[按登记版本校验并发布]
    V --> S[coordinator 选择 selected Search]
    S --> B[prepare_screen_batch --plan<br/>读取 candidate_count/batch_sizes]
    B --> K{去重候选数}
    K -- 0 --> Z[不启动 Screen<br/>保留 checkpoint]
    K -- 1-80 --> B1[登记 1 个 Screen task]
    K -- 81-160 --> B2[登记 2 个有序 Screen tasks]
    K -- 161-240 --> B3[登记 3 个有序 Screen tasks]
    K -- 241-320 --> B4[登记 4 个有序 Screen tasks]
    B1 --> M[按登记 attempt 生成 candidate_input.json]
    B2 --> M
    B3 --> M
    B4 --> M
    M --> SC[并行 Screen：每批最多 80<br/>只读自己的 candidate_input]
    SC --> A[收齐所有 selected Screen<br/>保留各批 d_result_file]
    A --> FT[处理全部 need_fulltext<br/>非空队列执行 Fetch → Compare]
    FT --> H{全轮无明确强候选<br/>且有可探索线索?}
    H -- 是 --> O[整轮 optional_fulltext 最多选择 2 篇<br/>Fetch → Compare]
    H -- 否 --> C[a_confirmation 与 coverage 汇总]
    O --> C
    C --> D{全文确认后仍有缺口<br/>且有检索方向和轮次预算?}
    D -- 是 --> N[下一轮 Search<br/>previous_d_result_files 传入全部 Screen pointers]
    D -- 否 --> END[按合同收口<br/>保留覆盖限制与未处理范围]
```

### 1. Feature 到 Search

现代 v2/v4 Search 都只能围绕已选 Feature 的 claim-only 特征和当前 route 生成查询，保留每条查询的目的、目标特征和 semantic handoff。现代 v2 原 Search attempt 的 `input_files` 必须包含当前 selected Feature 路径；若该轮后来作为 provider-gap origin，原 query 的 `basis_feature_ids` 还必须属于 route target，并由后续 v4 闭合证据覆盖。Search agent 负责查询词、CQL 和是否有技术理由续取；coordinator 负责整轮预算、provider-call 账本和调度。Search 不因命中总数自动宣称覆盖，也不能改写 Screen 的相关性结论。

下面的命令示例**仅适用于 contract-5 `gap_search` 的直接 EPO v4**。它的 raw evidence 先写入当前 Search attempt 的 `evidence/`，然后由已有 assembler 生成草稿。现代 v2（包括仍可使用现代 v2 的 `novelty_search`）按该 role 原有的草稿、校验和发布合同执行，不调用这个 v4 assembler。

```bash
python3 scripts/assemble_search_v4_draft.py \
  --task "{workspace_root}" \
  --attempt-dir "{absolute_attempt_dir}" \
  --feature "{absolute_feature_result_file}" \
  --semantic "{absolute_semantic_handoff}" \
  --task-key "{task_key}" \
  --attempt-id "{attempt_id}" \
  --output "{absolute_attempt_dir}/result.preflight.json"

python3 scripts/validate_workflow_contract.py \
  --task "{workspace_root}" \
  --search-attempt-draft "{absolute_attempt_dir}/result.preflight.json"

python3 scripts/validate_workflow_contract.py \
  --task "{workspace_root}" \
  --publish-search-attempt-draft "{absolute_attempt_dir}/result.preflight.json"
```

发布成功并由 coordinator 选择后，Search 的顺序、raw pointer、rank、公开日和可用性信息视为冻结事实。发布前不要预填未知数量的 `screen_task_keys`：新轮和 Search 已选用、尚未计算批次的开放中间态均省略该字段，不填空数组。批次计划完成后再登记完整键列表；关闭轮次仍须满足全部批次与全文确认要求。

### 2. 冻结后计算 Screen 批次

只对 selected Search 运行只读 plan；不要手工挑选或切分公开号：

```bash
python3 scripts/prepare_screen_batch.py \
  --task "{workspace_root}" \
  --round-id "{round_id}" \
  --plan
```

coordinator 读取返回的 `candidate_count` 和 `batch_sizes`，再按既有 `scripts/update_workflow_state.py --state ... --expected-revision ... --ops-json ...` 原子 state 事务登记有序 `screen_task_keys`、Screen tasks 和 attempts。登记数量必须与 plan 完全一致。

对每个已登记 attempt 生成本批输入：

```bash
python3 scripts/prepare_screen_batch.py \
  --task "{workspace_root}" \
  --task-key "{screen_task_key}" \
  --attempt-id "{attempt_id}"
```

将 helper 返回的完整 `input_files` 同步登记到该 attempt 和精确 running marker 后再启动 Screen。该列表保留原有输入，并包含 selected Search 的 `search_result_file`（任务消息中的 `c_result_file`）和本批 `candidate_input_file`；只读取 Search 的紧凑元数据也必须登记这个输入指针。输入保留 raw 的 `publication_date` 及存在时的不可用状态；Screen 只读取自己的 `candidate_input.json`，以及任务消息指定的 Feature、task info、selected Search 的紧凑元数据和 previous Compare 输入，不读取整轮 raw、其他批次摘要，也不调用摘要 provider。

### 3. Screen、全文和下一轮

Screen 负责摘要层相关性分区、`coverage_observations`、`re_search_needed` 及重搜方向建议。它可以把摘要代理线索放入 `optional_fulltext`，但不能把摘要线索写成全文事实或法律结论。Screen 不能修改 Search raw、候选顺序、provider total、公开日或 Feature。检索完成依据 不以 advisory `coverage_complete` 标签为依据，而以 validated raw、observations 和 queue closure 为依据；方向字段 `re_search_needed`、`gap_features_for_search` 本身不额外升级 material gap，`novelty_stop_blocker` 仍是独立质量/终止屏障，`search_work_pending` 仍是独立门。全文探索的“两篇”是 coordinator 的取全文预算，不是 Screen 的相关线索数量上限；有权利要求依据的技术子链或关联代理线索可以保留为低相关，不能为压到两篇而改判不相关。

部分 Screen 批次先完成并通过校验时，可以先在正常 state 事务中选择并保存该批；若已选结果显示覆盖障碍，同次或随后事务必须将 `coverage_gap_exists` 同步为 `true`，不能保留为 `false`。这只是中间进度；不得仅因单批缺口就把 `search_work_pending` 从 `false` 改为 `true`、建立下一轮 gap route 或启动下一轮 Search；下一轮派发仍须等待全部兄弟批次 selected 和全文确认。

所有批次都 selected 后，`need_fulltext` 中的必要候选按既有 Fetch → Compare 流程处理。若全轮没有明确强候选，coordinator 才能从全部 Screen 的 `optional_fulltext` 中按日期门、跨轮去重和全文预算选择最多 2 篇探索候选；这个额度属于整轮，不按 Screen 数量增加。每篇 Fetch/Compare 继续保存来源 Screen 的 `d_result_file`，不得创建合并 Screen 结果。

形成 `a_confirmation` 前不得关闭本轮。创建下一轮 Search 时，按上一轮有序 `screen_task_keys` 收集**全部** selected Screen 结果，将这些路径作为 `previous_d_result_files` 逐项传入，并逐项登记在新 Search attempt 的 `input_files`。合法无候选且未启动 Screen 时传空数组；历史单 `screen_task_key` 转为单元素数组。下一轮 Search 可以读取 Screen 的紧凑相关性反馈和重搜建议，但 Compare 的全文确认优先，不能遗漏任何批次或只传 coordinator 摘要。

## 候选数与未读取范围

| 事实 | 用途 | 处理规则 |
| --- | --- | --- |
| provider `total_results` | 表示该 CQL/范围在 provider 侧的总数 | 不能单独决定有效性或是否丢弃查询 |
| raw 实际返回数 | 表示本次 range 写入的候选数 | 由 raw 的 `results`、`range`、`retrieved_through` 机械核对 |
| 跨 query 去重候选数 | 决定 Screen 批次数 | 按公开号第一次 occurrence 稳定去重，硬上限 320 |
| raw `unavailable_positions` | 已读取但官方明确不可用的位置 | 不伪造候选；保留证据缺口，不能等同于未读范围或零命中 |
| 未读取的 provider 范围 | 表示尚未验证的候选空间 | 标为 `unknown`；需要时由 Search 在预算内续取 |

因此，provider total 很大但当前范围尚未读完时，不能把未读取结果当作已筛除；provider range 失败时也要保留已经写入的首段 raw 和失败事实。只有冻结后的实际去重候选数才用于 80 条分批。

相关合同与入口见：

- [README.md](../README.md) 的“直接 EPO Gap Search v4”；
- [patent-rounds.md](../.agents/skills/patent-workflow/references/patent-rounds.md) 的当前 v4 Search/Screen 与后续轮规则；
- [workflow-state.md](../.agents/skills/patent-workflow/references/workflow-state.md) 的 `screen_task_keys`、全文屏障和 `previous_d_result_files` 约束；
- [coordinator.toml](../.codex/agents/coordinator.toml) 与 [screen.toml](../.codex/agents/screen.toml) 的 agent 输入边界。

### 4. 历史不可用记录与当前案件缺口

Screen 对 `unavailable_positions` 的记录是当轮事实，后续不能改写它。案件级 `coverage_gap_exists` 则表示仍未解决的实质覆盖缺口。当前直接 EPO v4 gap route 可以在证据闭合后解除这类 provider 位置缺口：

- 当前权威 round 和同一路由已完成，路由以 `covered_by_preferred_source` 结束，显式 `remaining_feature_ids=[]`。
- 涉及的所有 Screen 批次均已选中且通过原始 Search/批次绑定校验；每个 `need_fulltext` 及已经启动的 optional Fetch 均有成功 selected Fetch 和完成的 selected Compare。
- 同一路由已闭合轮次的完整原文 Compare 对受影响 query 的全部 `basis_feature_ids` 给出经全文核验的 full/equivalent 覆盖；或者后续同 route 的完整 accepted Search 和全部 clean Screen 覆盖这些目标。失败、截断或未完成的补检不构成解除依据。
- 若 provider gap 起源于现代 v2 `novelty_search` / `common_knowledge_evidence`，`source_files` 必须指向 selected 原 v2 Screen，或指向完整验证的 selected Compare 且该 Compare 的 `d_result_file` 回指该 Screen；原 v2 所有兄弟 Screen、required Fetch/Compare queues 均须完成并 selected。仅共享 Feature ID 或 route 标志不能建立 origin。
- 未检索目标、无依据的 covered 声明、额外收窄、其他 unavailable/unassessed 等独立障碍仍保留。普通单篇 Compare 的 missing/partial 不自动产生新的检索缺口。

协调者保留历史文件，只在这些条件成立后更新当前 state。仅改 route/coverage 布尔值不能解除缺口。Judge 的草稿发布与 selected 案件校验使用同一判断：缺口仍在时只允许 provisional/indeterminate/insufficient_coverage 结论；缺口已解除时再执行原有新颖性、创造性证据规则。`search_work_pending` 仍独立控制在途或已授权检索工作，不能由方向提示字段单独改写。

已完成的 route 独立保留解除效力，当前 pointer 切到另一 route 不会使旧缺口复燃。相同公开号再次进入必要全文队列时，可以复用同 route 已核验的 selected Fetch/Compare，保留其原始 `d_result_file`，无需重复全文比对。这里仅解除 direct EPO v4 的 provider 位置缺口；其他来源的缺口和 route 终止理由继续执行原有合同。
