# Claude Contract Split Migration Map

This worktree rewrites the Claude Code contract without changing the original worktree.

## Git/worktree

- Source worktree: `{source_worktree}`
- New worktree: `{claude_contract_worktree}`
- Branch: `codex/claude-contract-split`
- The original worktree had uncommitted edits when this branch was created. Agent files were regenerated from the current source worktree, not only from HEAD.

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
| `workflow_state.json` control plane and resume logic | `.claude/rules/workflow-state.md` |
| CDFA barriers, deduplication, gap search, novelty termination | `.claude/rules/cdfa-rounds.md` |
| Paper GH/GHFA branch | `.claude/rules/paper-branch.md` |
| External `prior_art_literature.json` handling | `.claude/rules/external-prior-art.md` |
| Common knowledge evidence loop | `.claude/rules/common-knowledge.md` |
| `report.json` and `report.md` requirements | `.claude/rules/report-output.md` |

## Review notes

- This branch intentionally does not commit changes.
- The original source worktree is untouched.
- Before merge, run a real Claude Code dry run against a small workspace and confirm the coordinator reads the needed contract files before each stage.
- Claude Code 2.1.204 supports `.claude/rules/` with `paths` frontmatter; this branch uses that mechanism.
