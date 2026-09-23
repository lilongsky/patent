---
name: patent-evidence-output
description: Stage-gated evidence and final-report references. Use only when the current task requires external prior-art catalog handling, a Judge-requested common-knowledge loop, or final report drafting/acceptance.
---

# Patent Evidence and Output

Load only the reference required by the current decision:

- Before importing, refreshing, judging, or reporting a registered external prior-art catalog, read [external-prior-art.md](references/external-prior-art.md).
- Before coordinating a common-knowledge evidence loop, read [common-knowledge.md](references/common-knowledge.md).
- Before drafting or accepting the final report, read [report-output.md](references/report-output.md).

The coordinator's [Material Intake v7](../patent-workflow/references/material-intake-v7.md) governs provenance, candidate extraction, exact spans, identity resolution, and purpose assignment. `document_review` does not itself establish evidence. For `novelty_search`, `gap_search`, or `common_knowledge_evidence`, a user-supplied citation follows the same identity, date, full-text, Compare, and Judge requirements as another candidate of that purpose. Importing a file or seeing a citation does not automatically add it to an external prior-art catalog or make it admissible.

Legacy `review_support_document` records remain readable as their recorded context classification. Do not apply that legacy label automatically to new materials; use the v7 registered purpose and validated downstream role.
