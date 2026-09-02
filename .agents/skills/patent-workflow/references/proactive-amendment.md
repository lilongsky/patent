# 主动补正一期协调合同

该流程与 `reply_rounds` 独立。coordinator 用
`scripts/prepare_proactive_amendment_inputs.py` 导入恰有 `public_text`、`amended_claims`
两个 content-addressed input，并把 manifest path/hash 及逐字相同的两份 role pointer
写入可选 `review_basis`。缺件、错身份、坏 PDF 或 hash 不一致即阻断。

公开文本必须是真实 PDF，仍由 target_patent Fetch 正规化；其 local public PDF attempt 的 source
path/hash 和 state `input_files` 必须精确等于 manifest 的 public_text entry。修改后 claims
用普通 fetch task `proactive_amended_claims` 正规化并以 selected pointer 固定；
`build_task_info.py` 只以它构建 claims，以 selected target fulltext 构建 description、
著录信息和日期。Feature、Search、Compare 只能读取 claims。

若 claims-only PDF 本身不能证明身份，但案件已有 completed+selected 的可靠目标 Fetch，
coordinator 可以显式运行
`prepare_proactive_amendment_inputs.py --reuse-selected-target-public-text`。该命令只从
selected target 的 state attempt 的唯一已登记 PDF artifact/input 取得 public_text，严格核对
目标公开号/申请号、result/status、路径和 PDF SHA-256，并返回待登记的 `review_basis`；它
不修改 state。返回后必须新建一个消费 manifest public_text copy 的 local target Fetch attempt，
再新建 amended-claims Fetch attempt；旧 selected target 的结果不因内容相同而自动获得新
manifest 的 provenance。没有唯一 PDF 或任何身份不匹配时必须 fail closed，等待同案公开文本。

主动 `amendment-review` 使用普通 task/attempt（物理目录为 `attempts/amendment_review_proactive/<attempt_id>`），只读取 task_info 的两份 source，记录 identity、completeness、
scope determinacy、clarity、support 和 gate；身份、完整性或保护范围不能确定时
`blocked_input`。state、task_info、review result 与 coordinator-owned report manifest
均必须精确记录 `article_33: {"status":"not_reviewed"}`，一期不审查超范围。

coordinator 生成含 `claims_basis`、`description_basis`、pre-review pointer/result/hash
和 Article 33 的 `report.json`；report agent 只写 Markdown，并披露 coordinator 明确传入
的 basis 和前置审查结果。
