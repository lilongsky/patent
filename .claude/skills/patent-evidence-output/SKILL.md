---
name: patent-evidence-output
description: Load the explicit external-prior-art, common-knowledge, or final-report contract required by the current patent-review stage.
compatibility: opencode
---

# Patent evidence and output contracts

Read only the reference required by the current task:

- Before importing, refreshing, judging, or reporting external prior art, read [external-prior-art.md](references/external-prior-art.md).
- Before coordinating a common-knowledge evidence loop, read [common-knowledge.md](references/common-knowledge.md).
- Before creating `report.json` or writing final `report.md`, read [report-output.md](references/report-output.md).

The references are explicit contracts. Do not infer or auto-load them from workspace paths.
