# 智慧芽 Gap Search 接入实施计划

状态：`completed`
基线 HEAD：`5c0bab92b73d22ce6fc6523b613c79932374c219`
总控：当前 Codex 对话（验收、更新里程碑状态、提交）
执行：独立 Luna Max 对话（只修改分配范围，不提交）

## 冻结范围

- 首轮及后续 `novelty_search` 继续使用 EPO。
- `common_knowledge_evidence` 继续使用 EPO。
- 只有 `gap_search` 的 patent source 分支优先使用智慧芽：中文 PatSnap → 英文 PatSnap → 独立公开号 handoff → EPO 摘要；无 accepted/error 时走 EPO fallback。
- 论文优先的 gap route 仍先走论文；进入 patent source 时才应用智慧芽顺序。
- Fetch 不接入智慧芽：Google Patents → 其他公共来源 → EPO。
- 智慧芽技术文本查询必须包含 `TACD:(...)`；允许 CPC、IPC、日期等辅助过滤，但不得用其他文本字段替代 TACD。
- 中文优先；P002 live API 对声明的多词术语使用 `$W2`，不同技术特征之间使用 `$SEN`，多 feature query 的每个 group 单独括号化。中文查询不使用通配符；英文词形变化只允许安全的词尾 `*`，不使用 `?`、`#`。
- 候选上限按每个 `query_id` 独立计算：默认 100；同一查询连续两次有效 probe 超过 100 后放宽至 150。错误既不累计也不重置，`total=0` 重置到 100；查询文本或冻结 scope 改变时使用新的 `query_id` 和状态。
- P002 负责 M3 检索；M4 在双语结果去重后生成独立公开号 handoff，再由 EPO 摘要工具内部分批 ≤100 补齐摘要；不复用旧 PatSnap bibliography。
- 新 Feature attempt 使用 v3；当前 selected patent-gap Search/Screen 使用 v3。历史 v2 和 `attempt_legacy_001` 不回填。
- 不执行真实计费 API canary，除非用户另行授权。

官方参考：

