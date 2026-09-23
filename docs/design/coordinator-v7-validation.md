# 协调者 v7 实施与验收

本次实现位于独立工作目录 `/Users/longskyli/Desktop/Codex/patent-coordinator-redesign`，分支为 `codex/coordinator-redesign`。它使用 `/Users/longskyli/Desktop/Codex/patent-redesign-isolation/repo.git` 中的独立 Git 数据，保留实施开始时的工作文件快照作为基线 `b65bb86`。没有对实际运行目录 `Codex/patent` 执行写入、切换分支或运行测试。

## 原问题与对应实现

| 原问题 | 实现后的处理 |
| --- | --- |
| 报告被固定为支持材料，引用无法进入后续流程 | 材料以原始字节和哈希登记，可有多个用途；引用保留原文、位置和来源，再独立登记候选、解析身份、Fetch、Compare。导入本身不授予证据身份。 |
| 用户直接提供的专利与检索来源共用字段，Compare 枚举和继承规则冲突 | v7 分开记录来源与用途，并通过只读适配读取旧 Fetch。隔离复制的原案快照中，两件专利已走通新 Compare、Judge、Report 验收，旧文件字节未改写。 |
| 较早的论文跳过指令阻碍后来扩展的范围 | 最新明确意图调整当前义务；省略动作时继承，明确动作时替换。显式 Fetch/Compare 不能用“已解释”或“不相关”替代。 |
| 网页缺少凭据，被流程限制困住 | 保留真实 service_failure；仅有确切本地缺凭据回执时计零次 provider 调用。协调者可记录理由调整来源顺序，并以不同策略启动新轮次。 |
| 协调者只能调度，无法履行业务角色或收口失败 | `task.agent` 与 `executor.mode` 分离；接管沿用角色方法和校验。运行身份、正式结果、失败执行和维护记录分别登记。 |

具体设计和动作字段见 [设计说明](coordinator-v7.md) 与 [协调动作合同](../../.agents/skills/patent-workflow/references/coordinator-actions-v7.md)。

## 已验证的实际入口

