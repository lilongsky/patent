"""Hash-bound identity for an OA citation Fetch, independent of root review."""
from __future__ import annotations

import importlib.util
from pathlib import Path


def _validator():
    spec = importlib.util.spec_from_file_location(
        "reply_fetch_context_validator", Path(__file__).with_name("validate_reply_round.py")
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def derive(root: Path, state: dict, round_id: str, doc_id: str) -> dict:
    """Require the exact registered OA and citation table, never a root guess."""
    validator = _validator()
    round_state = state.get("reply_rounds", {}).get(round_id)
    if validator.ROUND_RE.fullmatch(round_id or "") is None or not isinstance(round_state, dict):
        raise ValueError("Reply citation Fetch requires a registered reply round")
    if not round_state.get("oa_citations_file"):
        raise ValueError("Reply citation Fetch requires register_reply_citations first")
    errors: list[str] = []
    manifest, _hashes = validator.validate_manifest(root, round_id, round_state, errors)
    if manifest is not None:
        validator.validate_selected_case_documents(
            root, state, round_id, round_state, manifest, require_all=False, errors=errors
        )
    citations = validator.selected_reply_prior_art_doc_ids(root, state, round_id, round_state, errors)
    if errors:
        raise ValueError("Reply citation Fetch source contract is invalid: " + "; ".join(errors))
    if doc_id not in citations:
        raise ValueError("Reply citation Fetch doc_id is not in the registered OA citations")
    application = round_state.get("application_number")
    if not isinstance(application, str) or not application.strip():
        raise ValueError("Reply citation Fetch requires the registered application identity")
    oa = round_state["selected_case_documents"]["previous_office_action"]
    return {
        "reply_round_id": round_id,
        "task_id": application,
        "application_number": application,
        "oa_citations_file": round_state["oa_citations_file"],
        "oa_citations_sha256": round_state["oa_citations_sha256"],
        "oa_citations_snapshot_file": round_state["oa_citations_snapshot_file"],
        "previous_office_action": {
            key: oa[key] for key in ("task_key", "attempt_id", "result_file", "result_sha256", "file_path", "file_sha256")
        },
    }


def infer_round(root: Path, state: dict, doc_id: str) -> str:
    matches = []
    for round_id, record in state.get("reply_rounds", {}).items():
        if not isinstance(record, dict) or not record.get("oa_citations_file"):
            continue
        try:
            derive(root, state, round_id, doc_id)
        except ValueError:
            continue
        matches.append(round_id)
    if len(matches) != 1:
        raise ValueError("comparative Reply Fetch requires --reply-round-id and registered OA citations")
    return matches[0]
