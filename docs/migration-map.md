# Claude Contract Split Migration Map

This document records the Claude Code contract split merged into `main` and its post-merge validation requirements. It describes repository content only and intentionally does not contain local worktree paths.

## Integration

- Merge candidate: `codex/claude-contract-split-clean`
- Remote review branch: `origin/codex/claude-contract-split`
- Target branch: `main`
- The migration was merged into `main` as `09dd88a`. The v2.0.1 contract repairs add bootstrap ownership, NPL identity mapping, semantic state migration and deterministic paper-loop limits.

## Agent rename map

| Old file | New file | Claude Code subagent name | Function |
| --- | --- | --- | --- |
| `.claude/agents/agent-e.md` | `.claude/agents/feature.md` | `feature` | 技术拆解 |
| `.claude/agents/agent-c.md` | `.claude/agents/search.md` | `search` | 专利检索 |
| `.claude/agents/agent-d.md` | `.claude/agents/screen.md` | `screen` | 摘要筛选 |
| `.claude/agents/agent-f.md` | `.claude/agents/fetch.md` | `fetch` | 全文获取 |
| `.claude/agents/agent-a.md` | `.claude/agents/compare.md` | `compare` | 特征比对 |
| `.claude/agents/agent-b.md` | `.claude/agents/judge.md` | `judge` | 最终判断 |
| `.claude/agents/agent-g.md` | `.claude/agents/paper.md` | `paper` | 论文检索 |
| `.claude/agents/agent-h.md` | `.claude/agents/pscreen.md` | `pscreen` | 论文摘要初筛 |

All new filenames are 10 characters or fewer before `.md`.

## CLAUDE.md split

| Old CLAUDE.md content | New location |
| --- | --- |
| Coordinator role, hard boundaries, main flow | `CLAUDE.md` |
| Coordinator routing | `.claude/skills/patent-workflow/SKILL.md` |
| `workflow_state.json` control plane and resume logic | `.claude/skills/patent-workflow/references/workflow-state.md` |
| Immutable attempts and interrupted-agent recovery | `.claude/skills/patent-workflow/references/attempt-recovery.md` |
| Patent barriers, deduplication, gap search, novelty termination | `.claude/skills/patent-workflow/references/patent-rounds.md` |
| Paper retrieval branch | `.claude/skills/patent-workflow/references/paper-branch.md` |
| External `prior_art_literature.json` handling | `.claude/rules/external-prior-art.md` |
| Common knowledge evidence loop | `.claude/rules/common-knowledge.md` |
| `report.json` and `report.md` requirements | `.claude/rules/report-output.md` |

## Review notes

- Before treating v2 as production-ready, run the contract validator and a real Claude Code dry run against a small workspace; confirm the coordinator reads the needed contract files before each stage.
- On 2026-07-10, an isolated `/tmp` dry run passed for initialization (`f_result.json` + target fulltext -> canonical `task_info.json` + schema 3 / contract 2 state) and for the synthetic paper handoff (`NPL:paper_001` -> `a_results/NPL_paper_001.json`). MCP, web search and production workspace writes were disabled.
- Contract 3 replaces writable fixed agent-result paths with immutable `attempts/{task_key_fs}/{attempt_id}/` outputs and state-selected pointers. Contract 2 files remain read-only legacy inputs until individually validated and registered as legacy attempts.
- The README merge overlap was resolved in favor of semantic subagent names while retaining the operational documentation.
- The merge retained the existing `main` updates to `mcp_servers_mac/pyproject.toml` and `mcp_servers_mac/uv.lock`.
- Coordinator-only contracts use a skill so ordinary subagents do not inherit them. Path-scoped rules remain only for external input, common-knowledge, and report artifacts.
