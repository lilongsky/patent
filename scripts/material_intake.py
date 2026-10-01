#!/usr/bin/env python3
"""Prepare immutable, content-addressed user materials and citation candidates.

This module deliberately does not write workflow state.  The coordinator owns
the atomic state transaction and can apply the returned records with its
existing state updater.  A staged file remains byte-for-byte identical to the
explicit input path; text extraction is only a source of unverified leads.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import importlib.util
import json
import re
import sys
from bisect import bisect_right
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parents[1]
WORKSPACE = (ROOT / "workspace").resolve()
SECURITY_SPEC = importlib.util.spec_from_file_location(
    "material_intake_security", ROOT / "scripts" / "reply_security.py"
)
assert SECURITY_SPEC and SECURITY_SPEC.loader
SECURITY = importlib.util.module_from_spec(SECURITY_SPEC)
SECURITY_SPEC.loader.exec_module(SECURITY)

SOURCE_TYPES = frozenset({"user", "material_citation", "retrieval"})
PURPOSES = frozenset(
    {"document_review", "novelty_search", "gap_search", "common_knowledge_evidence"}
)
DISPOSITIONS = frozenset(
    {"proceed", "duplicate", "irrelevant", "out_of_scope", "unresolved"}
)
IDENTITY_STATUSES = frozenset({"unverified", "verified", "rejected"})
IDENTITY_BLOCK_REASON = "resolve this candidate identity before the requested action can start"
IDENTITY_BLOCK_REASONS = frozenset({
    IDENTITY_BLOCK_REASON,
    "resolve identity first",
    "resolve candidate identity before Fetch/Compare",
})
ALLOWED_SUFFIXES = frozenset({".pdf", ".md", ".txt", ".html", ".htm"})
SAFE_SUFFIX_RE = re.compile(r"^\.[a-z0-9]{1,10}$")
PUBLICATION_RE = re.compile(r"\b[A-Z]{2}[0-9]{1,15}[A-Z][0-9]?\b", re.IGNORECASE)
PUBLICATION_BUNDLE_RE = re.compile(
    r"\b[A-Z]{2}[0-9]{1,15}[A-Z][0-9]?(?:/[A-Z])\b", re.IGNORECASE
)
DOI_RE = re.compile(r"(?<![A-Za-z0-9.])10\.\d{4,9}/[^\s<>\"'{}|\\^`]+", re.IGNORECASE)
URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
TRAILING_URL_PUNCTUATION = ".,;:!?)]}"
REFERENCE_HEADING_RE = re.compile(
    r"^\s{0,3}(?:#{1,6}\s*)?(?:references|bibliography|参考文献|引用文献)\s*#*\s*$",
    re.IGNORECASE,
)
REFERENCE_ITEM_RE = re.compile(r"^\s*(?:\[(\d{1,4})\]|\(?\d{1,4}[.)])\s+\S")
REPORT_TABLE_ROW_RE = re.compile(r"^\s*\|\s*\*\*(D\d{1,3})\*\*\s*\|", re.IGNORECASE)
REPOSITORY_SLUG_RE = re.compile(r"(?<![A-Za-z0-9_.-])([A-Za-z0-9_.-]{1,39}/[A-Za-z0-9_.-]{1,100})(?![A-Za-z0-9_.-])")


class MaterialIntakeError(ValueError):
    """The explicitly supplied material cannot be safely prepared."""


def _clean_string(value: object, label: str) -> str:
    if not isinstance(value, str) or not value:
        raise MaterialIntakeError(f"{label} must be a non-empty string")
    if "\x00" in value or any(ord(char) < 32 and char not in "\r\n\t" for char in value):
        raise MaterialIntakeError(f"{label} contains a control character")
    return value


def _normalise_purposes(values: object) -> list[str]:
    if values is None:
        return []
    if isinstance(values, str):
        values = [values]
    if not isinstance(values, (list, tuple, set, frozenset)):
        raise MaterialIntakeError("purposes must be a list of supported purposes")
    result: list[str] = []
    for value in values:
        if value not in PURPOSES:
            raise MaterialIntakeError(f"unsupported material purpose: {value!r}")
        if value not in result:
            result.append(value)
    return result


def _normalise_actions(values: object) -> list[str]:
    if values is None:
        return []
    if isinstance(values, str):
        values = [values]
    if not isinstance(values, (list, tuple, set, frozenset)):
        raise MaterialIntakeError("requested_actions must be a list")
    allowed = {"resolve", "fetch", "compare"}
    result: list[str] = []
    for value in values:
        if value not in allowed:
            raise MaterialIntakeError(f"unsupported requested action: {value!r}")
        if value not in result:
            result.append(value)
    return result


def resolve_material_requirements(
    state: dict[str, Any],
    material_id: str,
    *,
    requested_actions: object = None,
    required_by: str | None = None,
) -> dict[str, Any]:
    """Resolve registration obligations against the latest applicable intent.

    An all-material or specified-material intent remains authoritative for new
    manual citation candidates from that material. Registration payloads may
    not silently narrow that user scope; a user must record the narrower
    action set through ``record-intent`` first.
    """
    if not isinstance(state, dict) or not isinstance(material_id, str) or not material_id:
        raise MaterialIntakeError("state and material_id are required to resolve material obligations")
    if required_by not in {None, "user_explicit_all", "coordinator_judgment"}:
        raise MaterialIntakeError("required_by is invalid")
    coordination = state.get("coordination")
    intent_record = coordination.get("intent") if isinstance(coordination, dict) else None
    current = intent_record.get("current") if isinstance(intent_record, dict) else None
    history = intent_record.get("history", []) if isinstance(intent_record, dict) else []
    if not isinstance(history, list):
        history = []
    # Prose-only followups are recorded as the current intent, but do not
    # replace the last explicit user action set.  Search history for the most
    # recent explicit action scope, so a later explicit empty/narrow scope is
    # still authoritative and cannot fall back to an older all-material scope.
    explicit_scopes = [
        item for item in history
        if isinstance(item, dict)
        and item.get("requested_actions_explicit") is True
        and item.get("scope") in {"all_registered_materials", "specified_materials"}
    ]
    if (
        isinstance(current, dict)
        and current.get("requested_actions_explicit") is True
        and current.get("scope") in {"all_registered_materials", "specified_materials"}
        and (not explicit_scopes or explicit_scopes[-1] != current)
    ):
        explicit_scopes.append(current)
    applicable = explicit_scopes[-1] if explicit_scopes else None
    applies = False
    if isinstance(applicable, dict) and applicable.get("scope") == "all_registered_materials":
        applies = True
    elif isinstance(applicable, dict) and applicable.get("scope") == "specified_materials":
        material_ids = applicable.get("material_ids")
        if not isinstance(material_ids, list) or any(not isinstance(value, str) for value in material_ids):
            raise MaterialIntakeError("current specified_materials intent has invalid material_ids")
        applies = material_id in material_ids

    supplied_actions = None if requested_actions is None else _normalise_actions(requested_actions)
    if applies:
        inherited_actions = _normalise_actions(applicable.get("requested_actions", []))
        if supplied_actions is not None and set(supplied_actions) != set(inherited_actions):
            raise MaterialIntakeError(
                "registration cannot narrow or replace the current user action scope; record a new explicit intent first"
            )
        if required_by not in {None, "user_explicit_all"}:
            raise MaterialIntakeError(
                "registration cannot downgrade the current user action scope; record a new explicit intent first"
            )
        return {
            "requested_actions": inherited_actions,
            "required_by": "user_explicit_all",
            "intent_id": applicable.get("intent_id"),
            "inherited": True,
            "scope_excludes_material": False,
        }

    # A latest explicit specified-materials scope is authoritative even for a
    # material it excludes.  Keep that distinction visible to acceptance
    # callers: an empty action set here is a deliberate withdrawal, whereas a
    # missing explicit scope still permits the historical registration
    # fallback used by older cases.
    scope_excludes_material = (
        isinstance(applicable, dict)
        and applicable.get("scope") == "specified_materials"
    )
    return {
        "requested_actions": supplied_actions or [],
        "required_by": required_by or "coordinator_judgment",
        "intent_id": applicable.get("intent_id") if isinstance(applicable, dict) else None,
        "inherited": False,
        "scope_excludes_material": scope_excludes_material,
    }


def _requires_identity_resolution(candidate: dict[str, Any]) -> bool:
    resolution = candidate.get("identity_resolution")
    if isinstance(resolution, dict) and resolution.get("status") == "verified":
        return False
    return candidate.get("candidate_kind") not in {"patent", "doi", "url"}


def is_identity_blocked(obligation: object) -> bool:
    """Return whether a blocked action is waiting only for identity resolution.

    Older states used a few equivalent human-readable reasons.  Keep the
    allowlist narrow so a real Fetch failure, policy block, or in-progress
    action is never reopened merely because a candidate later gains identity
    evidence.
    """
    return (
        isinstance(obligation, dict)
        and obligation.get("status") == "blocked"
        and obligation.get("reason") in IDENTITY_BLOCK_REASONS
    )


def _same_normalized_artifact(left: object, right: object) -> bool:
    """Compare normalization provenance by immutable bytes, allowing retries."""
    return (
        isinstance(left, dict)
        and isinstance(right, dict)
        and left.get("kind") == right.get("kind") == "material_normalization"
        and left.get("sha256") == right.get("sha256")
    )


def build_candidate_obligations(
    candidate: dict[str, Any], *, required_by: str = "coordinator_judgment"
) -> list[dict[str, Any]]:
    """Create single-action obligations without treating disposition as completion."""
    if required_by not in {"user_explicit_all", "coordinator_judgment"}:
        raise MaterialIntakeError("required_by is invalid")
    candidate_id = candidate["candidate_id"]
    material_id = candidate["material_id"]
    unresolved = _requires_identity_resolution(candidate)
    actions = _normalise_actions(candidate.get("requested_actions", []))
    obligations: list[dict[str, Any]] = []
    if unresolved:
        obligations.append(
            {
                "obligation_id": f"obl_{candidate_id}_resolve",
                "material_id": material_id,
                "candidate_id": candidate_id,
                "action": "resolve",
                "status": "required",
                "required_by": "coordinator_judgment",
                "reason": "candidate has no sufficiently specific locator for identity resolution",
            }
        )
    for action in actions:
        blocked = unresolved and action in {"fetch", "compare"}
        obligations.append(
            {
                "obligation_id": f"obl_{candidate_id}_{action}",
                "material_id": material_id,
                "candidate_id": candidate_id,
                "action": action,
                "status": "blocked" if blocked else "required",
                "required_by": required_by,
                **(
                    {"reason": IDENTITY_BLOCK_REASON, "blocker": "identity_resolution"}
                    if blocked
                    else {}
                ),
            }
        )
    return obligations


def _safe_install_root(workspace_root: Path) -> Path:
    root = Path(workspace_root).resolve(strict=True)
    if not root.is_dir() or root.parent != WORKSPACE:
        raise MaterialIntakeError(
            "workspace_root must be an existing case root below this repository workspace/<case>"
        )
    try:
        SECURITY.read_relative(root, "workflow_state.json", "workflow state")
    except SECURITY.SecurityError as exc:
        raise MaterialIntakeError("workspace_root must contain a readable workflow_state.json") from exc
    return root


def classify_reference(value: str) -> tuple[str, str]:
    """Classify an exact supplied locator without resolving or rewriting it."""
    raw = _clean_string(value, "reference")
    if raw != raw.strip():
        raise MaterialIntakeError("reference must not have leading or trailing whitespace")
    if URL_RE.fullmatch(raw):
        parsed = urlsplit(raw)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise MaterialIntakeError("URL reference must include an HTTP(S) host")
        return "url", raw
    if DOI_RE.fullmatch(raw):
        return "doi", raw
    if PUBLICATION_RE.fullmatch(raw):
        return "publication_number", raw
    if not any(char.isspace() for char in raw):
        return "identifier", raw
    return "title", raw


def _position(text: str, starts: list[int], start: int, end: int) -> dict[str, Any]:
    start_line_index = bisect_right(starts, start) - 1
    end_line_index = bisect_right(starts, max(start, end - 1)) - 1
    return {
        "unit": "unicode_codepoint",
        "start": start,
        "end": end,
        "start_line": start_line_index + 1,
        "start_column": start - starts[start_line_index] + 1,
        "end_line": end_line_index + 1,
        "end_column": end - starts[end_line_index] + 1,
    }


def _candidate_id(material_id: str, span: dict[str, Any], identity: dict[str, str]) -> str:
    stable = json.dumps(
        {"material_id": material_id, "source_span": span, "observed_identity": identity},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return "cand_" + hashlib.sha256(stable).hexdigest()[:16]


def _identity_deduplication_key(identity: dict[str, str]) -> tuple[str, str]:
    """Normalize only identity components whose published syntax ignores case.

    URL hosts and schemes are case-insensitive, while paths, queries, and
    fragments can be case-sensitive.  Treating an entire URL as case-folded
    silently collapses distinct resources on case-sensitive servers.
    """
    kind, value = identity["kind"], identity["value"]
    if kind in {"publication_number", "doi"}:
        value = value.casefold()
    elif kind == "url":
        parsed = urlsplit(value)
        value = "\0".join((parsed.scheme.casefold(), parsed.netloc.casefold(), parsed.path, parsed.query, parsed.fragment))
    else:
        value = value.casefold()
    return kind, value


def _section_doc_type_hint(text: str, position: int, candidate_kind: str) -> str | None:
    if candidate_kind == "patent":
        return "patent"
    if candidate_kind == "doi":
        return "paper"
    if candidate_kind in {"repository_slug", "url_resolution", "unresolved_source_mention"}:
        return "external"
    prefix = text[:position]
    headings = list(re.finditer(r"(?m)^\s{0,3}#{1,6}\s+([^\n]+)", prefix))
    if headings:
        heading = headings[-1].group(1).casefold()
        if "论文类" in heading or "paper" in heading or "literature" in heading:
            return "paper"
        if "专利类" in heading or "patent" in heading:
            return "patent"
    return None


def extract_candidates(
    text: str,
    material_id: str,
    media_type: str,
    *,
    requested_actions: object = (),
    required_by: str = "coordinator_judgment",
    target_publication_number: str | None = None,
) -> list[dict[str, Any]]:
    """Extract conservative locator/title leads with exact source positions.

    PDF and unknown binary content is never decoded or interpreted.  A title
    candidate is emitted only for numbered entries under an explicit
    References/Bibliography heading; its full line remains unresolved text.
    """
    if media_type not in {"text/markdown", "text/plain", "text/html"}:
        return []
    starts = [0]
    starts.extend(index + 1 for index, char in enumerate(text) if char == "\n")
    action_values = _normalise_actions(requested_actions)
    matches: list[tuple[int, int, dict[str, str], str, str | None]] = []

    occupied_url_spans: list[tuple[int, int]] = []
    for match in URL_RE.finditer(text):
        end = match.end()
        while end > match.start() and text[end - 1] in TRAILING_URL_PUNCTUATION:
            end -= 1
        if end <= match.start():
            continue
        value = text[match.start():end]
        parsed = urlsplit(value)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
            continue
        occupied_url_spans.append((match.start(), end))
        matches.append((match.start(), end, {"kind": "url", "value": value}, "url", None))

    for match in DOI_RE.finditer(text):
        if any(start <= match.start() < end for start, end in occupied_url_spans):
            continue
        end = match.end()
        while end > match.start() and text[end - 1] in TRAILING_URL_PUNCTUATION:
            end -= 1
        value = text[match.start():end]
        if value:
            matches.append((match.start(), end, {"kind": "doi", "value": value}, "doi", None))

    for match in PUBLICATION_BUNDLE_RE.finditer(text):
        matches.append(
            (
                match.start(),
                match.end(),
                {"kind": "ambiguous_publication_bundle", "value": match.group(0)},
                "ambiguous_publication",
                "publication locator names multiple kind codes and must be resolved",
            )
        )

    for match in PUBLICATION_RE.finditer(text):
        if any(start <= match.start() < end for start, end, _identity, _kind, _reason in matches):
            continue
        line_start = text.rfind("\n", 0, match.start()) + 1
        line_end = text.find("\n", match.end())
        if line_end < 0:
            line_end = len(text)
        line = text[line_start:line_end]
        # The target publication in the report heading or target-information
        # row is context, not a comparative citation candidate.
        prefix = line[:match.start() - line_start]
        if line.lstrip().startswith("#") and not prefix.strip("# \t"):
            continue
        if re.search(r"申请公布号|target publication", line, re.IGNORECASE):
            continue
        if target_publication_number and match.group(0).casefold() == target_publication_number.casefold():
            # The case target may appear in the material's metadata or prose;
            # it is never an automatic comparative candidate.
            continue
        matches.append(
            (
                match.start(),
                match.end(),
                {"kind": "publication_number", "value": match.group(0)},
                "patent",
                None,
            )
        )

    if media_type in {"text/plain", "text/markdown"}:
        in_references = False
        offset = 0
        for line in text.splitlines(keepends=True):
            content = line.rstrip("\r\n")
            if REFERENCE_HEADING_RE.fullmatch(content):
                in_references = True
                offset += len(line)
                continue
            if in_references and content.strip() and REFERENCE_HEADING_RE.fullmatch(content) is None:
                if content.lstrip().startswith("#"):
                    in_references = False
                elif REFERENCE_ITEM_RE.match(content) and not any(
                    start >= offset and start < offset + len(content)
                    for start, _end, _identity, _kind, _reason in matches
                ):
                    leading = len(content) - len(content.lstrip())
                    begin = offset + leading
                    end = offset + len(content.rstrip())
                    quoted = text[begin:end]
                    matches.append(
                        (
                            begin,
                            end,
                            {"kind": "citation_text", "value": quoted},
                            "citation_text",
                            "citation text needs metadata identity resolution",
                        )
                    )
            offset += len(line)

    # Citation tables commonly label rows D1/D2/... without a References
    # heading. Keep the whole row as the exact observed text if it contains no
    # separately recognized locator; do not synthesize identity from a title.
    if media_type == "text/markdown":
        offset = 0
        for line in text.splitlines(keepends=True):
            content = line.rstrip("\r\n")
            row = REPORT_TABLE_ROW_RE.match(content)
            if row and not any(
                start >= offset and start < offset + len(content)
                for start, _end, _identity, _kind, _reason in matches
            ):
                begin = offset + len(content) - len(content.lstrip())
                end = offset + len(content.rstrip())
                quoted = text[begin:end]
                matches.append(
                    (
                        begin,
                        end,
                        {"kind": "citation_text", "value": quoted},
                        "citation_text",
                        "citation row contains no exact identifier and needs identity resolution",
                    )
                )
            offset += len(line)

    # A repository slug is a resolution lead, never an invented URL.
    if media_type in {"text/plain", "text/markdown"}:
        for match in REPOSITORY_SLUG_RE.finditer(text):
            token = match.group(1)
            if "/" not in token or not any(char.isalpha() for char in token):
                continue
            if any(start <= match.start() < end for start, end, _identity, _kind, _reason in matches):
                continue
            line_start = text.rfind("\n", 0, match.start()) + 1
            line_end = text.find("\n", match.end())
            if line_end < 0:
                line_end = len(text)
            line = text[line_start:line_end]
            if "github" not in line.casefold():
                continue
            matches.append(
                (
                    match.start(1),
                    match.end(1),
                    {"kind": "repository_slug", "value": token},
                    "url_resolution",
                    "repository slug is not a URL and needs source resolution",
                )
            )

    # A named source platform without a specific item is retained as an
    # unresolved item so an explicit all-sources instruction cannot drop it.
    if media_type in {"text/plain", "text/markdown"}:
        offset = 0
        for line in text.splitlines(keepends=True):
            content = line.rstrip("\r\n")
            found = re.search(r"CSDN", content, re.IGNORECASE)
            if found and not any(
                start < offset + found.end() and end > offset + found.start()
                for start, end, _identity, _kind, _reason in matches
            ):
                assert found is not None
                matches.append(
                    (
                        offset + found.start(),
                        offset + found.end(),
                        {"kind": "unresolved_source_mention", "value": found.group(0)},
                        "unresolved_source_mention",
                        "source platform is named without a specific item to resolve",
                    )
                )
            offset += len(line)

    matches.sort(key=lambda item: (item[0], item[1], item[2]["kind"]))
    seen_identity: set[tuple[str, str]] = set()
    candidates: list[dict[str, Any]] = []
    for start, end, identity, candidate_kind, unresolved_reason in matches:
        span = _position(text, starts, start, end)
        quote = text[start:end]
        key = _identity_deduplication_key(identity)
        duplicate = key in seen_identity
        seen_identity.add(key)
        if duplicate:
            disposition = "duplicate"
            reason = "the same locator already appears earlier in this material"
        elif unresolved_reason is not None:
            disposition = "unresolved"
            reason = unresolved_reason
        elif candidate_kind in {"patent", "doi", "url"}:
            disposition = "proceed"
            reason = "exact locator can be fetched; identity, publication date, and full text remain unverified"
        else:
            disposition = "unresolved"
            reason = (
                "citation text needs identity resolution"
                if candidate_kind == "citation_text"
                else "observed locator is a lead; identity, publication date, and full text are unverified"
            )
        candidate = {
            "candidate_id": _candidate_id(material_id, span, identity),
            "material_id": material_id,
            "source_span": span,
            "quote": quote,
            "observed_identity": identity,
            "candidate_kind": candidate_kind,
            "disposition": disposition,
            "reason": reason,
            "identity_resolution": {"status": "unverified"},
            "requested_actions": list(action_values),
            "required_by": required_by,
        }
        hint = _section_doc_type_hint(text, start, candidate_kind)
        if hint is not None:
            candidate["doc_type_hint"] = hint
        if candidate_kind == "citation_text":
            row_match = REPORT_TABLE_ROW_RE.match(quote)
            candidate["bibliographic_hint"] = {
                "row_label": row_match.group(1) if row_match else None,
                "citation_text": quote,
            }
        candidates.append(candidate)
    return candidates


def extract_normalized_candidates(
    material_record: dict[str, Any],
    normalized_text: str,
    *,
    normalized_path: str,
    normalized_sha256: str,
    normalized_media_type: str = "text/markdown",
    requested_actions: object = (),
    required_by: str = "coordinator_judgment",
    target_publication_number: str | None = None,
) -> dict[str, Any]:
    """Extract leads from the exact accepted normalization artifact.

    Candidate ``material_id`` remains bound to the original imported bytes;
    ``source_artifact`` separately identifies the text artifact that owns its
    span and quote.  The normalization receipt must already be registered and
    completed, so arbitrary extracted text cannot be promoted into provenance.
    """
    if not isinstance(material_record, dict):
        raise MaterialIntakeError("material_record must be an object")
    material_id = material_record.get("material_id")
    if not isinstance(material_id, str) or not re.fullmatch(r"[0-9a-f]{64}", material_id):
        raise MaterialIntakeError("material_record.material_id must be a SHA-256")
    if not isinstance(normalized_text, str):
        raise MaterialIntakeError("normalized_text must be UTF-8 text")
    if normalized_media_type not in {"text/markdown", "text/plain", "text/html"}:
        raise MaterialIntakeError("normalized_media_type must be a text media type")
    if not isinstance(normalized_path, str) or not normalized_path:
        raise MaterialIntakeError("normalized_path must be a case-relative path")
    encoded = normalized_text.encode("utf-8")
    digest = hashlib.sha256(encoded).hexdigest()
    if not isinstance(normalized_sha256, str) or digest != normalized_sha256:
        raise MaterialIntakeError("normalized_sha256 does not match normalized_text")
    receipt = material_record.get("normalization")
    if (
        not isinstance(receipt, dict)
        or receipt.get("status") != "completed"
        or receipt.get("normalized_file") != normalized_path
        or receipt.get("normalized_sha256") != normalized_sha256
    ):
        raise MaterialIntakeError("normalized source must match the completed registered normalization receipt")

    candidate_records = extract_candidates(
        normalized_text,
        material_id,
        normalized_media_type,
        requested_actions=requested_actions,
        required_by=required_by,
        target_publication_number=target_publication_number,
    )
    source_type = material_record.get("source_type")
    provenance = source_type if source_type in SOURCE_TYPES and source_type == "retrieval" else "material_citation"
    for candidate in candidate_records:
        candidate["source_artifact"] = {
            "kind": "material_normalization",
            "path": normalized_path,
            "sha256": normalized_sha256,
        }
        candidate["provenance"] = provenance
        candidate["source_round_id"] = material_record.get("source_round_id") if provenance == "retrieval" else None

    obligations: list[dict[str, Any]] = []
    for candidate in candidate_records:
        obligations.extend(build_candidate_obligations(candidate, required_by=required_by))
    if not candidate_records:
        actions = _normalise_actions(requested_actions)
        obligations.append({
            "obligation_id": f"obl_{material_id}_review_normalized",
            "material_id": material_id,
            "candidate_id": None,
            "action": "review",
            "status": "blocked" if actions else "required",
            "required_by": required_by,
            "reason": "accepted normalized text has no confidently extractable citation; inspect this exact artifact",
            "requested_actions": actions,
            "source_artifact": {
                "kind": "material_normalization",
                "path": normalized_path,
                "sha256": normalized_sha256,
            },
        })
    return {
        "material_id": material_id,
        "source_artifact": {"kind": "material_normalization", "path": normalized_path, "sha256": normalized_sha256},
        "candidate_records": candidate_records,
        "obligation_records": obligations,
    }


def _merge_normalized_candidate(
    existing: dict[str, Any] | None,
    incoming: dict[str, Any],
) -> dict[str, Any]:
    """Merge a repeated normalized lead without downgrading review decisions."""
    if existing is None:
        return copy.deepcopy(incoming)
    if not isinstance(existing, dict):
        raise MaterialIntakeError("existing candidate must be an object")
    immutable = (
        "candidate_id", "material_id", "source_span", "quote", "observed_identity",
        "candidate_kind", "bibliographic_hint", "doc_type_hint", "provenance", "source_round_id",
    )
    if any(existing.get(field) != incoming.get(field) for field in immutable):
        raise MaterialIntakeError("candidate_id is already registered with different source content")
    merged = copy.deepcopy(existing)
    if incoming.get("source_artifact") != merged.get("source_artifact"):
        raise MaterialIntakeError("candidate source artifact differs from its immutable registration")
    new_actions = incoming.get("requested_actions", [])
    # The accepted normalization is the authoritative action scope for this
    # extraction.  Reusing an older candidate must not resurrect actions that
    # an explicit intent narrowed away before this acceptance.
    merged["requested_actions"] = list(new_actions) if isinstance(new_actions, list) else []
    if incoming.get("required_by") == "user_explicit_all":
        merged["required_by"] = "user_explicit_all"
    # A later extraction is unverified by definition.  Preserve an existing
    # verified or rejected resolution and the operator's disposition/reason.
    if not isinstance(merged.get("identity_resolution"), dict):
        merged["identity_resolution"] = {"status": "unverified"}
    return merged


def _merge_normalized_obligation(
    obligations: dict[str, Any],
    obligation: dict[str, Any],
) -> None:
    """Add one candidate obligation while retaining immutable progress."""
    obligation_id = obligation.pop("obligation_id")
    existing = obligations.get(obligation_id)
    if existing is None:
        obligations[obligation_id] = copy.deepcopy(obligation)
        return
    if not isinstance(existing, dict):
        raise MaterialIntakeError("existing obligation must be an object")
    prior_status = existing.get("status")
    prior_reason = existing.get("reason")
    prior_explanation = existing.get("previous_explanation")
    if prior_status in {"fulfilled", "in_progress", "explained", "withdrawn"}:
        # A completed, actively running, explained, or withdrawn action is
        # history.  Re-importing the same source must not create or close work.
        if prior_status == "in_progress":
            return
        if prior_status == "fulfilled":
            return
        if prior_status == "withdrawn":
            return
        if obligation.get("required_by") != "user_explicit_all":
            return
        existing["previous_explanation"] = prior_reason or prior_explanation
        existing.update(copy.deepcopy(obligation))
        existing["status"] = obligation.get("status", "required")
        return
    # Keep a real blocker (for example fulltext_not_accessible) intact.  Only
    # the canonical identity prerequisite may later be recomputed by the
    # coordinator's resolve_identity action.
    if prior_status == "blocked" and not is_identity_blocked(existing):
        return
    existing.update(copy.deepcopy(obligation))
    if prior_status == "blocked" and is_identity_blocked(existing):
        existing["status"] = "blocked"
        if prior_reason:
            existing["reason"] = prior_reason


def register_normalized_candidates(
    state: dict[str, Any],
    extraction: dict[str, Any],
    *,
    requested_actions: object = (),
    required_by: str = "coordinator_judgment",
) -> dict[str, Any]:
    """Apply one accepted normalization's deterministic leads to state.

    The caller must first validate the normalized artifact's path, hash, and
    source spans.  This pure transition only records those exact candidate
    records, reconciles their per-item obligations, and leaves a material-level
    review obligation open for human/coordinator review.
    """
    if not isinstance(state, dict) or not isinstance(extraction, dict):
        raise MaterialIntakeError("state and extraction must be objects")
    material_id = extraction.get("material_id")
    if not isinstance(material_id, str) or not re.fullmatch(r"[0-9a-f]{64}", material_id):
        raise MaterialIntakeError("normalized extraction material_id must be a SHA-256")
    actions = _normalise_actions(requested_actions)
    if required_by not in {"user_explicit_all", "coordinator_judgment"}:
        raise MaterialIntakeError("required_by must be user_explicit_all or coordinator_judgment")
    coordination = state.get("coordination")
    if not isinstance(coordination, dict):
        raise MaterialIntakeError("state.coordination must be an object")
    materials = coordination.get("materials")
    material = materials.get(material_id) if isinstance(materials, dict) else None
    if not isinstance(material, dict):
        raise MaterialIntakeError("normalized extraction material is not registered")
    source_artifact = extraction.get("source_artifact")
    if (
        not isinstance(source_artifact, dict)
        or source_artifact.get("kind") != "material_normalization"
        or not isinstance(source_artifact.get("path"), str)
        or not isinstance(source_artifact.get("sha256"), str)
    ):
        raise MaterialIntakeError("normalized extraction source_artifact is invalid")
    candidates = coordination.setdefault("candidates", {})
    obligations = coordination.setdefault("obligations", {})
    if not isinstance(candidates, dict) or not isinstance(obligations, dict):
        raise MaterialIntakeError("candidate and obligation maps must be objects")

    candidate_ids: list[str] = []
    candidate_records = extraction.get("candidate_records", [])
    if not isinstance(candidate_records, list):
        raise MaterialIntakeError("normalized candidate_records must be an array")
    for raw_candidate in candidate_records:
        if not isinstance(raw_candidate, dict):
            raise MaterialIntakeError("normalized candidate record must be an object")
        candidate = copy.deepcopy(raw_candidate)
        if candidate.get("material_id") != material_id or candidate.get("source_artifact") != source_artifact:
            raise MaterialIntakeError("normalized candidate source binding differs from extraction")
        candidate["requested_actions"] = list(actions)
        candidate["required_by"] = required_by
        candidate_id = candidate.get("candidate_id")
        if not isinstance(candidate_id, str):
            raise MaterialIntakeError("normalized candidate_id is missing")
        existing = candidates.get(candidate_id)
        if isinstance(existing, dict) and existing.get("source_artifact") != source_artifact:
            if _same_normalized_artifact(existing.get("source_artifact"), source_artifact):
                # A retry can write the same normalized bytes under a new
                # attempt path.  Keep the first candidate's exact binding and
                # avoid creating duplicate obligations for identical content.
                candidate["source_artifact"] = copy.deepcopy(existing["source_artifact"])
            else:
                # The stable source-span ID is retained for the first occurrence;
                # a different accepted normalization is a distinct immutable
                # source occurrence and therefore receives an artifact-bound ID.
                stable = json.dumps(
                    {
                        "material_id": material_id,
                        # Paths are attempt-local and may change on a retry;
                        # the normalized bytes/hash identify the immutable
                        # source occurrence for candidate identity.
                        "source_artifact": {
                            "kind": source_artifact["kind"],
                            "sha256": source_artifact["sha256"],
                        },
                        "source_span": candidate.get("source_span"),
                        "observed_identity": candidate.get("observed_identity"),
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
                candidate_id = "cand_" + hashlib.sha256(stable).hexdigest()[:16]
                candidate["candidate_id"] = candidate_id
                # The artifact-bound candidate may already exist from an
                # earlier acceptance of these same normalized bytes.  Rebind
                # this retry to that candidate's first path before merging;
                # otherwise the immutable-source check would compare the new
                # attempt path and raise on the third A->B->B retry.
                artifact_existing = candidates.get(candidate_id)
                if isinstance(artifact_existing, dict) and _same_normalized_artifact(
                    artifact_existing.get("source_artifact"), source_artifact
                ):
                    candidate["source_artifact"] = copy.deepcopy(artifact_existing["source_artifact"])
        merged = _merge_normalized_candidate(candidates.get(candidate_id), candidate)
        candidates[candidate_id] = merged
        candidate_ids.append(candidate_id)
        for item in build_candidate_obligations(
            merged, required_by=merged.get("required_by", required_by)
        ):
            _merge_normalized_obligation(obligations, item)

    # Keep one actionable material-level review obligation.  Existing active
    # status is preserved; a new normalized artifact after a terminal review
    # receives a content-addressed obligation instead of reopening history.
    base_id = f"obl_{material_id}_review_normalized"
    review_entries = [
        (obligation_id, value)
        for obligation_id, value in obligations.items()
        if (
            isinstance(value, dict)
            and value.get("material_id") == material_id
            and value.get("candidate_id") is None
            and value.get("action") == "review"
        )
    ]
    # Prefer the same immutable artifact even when an older A review appears
    # first in insertion order.  This keeps a terminal B review terminal on a
    # same-B retry instead of rebuilding it from the older A record.
    existing_review_id = next(
        (
            obligation_id for obligation_id, value in review_entries
            if _same_normalized_artifact(value.get("source_artifact"), source_artifact)
        ),
        None,
    )
    if existing_review_id is None:
        existing_review_id = next(
            (
                obligation_id for obligation_id, value in review_entries
                if value.get("status") not in {"fulfilled", "explained", "withdrawn"}
            ),
            None,
        )
    if existing_review_id is not None:
        current_review = obligations[existing_review_id]
        same_artifact = _same_normalized_artifact(current_review.get("source_artifact"), source_artifact)
        if current_review.get("status") in {"fulfilled", "explained", "withdrawn"} and not same_artifact:
            existing_review_id = None
    if existing_review_id is None:
        review_id = base_id
        if review_id in obligations and obligations[review_id].get("source_artifact") != source_artifact:
            review_id = f"{base_id}_{source_artifact['sha256'][:16]}"
        obligations[review_id] = {
            "material_id": material_id,
            "candidate_id": None,
            "action": "review",
            "status": "blocked" if actions else "required",
            "required_by": required_by,
            "reason": (
                "accepted normalized text yielded exact citation leads; review each span and identity before Fetch/Compare"
                if candidate_ids
                else "accepted normalized text has no confidently extractable citation; inspect this exact artifact"
            ),
            "requested_actions": list(actions),
            "source_artifact": copy.deepcopy(source_artifact),
            "candidate_ids": list(candidate_ids),
            "next_step": (
                "review normalized candidates and resolve identity before Fetch/Compare"
                if candidate_ids
                else "inspect the exact normalized artifact and register a citation candidate if one is present"
            ),
        }
    else:
        current_review = obligations[existing_review_id]
        # A retry may use a new attempt-local path for identical bytes.  Keep
        # the first review binding stable while the material receipt records
        # the newer attempt separately.
        if not _same_normalized_artifact(current_review.get("source_artifact"), source_artifact):
            current_review["source_artifact"] = copy.deepcopy(source_artifact)
        current_review["candidate_ids"] = list(candidate_ids)
        current_review["requested_actions"] = list(actions)
        if required_by == "user_explicit_all":
            current_review["required_by"] = required_by
        current_review["next_step"] = (
            "review normalized candidates and resolve identity before Fetch/Compare"
            if candidate_ids
            else "inspect the exact normalized artifact and register a citation candidate if one is present"
        )
        if current_review.get("status") not in {"fulfilled", "explained", "withdrawn", "in_progress"}:
            current_review["reason"] = (
                "accepted normalized text yielded exact citation leads; review each span and identity before Fetch/Compare"
                if candidate_ids
                else "accepted normalized text has no confidently extractable citation; inspect this exact artifact"
            )
            current_review["status"] = "blocked" if actions else "required"
    return {
        "state": state,
        "candidate_ids": candidate_ids,
        "review_obligation_id": existing_review_id or review_id,
    }


def _read_explicit_file(source: Path) -> tuple[bytes, str, str, str]:
    try:
        snapshot = SECURITY.read_path(source, "material source")
    except SECURITY.SecurityError as exc:
        raise MaterialIntakeError(str(exc)) from exc
    suffix = source.suffix.casefold()
    is_pdf = snapshot.data.startswith(b"%PDF-")
    if suffix == ".pdf" and not is_pdf:
        raise MaterialIntakeError("a .pdf input must contain real PDF bytes")
    if is_pdf:
        suffix, media_type = ".pdf", "application/pdf"
    else:
        if suffix not in ALLOWED_SUFFIXES - {".pdf"}:
            raise MaterialIntakeError("file material requires PDF, Markdown, text, or HTML")
        suffix = ".html" if suffix == ".htm" else suffix
        media_type = {
            ".md": "text/markdown",
            ".txt": "text/plain",
            ".html": "text/html",
        }[suffix]
        try:
            snapshot.data.decode("utf-8")
        except UnicodeDecodeError:
            # Keep the original bytes, but do not make unverifiable text claims.
            media_type = "application/octet-stream"
    return snapshot.data, suffix, media_type, source.name


def prepare_material(
    workspace_root: Path,
    source: str | Path,
    *,
    source_type: str = "user",
    purposes: object = (),
    requested_actions: object = (),
    required_by: str = "coordinator_judgment",
    target_publication_number: str | None = None,
    source_round_id: str | None = None,
    doc_type_hint: str | None = None,
    material_id: str | None = None,
) -> dict[str, Any]:
    """Prepare one exact file or reference and return state-ready records.

    A string is treated as an exact user-supplied reference; it is never used
    to search for a local file.  A Path reads that exact file only.
    """
    if source_type not in SOURCE_TYPES:
        raise MaterialIntakeError(f"unsupported source_type: {source_type!r}")
    purpose_values = _normalise_purposes(purposes)
    action_values = _normalise_actions(requested_actions)
    if required_by not in {"user_explicit_all", "coordinator_judgment"}:
        raise MaterialIntakeError("required_by must be user_explicit_all or coordinator_judgment")
    if source_type == "retrieval":
        if not isinstance(source_round_id, str) or not source_round_id.strip():
            raise MaterialIntakeError("retrieval material requires its exact source_round_id")
    elif source_round_id is not None:
        raise MaterialIntakeError("source_round_id is only valid for retrieval material")
    if doc_type_hint not in {None, "paper", "patent", "external"}:
        raise MaterialIntakeError("doc_type_hint must be paper, patent, or external")
    root = _safe_install_root(Path(workspace_root))
    reference: dict[str, str] | None = None
    original_name: str | None = None
    if isinstance(source, Path):
        payload, suffix, media_type, original_name = _read_explicit_file(source)
        identity_input: dict[str, str] | None = None
    elif isinstance(source, str):
        raw = _clean_string(source, "reference")
        identity_kind, value = classify_reference(raw)
        payload = raw.encode("utf-8")
        suffix = ".ref"
        media_type = "text/plain"
        identity_input = {"kind": identity_kind, "value": value}
        reference = identity_input
    else:
        raise MaterialIntakeError("source must be an exact reference string or Path")

    digest = hashlib.sha256(payload).hexdigest()
    if material_id is not None and material_id != digest:
        raise MaterialIntakeError("material_id must equal the content SHA-256")
    relative = Path("manual_inputs") / "materials" / f"{digest}{suffix}"
    try:
        created = SECURITY.install_bytes(
            root / relative,
            payload,
            allow_existing_same=True,
            label="material source",
        )
    except SECURITY.SecurityError as exc:
        raise MaterialIntakeError(str(exc)) from exc

    text: str | None = None
    if media_type in {"text/markdown", "text/plain", "text/html"} and suffix != ".ref":
        text = payload.decode("utf-8")
    candidates = (
        extract_candidates(
            text,
            digest,
            media_type,
            requested_actions=action_values,
            required_by=required_by,
            target_publication_number=target_publication_number,
        )
        if text is not None
        else []
    )
    candidate_provenance = (
        source_type
        if isinstance(source, str) or source_type == "retrieval"
        else "material_citation"
    )
    for candidate in candidates:
        candidate["provenance"] = candidate_provenance
        candidate["source_round_id"] = source_round_id
    if reference is not None:
        reference_text = payload.decode("utf-8")
        span = _position(reference_text, [0], 0, len(reference_text))
        candidate_kind = {
            "publication_number": "patent",
            "doi": "doi",
            "url": "url",
        }.get(reference["kind"], reference["kind"])
        needs_resolution = candidate_kind not in {"patent", "doi", "url"}
        candidates = [
            {
                "candidate_id": _candidate_id(digest, span, reference),
                "material_id": digest,
                "source_span": span,
                "quote": reference_text,
                "observed_identity": reference,
                "candidate_kind": candidate_kind,
                "disposition": "unresolved" if needs_resolution else "proceed",
                "reason": (
                    "title or opaque identifier needs metadata identity resolution"
                    if needs_resolution
                    else "exact locator can be fetched; identity, publication date, and full text remain unverified"
                ),
                "identity_resolution": {"status": "unverified"},
                "requested_actions": list(action_values),
                "required_by": required_by,
                "provenance": candidate_provenance,
                "source_round_id": source_round_id,
                **({"doc_type_hint": doc_type_hint or ("patent" if candidate_kind == "patent" else "paper" if candidate_kind == "doi" else None)} if doc_type_hint or candidate_kind in {"patent", "doi"} else {}),
            }
        ]
    obligations: list[dict[str, Any]] = []
    for candidate in candidates:
        obligations.extend(build_candidate_obligations(candidate, required_by=required_by))
    if not candidates and suffix != ".ref":
        obligations.append(
            {
                "obligation_id": f"obl_{digest}_review",
                "material_id": digest,
                "candidate_id": None,
                "action": "review",
                "status": "blocked" if action_values else "required",
                "required_by": required_by,
                "reason": (
                    "material is opaque or has no confidently extractable citation; inspect this exact material"
                ),
                "requested_actions": list(action_values),
            }
        )

    record: dict[str, Any] = {
        "material_id": digest,
        "source_type": source_type,
        "purposes": purpose_values,
        "sha256": digest,
        "byte_count": len(payload),
        "media_type": media_type,
        "path": relative.as_posix(),
        "staged_path": relative.as_posix(),
        "storage_path": relative.as_posix(),
        "extraction_scope": "conservative_unverified_leads_not_exhaustive; PDF content is not parsed",
        "original_name": original_name,
        "identity": reference,
        **({"doc_type_hint": doc_type_hint} if doc_type_hint else {}),
        **({"source_round_id": source_round_id} if source_round_id is not None else {}),
        "ingestion_status": "prepared",
    }
    return {
        "status": "imported" if created else "reused",
        "material": record,
        "candidate_records": candidates,
        "obligation_records": obligations,
        "stored_bytes_identical": True,
    }


def resolve_candidate_normalization_source(
    root: Path, state: dict[str, Any], material: dict[str, Any], candidate: dict[str, Any],
) -> tuple[str, str]:
    """Resolve this candidate's exact current or accepted historical artifact.

    Retries may advance the current receipt without rewriting a candidate's
    original span source. History is usable only through its registered,
    immutable completed normalization result; matching content alone is not
    permission to substitute an unregistered path.
    """
    artifact = candidate.get("source_artifact")
    if (not isinstance(artifact, dict) or artifact.get("kind") != "material_normalization"
            or not isinstance(artifact.get("path"), str) or not isinstance(artifact.get("sha256"), str)):
        raise MaterialIntakeError("candidate normalized source binding is invalid")

    def matches(receipt: object) -> bool:
        return (isinstance(receipt, dict) and receipt.get("status") == "completed"
                and receipt.get("normalized_file") == artifact["path"]
                and receipt.get("normalized_sha256") == artifact["sha256"])

    if matches(material.get("normalization")):
        return artifact["path"], artifact["sha256"]
    history = material.get("normalization_history", [])
    receipts = [item for item in history if matches(item)] if isinstance(history, list) else []
    for receipt in receipts:
        task_key, attempt_id = receipt.get("task_key"), receipt.get("attempt_id")
        task = state.get("tasks", {}).get(task_key) if isinstance(state.get("tasks"), dict) and isinstance(task_key, str) else None
        attempts = task.get("attempts", []) if isinstance(task, dict) else []
        registered = [item for item in attempts if isinstance(item, dict) and item.get("attempt_id") == attempt_id] if isinstance(attempts, list) else []
        if (not isinstance(task, dict) or task.get("agent") != "fetch" or len(registered) != 1
                or registered[0].get("status") not in {"completed", "late_completed"}
                or registered[0].get("output_file") != receipt.get("result_file")
                or registered[0].get("result_sha256") != receipt.get("result_sha256")):
            continue
        try:
            snapshot = SECURITY.read_relative(root, receipt["result_file"], "historical normalization result")
            result = json.loads(snapshot.data.decode("utf-8"))
        except (SECURITY.SecurityError, OSError, UnicodeError, ValueError, KeyError, TypeError):
            continue
        source = result.get("source") if isinstance(result, dict) else None
        if (snapshot.digest == receipt.get("result_sha256") and isinstance(result, dict)
                and result.get("task_key") == task_key and result.get("attempt_id") == attempt_id
                and result.get("mode") == "material_normalization" and result.get("status") == "success"
                and result.get("file_path") == artifact["path"] and result.get("fulltext_sha256") == artifact["sha256"]
                and isinstance(source, dict) and source.get("source_material_id") == candidate.get("material_id")):
            return artifact["path"], artifact["sha256"]
    raise MaterialIntakeError("candidate normalized source lacks an exact registered current or historical normalization")


def validate_candidate_source_bytes(payload: bytes, candidate: dict[str, Any]) -> None:
    """Raise when a candidate's content hash, source span, or quote is wrong."""
    if not isinstance(payload, bytes) or not isinstance(candidate, dict):
        raise MaterialIntakeError("payload must be bytes and candidate must be an object")
    source_artifact = candidate.get("source_artifact")
    expected_sha = candidate.get("material_id")
    if source_artifact is not None:
        if (
            not isinstance(source_artifact, dict)
            or source_artifact.get("kind") != "material_normalization"
            or not isinstance(source_artifact.get("path"), str)
            or not source_artifact.get("path")
            or not isinstance(source_artifact.get("sha256"), str)
        ):
            raise MaterialIntakeError("candidate source_artifact binding is invalid")
        expected_sha = source_artifact["sha256"]
    if expected_sha != hashlib.sha256(payload).hexdigest():
        label = "normalized source artifact" if source_artifact is not None else "material_id"
        raise MaterialIntakeError(f"candidate {label} does not match source bytes")
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise MaterialIntakeError("candidate source must be UTF-8 text") from exc
    span = candidate.get("source_span")
    if not isinstance(span, dict) or span.get("unit") != "unicode_codepoint":
        raise MaterialIntakeError("candidate source_span must use unicode_codepoint offsets")
    start, end = span.get("start"), span.get("end")
    if type(start) is not int or type(end) is not int or not 0 <= start < end <= len(text):
        raise MaterialIntakeError("candidate source_span is outside the source text")
    if candidate.get("quote") != text[start:end]:
        raise MaterialIntakeError("candidate quote does not match its exact source span")
    starts = [0]
    starts.extend(index + 1 for index, char in enumerate(text) if char == "\n")
    if span != _position(text, starts, start, end):
        raise MaterialIntakeError("candidate line/column values do not match the source span")


