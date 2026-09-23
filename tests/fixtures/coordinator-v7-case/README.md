# Coordinator v7 replay fixture

This read-only, 14-file fixture contains selected public patent artifacts for
target `CN116541649A`, including the older Fetch full texts for
`CN115034454A` and `CN115659845A`, their prior Compare drafts, and the
supplementary review report used for citation extraction. `snapshot-manifest.json`
records the SHA-256 and byte count of every copied original.

`tests/test_coordinator_v7_acceptance.py` verifies those bytes before copying
them into a disposable checkout. It runs real coordinator registration,
dispatch, result publication, and acceptance code there; generated acceptance
receipts are controlled test inputs and no external provider is called. The
local paper/PDF normalization cases use controlled Markdown output to exercise
the registered-normalization contract; they do not perform OCR or provider
retrieval.
