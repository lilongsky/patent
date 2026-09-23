---
name: patent-workflow
description: Coordinator-only routing for intent, material, workflow state, attempts, retrieval rounds, recovery, and completion under contract v7. Load before the coordinator changes workflow state or dispatches a task.
---

# Patent Workflow

At the start of coordination, read [the shared v7 agent contract](references/agent-contract-v7.md) and use this file to select only the references needed for the current decision. The coordinator is the accountable review lead: it normally delegates, can take over a business role, and uses that role's method and acceptance checks when it does so. Do not claim that delegation creates an independent blind review.

All workflow changes use `scripts/coordinator_action.py --state ABS_PATH <action>` as defined in [Coordinator Actions v7](references/coordinator-actions-v7.md). Do not reconstruct its dispatch envelope or payload from legacy helpers, shell inspection, or directory scans. Legacy state and attempts stay unchanged and use their version-specific compatibility path.

## Route references

1. For a fresh request with a target, exact user files, publication IDs, report citations, or other materials, read [Material Intake v7](references/material-intake-v7.md) and [Direct Fetch Bootstrap](references/direct-fetch-bootstrap.md) before importing or registering an item. A fresh target still enters the normal Feature and retrieval pipeline after target Fetch and `task_info.json`; direct user material does not replace Search/Screen coverage.
2. Before selecting an existing case root, inspecting old state, continuing work, or recovering a task, read [Workflow State](references/workflow-state.md) and [Attempt Recovery](references/attempt-recovery.md).
3. Before creating, dispatching, accepting, or settling a root-review attempt, read the relevant action section in [Coordinator Actions v7](references/coordinator-actions-v7.md). Reply and proactive-amendment attempts still use their separately routed contract-6 helpers; do not send them through v7 actions. For stage-specific output or recovery rules, also read the routed reference for that stage.
4. Before advancing a patent `Search → Screen → Fetch → Compare` route, calculating gaps, or evaluating the Judge barrier, read [Patent Rounds](references/patent-rounds.md).
5. Before advancing `Paper → PScreen → Fetch → Compare`, changing paper/patent source order, or handling a manual paper full-text barrier, read [Paper Branch](references/paper-branch.md).
6. For v7 Web rounds, use `open_web_round` and the returned `workflow_v7_web.py` dispatch documented in [Coordinator Actions v7](references/coordinator-actions-v7.md). Read [Web Search Fallback](references/web-search-fallback.md) only for a case whose recorded route uses its separate contract-6 WebSearch contract; that legacy state schema is not a v7 adapter. Before using archive history evidence in a downstream stage, also read [web-history-integration.md](../../../docs/web-history-integration.md).
7. Before importing an office action, applicant statement, amended claims, or routing a reply branch, read [Reply Office Action](references/reply-office-action.md) and [Attempt Recovery](references/attempt-recovery.md).
8. Before starting the independent proactive-amendment route, read [Proactive Amendment](references/proactive-amendment.md) and the applicable Fetch, evidence-output, and report references.

Load no coordinator reference into a specialist's context. Pass specialists the minimum task-local inputs and method references they need. `fetch` uses [fetch-document/SKILL.md](../fetch-document/SKILL.md), which separately routes shared role rules and exactly one document-mode reference.

The current user intent supersedes earlier task scope. Track explicit material-processing obligations separately from evidence readiness. When the user says to handle every item, record a disposition for each and perform each specifically requested action when its identity and hard boundaries permit it; a relevance/disposition decision alone does not fulfill a requested Fetch or Compare. Block only the affected ambiguous item and continue independent obligations.
