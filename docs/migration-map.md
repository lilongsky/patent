# OpenCode Migration Map

This document records the earlier Claude contract split and its OpenCode/OMO Slim repository migration. It describes repository content only and intentionally does not contain local worktree paths.

## Integration

- Merge candidate: `codex/claude-contract-split-clean`
- Remote review branch: `origin/codex/claude-contract-split`
- Target branch: `main`
- The migration was merged into `main` as `09dd88a`. The v2.0.1 contract repairs add bootstrap ownership, NPL identity mapping, semantic state migration and deterministic paper-loop limits.

## Agent prompt map

| Old Claude file | OMO Slim prompt | OpenCode agent | Function |
| --- | --- | --- | --- |
| `.claude/agents/coordinator.md` | `.opencode/oh-my-opencode-slim/orchestrator.md` | `orchestrator` (`coordinator` display name) | 调度与恢复 |
| `.claude/agents/feature.md` | `.opencode/oh-my-opencode-slim/feature.md` | `feature` | 技术拆解 |
| `.claude/agents/search.md` | `.opencode/oh-my-opencode-slim/search.md` | `search` | 专利检索 |
| `.claude/agents/screen.md` | `.opencode/oh-my-opencode-slim/screen.md` | `screen` | 摘要筛选 |
| `.claude/agents/fetch.md` | `.opencode/oh-my-opencode-slim/fetch.md` | `fetch` | 全文获取 |
| `.claude/agents/compare.md` | `.opencode/oh-my-opencode-slim/compare.md` | `compare` | 特征比对 |
| `.claude/agents/judge.md` | `.opencode/oh-my-opencode-slim/judge.md` | `judge` | 最终判断 |
| `.claude/agents/report.md` | `.opencode/oh-my-opencode-slim/report.md` | `report` | 报告成文 |
| `.claude/agents/paper.md` | `.opencode/oh-my-opencode-slim/paper.md` | `paper` | 论文检索 |
| `.claude/agents/pscreen.md` | `.opencode/oh-my-opencode-slim/pscreen.md` | `pscreen` | 论文摘要初筛 |
| `.claude/agents/amendment-review.md` | `.opencode/oh-my-opencode-slim/amendment-review.md` | `amendment-review` | 修改审查 |
| `.claude/agents/reply-review.md` | `.opencode/oh-my-opencode-slim/reply-review.md` | `reply-review` | 意见复核 |
| `.claude/agents/reply.md` | `.opencode/oh-my-opencode-slim/reply.md` | `reply` | 回案成文 |

## Instruction split

| Contract | Location |
| --- | --- |
| Coordinator role, hard boundaries, main flow | `AGENTS.md` |
| Coordinator routing | `.claude/skills/patent-workflow/SKILL.md` |
| `workflow_state.json` control plane and resume logic | `.claude/skills/patent-workflow/references/workflow-state.md` |
| Immutable attempts and interrupted-agent recovery | `.claude/skills/patent-workflow/references/attempt-recovery.md` |
| Patent barriers, deduplication, gap search, novelty termination | `.claude/skills/patent-workflow/references/patent-rounds.md` |
| Paper retrieval branch | `.claude/skills/patent-workflow/references/paper-branch.md` |
| External `prior_art_literature.json` handling | `.claude/skills/patent-evidence-output/references/external-prior-art.md` |
| Common knowledge evidence loop | `.claude/skills/patent-evidence-output/references/common-knowledge.md` |
| `report.json` and `report.md` requirements | `.claude/skills/patent-evidence-output/references/report-output.md` |

## Review notes

- Before treating the migration as production-ready, run the contract validator and the real OpenCode entrypoint; confirm the coordinator reads the needed skill references before each stage.
- On 2026-07-10, an isolated `/tmp` dry run passed for initialization (`f_result.json` + target fulltext -> canonical `task_info.json` + schema 3 / contract 2 state) and for the synthetic paper handoff (`NPL:paper_001` -> `a_results/NPL_paper_001.json`). MCP, web search and production workspace writes were disabled.
- Contract 3 replaces writable fixed agent-result paths with immutable `attempts/{task_key_fs}/{attempt_id}/` outputs and state-selected pointers. Contract 2 files remain read-only legacy inputs until individually validated and registered as legacy attempts.
- The README merge overlap was resolved in favor of semantic subagent names while retaining the operational documentation.
- The merge retained the existing `main` updates to `mcp_servers_mac/pyproject.toml` and `mcp_servers_mac/uv.lock`.
- Coordinator-only contracts remain in `patent-workflow`; external input, common-knowledge, and report contracts are explicit references in `patent-evidence-output`.