- 专利主链通过 CLI 完成原始检索回执登记、Search 组装、Screen、Fetch、Compare、关闭轮次、Judge、Report 和完成判定；另验了 v2 来源进入 v4 补检的派发与来源绑定。
- R9 验证同一 route 的来源链：Paper/PScreen 关闭后仍保留 F3 residual，Patent v4 Search/Screen 再以当前 selected 输出、哈希及冻结输入建立 route-bound witness。旧 PScreen 结果不被改写；共享 resolver 使全局 coverage 与 Judge 一致地认可该 F3 residual 已被后续来源覆盖。重新发布 Judge、Report 后，受控案例由 `settle(full_completion=true)` 返回 `full_complete`。回归见 [fallback 集成测试](../../tests/test_coordinator_v7_gap_fallback_integration.py) 的 `test_paper_residual_then_patent_f3_coverage_reaches_full_settlement`。
- R10 对正式 Search 失败进行受检交接：本地零调用 preflight failure、已登记 provider 收据和调用量未核实的 native 失败分别走终结与 `close_round` 路径；失败 attempt 不会被选择，收据照实计费，未知调用保留为预算 reservation。回归见 [失败交接测试](../../tests/test_coordinator_v7_patent_failure_handoff.py)。
- R11 允许协调者从 selected Compare 显式选择 `missing`/`partial` Feature 登记 gap source，复验 Compare、candidate、Fetch、全文、attempt、hash 和 frozen inputs。回归覆盖检索来源 Compare 及 `source_round_id: null` 的 direct legacy Fetch→Compare：`test_coordinator_v7_compare_gap_integration.py::test_retrieval_compare_missing_f3_routes_to_patent_and_full_settlement` 与 `test_coordinator_v7_compare_gap_integration.py::test_direct_legacy_fetch_compare_partial_f3_routes_to_full_settlement`。非空 PScreen 全文队列也由 [Paper dispatch 回归](../../tests/test_coordinator_v7_paper_dispatch.py) 的 `test_paper_round_closes_after_required_retrieval_candidate_fetch_and_compare` 验证 candidate ID 与 selected Fetch/Compare witness 的精确绑定。
- R12 让每个 Patent/Paper gap source round 先重验活动 route，再将当前 `remaining_feature_ids` 冻结到 round 的 `target_features` 与 `retrieval_target_feature_ids`。例如 route 原目标 F2/F3、Patent 已用受检 Search/Screen witness 覆盖 F3 后，Paper/PScreen 只收到 F2；没有新证据时可带着 F2 residual 关闭并推进 Web，保留先前 F3 witness。round 目标快照以外的 residual 被拒绝，不会静默忽略。由 [partial gap CLI 回归](../../tests/test_coordinator_v7_partial_gap_integration.py) 验证。
- R13 允许以当前 selected source 和显式 `supersedes_route_id` 建立受检 route 替代；当前 selected attempt 可以仍然是旧 attempt，较新 Compare 是回归场景而非替代前提。旧 route 标记为历史并保留旧 witness；每个已完成来源 round 的 selected task/attempt/result path/hash 冻结进 `archived_source_receipts`。新 route 必须承担 predecessor 的全部目标，witness 从空集开始，完整覆盖后才可结束 gap。Completion resolver 仅在有效替代链、新 route 全目标新覆盖、归档的精确旧 attempt 仍 selected 且其历史结果/frozen inputs 复验通过时，才解决该旧 attempt 的 Feature residual；其他阻塞及未完成 Fetch/Compare 义务仍生效。direct legacy Compare 链连续重审到 `route_003`/`round_004` 并经 fresh Judge/Report 达到受控 `full_complete`；R9 Paper/PScreen residual 的组合回归也验证了这条归档链。详见 [route supersession CLI 回归](../../tests/test_coordinator_v7_gap_supersession.py) 的 `test_direct_compare_rereview_supersedes_stale_route_and_repeats_gap_chain`、`test_supersession_rejects_an_active_predecessor_source_attempt` 和 `test_replacement_coverage_resolves_still_selected_old_paper_residual`。active source execution 负例是本地 coordinator Search，未启动 native runtime。
- 隔离复制的原案快照里，两份旧 Fetch 进入新 Compare、Judge 和 Report，Fetch 结果与全文原始字节保持不变。由于该快照缺少完整检索覆盖且仍有待处理义务，`tests/test_coordinator_v7_acceptance.py::test_two_legacy_fetches_bind_through_judge_report_and_phase_settlement` 的结算仍为 `phase_result`。这与上述隔离受控 gap 案例的 `full_complete` 是两个不同状态，未把受控证据注入原案；生产案例未被写入或修改。
- 论文流程包含 Paper 调用账本与 capture、PScreen、多轮反馈，以及非空全文队列的候选登记、Fetch、Compare、关闭轮次。PScreen 目录 ID 与 DOI 不同的情况通过精确标识和 selected 来源绑定关联。
- Paper 的合法 `failed_mcp_unavailable` 经原有业务和零调用账本校验后可结束协调者执行，不选择失败结果，不伪造 PScreen 或原生 runtime 终止。
- WebSearch 覆盖调整后的来源顺序、真实旧失败回执、不同策略的新轮次、成功 URL 进入 Fetch，以及调用数少报、来源不匹配和用户硬限制的拒绝路径。
- 材料重复导入保留已核验身份、处置、原文件与已完成义务；新增用途和显式用户动作分别处理。新的全文分析使 Judge/Report 失效，意图或材料上下文变化使旧 Report 失效。
- Report 在 attempt 内校验并固定产物，选中后才交付根副本；更新报告保留上一份 attempt。迁移拒绝活动案件，Reply 与主动补正继续保留各自的 v6 合同。

这些测试运行真实注册、派发、发布、验收和状态事务代码，分析结果及 provider 回执使用受控输入。报告里的 gap `full_complete` 是独立受控案例；原案仍为 `phase_result`，并未把受控证据混入原案。没有进行 live provider、OCR 或 native 服务实调，也不据此声称法律结论质量或在线性能提升。

## 隔离与原件核验

最终 round-2 隔离审计确认生产分支 `runtime/codex`、HEAD `4dc2ca0c8d48043ff6b4bab440837f09a1ed78ee` 和生产 Git 状态均与基线完全一致；17/17 份基线工作文件哈希未变。13 份 agent TOML 均可解析，四个运行配置字段相对基线 `b65bb86` 未变。以下数量、全量结果和审计记录是 round 2 的历史证据；round 3 最终结果见下节。

[原案快照清单](../../tests/fixtures/coordinator-v7-case/snapshot-manifest.json) 的 14 份原件共 839,173 字节；[网页失败快照清单](../../tests/fixtures/coordinator-v7-web-failure/snapshot-manifest.json) 的两份原件共 1,933 字节。共 16 份、841,106 字节；审计逐项确认 SHA-256/字节与生产原件匹配，作为可移植测试夹具纳入 Git，生产源原件未变。

完整测试命令：

```sh
uv run --no-project --with pytest --with pytest-subtests --with httpx --with python-dotenv --with markdownify --with warcio python -m pytest -q -rs --tb=short
```

