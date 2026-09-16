---
name: patent-workflow
description: Coordinator-only control contract for starting, resuming, scheduling, recovering, or completing a patent review under workspace/*/workflow_state.json. Use before the patent-examiner coordinator writes workflow state, launches a subagent, selects an attempt, advances patent or paper retrieval rounds, evaluates barriers, or resumes after interruption or compaction. Do not preload into feature, search, screen, fetch, compare, judge, paper, or pscreen subagents.
---

# Patent Workflow

Keep detailed coordinator contracts out of ordinary subagent contexts. Load only the references required for the current coordination decision.

## Route references

1. Before initializing or resuming `workflow_state.json`, read:
   - [workflow-state.md](references/workflow-state.md)
   - [attempt-recovery.md](references/attempt-recovery.md)
2. Before registering, launching, retrying, selecting, or abandoning any attempt, read [attempt-recovery.md](references/attempt-recovery.md).
3. Before advancing a patent `search -> screen -> fetch -> compare` round, recomputing a patent gap, deduplicating documents, or evaluating the novelty/judge barrier, read [patent-rounds.md](references/patent-rounds.md).
4. Before advancing `paper -> pscreen -> fetch -> compare`, switching paper/patent source order, or handling a manual-paper-fulltext barrier, read [paper-branch.md](references/paper-branch.md).
5. Before registering, launching, resuming, or terminalizing a contract-6 WebSearch goal or binding a WebSearch candidate to `external_document`, read [web-search-fallback.md](references/web-search-fallback.md).
6. Before importing a prior office action, amended claims, applicant statement, or routing a reply branch, read [reply-office-action.md](references/reply-office-action.md).

Read multiple references only when the decision crosses those boundaries. Treat the references as coordinator contracts: pass only the small task-local subset needed by a subagent in its delegation message; never ask a subagent to load this skill or its coordinator references.

After changing state, preserve immutable attempt results, increment the state revision, and keep all selected pointers explicit.
