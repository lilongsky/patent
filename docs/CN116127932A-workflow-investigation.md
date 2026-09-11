# CN116127932A 回案链路排查

排查日期：2026-09-10。时间均为新加坡时间（UTC+8）。本报告依据本机运行记录、两份归档状态、选定案卷 Markdown 和当前代码；不对专利实体结论作重新审查。

## 结论

反复“跑一半重新开始”包含三种不同现象：整案错误重启、工作流缺陷导致的单阶段返工、修改后权利要求依法定流程要求的证据重审。不能统一归因于 PatSnap。

1. **第二次整案归档是协调器错误。** 当前 run 已到 `reply_prechecked`，用户最新消息仅为“继续”，协调器却重新套用了上午已经执行过的“只复用资源，不复用状态”，再次调用 `restart_task.py`。结果是 35 个任务、44 个 attempts 被整体归档，当前案件目录为空。
2. **回案证据路线发生偏离。** 一通原 D1/D2 为 `CN112527848A` / `CN112699134A`；“自动获取D1,D2”却被扩展为针对原始十项权利要求的新检索，最终根 Judge 采用了另外三篇文献。原 D1/D2 不在该 run 的 documents 中。
3. **并发发布与 Judge 跨链合同仍有实质缺陷。** Compare 把 running marker 数组下标作为不可变身份；主链 Judge 要求绑定全部 selected Compare，回案门却要求绑定范围精确等于采纳的 D1/D2。两处都会让已完成的实质工作返工。
4. **回案重审入口尚不完整。** 路由要求修改后六项 claims 的轮次 task_info，但当前案例未物化；通用状态入口又保护这些字段，缺少受检的首次构建/登记入口。
5. **PatSnap 确实失败，但不是整案重启原因。** 六次 P002 都返回余额不足；随后走了真实 EPO fallback。后续按不再使用 PatSnap 处理，不能把临时开关关闭误称为 EPO-only 链路已经完成。

## 实际链路与时间线

| 时间/阶段 | 实际发生的事 | 判断 |
|---|---|---|
| 9 月 9 日，案卷导入 | applicant_statement 共登记 4 次尝试，前三次因 PDF 无可观察申请号等问题未选中，第四次中断；amended_claims 也因脚本相对路径错误换过 attempt | 身份政策与执行入口问题；尚未发生检索 |
| 9 月 10 日 10:04 前 | 用户身份确认支持已加入，但旧 manifest 已锁定，无法替换为带确认的新 manifest | 首次重开的前因；输入冻结缺少受检更新路径 |
| 10:57:35 | 用户明确要求重新开始、只复用资源，第一次调用 restart，生成 `run_001` | 这次重开有对应的新用户指令 |
| 11:09–11:24 | 新 target Fetch、四份案卷正规化、amendment-review 成功；修改为原始十项到六项，gate=`rerun_existing_evidence` | 新 run 已有效推进 |
| 14:16 | 用户要求“自动获取D1,D2” | 应优先获取一通明确引用文献 |
| 14:24–16:约30 | 启动根 Feature（原始十项、46 特征）、三轮 EPO novelty Search/Screen、多篇 Fetch/Compare | 扩展成完整新检索；原 OA 两篇文献未进入 documents |
| 16:约30–17:约40 | gap Search 一次；PatSnap 六次余额不足后 EPO fallback；Screen 共四次尝试 | Search 没有整轮重启；筛选反复返工 |
| 18:06 | 论文后备来源 `failed_mcp_unavailable` | 工具未暴露，不代表没有相关论文 |
| 18:约20–18:40 | Judge 第一份绑定全部八篇 Compare，回案门拒绝；第二份收缩为三篇，主链发布门又拒绝；运行中修改代码后选中 | 同一字段的跨链规则冲突 |
| 18:46 | 回案 precheck 选中，route=`rerun_feature_compare_judge`，revision=120 | 应继续物化轮次 task_info，再进行六项 claims 的证据重审 |
| 19:18:57、19:20:23 | 用户两次消息均为“继续” | 没有新的整案重开指令 |
| 19:25:17 | 再次执行 restart，生成 `run_002` | 已执行过的重开要求被重复使用；有效 checkpoint 被移走 |
| 19:27 后至排查时 | 新案件目录为空，无新 workflow_state | 当前没有正在继续的本案链路；旧文件仍在归档 |

