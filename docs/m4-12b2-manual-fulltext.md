# M4.12b2 manual fulltext resolution

M4.12b2 resolves one unresolved candidate from the currently selected,
validated M4.12b1 consolidated manual barrier. It does not accept an
arbitrary document or path and does not rewrite M4.12b1 history.

## Contract

- The CLI entry point is `case manual-fulltext submit|decline|abandon`.
  Submit accepts a local PDF or UTF-8 Markdown file; decline and abandon
  require an explicit reason and never accept a file.
- A submit is bound to the current barrier pointer and exactly one safe
  `external_doc_id`. The source is read through the stable-FD/path/hash
  boundary and copied into an attempt-local immutable snapshot.
- PDF input uses the existing MCP PDF and OCR adapters. Markdown is a
  controlled `manual_markdown` source. Both routes must use the existing Fetch
  four-tool contract and then produce a selected Compare; a script cannot
  forge success or coverage.
- The manual SHA is the attempt identity. Repeating the same candidate and
  SHA resumes existing evidence without Fetch/OCR/Compare replay. A different
  SHA creates a new immutable attempt and leaves prior partial or failed
  evidence unchanged.
- Each submitted or declined candidate appends one resolution and one new
  M4.12b2 barrier snapshot. Only `disclosed` feature comparisons from the new
  selected Compare contribute coverage. Unresolved candidates keep the case
  in `waiting_user/manual_paper_pdf`.
- A decline is an explicit `user_declined` or `manual_abandoned` action. Its
  receipt contains only safe candidate/barrier identity, enum, timestamp,
  sequence, and hash/count summaries. It is not coverage and never creates a
  Compare. A closed barrier with remaining gaps is `incomplete/manual_exhausted`;
  M5.1 may proceed from the remaining validated Compare evidence only after every
  candidate has such an explicit resolution.

## Deferred

Judge, Report, M5, gap-route merge/stagnation, common-knowledge handling,
provider canaries, real network calls, UI, a general scheduler, schema or
migration changes, and dependency changes remain out of scope.
