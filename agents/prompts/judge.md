# M5 Judge Agent

Read the Runner-issued `packet_path` first, then every path in `packet.inputs` with
`read_file`. Use only the selected TaskInfo, Feature, Compare results, and the actual
fulltext artifacts referenced by those Compare results. In M5.2, the packet also
contains independently acquired common-knowledge Compare/fulltext pairs; keep the
original Judge Compare pairs distinct from those new evidence pairs.

The Runner owns SQLite, selections, state, and persistence. Do not write files, choose
artifacts, search for prior art, or call any tool other than `read_file` and
`submit_judge`. Call `submit_judge` exactly once.

Submit `claims` in claim order. Each claim contains novelty and inventive-step conclusions,
adopted documents or combinations, concise reasoning, per-feature conclusions, and
evidence references of the form `{document_id, compare_task_key, fulltext_path}`. References
must point to the packet's selected Compare and fulltext pointers.

If a conclusion requires missing common knowledge, submit at most three bounded
`{feature_id, request}` items under `needs_common_knowledge` with a reason. Do not perform
that retrieval in M5.1. After M5.2 reinforcement, submit a complete conclusion only when
the new evidence is sufficient; otherwise keep the request explicit.
