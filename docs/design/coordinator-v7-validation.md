# 协调者 v7 实施与验收

本次实现位于独立工作目录 `/Users/longskyli/Desktop/Codex/patent-coordinator-redesign`，分支为 `codex/coordinator-redesign`。它使用 `/Users/longskyli/Desktop/Codex/patent-redesign-isolation/repo.git` 中的独立 Git 数据，保留实施开始时的工作文件快照作为基线 `b65bb86`。没有对实际运行目录 `Codex/patent` 执行写入、切换分支或运行测试。

## 原问题与对应实现

| 原问题 | 实现后的处理 |
| --- | --- |
| 报告被固定为支持材料，引用无法进入后续流程 | 材料以原始字节和哈希登记，可有多个用途；引用保留原文、位置和来源，再独立登记候选、解析身份、Fetch、Compare。导入本身不授予证据身份。 |
| 用户直接提供的专利与检索来源共用字段，Compare 枚举和继承规则冲突 | v7 分开记录来源与用途，并通过只读适配读取旧 Fetch。原案两件专利已走通新 Compare、Judge、Report 验收，旧文件未改写。 |
| 较早的论文跳过指令阻碍后来扩展的范围 | 最新明确意图调整当前义务；省略动作时继承，明确动作时替换。显式 Fetch/Compare 不能用“已解释”或“不相关”替代。 |
| 网页缺少凭据，被流程限制困住 | 保留真实 service_failure；仅有确切本地缺凭据回执时计零次 provider 调用。协调者可记录理由调整来源顺序，并以不同策略启动新轮次。 |
| 协调者只能调度，无法履行业务角色或收口失败 | `task.agent` 与 `executor.mode` 分离；接管沿用角色方法和校验。运行身份、正式结果、失败执行和维护记录分别登记。 |

具体设计和动作字段见 [设计说明](coordinator-v7.md) 与 [协调动作合同](../../.agents/skills/patent-workflow/references/coordinator-actions-v7.md)。

## 已验证的实际入口

- 专利主链通过 CLI 完成原始检索回执登记、Search 组装、Screen、Fetch、Compare、关闭轮次、Judge、Report 和完成判定；另验了 v2 来源进入 v4 补检的派发与来源绑定。
- 另用真实 coordinator CLI 跑完 gap 收口：对选中 F3 gap 登记 route，登记并组装受控 Search 回执，接受 Screen 后以 Search/Screen 的精确 path/hash coverage witness 关闭 route，确认 `covered_by_ordered_source`、`remaining_feature_ids: []` 和后续来源 `not_needed`；随后重新接受 Judge 和 Report，并由 `settle(full_completion=true)` 返回 `full_complete`。此路径复现于 [受控 gap 集成测试](../../tests/test_coordinator_v7_gap_integration.py)。
- 原案两份旧 Fetch 进入新 Compare，并保留原始文件字节。原案局部快照缺少完整检索覆盖且有待处理义务，因此其最终状态仍为 `phase_result`，没有宣称该实际案件已完成审查。
- 论文流程包含 Paper 调用账本与 capture、PScreen、多轮反馈，以及非空全文队列的候选登记、Fetch、Compare、关闭轮次。PScreen 目录 ID 与 DOI 不同的情况通过精确标识和 selected 来源绑定关联。
- Paper 的合法 `failed_mcp_unavailable` 经原有业务和零调用账本校验后可结束协调者执行，不选择失败结果，不伪造 PScreen 或原生 runtime 终止。
- WebSearch 覆盖调整后的来源顺序、真实旧失败回执、不同策略的新轮次、成功 URL 进入 Fetch，以及调用数少报、来源不匹配和用户硬限制的拒绝路径。
- 材料重复导入保留已核验身份、处置、原文件与已完成义务；新增用途和显式用户动作分别处理。新的全文分析使 Judge/Report 失效，意图或材料上下文变化使旧 Report 失效。
- Report 在 attempt 内校验并固定产物，选中后才交付根副本；更新报告保留上一份 attempt。迁移拒绝活动案件，Reply 与主动补正继续保留各自的 v6 合同。

这些测试运行真实注册、派发、发布、验收和状态事务代码，分析结果及 provider 回执使用受控输入。报告里的 gap full-complete 是独立受控案例；原案仍为 `phase_result`，并未把受控证据混入原案。没有进行外部检索或 OCR 服务实调，也不据此声称法律结论质量或在线性能提升。

## 隔离与原件核验

已复核生产分支 `runtime/codex`、HEAD `4dc2ca0c8d48043ff6b4bab440837f09a1ed78ee` 和开始时记录的 17 份工作文件哈希。13 个 agent 的模型与运行配置保持不变。

[原案快照清单](../../tests/fixtures/coordinator-v7-case/snapshot-manifest.json) 的 14 份原件共 839,173 字节；[网页失败快照清单](../../tests/fixtures/coordinator-v7-web-failure/snapshot-manifest.json) 的两份原件共 1,933 字节。全部核对哈希，并作为可移植测试夹具纳入 Git。

完整测试命令：

```sh
uv run --no-project --with pytest --with pytest-subtests --with httpx --with python-dotenv --with markdownify --with warcio python -m pytest -q -rs --tb=short
```

最终全量结果：**1,388 passed，1 skipped，888 subtests passed**，耗时 168.85 秒。唯一跳过项为 `tests/test_paper_provenance_rejection.py:574` 的真实审计样本；该样本是开发专用 fixture。完整日志保存在 `/Users/longskyli/Desktop/Codex/patent-redesign-isolation/pr16-round1-release.log`。

53 份改动或新增 Python 文件通过 AST 解析检查，13 份 agent TOML 均可解析，agent 运行配置相对基线未变。最终隔离审计记录保存在 `/Users/longskyli/Desktop/Codex/patent-redesign-isolation/pr16-round1-isolation-checks.json`：生产 `runtime/codex` HEAD、status 和 17 份基线文件未变；原案及 Web 失败 fixture 的 16 份原件共 841,106 字节，逐一保持原 SHA-256 与字节内容。
