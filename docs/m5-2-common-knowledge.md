# M5.2 common-knowledge reinforcement

M5.2 consumes only the selected M5.1 Judge result whose
`needs_common_knowledge` contains one to three Feature requests. The Runner
persists a deterministic `judge:m5-2` packet and keeps the selected M5.1 packet
immutable.

Each request is independent and runs through the existing normal
Search → Screen → Fetch → Compare path. Search excludes every document in the
original Judge packet (D1/D2) and earlier reinforcement attempts. Compare keeps
the ordinary fulltext contract and must conclude every selected Feature; only a
`disclosed` conclusion for the requested Feature becomes reinforcement evidence.

The loop permits at most two rounds and at most three independent evidence
documents per request. A completed evidence set creates a new Judge attempt with
the new Compare/fulltext pointers and selects it only after the existing M5.1
schema validator accepts a complete result. Insufficient evidence, malformed
model output, and ordinary agent failures produce a controlled waiting/error
snapshot without selecting the new Judge.

The M5.2 input contract includes the selected M5.1 pointer, request list,
excluded document IDs, and limits. Same-input resume reuses the selected packet
and deterministic round artifacts; a changed M5.1 selection creates a new
attempt. Report, Coordinator natural-language interrupt, route retry/fallback,
model I/O capture, M6, and network canary remain deferred.