两份状态：[run_001](../workspace/.history/CN116127932A/run_001/workflow_state.json)、[run_002](../workspace/.history/CN116127932A/run_002/workflow_state.json)。运行记录来自本机 CLI 主任务 `01a0859d-52d4-71a1-891a-2e300b8a08e0` 与 `01a0893c-876c-7403-859c-6e0b8dfd4457`。

## 仍存在的缺陷与修复顺序

### P1：重开授权被重复使用

`coordinator.toml:29` 已规定已有非空 workspace 默认恢复，但只有文字层面的“用户明确确认”，没有把一次重开要求绑定到具体旧 run。`restart_task.py` 只校验公开号和无 running task；同一条历史要求可被协调器再次拿来执行。

**修复方向：** 重开必须针对当时的 run/revision，授权消费后只允许幂等返回该次归档，不能再次归档后续新 run。恢复决策必须先读取当前 checkpoint；“继续”、换模型、上下文恢复、某个阶段缺 helper 均不能触发 restart。历史“只复用资源不复用状态”只适用于当次重开边界。

这次排查未移动或恢复案件目录，避免再次改变取证现场。

### P1：原 OA 的 D1/D2 与新检索证据混同

[一通正规化文本](../workspace/.history/CN116127932A/run_002/attempts/case_document_oa_01_previous_office_action/attempt_001/normalized.md)第 48、50 行明确列出 `CN112527848A`、`CN112699134A`。但是 run_002 的根 Judge 采用 `US10372807B1`、`CN109558194A`、`US9244899B1`，九项 documents 均不是原 OA 两篇。

`reply-office-action.md:26` 明确要求按精确身份 Fetch 既有 OA D1/D2，普通回案不搜索新 D1/D2。此次“自动获取”被解释为完整检索授权，并在 attempts 中登记 `full_review_stage` override，扩大了用户当时的要求。后续 precheck 又标记 `uses_new_prior_art=false`；说明现有 gate 没有把实际文献身份与 OA 引证表绑定。

**修复方向：** 从 selected OA 正规化文本确认本轮引证表，持久登记原 OA 的文献身份；按公开号直接 Fetch→Compare。新检索文献单独记录来源，不能替换原 OA 的 D1/D2。没有根 Judge 的新回案也应能够围绕原 OA 文献和修改后 claims 建立证据链，无须先对旧十项 claims 跑一遍完整检索。

### P1：Compare 发布被无关并发任务退出打断

`compare_US10732810B1/attempt_001` 完成 46 行 matrix 和 10 项 claim results 后，在 publish 被 `running_marker_mismatch` 拒绝。运行记录明确指出：初始化 marker_index=4，其他任务收口后本任务下标变为 1。