round-2 全量结果：**1,394 passed，1 skipped，888 subtests passed**，耗时 238.30 秒。唯一跳过项为 `tests/test_paper_provenance_rejection.py:574` 的真实审计样本；该样本是开发专用 fixture。完整日志保存在 `/Users/longskyli/Desktop/Codex/patent-redesign-isolation/pr16-round2-release.log`。

53 份改动 tracked 和 3 份新增 untracked Python 文件（共 56 份）通过 AST 解析检查；`git diff --check` 通过。round-2 隔离审计记录保存在 `/Users/longskyli/Desktop/Codex/patent-redesign-isolation/pr16-round2-isolation-checks.json`。

## Round 3 最终全量与隔离审计

round-3 全量命令仍为：

```sh
uv run --no-project --with pytest --with pytest-subtests --with httpx --with python-dotenv --with markdownify --with warcio python -m pytest -q -rs --tb=short
```

结果为 **1,398 passed，1 skipped，888 subtests passed**，耗时 297.67 秒。唯一跳过项仍是 `tests/test_paper_provenance_rejection.py:574` 的开发专用审计 fixture。日志：`/Users/longskyli/Desktop/Codex/patent-redesign-isolation/pr16-round3-release.log`。

Round 3 隔离审计通过：生产 `runtime/codex` 分支、HEAD `4dc2ca0c8d48043ff6b4bab440837f09a1ed78ee`、Git 状态和 17 份基线文件均未变。两类可移植 fixture 共 16 份、841,106 bytes，与生产原件逐项字节和 SHA-256 一致。13 份 agent TOML 均解析成功，模型、effort、sandbox 与 approval 配置没有相对基线变化。58 份变动/新增 Python 文件（56 tracked、2 untracked）通过 AST 解析，`git diff --check` 通过。审计记录：`/Users/longskyli/Desktop/Codex/patent-redesign-isolation/pr16-round3-isolation-checks.json`。

## Round 4 focused regression

R14/R15 联合定向回归运行命令：

```sh
PYTHONPATH=. uv run --with pytest --with jsonschema pytest -q tests/test_coordinator_v7_gap_revalidation.py tests/test_coordinator_v7_terminated_source_recovery.py tests/test_coordinator_v7_gap_supersession.py tests/test_coordinator_v7_patent_failure_handoff.py tests/test_coordinator_v7_gap_integration.py tests/test_coordinator_v7_partial_gap_integration.py
```

结果：**13 passed in 153.41s**。Compare 替代复验保留 route 全目标，并将当前 `full`/`equivalent` 与 `missing`/`partial` 分类为 resolved 和 unresolved；source rounds 只处理剩余 IDs。mixed-target 测试 helper 分开 whole-route semantic `target_feature_ids` 与当前来源的 `retrieval_target_feature_ids`，这是测试状态构造的区分，production Search assembler 未修改。

no-output Patent 失败关闭仅在 `_terminal_failure_receipt` 的原输入/哈希、签名、收据、计费和未知余额检查均通过后，才用历史 origin、witness 和 Compare revalidation 分类保留失败转换的覆盖及 `remaining_feature_ids` 投影。若失败投影需要替换指向另一轮的旧 loop pointer，则旧 loop 必须已终结且没有运行任务；`_all_route_flags` 与最终完成检查仍要求 current-selected，有效归档旧来源 residual 也仍要求该 attempt 自身 current-selected。该失败投影不适用于成功输出。

R14 四个场景和 R15 一个场景的逐项测试映射见 [round4 修复说明](pr16-round4-fixes.md#focused-regression-cases)。

## Round 4 final full suite and isolation audit

全量命令：

```sh
uv run --no-project --with pytest --with pytest-subtests --with httpx --with python-dotenv --with markdownify --with warcio python -m pytest -q -rs --tb=short
```

结果：**1,403 passed，1 skipped，888 subtests passed**，耗时 **357.64 秒**。唯一 skip 为 `tests/test_paper_provenance_rejection.py:574`：real audit sample is a development-only fixture。日志位于 `/Users/longskyli/Desktop/Codex/patent-redesign-isolation/pr16-round4-release.log`。

Round 4 隔离审计通过：生产分支 `runtime/codex`、HEAD `4dc2ca0c8d48043ff6b4bab440837f09a1ed78ee`、生产 Git 状态及 17 份基线文件均未变化。16 份夹具原件合计 841,106 bytes，逐项 SHA-256/字节保持一致；13 份 agent TOML 解析成功，运行配置无变化。60 份 Python 文件通过 AST 检查（58 tracked changed、2 new untracked），`git diff --check` 通过。审计 JSON：`/Users/longskyli/Desktop/Codex/patent-redesign-isolation/pr16-round4-isolation-checks.json`。
