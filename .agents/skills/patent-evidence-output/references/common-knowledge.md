# Common Knowledge Evidence

只有 `judge` 输出 `evidence_search_request.needed=true` 时启动。最多 2 次证据循环。

## 循环规则

1. 每次证据循环分配唯一 `evidence_cycle_id`。
2. 对 `evidence_search_request.features` 中每个 feature 分配独立 `round_id`。
3. 每个 feature round 完整执行 `search -> screen -> fetch -> compare`。
4. `search_goal` 固定为 `common_knowledge_evidence`。
5. 明确传入 `target_features`、`search_focus`、`exclude_doc_ids: [D1, D2...]`。
6. 禁止多个 `search` 写入同一个 round 目录。

## 独立证据

- D1/D2 用于特征比对，公知常识证据用于证明某做法在本领域已知，二者不能复用。
- `screen` 只判断摘要是否可能作为排除 D1/D2 后的独立证据。
- `compare` 仍按普通全文特征比对契约运行，不新增“证据模式”。
- selected `b_evidence` attempt 必须通过指针累计引用 `evidence_cycles`、`round_ids`、`evidence_doc_ids`、`excluded_doc_ids`、selected `a_result_files`；新循环创建新 attempt，不得覆盖前一轮证据。

公知常识循环的 `search_goal` 仍为 `common_knowledge_evidence`，不把当前 patent gap 的直接 EPO Search v4 当作公知常识结论。若循环使用 EPO 检索，沿对应 selected Search/Screen evidence pointer 记录 raw `SearchOutput` 的路径和 SHA-256；v4 gap 的失败/未评估状态只能作为检索局限，不能绕过独立全文证据和 D1/D2 排除规则。

## 重启 B

重启 `judge` 时创建新的 judge attempt；旧 B attempt 自动保留，不再通过复制或覆盖固定 `b_result.json` 归档。

达到 2 次后不得继续启动 `search` / `screen` / `fetch` / `compare`。若 `judge` 仍输出 `needed=true`，协调者以“证据检索已穷尽、不得依赖未举证公知常识”重启一次 `judge`；若仍自相矛盾，标记 `blocked_invalid_b_result`，不得生成依赖未举证公知常识的最终报告。