def register_material(state: dict[str, Any], material_record: dict[str, Any]) -> dict[str, Any]:
    """Purely add/update one material record and union its usage purposes."""
    if not isinstance(state, dict) or not isinstance(material_record, dict):
        raise MaterialIntakeError("state and material_record must be objects")
    material_id = material_record.get("material_id")
    if not isinstance(material_id, str) or not re.fullmatch(r"[0-9a-f]{64}", material_id):
        raise MaterialIntakeError("material_record.material_id must be a SHA-256")
    if material_record.get("sha256") != material_id:
        raise MaterialIntakeError("material_record.sha256 must match material_id")
    result = copy.deepcopy(state)
    coordination = result.setdefault("coordination", {})
    if not isinstance(coordination, dict):
        raise MaterialIntakeError("state.coordination must be an object")
    materials = coordination.setdefault("materials", {})
    if not isinstance(materials, dict):
        raise MaterialIntakeError("state.coordination.materials must be an object")
    incoming = copy.deepcopy(material_record)
    incoming["purposes"] = _normalise_purposes(incoming.get("purposes", []))
    existing = materials.get(material_id)
    if existing is not None:
        if not isinstance(existing, dict):
            raise MaterialIntakeError("existing material record must be an object")
        for field in ("sha256", "byte_count", "media_type", "storage_path"):
            if field in existing and field in incoming and existing[field] != incoming[field]:
                raise MaterialIntakeError(f"immutable material field changed: {field}")
        merged = copy.deepcopy(existing)
        purposes = _normalise_purposes(merged.get("purposes", []))
        for purpose in incoming["purposes"]:
            if purpose not in purposes:
                purposes.append(purpose)
        for field in ("source_type", "original_name", "identity"):
            if field in existing and field in incoming and existing[field] != incoming[field]:
                continue
            if field in incoming:
                merged[field] = incoming[field]
        for field in ("ingestion_status",):
            if field in incoming:
                merged[field] = incoming[field]
        for field in ("sha256", "byte_count", "media_type", "storage_path"):
            if field in incoming:
                merged[field] = incoming[field]
        merged["purposes"] = purposes
        materials[material_id] = merged
    else:
        materials[material_id] = incoming
    return result


