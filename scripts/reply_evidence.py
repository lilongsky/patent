#!/usr/bin/env python3
"""Register the prior-art citations named by a selected office action.

The reply branch must get its literature universe from the selected OA itself.
This module keeps that binding small and deterministic: it extracts the first
publication number attached to each numbered OA reference, records the source
line and text, then installs one immutable table for the reply round.  State
is updated through :func:`update_state_checked` so a stale revision cannot
silently move the citation binding.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import re
import sys
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
_SECURITY_SPEC = importlib.util.spec_from_file_location(
    "reply_evidence_security", ROOT / "scripts" / "reply_security.py"
)
assert _SECURITY_SPEC and _SECURITY_SPEC.loader
SECURITY = importlib.util.module_from_spec(_SECURITY_SPEC)
_SECURITY_SPEC.loader.exec_module(SECURITY)
_UPDATER_SPEC = importlib.util.spec_from_file_location(
    "reply_evidence_updater", ROOT / "scripts" / "update_workflow_state.py"
)
assert _UPDATER_SPEC and _UPDATER_SPEC.loader
UPDATER = importlib.util.module_from_spec(_UPDATER_SPEC)
_UPDATER_SPEC.loader.exec_module(UPDATER)


ROUND_RE = re.compile(r"^oa_(\d{2})_reply$")
PUBLICATION_RE = re.compile(
    r"(?<![A-Za-z0-9])(?P<publication>(?:CN|EP|US|WO|JP|KR|DE|GB|FR|ES)"
    r"[A-Z]?\d{5,14}(?:[A-Z]\d?)?)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
# Chinese OA tables use ``编号 1``; generated/translated text commonly uses
# D1, [D1], No. 1 or ``对比文件1``.  Requiring the number before the
# publication avoids treating an arbitrary publication mentioned in prose as
# a cited document.
LABEL_RE = re.compile(
    r"(?:\bD\s*(?P<dnum>\d{1,2})\b|"
    r"(?:编号|对比文件|文献|文件|reference|ref\.?|no\.?|number)\s*"
    r"(?P<num>\d{1,2})\b|"
    r"^\s*(?P<bare>\d{1,2})\s*[.．、:：)\]]?)",
    re.IGNORECASE,
)
HEX_RE = re.compile(r"^[0-9a-f]{64}$")
SCHEMA_VERSION = 1


def citation_table_relative_path(round_id: str) -> str:
    """Return the fixed table path for a validated reply round id."""
    match = ROUND_RE.fullmatch(round_id) if isinstance(round_id, str) else None
    if match is None:
        raise ValueError("round_id must be oa_NN_reply")
    return f"reply_rounds/{round_id}/oa_{match.group(1)}_citations.json"


def normalize_publication_number(value: str) -> str:
    """Canonicalize common punctuation around a publication number."""
    value = re.sub(r"[\s\u00a0\-‐‑‒–—]", "", value).upper()
    # Chinese tables sometimes write CN 112527848 A.  The regex already
    # captures the contiguous form; this normalization also serves callers
    # that provide a number directly.
    return value


def _label_from_match(match: re.Match[str]) -> tuple[str, int] | None:
    raw = match.group("dnum") or match.group("num") or match.group("bare")
    if raw is None:
        return None
    number = int(raw)
    return f"D{number}", number


def extract_citations(text: str) -> list[dict[str, Any]]:
    """Extract numbered publication references from normalized OA text.

    The extractor is deliberately line based.  A line may contain several
    references, but only the first publication after a label is registered;
    the same label may occur again when the OA discusses the document and is
    required to resolve to the same publication number.
    """
    if not isinstance(text, str) or not text.strip():
        raise ValueError("selected office action text is empty")
    found: dict[str, dict[str, Any]] = {}
    for line_number, raw_line in enumerate(text.splitlines(), 1):
        line = " ".join(raw_line.split())
        if not line:
            continue
        labels = list(LABEL_RE.finditer(raw_line))
        publications = list(PUBLICATION_RE.finditer(raw_line))
        if not labels or not publications:
            continue
        for label_match in labels:
            label_data = _label_from_match(label_match)
            if label_data is None:
                continue
            label, _number = label_data
            after = [item for item in publications if item.start() >= label_match.end()]
            # If punctuation/whitespace caused the label match to end after
            # the publication, the next occurrence cannot be its evidence.
            publication_match = after[0] if after else None
            if publication_match is None:
                continue
            publication_number = normalize_publication_number(publication_match.group("publication"))
            record = {
                "label": label,
                "publication_number": publication_number,
                "source_line": line_number,
                "source_text": line,
            }
            previous = found.get(label)
            if previous is not None and previous["publication_number"] != publication_number:
                raise ValueError(
                    f"{label} maps to conflicting publications "
                    f"{previous['publication_number']} and {publication_number}"
                )
            found.setdefault(label, record)

    if not found:
        raise ValueError("selected office action contains no numbered publication citations")
    numbers = sorted(int(label[1:]) for label in found)
    if numbers != list(range(1, max(numbers) + 1)):
        raise ValueError("office-action citations must be numbered consecutively from D1")
    return [found[f"D{number}"] for number in numbers]


def build_citation_table(
    *, source_file: str, source_sha256: str, source_text: str
) -> dict[str, Any]:
    """Build and validate the immutable citation table payload."""
    if not isinstance(source_file, str) or not source_file.strip():
        raise ValueError("source_file must be a non-empty task-relative path")
    if not HEX_RE.fullmatch(source_sha256 or ""):
        raise ValueError("source_sha256 must be a SHA-256 digest")
    citations = extract_citations(source_text)
    return {
        "schema_version": SCHEMA_VERSION,
        "source_file": source_file,
        "source_sha256": source_sha256,
        "citations": citations,
    }


def serialize_table(table: dict[str, Any]) -> bytes:
    return (json.dumps(table, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _read_state(path: Path) -> dict[str, Any]:
    payload, _mode = UPDATER.read_state_readonly(path)
    state = json.loads(payload.decode("utf-8"))
    if not isinstance(state, dict):
        raise ValueError("workflow_state must be an object")
    return state


def _selected_oa_source(root: Path, state: dict[str, Any], round_id: str) -> tuple[str, str, Path]:
    rounds = state.get("reply_rounds")
    round_state = rounds.get(round_id) if isinstance(rounds, dict) else None
    if not isinstance(round_state, dict):
        raise ValueError(f"reply round {round_id} is not registered")
    selected = round_state.get("selected_case_documents")
    pointer = selected.get("previous_office_action") if isinstance(selected, dict) else None
    if not isinstance(pointer, dict):
        raise ValueError("selected previous_office_action is required before citation registration")
    source_file = pointer.get("file_path")
    source_sha256 = pointer.get("file_sha256")
    if not isinstance(source_file, str) or not isinstance(source_sha256, str):
        raise ValueError("selected previous_office_action must bind file_path and file_sha256")
    try:
        source_path = SECURITY.lexical_path(root, source_file)
        snapshot = SECURITY.read_path(source_path, "selected previous office action")
    except SECURITY.SecurityError as exc:
        raise ValueError(f"selected previous office action is unreadable: {exc}") from exc
    if snapshot.digest != source_sha256:
        raise ValueError("selected previous office action SHA-256 changed")
    try:
        text = SECURITY.decode_text(snapshot, "selected previous office action")
    except SECURITY.SecurityError as exc:
        raise ValueError(f"selected previous office action is not normalized text: {exc}") from exc
    return source_file, source_sha256, source_path


def register_citations(
    workspace_root: Path,
    notice_round: int | None = None,
    expected_revision: int | None = None,
    *,
    round_id: str | None = None,
    source_file: str | Path | None = None,
) -> dict[str, Any]:
    """Create/register the selected OA citation table atomically.

    ``expected_revision`` is checked while the updater lock is held.  The
    fixed table is content-addressed through its state hash and is idempotent
    when the same table was already registered.
    """
    root = Path(workspace_root).resolve()
    if round_id is None:
        if type(notice_round) is not int or not 0 < notice_round < 100:
            raise ValueError("notice_round must be 01-99")
        round_id = f"oa_{notice_round:02d}_reply"
    match = ROUND_RE.fullmatch(round_id)
    if match is None:
        raise ValueError("round_id must be oa_NN_reply")
    if type(expected_revision) is not int or expected_revision < 0:
        raise ValueError("expected_revision must be a non-negative integer")
    state_path = root / "workflow_state.json"
    initial: dict[str, Any] = {}

    def build_operations(state: dict[str, Any]):
        nonlocal initial
        rounds = state.get("reply_rounds")
        round_state = rounds.get(round_id) if isinstance(rounds, dict) else None
        if not isinstance(round_state, dict):
            raise ValueError(f"reply round {round_id} is not registered")
        status = round_state.get("status")
        if status not in {"awaiting_input", "input_ready", "amendment_reviewed"}:
            raise ValueError("citation registration is only allowed before reply evidence is consumed")
        selected_file, selected_sha, selected_path = _selected_oa_source(root, state, round_id)
        if source_file is not None:
            supplied = str(source_file)
            if supplied != selected_file:
                raise ValueError("source_file must equal selected previous_office_action file_path")
        source_snapshot = SECURITY.read_path(selected_path, "selected previous office action")
        source_text = SECURITY.decode_text(source_snapshot, "selected previous office action")
        table = build_citation_table(
            source_file=selected_file,
            source_sha256=selected_sha,
            source_text=source_text,
        )
        payload = serialize_table(table)
        table_sha = hashlib.sha256(payload).hexdigest()
        table_rel = citation_table_relative_path(round_id)
        snapshot_rel = f".reply-snapshots/{table_sha}.json"
        initial = {
            "table": table,
            "payload": payload,
            "table_sha256": table_sha,
            "table_rel": table_rel,
            "snapshot_rel": snapshot_rel,
            "source_snapshot": source_snapshot,
        }
        existing = {
            round_state.get("oa_citations_file"),
            round_state.get("oa_citations_sha256"),
            round_state.get("oa_citations_snapshot_file"),
        }
        desired = {table_rel, table_sha, snapshot_rel}
        if existing == desired:
            return UPDATER._NO_STATE_CHANGE
        if any(value is not None for value in existing):
            raise ValueError("reply citation binding already exists with different content")
        return [
            {"op": "add", "path": f"/reply_rounds/{round_id}/oa_citations_file", "value": table_rel},
            {"op": "add", "path": f"/reply_rounds/{round_id}/oa_citations_sha256", "value": table_sha},
            {"op": "add", "path": f"/reply_rounds/{round_id}/oa_citations_snapshot_file", "value": snapshot_rel},
        ]

    def before_replace() -> None:
        if not initial:
            return
        SECURITY.install_bytes(
            root / initial["table_rel"], initial["payload"],
            allow_existing_same=True, label="reply citation table",
        )
        SECURITY.install_bytes(
            root / initial["snapshot_rel"], initial["payload"],
            allow_existing_same=True, label="reply citation table snapshot",
        )

    new_revision = UPDATER.update_state_checked(
        state_path, expected_revision, build_operations, before_replace=before_replace
    )
    if not initial:
        # An idempotent call still returns the current registered pointer.
        state = _read_state(state_path)
    else:
        state = _read_state(state_path)
    round_state = state.get("reply_rounds", {}).get(round_id, {})
    return {
        "status": "reused" if new_revision == expected_revision else "registered",
        "reply_round_id": round_id,
        "revision": new_revision,
        "oa_citations_file": round_state.get("oa_citations_file"),
        "oa_citations_sha256": round_state.get("oa_citations_sha256"),
        "oa_citations_snapshot_file": round_state.get("oa_citations_snapshot_file"),
        "citations": initial.get("table", {}).get("citations") if initial else None,
    }


# Friendly aliases used by callers/tests during the transition.
register_reply_citations = register_citations
extract_citation_table = build_citation_table


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--workspace-root", required=True, type=Path)
    parser.add_argument("--notice-round", type=int)
    parser.add_argument("--round-id")
    parser.add_argument("--expected-revision", required=True, type=int)
    parser.add_argument("--source-file")
    args = parser.parse_args()
    try:
        result = register_citations(
            args.workspace_root,
            args.notice_round,
            args.expected_revision,
            round_id=args.round_id,
            source_file=args.source_file,
        )
    except (OSError, UnicodeError, ValueError, SECURITY.SecurityError) as exc:
        print(f"REPLY_CITATION_REGISTRATION_FAILED: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
