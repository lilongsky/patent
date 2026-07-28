#!/usr/bin/env python3
"""Validate one fetch result without loading its full text into model context."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


CONTRACT_PATH = Path(__file__).parents[1] / "references/result-contract.json"
LOCAL_PDF_OCR_SOURCES = {"local_pdf", "paddleocr_vl", "deepseek_ocr_2"}


def load_contract() -> dict:
    return json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))


def template_for_mode(mode: str, contract: dict) -> dict:
    mode_contract = contract["modes"].get(mode)
    if mode_contract is None:
        raise ValueError(f"unknown mode: {mode}")
    fields = contract["common_required"] + mode_contract["required"]
    template = {field: None for field in fields}
    template["mode"] = mode
    template["attempts"] = []
    if "priority_dates" in template:
        template["priority_dates"] = []
    if "identity_check" in template:
        template["identity_check"] = {
            field: None for field in mode_contract.get("identity_required", [])
        }
    return template


def validate_result(
    result: dict, mode: str, task_key: str, attempt_id: str,
    fulltext_output_file: str | None, workspace_root: Path, result_file: Path | None = None,
) -> list[str]:
    errors: list[str] = []
    if not workspace_root.is_absolute():
        errors.append("workspace_root must be absolute")
        return errors
    workspace_root = workspace_root.resolve()
    if result_file is not None:
        try:
            result_file.resolve().relative_to(workspace_root)
        except ValueError:
            errors.append("result_file must be inside workspace_root")
    artifact = None
    if fulltext_output_file is not None:
        fulltext_path = Path(fulltext_output_file)
        if fulltext_path.is_absolute():
            errors.append("fulltext_output_file must be task-relative")
            artifact = None
        else:
            artifact = (workspace_root / fulltext_path).resolve()
            try:
                artifact.relative_to(workspace_root)
            except ValueError:
                errors.append("fulltext_output_file escapes workspace_root")
                artifact = None
    contract = load_contract()
    mode_contract = contract["modes"].get(mode)
    if mode_contract is None:
        return [f"unknown mode: {mode}"]
    required = set(contract["common_required"]) | set(mode_contract["required"])
    missing = sorted(required - result.keys())
    if missing:
        errors.append(f"missing fields: {', '.join(missing)}")
    if result.get("mode") != mode:
        errors.append("mode mismatch")
    if result.get("task_key") != task_key:
        errors.append("task_key mismatch")
    if result.get("attempt_id") != attempt_id:
        errors.append("attempt_id mismatch")
    attempts = result.get("attempts")
    if not isinstance(attempts, list) or not attempts:
        errors.append("attempts must be a non-empty array")
    else:
        attempt_required = set(contract["attempt_required"])
        for index, attempt in enumerate(attempts):
            if not isinstance(attempt, dict):
                errors.append(f"attempts[{index}] must be an object")
                continue
            attempt_missing = sorted(attempt_required - attempt.keys())
            if attempt_missing:
                errors.append(f"attempts[{index}] missing: {', '.join(attempt_missing)}")

    if result.get("status") not in contract["statuses"]:
        errors.append("invalid status")
    method = result.get("method")
    if method is not None and method not in mode_contract.get("methods", []):
        errors.append(f"invalid method for {mode}: {method}")
    if mode == "comparative_docs" and method == "local_pdf_ocr":
        sources = {
            str(attempt.get("source", "")).strip().casefold()
            for attempt in (attempts if isinstance(attempts, list) else [])
            if isinstance(attempt, dict)
        }
        invalid_sources = sorted(sources - LOCAL_PDF_OCR_SOURCES)
        if invalid_sources:
            errors.append(
                "local_pdf_ocr attempts must use only local PDF or OCR sources: "
                + ", ".join(invalid_sources)
            )

    if result.get("status") == "success":
        if fulltext_output_file is None:
            errors.append("success requires task-relative fulltext_output_file")
        if result.get("file_path") != fulltext_output_file:
            errors.append("file_path must exactly equal fulltext_output_file")
        if artifact is None or not artifact.is_file():
            errors.append("formal artifact is missing")
        else:
            actual_count = len(artifact.read_text(encoding="utf-8"))
            if result.get("char_count") != actual_count:
                errors.append(f"char_count mismatch: expected {actual_count}")
        if result.get("error_code") is not None or result.get("error") is not None:
            errors.append("success requires null error_code and error")
        if mode == "paper_doi":
            identity = result.get("identity_check")
            if not isinstance(identity, dict) or identity.get("status") != "passed":
                errors.append("paper success requires identity_check.status=passed")
            elif missing_identity := sorted(
                set(mode_contract.get("identity_required", [])) - identity.keys()
            ):
                errors.append(f"identity_check missing: {', '.join(missing_identity)}")
    elif result.get("file_path") is not None:
        errors.append("non-success result requires null file_path")
    return errors


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--workspace-root", required=True, type=Path)
    parser.add_argument("--result-file", required=True, type=Path)
    parser.add_argument("--mode", required=True)
    parser.add_argument("--task-key", required=True)
    parser.add_argument("--attempt-id", required=True)
    parser.add_argument("--fulltext-output-file", required=True)
    parser.add_argument("--print-template", action="store_true")
    args = parser.parse_args()

    if args.print_template:
        try:
            print(json.dumps(template_for_mode(args.mode, load_contract()), indent=2))
        except (OSError, json.JSONDecodeError, KeyError, ValueError) as exc:
            print(f"invalid result contract: {exc}", file=sys.stderr)
            return 1
        return 0

    try:
        result = json.loads(args.result_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"invalid result JSON: {exc}", file=sys.stderr)
        return 1
    errors = validate_result(
        result, args.mode, args.task_key, args.attempt_id,
        args.fulltext_output_file, args.workspace_root, args.result_file,
    )
    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1
    print("fetch result: OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