def register_candidate(state: dict[str, Any], candidate_record: dict[str, Any]) -> dict[str, Any]:
    """Purely add one provenance-preserving candidate without granting evidence status."""
    if not isinstance(state, dict) or not isinstance(candidate_record, dict):
        raise MaterialIntakeError("state and candidate_record must be objects")
    candidate_id = candidate_record.get("candidate_id")
    material_id = candidate_record.get("material_id")
    if not isinstance(candidate_id, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", candidate_id):
        raise MaterialIntakeError("candidate_id must be a safe non-empty slug")
    if not isinstance(material_id, str) or not re.fullmatch(r"[0-9a-f]{64}", material_id):
        raise MaterialIntakeError("candidate material_id must be a SHA-256")
    disposition = candidate_record.get("disposition")
    if disposition not in DISPOSITIONS:
        raise MaterialIntakeError("candidate disposition is invalid")
    if not isinstance(candidate_record.get("reason"), str) or not candidate_record["reason"].strip():
        raise MaterialIntakeError("candidate disposition requires a reason")
    if not isinstance(candidate_record.get("quote"), str):
        raise MaterialIntakeError("candidate quote must preserve the original excerpt")
    if not isinstance(candidate_record.get("observed_identity"), dict):
        raise MaterialIntakeError("candidate observed_identity must be an object")
    if not isinstance(candidate_record["observed_identity"].get("kind"), str) or not isinstance(
        candidate_record["observed_identity"].get("value"), str
    ):
        raise MaterialIntakeError("candidate observed_identity needs kind and value")
    span = candidate_record.get("source_span")
    if not isinstance(span, dict) or span.get("unit") != "unicode_codepoint":
        raise MaterialIntakeError("candidate source_span must use unicode_codepoint offsets")
    if type(span.get("start")) is not int or type(span.get("end")) is not int or not 0 <= span["start"] < span["end"]:
        raise MaterialIntakeError("candidate source_span offsets are invalid")
    result = copy.deepcopy(state)
    coordination = result.setdefault("coordination", {})
    if not isinstance(coordination, dict):
        raise MaterialIntakeError("state.coordination must be an object")
    candidates = coordination.setdefault("candidates", {})
    if not isinstance(candidates, dict):
        raise MaterialIntakeError("state.coordination.candidates must be an object")
    incoming = copy.deepcopy(candidate_record)
    materials = coordination.get("materials")
    if not isinstance(materials, dict) or material_id not in materials:
        raise MaterialIntakeError("candidate source material must be registered first")
    incoming["requested_actions"] = _normalise_actions(incoming.get("requested_actions", []))
    resolution = incoming.setdefault("identity_resolution", {"status": "unverified"})
    if not isinstance(resolution, dict) or resolution.get("status") not in IDENTITY_STATUSES:
        raise MaterialIntakeError("candidate identity_resolution status is invalid")
    existing = candidates.get(candidate_id)
    if existing is not None and existing != incoming:
        raise MaterialIntakeError("candidate_id is already registered with different content")
    candidates[candidate_id] = incoming
    obligations = coordination.setdefault("obligations", {})
    if not isinstance(obligations, dict):
        raise MaterialIntakeError("state.coordination.obligations must be an object")
    for obligation in build_candidate_obligations(
        incoming, required_by=incoming.get("required_by", "coordinator_judgment")
    ):
        obligation_key = obligation.pop("obligation_id")
        existing_obligation = obligations.get(obligation_key)
        if existing_obligation is None:
            obligations[obligation_key] = obligation
        elif not isinstance(existing_obligation, dict):
            raise MaterialIntakeError("existing obligation must be an object")
    return result


def register_obligation(state: dict[str, Any], obligation_record: dict[str, Any]) -> dict[str, Any]:
    """Purely add a material-level or candidate-level single-action obligation."""
    if not isinstance(state, dict) or not isinstance(obligation_record, dict):
        raise MaterialIntakeError("state and obligation_record must be objects")
    obligation_id = obligation_record.get("obligation_id")
    if not isinstance(obligation_id, str) or not re.fullmatch(r"obl_[a-zA-Z0-9_-]{1,128}", obligation_id):
        raise MaterialIntakeError("obligation_id must be a safe slug")
    if obligation_record.get("status") not in {"required", "in_progress", "blocked", "fulfilled", "explained", "withdrawn"}:
        raise MaterialIntakeError("obligation status is invalid")
    if obligation_record.get("required_by") not in {"user_explicit_all", "coordinator_judgment"}:
        raise MaterialIntakeError("obligation required_by is invalid")
    result = copy.deepcopy(state)
    coordination = result.setdefault("coordination", {})
    if not isinstance(coordination, dict):
        raise MaterialIntakeError("state.coordination must be an object")
    obligations = coordination.setdefault("obligations", {})
    if not isinstance(obligations, dict):
        raise MaterialIntakeError("state.coordination.obligations must be an object")
    value = {key: copy.deepcopy(item) for key, item in obligation_record.items() if key != "obligation_id"}
    existing = obligations.get(obligation_id)
    if existing is not None and existing != value:
        raise MaterialIntakeError("obligation id is already registered with different content")
    obligations[obligation_id] = value
    return result


def set_candidate_disposition(
    state: dict[str, Any], candidate_id: str, disposition: str, reason: str
) -> dict[str, Any]:
    """Purely update a single candidate's explicit disposition and reason."""
    if disposition not in DISPOSITIONS:
        raise MaterialIntakeError("candidate disposition is invalid")
    if not isinstance(reason, str) or not reason.strip():
        raise MaterialIntakeError("candidate disposition requires a reason")
    result = copy.deepcopy(state)
    try:
        candidate = result["coordination"]["candidates"][candidate_id]
    except (KeyError, TypeError) as exc:
        raise MaterialIntakeError("candidate is not registered") from exc
    if not isinstance(candidate, dict):
        raise MaterialIntakeError("registered candidate must be an object")
    candidate["disposition"] = disposition
    candidate["reason"] = reason.strip()
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace-root", required=True, type=Path)
    source_group = parser.add_mutually_exclusive_group(required=True)
    source_group.add_argument("--file", type=Path)
    source_group.add_argument("--reference")
    parser.add_argument("--source-type", choices=sorted(SOURCE_TYPES), default="user")
    parser.add_argument("--purpose", choices=sorted(PURPOSES), action="append", default=[])
    parser.add_argument("--requested-action", choices=("resolve", "fetch", "compare"), action="append", default=[])
    parser.add_argument("--required-by", choices=("user_explicit_all", "coordinator_judgment"), default="coordinator_judgment")
    parser.add_argument("--target-publication-number")
    parser.add_argument("--source-round-id")
    parser.add_argument("--doc-type-hint", choices=("paper", "patent", "external"))
    args = parser.parse_args(argv)
    try:
        source: str | Path = args.file if args.file is not None else args.reference
        result = prepare_material(
            args.workspace_root,
            source,
            source_type=args.source_type,
            purposes=args.purpose,
            requested_actions=args.requested_action,
            required_by=args.required_by,
            target_publication_number=args.target_publication_number,
            source_round_id=args.source_round_id,
            doc_type_hint=args.doc_type_hint,
        )
    except (OSError, ValueError, UnicodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
