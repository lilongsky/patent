#!/usr/bin/env python3
"""Validate one fetch result without loading its full text into model context."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path


CONTRACT_PATH = Path(__file__).parents[1] / "references/result-contract.json"


def load_contract() -> dict:
    return json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))


def template_for_mode(mode: str, contract: dict) -> dict:
    mode_contract = contract["modes"].get(mode)
    if mode_contract is None:
        raise ValueError(f"unknown mode: {mode}")
    fields = (
        contract["common_required"]
        + mode_contract["required"]
        + mode_contract.get("template_fields", [])
    )
    template = {field: None for field in fields}
    template["mode"] = mode
    template["attempts"] = []
    for field in ("priority_dates", "authors"):
        if field in template:
            template[field] = []
    if "identity_check" in template:
        identity_fields = (
            mode_contract.get("identity_required", [])
            + mode_contract.get("identity_template_fields", [])
        )
        template["identity_check"] = {
            field: None for field in identity_fields
        }
        if "matched_secondary_fields" in template["identity_check"]:
            template["identity_check"]["matched_secondary_fields"] = []
    return template


def normalized_title(value: object) -> str:
    return re.sub(r"[\W_]+", "", str(value or ""), flags=re.UNICODE).casefold()


def has_identity_value(value: object) -> bool:
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, dict)):
        return bool(value)
    return value is not None


def valid_year(value: object) -> bool:
    return (
        isinstance(value, int) and 1000 <= value <= 9999
    ) or (
        isinstance(value, str) and re.fullmatch(r"\d{4}", value) is not None
    )


def validate_result(
    result: dict, mode: str, task_key: str, attempt_id: str,
    fulltext_output_file: str | None, workspace_root: Path, result_file: Path | None = None,
    enforce_document_namespace: bool = True,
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
    if enforce_document_namespace and mode == "paper_doi":
        external_doc_id = result.get("external_doc_id")
        if isinstance(external_doc_id, str) and external_doc_id:
            if task_key != f"fetch_NPL_{external_doc_id}":
                errors.append("DOCUMENT_NAMESPACE_MISMATCH: invalid paper task_key")
            if result.get("doc_id") != f"NPL:{external_doc_id}":
                errors.append("DOCUMENT_NAMESPACE_MISMATCH: invalid paper doc_id")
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
            if not result.get("doi"):
                missing_metadata = sorted(
                    set(mode_contract.get("no_doi_required", [])) - result.keys()
                )
                if missing_metadata:
                    errors.append(
                        f"paper success without DOI missing metadata: {', '.join(missing_metadata)}"
                    )
                if not re.search(r"[\u3400-\u9fff]", str(result.get("title") or "")):
                    errors.append("paper success without DOI requires a Chinese original title")
                if result.get("language") != "zh":
                    errors.append("paper success without DOI requires language=zh")
                if not isinstance(result.get("paper_id"), str) or not result["paper_id"].strip():
                    errors.append("paper success without DOI requires paper_id")
                if not valid_year(result.get("year")):
                    errors.append("paper success without DOI requires a four-digit year")
                if not (
                    has_identity_value(result.get("authors"))
                    or has_identity_value(result.get("venue"))
                ):
                    errors.append("paper success without DOI requires authors or venue")
                for field in ("source_round_id", "h_result_file"):
                    if not isinstance(result.get(field), str) or not result[field].strip():
                        errors.append(f"paper success without DOI requires {field}")
                if isinstance(identity, dict):
                    title = normalized_title(result.get("title"))
                    if (
                        not title
                        or normalized_title(identity.get("expected_title")) != title
                        or normalized_title(identity.get("observed_title")) != title
                    ):
                        errors.append(
                            "paper success without DOI requires exact normalized title identity"
                        )
                    matched_fields = identity.get("matched_secondary_fields")
                    secondary_matches = {
                        "authors": has_identity_value(result.get("authors")),
                        "venue": has_identity_value(result.get("venue")),
                        "year": valid_year(result.get("year")),
                    }
                    if not (
                        isinstance(matched_fields, list)
                        and matched_fields
                        and all(isinstance(field, str) for field in matched_fields)
                        and set(matched_fields) <= set(secondary_matches)
                        and all(secondary_matches[field] for field in matched_fields)
                    ):
                        errors.append(
                            "paper success without DOI requires matched secondary identity fields"
                        )
                if method == "annas_article_download_ocr":
                    errors.append("paper without DOI must not use Anna")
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
