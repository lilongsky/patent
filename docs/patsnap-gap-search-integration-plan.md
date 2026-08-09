# 智慧芽 Gap Search 接入实施计划

状态：`active`  
基线 HEAD：`5c0bab92b73d22ce6fc6523b613c79932374c219`  
总控：当前 Codex 对话（验收、更新里程碑状态、提交）  
执行：独立 Luna Max 对话（只修改分配范围，不提交）

## 冻结范围

- 首轮及后续 `novelty_search` 继续使用 EPO。
- `common_knowledge_evidence` 继续使用 EPO。
- 只有 `gap_search` 的 patent source 分支优先使用智慧芽：中文 PatSnap → 英文 PatSnap → EPO fallback。
- 论文优先的 gap route 仍先走论文；进入 patent source 时才应用智慧芽顺序。
- Fetch 不接入智慧芽：Google Patents → 其他公共来源 → EPO。
- 智慧芽技术文本查询必须包含 `TACD:(...)`；允许 CPC、IPC、日期等辅助过滤，但不得用其他文本字段替代 TACD。
- 中文优先；专有术语内部默认 `$W2`，不同技术特征之间默认 `$SEN`，英文词形变化优先使用 `*`、`?`、`#`。
- 候选上限按每条 accepted query 计算：默认 100；同一 `gap_route_id + language + purpose` 连续两次超过 100 后，允许放宽至 150；错误调用不计入连续次数。
- P002 负责检索；双语结果去重后使用 P011 分批补齐摘要；P012 不使用。
- 新 Feature/Search/Screen attempt 使用 `retrieval_contract_version: 3`；历史 v2 和 `attempt_legacy_001` 不回填。
- 不执行真实计费 API canary，除非用户另行授权。

官方参考：

- [P002 检索式检索专利](https://open.zhihuiya.com/devportal/api-reference/search/patent/query-search-patent/v2)
- [P011 简单著录项](https://open.zhihuiya.com/devportal/api-reference/basic-patent-data/simple-bibliography)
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
| M1 | completed | Retrieval contract v3 与 Feature 中文检索素材 | `.claude/agents/feature.md`, validator, tests | 新 attempt 要求 `synonyms_cn` 非空、`key_terms_cn` 为 2–4 项；v2 历史输入保持有效 |
| M2 | completed | 最小 PatSnap MCP：P002 + P011 | `mcp_servers_mac/patsnap-search-mcp/`, `.env.example`, README | 假 HTTP 单测覆盖鉴权、业务错误、工作区约束、原子写入、P011 100 条上限；无真实 API 调用 |
| M3 | pending | Search 路由、中文优先语法、100→150 收敛证据 | `.claude/agents/search.md`, `patent-rounds.md`, validator, tests | PatSnap 只能用于 patent gap；中文先于英文；TACD、`$W2`、`$SEN` 和超限证据 fail-closed |
| M4 | pending | 双语去重、P011 enriched log 与 Screen provider 上限 | `.claude/agents/screen.md`, validator, tests | 中文 provenance 优先；P011 按 100 分批；EPO 1–80、PatSnap 1–100/150 分别校验 |
| M5 | pending | 全量离线回归与文档收口 | README、计划状态、必要契约文档 | MCP 单测、全部 unittest、workflow validator、`git diff --check` 全部通过；Fetch 无 PatSnap |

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

只提供两个工具：

- `search_patents`：调用 P002；支持 probe、最终物化、公开日截止和 `output_file`。
- `get_simple_bibliography`：调用 P011；每次最多 100 个 `patent_id` 或 `patent_number`，写入不可变批次日志。

API Key 只从环境变量读取。不得进入查询参数、返回摘要或日志。`output_file` 必须是 `PATENT_WORKSPACE_ROOT` 下已存在父目录中的绝对路径，并使用原子写入。

### Search

PatSnap accepted query 至少记录：

```json
{
  "provider": "patsnap",
  "language": "zh",
  "query_text": "TACD:(...)",
  "query_sha256": "...",
  "basis_feature_ids": ["F1"],
  "purpose": "gap_feature_proximity",
  "total_results": 80,
  "initial_result_cap": 100,
  "effective_result_cap": 100,
  "over_cap_threshold": 2,
  "over_cap_evidence": [],
  "accepted": true
}
```

超限连续性作用域为 `gap_route_id + language + purpose`。route、语言、purpose 或目标特征改变时重置；HTTP、鉴权和语法错误不计数。最终物化请求必须与 accepted query 的查询哈希和截止日一致。

### 合并与 Screen

1. 保存中文 P002、英文 P002 和每个 P011 batch 的不可变原始日志。
2. 按 `patent_id` 去重；缺失时使用规范化 `pn`。
3. 双语命中保留一条候选，中文命中为主 provenance，英文命中追加为补充 provenance。
4. 去重后按每批最多 100 条调用 P011，生成新的 enriched candidate log，供 Screen 读取。
5. Screen 对每条 accepted query 分别校验：EPO 为 1–80；PatSnap 默认 1–100，只有合法超限证据时允许 101–150。

## 必测反例

- novelty/common-knowledge 使用 PatSnap。
- gap 英文查询早于中文。
- 缺少 TACD，或只有 CPC/IPC。
- 用 CLMS、DESC、TTL、ABST 替代 TACD。
- 多特征查询只有裸 AND 且没有明确例外理由。
- 无两次连续超限证据却接受 101–150。
- 超限证据的 route、语言、purpose、目标特征或最终查询不一致。
- P011 单次输入超过 100。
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
- 2026-08-10：M2 实现完成；修复不可变 evidence、真实 TACD 字段、P011 输入和响应 schema 边界后，Sol xhigh 独立复审 PASS。
