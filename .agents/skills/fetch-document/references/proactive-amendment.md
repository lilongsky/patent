# 主动补正输入与修改后权利要求

coordinator 先用 `scripts/prepare_proactive_amendment_inputs.py` 成对导入公开文本 PDF 和完整
修改后权利要求。由于 target Fetch 仅支持 `local_public_pdf`，public_text 必须是真实 PDF；Fetch 只接受 manifest 指向的
`proactive_amendments/inputs/amended_claims/<sha>.<suffix>`，核对其 hash，并在普通
`tasks`/`running_tasks`/`update_workflow_state.py` 协议登记一个
`task_key: proactive_amended_claims`、`mode: proactive_amended_claims` 的 local attempt。
输出必须位于该 attempt 的 `normalized.md`，带 source copy/hash 和完整 claims section；
通过 `validate_fetch_result.py` 后由普通 selected pointer 选择。不得扫描输入目录、读取
原始绝对路径或写入 documents、D1/D2、NPL、reply_rounds。

目标公开文本另行走 target_patent 正规化；其 `local_public_pdf` attempt 的 source
path/hash 以及 state attempt `input_files` 必须精确等于 manifest 的 `public_text` entry，
否则不能把 selected fulltext 当 description basis。公开文本只能用于著录信息、日期、
清楚性和说明书支持性，不能成为 Feature/Search/Compare 的权利要求特征。

若 claims-only PDF 本身不能证明身份，但案件已有 completed+selected 的可靠目标 Fetch，
coordinator 可以显式运行
`prepare_proactive_amendment_inputs.py --reuse-selected-target-public-text`。该命令只从
selected target 的 state attempt 的唯一已登记 PDF artifact/input 取得 public_text，严格核对
目标公开号/申请号、result/status、路径和 PDF SHA-256，并返回待登记的 `review_basis`；它
不修改 state。返回后必须新建一个消费 manifest public_text copy 的 local target Fetch attempt，
再新建 amended-claims Fetch attempt；旧 selected target 的结果不因内容相同而自动获得新
manifest 的 provenance。没有唯一 PDF 或任何身份不匹配时必须 fail closed，等待同案公开文本。