- [P002 检索式检索专利](https://open.zhihuiya.com/devportal/api-reference/search/patent/query-search-patent/v2)
- [EPO OPS published-data](https://www.epo.org/searching-for-patents/data/bulk-data-sets)
- [智慧芽 Search Helper](https://analytics.zhihuiya.com/search_helper)

## 协作与提交规则

1. 同一时间只允许一个执行对话修改共享 checkout。
2. 执行对话不得 commit、push、修改未分配文件或运行真实智慧芽调用。
3. 总控对话在每个里程碑后检查 `git status`、diff、相关测试和 `git diff --check`。
4. 只有里程碑验收通过后，总控对话才更新本文件状态并创建一个独立 commit。
5. 发现基线漂移、范围外修改或历史 attempt 被改写时立即停止验收。

## 里程碑

| 里程碑 | 状态 | 内容 | 主要文件 | 验收门槛 |
|---|---|---|---|---|
| M0 | completed | 计划落盘与协作基线 | 本文件 | 文档完整、工作树仅含计划文件 |
| M1 | completed | Retrieval contract v3 与 Feature 中文检索素材 | `.codex/agents/feature.toml`, `.claude/agents/feature.md`, validator, tests | 新 attempt 要求 `synonyms_cn` 非空、`key_terms_cn` 为 2–4 项；v2 历史输入保持有效 |
| M2 | completed | 最小 PatSnap MCP：P002 | `mcp_servers_mac/patsnap-search-mcp/`, `.env.example`, README | 假 HTTP 单测覆盖鉴权、业务错误、工作区约束和原子写入；无真实 API 调用 |
| M3 | completed | Search 路由、中文优先语法、100→150 收敛证据 | `.codex/agents/search.toml`, `.claude/agents/search.md`, `patent-rounds.md`, validator, tests | PatSnap 只能用于 patent gap；中文先于英文；TACD、P002 `$W2` / `$SEN` 和超限证据 fail-closed |
| M4 | completed | 双语去重、公开号 handoff、EPO enriched log 与 Screen provider 上限 | `.codex/agents/screen.toml`, `.claude/agents/screen.md`, validator, tests | 中文 provenance 优先；EPO 摘要按 ≤100 分批；EPO search 1–80、PatSnap 1–100/150 分别校验 |
| M5 | completed | 全量离线回归与文档收口 | README、计划状态、必要契约文档 | 两个 MCP module 的 test/vet/gofmt、全部 unittest、workflow/workspace validator、Fetch 无 PatSnap 静态门禁和 `git diff --check` 全部通过；真实 canary 仅在用户明确授权后执行 |

## 设计明细

### Feature

每个 `atomic_features[]` 新增并校验：

```json
{
  "synonyms_cn": ["中文同义词"],
  "key_terms_cn": ["完整术语1", "完整术语2"]
}
```

Feature 只提供检索素材，不输出 PatSnap 查询语法。现有英文地道表达、英文同义词、机器翻译变体和 EPO 检索素材继续保留。

### PatSnap MCP

只提供一个工具：

- `search_patents`：调用 P002；支持 probe、最终物化、公开日截止和 `output_file`。
- 公开号 handoff 不调用 PatSnap；EPO `get_patent_abstracts` 由独立服务接收 handoff，并在服务内部按 ≤100 批次写入不可变证据。

API Key 只从环境变量读取。不得进入查询参数、返回摘要或日志。`output_file` 必须是 `PATENT_WORKSPACE_ROOT` 下已存在父目录中的绝对路径，并使用原子写入。

### Search

Search v3 只记录查询定义和真实 evidence 指针：

```json
{
  "query_id": "q_zh_001",
  "scope": {
    "gap_route_id": "gap_route_001",
    "language": "zh",
    "purpose": "gap_feature_proximity",
    "target_feature_ids": ["F1"]
  },
  "query_text": "TACD:(...)",
  "expression_source": "feature_cn",
  "term_groups": [
    {"target_feature_id": "F1", "terms": ["中文术语"], "source": "F1.feature_cn"}
  ]
}
```

唯一有序的 `patsnap_calls` 仅保存 `query_id`、`role` 和 `evidence_file`。accepted、total、cap、query hash、provider success 和 cutoff 均从不可变 P002 evidence 推导，不在 Search result 重复保存。

100→150 状态只作用于同一 `query_id` 的有序 probe。查询文本、route、语言、purpose 或目标特征变化时必须使用新 `query_id`；错误既不计数也不重置，`total=0` 重置状态。最终物化请求必须与最后 accepted probe 的查询、哈希、截止日、total 和有效 cap 一致。

### 合并与 Screen

1. 保存中文 P002、英文 P002 的不可变原始日志。
2. 先按规范化 `patent_id` 折叠全部 occurrence：组内有 A-kind 取 canonical 顺序首个 A，否则取首个实际公开号；该组 provenance 全部合并去重。
3. 对代表项与无 `patent_id` occurrence 按规范化 country+document-number root 归并：完全相同的规范公开号只保留一份；root 有实际 A-kind 时保留所有不同 A 公开号并丢弃 B/C，root 无 A-kind 时保留所有实际非 A 公开号，不合成 kind。保留公开号按 root/首次出现顺序排列；primary 只能来自所选 PN occurrence（优先首个中文），其余 provenance 为 supplemental，A 选择淘汰的 B/C provenance 不挂到任何 A。
4. handoff 只是初步 identity/publication 过滤，按候选顺序交给 EPO `get_patent_abstracts`；同一 batch 同一规范 PN 的 transport 重复回显由工具确定性归并并保留完整 raw body，跨 batch duplicate、extra、unbound、ambiguous、XML 错误仍 fail closed。工具按每批最多 100 条生成完整 EPO evidence，再生成 v2 enriched candidate log。
5. Screen 对每条 accepted query 分别校验：EPO search 为 1–80；PatSnap 默认 1–100，只有合法超限证据时允许 101–150；业务重复由 Screen/agent 根据明确的 P002 identity、application number 和 exact PN 信号排除，不进入全文队列。

## 必测反例

- novelty/common-knowledge 使用 PatSnap。
- gap 英文查询早于中文。
- 缺少 TACD，或只有 CPC/IPC。
- 用 CLMS、DESC、TTL、ABST 替代 TACD。
- 多特征查询只有裸 AND 且没有明确例外理由。
- 同一 `query_id` 无两次连续有效超限 probe 却物化 101–150。
- 复用其他 `query_id` 的超限状态，或最终物化与 accepted probe 的 query、cutoff、total、cap 不一致。
- EPO 摘要内部 batch 超过 100，或 201 个公开号没有形成 100+100+1 三批。
- 双语重复候选未去重或英文覆盖中文主 provenance。
- Fetch 工具、方法或来源顺序出现 PatSnap。

## 验收命令

```bash
go test ./...
python3 -m unittest discover -s tests -p 'test_*.py'
python3 scripts/validate_workflow_contract.py
git diff --check
```

Go 测试在各自 module 目录执行；全仓命令按实际 module 布局逐项运行。

## 进度记录

- 2026-08-10：创建计划基线；M0 验收完成。
- 2026-08-10：M1 实现完成；Luna Max 离线测试通过，Sol xhigh 独立复审 PASS。
- 2026-08-10：M2 实现完成；修复不可变 evidence、真实 TACD 字段和响应 schema 边界后，Sol xhigh 独立复审 PASS。
- 2026-08-10：M3 实现完成；canonical Search v3、P002 evidence 状态机、TACD/中文优先语法和路径/回放信任边界经 Sol xhigh 独立复审 PASS。M3 不含摘要 enrichment，Screen 保持历史兼容。
- 2026-08-10：M4 实现完成；双语候选去重、公开号 handoff、EPO 摘要补齐、immutable v2 enriched log、Screen v3 provider/cap 校验和 EPO no-replace evidence 写入经 Sol xhigh 独立复审 PASS。未运行 live/paid canary。
- 2026-08-10：M5 完成；以历史基线收口 README、计划和精确 ignore 规则，固定 API Key 唯一填写位置、可执行 build、完整 MCP lifecycle handshake、reload/restart 及 accepted PatSnap/fallback 边界。当前迁移重新要求仅本地构建与握手验证，不运行真实 provider。单次离线检查不证明性能、覆盖率、配额持续性或生产稳定性。