当前 [`prepare_agent_result.py:1450`](../scripts/prepare_agent_result.py#L1450) 仍把 `marker_index` 纳入不可变绑定比较。它随后还会比较完整 `running_marker`；因此数组位置变化被多余地当作任务身份变化。对相同上下文仅改 marker_index，已在当前代码复现相同 fatal。

**修复方向：** 按 task_key + attempt_id + runtime identity 定位并比较 marker 内容，允许无关任务增删导致的位置移动；仍拒绝本任务 marker 被替换、重复或内容变化。应补“并发兄弟任务完成后本任务仍能发布”的完整回归用例。

### P1：Judge 主链与回案门约束互斥

- [`validate_workflow_contract.py:2675`](../scripts/validate_workflow_contract.py#L2675)：`compare_result_files` 必须等于全部 selected validated Compare paths。
- [`validate_reply_round.py:2232`](../scripts/validate_reply_round.py#L2232)：同一列表的集合必须精确等于 closest + secondary 实际采纳文献对应的 Compare。

当选择了八篇 Compare、Judge 只采纳三篇时，不存在同时满足这两个规则的列表。先前修改恢复了主链完整追溯，但回案门仍保留子集限制，因此问题没有整体消失。

**本案验证：** 用当前代码只读检查 run_002，`validate_reply_round.py` 返回 OK；主链 validator 则拒绝 Judge attempt_002 的 Compare paths/hash 绑定。八项额外 Search evidence 路径错误来自归档后的绝对输出路径绑定变化，不能把这些归档路径错误当成本次原始运行的失败原因。

**修复方向：** 将“全部输入追溯”与“实际采纳文献”分开使用。根 Judge 保留全部 Compare 的真实 paths/hash；回案门要求所采纳文献的 Compare 存在于已验证输入集合，而不是要求二者集合相等。Reply 重审结果仍按其明确输入范围校验。

### P1：轮次 task_info 缺少受检首次登记入口

run_002 的 precheck 已要求 `rerun_feature_compare_judge`，但 `oa_task_info_file` / hash / snapshot 均为空。[`start_reply_stage_attempt.py:344`](../scripts/start_reply_stage_attempt.py#L344) 要求这些前置材料；[`update_workflow_state.py:55`](../scripts/update_workflow_state.py#L55) 将其列为受保护身份字段；当前脚本未提供与该门配套的首次构建并登记入口。

**修复方向：** 提供受检的轮次 task_info builder，在同一状态锁和 revision 下从 selected amended claims/anchors、amendment-review 生成六项 claims，绑定 hash/snapshot；保留根十项 claims。调用此 builder 后继续 reply-feature→既有 D1/D2 reply-compare→reply-judge→final reply-review→reply，无须重启整案。

## 历史阶段返工

| 阶段 | 证据 | 当前判断 |
|---|---|---|
| 意见陈述身份确认 | run_001 applicant_statement attempts 001–004；失败 payload 保留在 `result.invalid.json` | 新 user_identity_assertion 已使 run_002 首次导入成功；不要继续靠重新 OCR 或换 attempt 解决同一缺失申请号 |
| Fetch namespace | US20170154123A1 attempt_001 返回 `candidate_file_not_attempt_local`；其他部分 US 文献首个 Fetch 结果失败后重新获取 | 派发参数与产物目录要在启动前由同一登记记录派生 |
| Screen attempt_002 | workspace_root 被传成仓库根，返回 `fatal/state_untrusted` | 协调器参数错误，与检索质量无关 |
| Screen attempts_001/003 | schema/manifest 冲突及预检路径被发布为正式路径；最终 attempt_004 成功 | 先前提交已修正部分模板/预检发布规则，本次未为历史失败重跑案件 |
| 论文后备 | AMiner 工具未暴露，留下 failed_mcp_unavailable | 应先验证工具可用性，再进入昂贵主链；不能按“无候选”处理 |
| 回案再次 Feature/Compare/Judge | precheck=`rerun_feature_compare_judge`，原十项变为修改后六项 | 必要的本轮证据重审；不等于重新下载目标、重做全部 OCR 或重跑整案 |

## PatSnap 退出后的处理

run_002 gap Search 六份 P002 evidence 均返回 HTTP 200、业务错误 `67200005`，消息为 `Insufficient balance, call failed!`。真实失败已进入 `patsnap_provider_error`，然后执行两条 EPO 查询。没有理由为了本案充值或重新开启 PatSnap。

本次落实：

- 保持项目和 Search 的既有 `enabled=false`；全部角色的 PatSnap 注册均核验为关闭。
- 根 AGENTS、Search 角色和 README 明确后续不再使用 PatSnap；不得直调二进制或 HTTP 绕过停用。
- `mcp_launcher.py` 对 `patsnap` 返回 `PATSNAP_RETIRED`，在启动子进程前结束。
- 新 contract-5 patent-gap 在 EPO-only 合同落地前保持当前 checkpoint，报告能力停用，不制造假 provider error、不重复尝试或重启案件。

**这不是完成 EPO-only 迁移。** 当前 v3 validator 仍要求非空真实 `patsnap_queries/patsnap_calls`；关闭工具不会自动得到合法 EPO fallback。长期实现应为直接 EPO gap 提供独立、明确的 producer/schema 分支，并同步 Search、assembler、Screen template、validator、round completion 和协调路由。历史 PatSnap evidence 只读验证，不能要求重放其 API 调用。

原 OA 的已知公开号 Fetch→Compare 路线本身不需要 PatSnap，应先修好这条回案主线，再处理确有新检索需求的 EPO gap 路线。

## 验证与完成范围

- 持续停用相关测试：MCP launcher 6 项、agent routing 3 项，合计 9 项通过；包含验证 PatSnap 不启动子进程和全部注册保持禁用。
- `git diff --check` 通过。
- 当前代码已复现 marker 下标变化 fatal。
- 对归档 run_002 运行一次主链和回案只读校验，确认 Judge 跨链判定不一致。
- 本次修改限于持续停用及本报告；上述业务缺陷仍按修复顺序列出，未改写旧案件、重新启动审查或调用外部检索服务。

建议实施顺序：一次性重开边界 → 固定原 OA D1/D2 身份 → 并发 marker 与 Judge 合同统一 → 轮次 task_info builder → 用同案回案路线验收 → EPO-only gap 迁移。仅恢复 run_002 的路径不能修复其错误文献路线和未完成的六项 claims 重审。
