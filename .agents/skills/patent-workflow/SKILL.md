---
name: patent-workflow
description: Coordinator-only control contract for starting, resuming, scheduling, recovering, or completing a patent review under the task-local workspace_root/workflow_state.json. Use before the coordinator writes workflow state, launches a subagent, selects an attempt, advances patent or paper retrieval rounds, evaluates barriers, or resumes after interruption or compaction. Do not preload into feature, search, screen, fetch, compare, judge, paper, or pscreen subagents.
---

# Patent Workflow

Keep detailed coordinator contracts out of ordinary subagent contexts. Load only the references required for the current coordination decision.

## Route references

1. Before selecting the case root, initializing or resuming `workflow_state.json`, read:
   - [workflow-state.md](references/workflow-state.md)
   - [attempt-recovery.md](references/attempt-recovery.md)
2. Before registering, launching, retrying, selecting, or abandoning any attempt, read [attempt-recovery.md](references/attempt-recovery.md).
3. Before advancing a patent `search -> screen -> fetch -> compare` round, recomputing a patent gap, deduplicating documents, or evaluating the novelty/judge barrier, read [patent-rounds.md](references/patent-rounds.md).
4. Before advancing `paper -> pscreen -> fetch -> compare`, switching paper/patent source order, or handling a manual-paper-fulltext barrier, read [paper-branch.md](references/paper-branch.md).
5. Before registering, launching, resuming, or terminalizing a contract-6 WebSearch goal or binding a WebSearch candidate to `external_document`, read [web-search-fallback.md](references/web-search-fallback.md).
6. Before importing a prior office action, amended claims, applicant statement, or routing a reply branch, read [reply-office-action.md](references/reply-office-action.md).
7. Before starting an independent active-amendment review from public text plus amended claims, read [proactive-amendment.md](references/proactive-amendment.md).
8. Before selecting a WebSearch candidate for historical verification, or before
   passing a history-enabled Fetch into Compare/Judge/Report, read the
   repository integration contract [web-history-integration.md](../../../docs/web-history-integration.md).

仅在当前决策跨越边界时读取多个 reference。将这些 reference 视为 coordinator 合同：在委派消息中只传递 subagent 所需的最小 task-local 子集；不得要求 subagent 加载本 Skill 或其 coordinator reference。

After changing state, preserve immutable attempt results, increment the state revision, and keep all selected pointers explicit.

History-enabled WebSearch candidates keep the normal case-only attempt chain.
Search/coordinator owns `high_relevance`; Fetch verifies any page-claimed early
date and, when either trigger applies, must call the sole
`mcp__web_history__check_web_history` tool with absolute case paths. A wider
lookup when both triggers apply does not remove the early-page current-content
fallback. The receipt, selected snapshot and normalized body must be validated
before Compare/Judge/Report consume them; missing historical body leaves a
late or unknown page as a lead.

Before dispatching a registered agent, use `scripts/prepare_agent_dispatch.py` with the same absolute `workspace_root`, state path, `task_key`, and `attempt_id`. It derives the registered attempt paths and performs the capability gate; a `capability_unavailable` checkpoint keeps the attempt running for later recovery and must not be treated as a no-candidate result or an instruction to restart the case.

Before any continue, model change, context restore, or stage-failure recovery, run the read-only checkpoint entry `python3 scripts/recovery_checkpoint.py --workspace-root "{workspace_root}" --state "{workspace_root}/workflow_state.json" --trigger <continue|model-change|stage-failure>`. Use its exact `checkpoint` and `revision` for the decision; all three triggers inspect the same state and must return the same checkpoint. A missing state, empty root, or archive mismatch returns `manual_recovery_required`; the entry never restarts or mutates a case.
