---
name: patent-evidence-output
description: Coordinator-only contracts for a registered external prior-art catalog, a judge-requested common-knowledge loop, or final report output. Do not use for direct user publication IDs, explicitly staged local files used as target/comparative Fetch inputs, review-support material, or initial Fetch. Explicitly classified external-prior-art catalogs/reports and common-knowledge sources still use this skill.
---

# Patent evidence and output contracts

This skill is stage-gated. It is not part of fresh-case or Fetch bootstrap.
Read only the reference required by the current decision:

- Before importing, refreshing, judging, or reporting external prior art, read [external-prior-art.md](references/external-prior-art.md).
- Before coordinating a common-knowledge evidence loop, read [common-knowledge.md](references/common-knowledge.md).
- Before creating `report.json` or writing final `report.md`, read [report-output.md](references/report-output.md).

Direct `user_publication_id` and `user_local_pdf` comparative inputs remain in
the patent Fetch/Compare contract. A `review_support_document` remains a
separate context input. None of these classifications loads
`external-prior-art.md`, and a path or directory name must never promote a
user file into an external prior-art catalog. The references are explicit
contracts; Do not infer or auto-load them from workspace paths.
