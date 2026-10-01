"""Report-only failure facts from exact registered terminal result pointers.

These inputs describe acquisition failures, never legal prior-art evidence.
A legacy attempt without a recorded hash is observed and frozen by the new
Report dispatch; its historical attempt is never backfilled or rewritten.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any, Mapping


def _load(name: str, file: str):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(file))
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


SECURITY = _load("report_failure_security", "reply_security.py")
SUGGESTIONS = _load("report_failure_suggestions", "report_search_suggestions.py")
TERMINAL = {"completed", "late_completed", "failed", "interrupted"}


def _safe_path(root: Path, relative: str, label: str) -> Path:
    parts = SECURITY.relative_parts(relative)
    path = root
    for part in parts:
        path /= part
        if path.is_symlink():
            raise ValueError(f"{label} contains an untrusted symlink")
    return path


def registered_terminal_binding(state: Mapping[str, Any], relative: str, availability: str) -> dict[str, Any]:
    matches = [(key, attempt) for key, task in state.get("tasks", {}).items() if isinstance(task, Mapping)
               for attempt in task.get("attempts", []) if isinstance(attempt, Mapping) and attempt.get("output_file") == relative]
    if len(matches) != 1 or matches[0][1].get("status") not in TERMINAL:
        raise ValueError("paper disclosure result must be one exact registered terminal output")
    key, attempt = matches[0]
    version = attempt.get("contract_version")
    if version not in {None, 1, 2, 3, 4, 5, 6, 7}:
        raise ValueError("paper disclosure attempt contract_version is invalid")
    return {"kind": "failure_disclosure", "task_key": key, "attempt_id": attempt.get("attempt_id"),
            "path": relative, "registered_sha256": attempt.get("result_sha256"),
            "contract_version": version, "terminal_status": attempt.get("status"), "availability": availability}


def registered_terminal_result(root: Path, state: Mapping[str, Any], relative: str) -> tuple[dict[str, Any], dict[str, Any]]:
    binding = registered_terminal_binding(state, relative, "present")
    snapshot = SECURITY.read_relative(root, relative, "paper disclosure result")
    registered = binding["registered_sha256"]
    if registered is not None and registered != snapshot.digest:
        raise ValueError("paper disclosure result SHA-256 does not match registered bytes")
    if binding["contract_version"] == 7 and registered is None:
        raise ValueError("v7 paper disclosure result requires registered SHA-256")
    binding.update(sha256=snapshot.digest, integrity="registered_sha256" if registered is not None else "dispatch_observed_sha256")
    return SECURITY.parse_json(snapshot, "paper disclosure result"), binding


def build_failure_disclosure(root: Path, state: Mapping[str, Any], judge: Mapping[str, Any]) -> dict[str, Any]:
    """Account for current failed papers using registered pointers only."""
    disclosed: list[dict[str, Any]] = []
    inputs: dict[str, dict[str, Any]] = {}
    unavailable: list[dict[str, Any]] = []
    missing = set(SUGGESTIONS.ordinary_missing_feature_ids(judge)) | SUGGESTIONS.common_knowledge_feature_ids(judge)
    documents = state.get("documents", {})
    tasks = state.get("tasks", {})
    for document_id, document in documents.items() if isinstance(documents, Mapping) else []:
        if not isinstance(document, Mapping) or document.get("doc_type") != "paper":
            continue
        task = tasks.get(document.get("task_key")) if isinstance(tasks, Mapping) else None
        attempts = task.get("attempts", []) if isinstance(task, Mapping) else []
        pointer = document.get("selected_result_file")
        if pointer is None and document.get("selected_f_attempt") is not None:
            selected = [item for item in attempts if isinstance(item, Mapping) and item.get("attempt_id") == document["selected_f_attempt"]]
            if len(selected) != 1:
                raise ValueError("paper disclosure selected Fetch pointer is not registered")
            pointer = selected[0].get("output_file")
        if pointer is None:
            terminal = [item for item in attempts if isinstance(item, Mapping) and item.get("status") in {"completed", "late_completed", "failed", "interrupted"}]
            if terminal:
                pointer = terminal[-1].get("output_file")
        declared_pointer = pointer
        fetched = None
        f_integrity = None
        if isinstance(pointer, str):
            declared = [item for item in attempts if isinstance(item, Mapping) and item.get("output_file") == pointer]
            if not declared:
                # A legacy document may omit task_key; verify its explicit
                # result pointer against the full registered task ledger.
                declared = [item for entry in tasks.values() if isinstance(entry, Mapping) for item in entry.get("attempts", []) if isinstance(item, Mapping) and item.get("output_file") == pointer]
            if len(declared) != 1 or declared[0].get("status") not in {"completed", "late_completed", "failed", "interrupted"}:
                raise ValueError("paper disclosure output is not one registered terminal result")
            output_path = _safe_path(root, pointer, "paper disclosure output")
            if output_path.exists():
                fetched, binding = registered_terminal_result(root, state, pointer)
                inputs[pointer] = binding
                f_integrity = binding["integrity"]
            else:
                unavailable.append(registered_terminal_binding(state, pointer, "missing"))
                pointer = None
        status = "abandoned" if document.get("f_status") == "abandoned" else fetched.get("status") if isinstance(fetched, Mapping) else document.get("f_status", document.get("status"))
        if status not in {"failed", "partial", "abandoned"}:
            continue
        if fetched is not None and not (
            fetched.get("mode") == "paper_doi"
            or (fetched.get("mode") == "candidate_document" and fetched.get("doc_type") == "paper")
        ):
            continue
        fetched = fetched or {}
        external_id = fetched.get("external_doc_id", document.get("external_doc_id", document_id))
        h_pointer = fetched.get("h_result_file", document.get("h_result_file"))
        screen = {}
        h_integrity = None
        if isinstance(h_pointer, str):
            screen, binding = registered_terminal_result(root, state, h_pointer)
            inputs[h_pointer] = binding
            h_integrity = binding["integrity"]
        matched: list[str] = []
        for field in ("need_fulltext", "ranked_candidates", "candidates", "relevant_documents"):
            for item in screen.get(field, []) if isinstance(screen.get(field), list) else []:
                if isinstance(item, Mapping) and item.get("external_doc_id") == external_id:
                    matched = [value for value in item.get("matched_features", []) if isinstance(value, str) and value in missing]
        reason = document.get("reason", document.get("abandonment_reason"))
        manual = document.get("manual_fulltext_status")
        if manual not in {"not_required", "requested", "user_declined", "manual_failed"}:
            manual = "user_declined" if reason == "user_declined_manual_fulltext" else "manual_failed" if fetched.get("method") == "manual_fulltext_ocr" else "requested" if document.get("f_status") == "awaiting_manual" or document.get("manual_fulltext_path") else "not_required"
        disclosed.append({
            "external_doc_id": external_id, "doc_id": fetched.get("doc_id", document.get("doc_id", document_id)),
            "title": fetched.get("title", document.get("title")),
            "doi": fetched.get("doi") or document.get("doi") or (
                fetched.get("doc_id") if fetched.get("mode") == "candidate_document" and fetched.get("identity_kind") == "doi" else None
            ),
            "source_round_id": fetched.get("source_round_id", document.get("source_round_id")), "status": status,
            "error_code": fetched.get("error_code"), "failure_reason": fetched.get("error") or reason,
            "identity_check_status": fetched.get("identity_check", {}).get("status") if isinstance(fetched.get("identity_check"), Mapping) else None,
            "affected_feature_ids": matched, "manual_fulltext_status": manual,
            "h_result_file": h_pointer, "f_result_file": pointer,
            "registered_f_output_file": declared_pointer,
            "result_availability": "verified" if f_integrity == "registered_sha256" else "observed_legacy" if pointer else "missing" if declared_pointer else "not_produced",
            "f_result_integrity": f_integrity, "h_result_integrity": h_integrity,
        })
    # Successful paper receipts are not failure inputs. Include only the
    # sources actually referenced by the disclosed failure records.
    used = {p[key] for p in disclosed for key in ("f_result_file", "h_result_file") if isinstance(p.get(key), str)}
    declared_missing = {p["registered_f_output_file"] for p in disclosed if p.get("result_availability") == "missing"}
    return {"papers": disclosed, "inputs": [value for key, value in inputs.items() if key in used],
            "unavailable_inputs": [item for item in unavailable if item["path"] in declared_missing]}



def validate_frozen_disclosure(root: Path, payload: Mapping[str, Any]) -> None:
    """Check frozen bytes and declared absence without consulting workflow state."""
    if not isinstance(payload, Mapping) or not isinstance(payload.get("papers"), list) or not isinstance(payload.get("inputs"), list) or not isinstance(payload.get("unavailable_inputs"), list):
        raise ValueError("Report failure disclosure payload is invalid")
    for binding in payload["inputs"]:
        if not isinstance(binding, Mapping) or binding.get("kind") != "failure_disclosure":
            raise ValueError("Report failure disclosure input binding is invalid")
        snapshot = SECURITY.read_relative(root, binding.get("path"), "Report failure disclosure input")
        if snapshot.digest != binding.get("sha256"):
            raise ValueError("Report failure disclosure input changed bytes after dispatch")
    for binding in payload["unavailable_inputs"]:
        if not isinstance(binding, Mapping) or binding.get("availability") != "missing":
            raise ValueError("Report unavailable failure input binding is invalid")
        if _safe_path(root, binding.get("path"), "Report unavailable failure input").exists():
            raise ValueError("Report previously unavailable failure input appeared after dispatch")
