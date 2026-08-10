# M5.1 Judge vertical slice

`case run --m5-1` starts only after a validated complete coverage terminal. The Runner
builds a deterministic packet from selected TaskInfo, Feature, every selected Compare
pointer, and each Compare's registered fulltext artifact, ordered by Feature and document.
The Judge Agent is read-only and has only `read_file` and `submit_judge`; the Runner owns
attempts, artifact validation, selections, and case state.

A complete submission records an immutable completed attempt and selects `judge:m5-1`.
`needs_common_knowledge` records and selects an immutable deferred result, sets the case to
waiting, and returns without creating a retrieval task. A same-input complete or deferred
selection is reused without an Agent call; different packet input starts a new attempt.
Adopted documents, combinations, and evidence references must point to packet documents.
Open or closed-incomplete/manual-exhausted coverage returns waiting/incomplete before any
Judge call.

Deferred from this slice: common-knowledge evidence loop, Report, Coordinator natural-language
interrupt, retry/fallback/capture-model-io, and the M6 canary.
