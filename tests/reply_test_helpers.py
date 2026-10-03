"""Shared fixture writer helpers for immutable reply-round selections."""

from __future__ import annotations

from pathlib import Path


def claim_features(claims: list[dict], *, split_first: bool = False) -> list[dict]:
    features = [{
        "id": f"F{index}", "source_claim": claim["claim_number"],
        "source_claim_type": claim["type"], "source_claim_category": claim["category"],
        "claim_quote": claim["text"], "claim_anchor": {"start": 0, "end": len(claim["text"])},
        "feature_cn": claim["text"], "feature_en": "device", "feature_native_en": "device",
        "synonyms_cn": [], "key_terms_cn": [], "synonyms_en": ["apparatus"],
        "translation_variants_en": ["device", "apparatus"], "key_terms_en": ["device"],
        "is_essential": True, "retrieval_priority": 1, "retrieval_reason": "Exact selected claim limitation",
    } for index, claim in enumerate(claims, 1)]
    if split_first and features:
        first = features[0]
        text = first["claim_quote"]
        boundary = max(1, len(text) // 2)
        left, right = dict(first), dict(first)
        left.update(claim_quote=text[:boundary], claim_anchor={"start": 0, "end": boundary}, feature_cn=text[:boundary])
        right.update(claim_quote=text[boundary:], claim_anchor={"start": boundary, "end": len(text)}, feature_cn=text[boundary:])
        features[:1] = [left, right]
        for index, feature in enumerate(features, 1):
            feature["id"] = f"F{index}"
    return features


def comparison_rows(features: list[dict], *, full: bool = False) -> list[dict]:
    return [{
        "feature_id": item["id"], "feature_text": item["claim_quote"],
        "match_status": "full" if full else "missing", "evidence_type": "direct_quote" if full else "none",
        "evidence_quote": item["claim_quote"] if full else "", "disclosure_location": "Prior art claims" if full else "",
        "reason": "The selected original passage discloses this limitation." if full else "No passage in the selected full text discloses this limitation.",
    } for item in features]


def judge_legal_conclusions(claims: list[dict], *, allowable: bool | None = False, doc_ids: list[str] | None = None) -> dict:
    rejection = "none" if allowable is True else "inventive_step" if allowable is False else None
    return {
        "claims_allowable": allowable, "rejection_type": rejection,
        "novelty_conclusion": "The selected comparisons define the novelty assessment for each current claim.",
        "inventive_step_conclusion": "The existing evidence and reviewed prior common-knowledge basis define the inventive-step assessment.",
        "office_action_reasoning": "The selected evidence supports the stated per-claim legal findings.",
        "claim_results": [{"claim_number": claim["claim_number"], "claims_allowable": allowable,
            "rejection_type": rejection, "missing_features": [], "compare_doc_ids": doc_ids or ["D1"]}
            for claim in claims],
    }


_POINTER_FIELDS = (
    "selected_amendment_review",
    "selected_reply_precheck",
    "selected_reply_review",
    "selected_reply",
)
_SOURCE_FIELDS = (
    ("result_file", "result_snapshot_file"),
    ("output_file", "output_snapshot_file"),
    ("attempt_output_file", "attempt_output_snapshot_file"),
    ("file_path", "file_snapshot_file"),
    ("claim_anchor_file", "claim_anchor_snapshot_file"),
)


def _pointers(round_state: dict) -> list[dict]:
    pointers = [
        value
        for value in (round_state.get("selected_case_documents") or {}).values()
        if isinstance(value, dict)
    ]
    pointers.extend(
        value for field in _POINTER_FIELDS
        if isinstance(value := round_state.get(field), dict)
    )
    evidence = round_state.get("selected_evidence_recheck")
    if isinstance(evidence, dict):
        pointers.extend(
            value for value in (evidence.get("feature"), evidence.get("judge"), *(evidence.get("compares") or []))
            if isinstance(value, dict)
        )
    return pointers


def ensure_selection_snapshots(
    root: Path, state: dict, security, *, include_root: bool = False
) -> None:
    """Add missing snapshot bindings while preserving existing bindings verbatim."""
    root = Path(root).resolve()
    snapshots = {}
    pending: list[tuple[dict, str, object]] = []

    def read(relative: object, label: str):
        if not isinstance(relative, str):
            return None
        try:
            return security.read_relative(root, relative, label)
        except (OSError, security.SecurityError):
            return None

    def bind(value: dict) -> None:
        for source_field, snapshot_field in _SOURCE_FIELDS:
            relative = value.get(source_field)
            snapshot = read(relative, f"fixture {source_field}")
            hash_field = {
                "result_file": "result_sha256",
                "output_file": "result_sha256",
                "attempt_output_file": "result_sha256",
                "file_path": "file_sha256",
                "claim_anchor_file": "claim_anchor_sha256",
            }.get(source_field)
            if snapshot is None or not isinstance(value.get(hash_field), str):
                continue
            if snapshot.digest != value[hash_field]:
                continue
            snapshots.setdefault(snapshot.path, snapshot)
            expected = security.snapshot_path(root, snapshot).relative_to(root)
            if value.get(snapshot_field) == str(expected):
                continue
            value.pop(snapshot_field, None)
            pending.append((value, snapshot_field, snapshot))

    for round_state in (state.get("reply_rounds") or {}).values():
        if not isinstance(round_state, dict):
            continue
        for source_field, snapshot_field in (
            ("input_manifest_file", "input_manifest_snapshot_file"),
            ("oa_task_info_file", "oa_task_info_snapshot_file"),
        ):
            snapshot = read(round_state.get(source_field), f"fixture {source_field}")
            hash_field = {
                "input_manifest_file": "input_manifest_sha256",
                "oa_task_info_file": "oa_task_info_sha256",
            }[source_field]
            if snapshot is None or not isinstance(round_state.get(hash_field), str):
                continue
            if snapshot.digest != round_state[hash_field]:
                continue
            snapshots.setdefault(snapshot.path, snapshot)
            expected = security.snapshot_path(root, snapshot).relative_to(root)
            if round_state.get(snapshot_field) == str(expected):
                continue
            round_state.pop(snapshot_field, None)
            pending.append((round_state, snapshot_field, snapshot))
        for pointer in _pointers(round_state):
            bind(pointer)

    if include_root:
        for task in (state.get("tasks") or {}).values():
            if (
                not isinstance(task, dict)
                or task.get("reply_round_id") is not None
                or task.get("agent") not in {"feature", "compare", "judge"}
                or not isinstance(task.get("selected_attempt"), str)
            ):
                continue
            attempts = task.get("attempts")
            matches = [
                attempt for attempt in attempts
                if isinstance(attempt, dict)
                and attempt.get("attempt_id") == task["selected_attempt"]
            ] if isinstance(attempts, list) else []
            if len(matches) != 1:
                continue
            attempt = matches[0]
            snapshot = read(attempt.get("output_file"), "fixture root output_file")
            if snapshot is None or snapshot.digest != attempt.get("result_sha256"):
                continue
            snapshots.setdefault(snapshot.path, snapshot)
            expected = security.snapshot_path(root, snapshot).relative_to(root)
            if attempt.get("result_snapshot_file") == str(expected):
                continue
            attempt.pop("result_snapshot_file", None)
            pending.append((attempt, "result_snapshot_file", snapshot))

    bindings, _created = security.materialize(root, list(snapshots.values())) if snapshots else ({}, ())
    for value, snapshot_field, snapshot in pending:
        destination = bindings.get(snapshot.path)
        if destination is not None and snapshot_field not in value:
            value[snapshot_field] = str(destination.relative_to(root))


def rebuild_selection_binding(root: Path, state: dict, security) -> None:
    """Rebuild an intentionally changed test selection from its live payloads.

    This is a fixture-builder operation, not validator compatibility: callers
    must opt in after changing a payload that is meant to remain selected.
    Paths are never inferred or changed; only hashes and snapshots are rebuilt.
    """
    root = Path(root).resolve()

    def read(relative: object, label: str):
        if not isinstance(relative, str):
            return None
        try:
            return security.read_relative(root, relative, label)
        except (OSError, security.SecurityError):
            return None

    def digest(value: dict, source_field: str, hash_field: str):
        snapshot = read(value.get(source_field), f"fixture {source_field}")
        if snapshot is not None:
            value[hash_field] = snapshot.digest
        return snapshot

    def registered(pointer: dict) -> dict | None:
        task_key = pointer.get("task_key")
        attempt_id = pointer.get("attempt_id")
        tasks = state.get("tasks")
        task = tasks.get(task_key) if isinstance(tasks, dict) and isinstance(task_key, str) else None
        attempts = task.get("attempts") if isinstance(task, dict) else None
        matches = [
            attempt for attempt in attempts
            if isinstance(attempt, dict) and attempt.get("attempt_id") == attempt_id
        ] if isinstance(attempts, list) else []
        return matches[0] if len(matches) == 1 else None

    for round_state in (state.get("reply_rounds") or {}).values():
        if not isinstance(round_state, dict):
            continue
        for source_field, hash_field in (
            ("input_manifest_file", "input_manifest_sha256"),
            ("oa_task_info_file", "oa_task_info_sha256"),
        ):
            digest(round_state, source_field, hash_field)
        for pointer in _pointers(round_state):
            result = digest(pointer, "result_file", "result_sha256")
            if result is None:
                result = digest(pointer, "output_file", "result_sha256")
            digest(pointer, "file_path", "file_sha256")
            digest(pointer, "claim_anchor_file", "claim_anchor_sha256")
            attempt = registered(pointer)
            if attempt is not None:
                attempt_result = read(attempt.get("output_file"), "fixture registered attempt output")
                if attempt_result is not None:
                    attempt["result_sha256"] = attempt_result.digest
                anchor = read(attempt.get("claim_anchor_file"), "fixture registered attempt anchor")
                if anchor is not None:
                    attempt["claim_anchor_sha256"] = anchor.digest

        reply = round_state.get("selected_reply")
        if not isinstance(reply, dict):
            continue
        output = read(reply.get("output_file"), "fixture selected reply delivery")
        attempt_output = reply.get("attempt_output_file")
        if output is not None and isinstance(attempt_output, str):
            destination = root / attempt_output
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(output.data)
            reply["result_sha256"] = output.digest
            attempt = registered(reply)
            if attempt is not None:
                attempt["result_sha256"] = output.digest

    ensure_selection_snapshots(root, state, security)
