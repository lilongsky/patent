#!/usr/bin/env python3
"""Build selected-only judge/report packets and materialize a strict report."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
from pathlib import Path
from typing import Any

try:
    import report_json_to_md as contract
except ModuleNotFoundError:
    _contract_path = Path(__file__).with_name("report_json_to_md.py")
    _contract_spec = importlib.util.spec_from_file_location("report_json_to_md", _contract_path)
    assert _contract_spec and _contract_spec.loader
    contract = importlib.util.module_from_spec(_contract_spec)
    _contract_spec.loader.exec_module(contract)


SOFT_CONTEXT_TARGET = 512 * 1024


def load_object(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"{path}: root must be an object")
    return value


def _workspace_path(root: Path, path: str | Path) -> Path:
    return contract.resolve_under_workspace(root, str(path))


def _internal_workspace_path(root: Path, path: str | Path) -> Path:
    root = root.resolve()
    candidate = Path(path)
    if candidate.is_absolute():
        try:
            candidate = candidate.resolve()
            candidate.relative_to(root)
        except ValueError:
            raise ValueError(f"path escapes task workspace: {candidate}") from None
        return candidate
    return _workspace_path(root, candidate)


def _load_workspace_object(root: Path, relative: str | Path) -> dict[str, Any]:
    return load_object(_workspace_path(root, relative))


def estimate_context_size(value: object) -> dict[str, Any]:
    byte_count = len(
        json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    )
    estimated_tokens = (byte_count + 3) // 4
    return {
        "estimated_input_tokens": estimated_tokens,
        "soft_target_tokens": SOFT_CONTEXT_TARGET,
        "exceeds_soft_target": estimated_tokens > SOFT_CONTEXT_TARGET,
        "policy": "advisory_only_no_truncation_no_agent_split",
    }


def _one_selected(state: dict[str, Any], agent: str) -> str:
    outputs = contract.selected_output_files(state, agent)
    if len(outputs) != 1:
        raise ValueError(f"workflow_state must select exactly one {agent} attempt, got {outputs}")
    return outputs[0]


def _selected_objects(
    root: Path, state: dict[str, Any], agent: str
) -> list[tuple[str, dict[str, Any]]]:
    return [
        (relative, _load_workspace_object(root, relative))
        for relative in contract.selected_output_files(state, agent)
    ]


def _source_hashes(root: Path, relatives: list[str]) -> dict[str, str]:
    return {
        relative: contract.file_sha256(_workspace_path(root, relative))
        for relative in relatives
    }


def _compare_evidence(
    root: Path,
    state: dict[str, Any],
) -> list[dict[str, Any]]:
    evidence: list[dict[str, Any]] = []
    for relative, result in _selected_objects(root, state, "compare"):
        evidence.append(
            {
                "compare_result_file": relative,
                "doc_id": result.get("doc_id"),
                "source_round_id": result.get("source_round_id"),
                "selected_fulltext_file": result.get("selected_fulltext_file"),
                "claim_correspondence": result.get("claim_correspondence"),
                "family_reuse_assessments": result.get("family_reuse_assessments", []),
            }
        )
    return evidence


def _selected_fulltext_artifacts(root: Path, state: dict[str, Any]) -> set[str]:
    artifacts: set[str] = set()
    for _relative, result in _selected_objects(root, state, "fetch"):
        file_path = result.get("file_path")
        if isinstance(file_path, str):
            _workspace_path(root, file_path)
            artifacts.add(file_path)
    return artifacts


def failed_paper_fulltexts(root: Path, state: dict[str, Any]) -> list[dict[str, Any]]:
    inventory: list[dict[str, Any]] = []
    tasks = state.get("tasks")
    if not isinstance(tasks, dict):
        return inventory
    for task_key, task in tasks.items():
        if not isinstance(task, dict) or task.get("agent") != "fetch":
            continue
        attempts = [item for item in task.get("attempts", []) if isinstance(item, dict)]
        selected_id = task.get("selected_attempt")
        attempt = next(
            (item for item in attempts if item.get("attempt_id") == selected_id),
            None,
        )
        if not isinstance(attempt, dict):
            continue
        result = {}
        output_file = attempt.get("output_file")
        if isinstance(output_file, str):
            result_path = _workspace_path(root, output_file)
            if result_path.is_file():
                result = load_object(result_path)
        doc_id = result.get("doc_id")
        is_paper = result.get("mode") == "paper_doi" or (
            isinstance(doc_id, str) and doc_id.startswith("NPL:")
        )
        status = result.get("status") or task.get("status") or attempt.get("status")
        if not is_paper or status not in {"failed", "partial", "abandoned"}:
            continue
        identity = result.get("identity_check")
        input_files = attempt.get("input_files", [])
        inventory.append({
            "external_doc_id": result.get("external_doc_id"),
            "doc_id": doc_id,
            "title": result.get("title"),
            "doi": result.get("doi"),
            "source_round_id": result.get("source_round_id"),
            "status": status,
            "error_code": result.get("error_code"),
            "failure_reason": result.get("error") or task.get("reason"),
            "identity_check_status": identity.get("status") if isinstance(identity, dict) else None,
            "affected_feature_ids": result.get("affected_feature_ids", []),
            "manual_fulltext_status": result.get("manual_fulltext_status", "not_required"),
            "h_result_file": next(
                (
                    relative
                    for relative in input_files
                    if isinstance(relative, str) and ("pscreen" in relative or "h_result" in relative)
                ),
                None,
            ),
            "f_result_file": output_file,
            "task_key": task_key,
        })
    return inventory


def _write_packet(root: Path, output: Path, packet: dict[str, Any]) -> Path:
    requested_output = output
    output = _internal_workspace_path(root, output)
    packet["context_size_advisory"] = estimate_context_size(packet)
    packet["selected_pointer_sha256"] = contract.selected_pointer_sha256(
        packet.get("selected_pointers")
    )
    packet["packet_sha256"] = contract.packet_content_sha256(packet)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(packet, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return requested_output


def build_judge_packet(root: Path, output: Path) -> Path:
    root = root.resolve()
    state = _load_workspace_object(root, "workflow_state.json")
    task_info_file = "task_info.json"
    feature_file = _one_selected(state, "feature")
    compare_files = contract.selected_output_files(state, "compare")
    task_info = _load_workspace_object(root, task_info_file)
    feature = _load_workspace_object(root, feature_file)
    errors = [
        *contract.validate_claim_units(feature, task_info),
        *contract.validate_claim_families(feature, task_info),
    ]
    allowed_fulltexts = _selected_fulltext_artifacts(root, state)
    for relative, result in _selected_objects(root, state, "compare"):
        selected_fulltext = result.get("selected_fulltext_file")
        if selected_fulltext not in allowed_fulltexts:
            errors.append(f"{relative}: selected_fulltext_file is not a selected fetch artifact")
            continue
        fulltext = _workspace_path(root, selected_fulltext).read_text(encoding="utf-8")
        errors.extend(
            contract.validate_compare_result(
                result, task_info, fulltext, feature, label=relative
            )
        )
    if errors:
        raise ValueError("judge packet validation failed:\n- " + "\n- ".join(errors))
    compare_evidence = _compare_evidence(root, state)
    fulltext_locators = {
        str(item["doc_id"]): item["selected_fulltext_file"]
        for item in compare_evidence
        if item.get("doc_id") and item.get("selected_fulltext_file")
    }
    packet = {
        "packet_contract_version": 1,
        "packet_type": "judge",
        "workflow_state_file": "workflow_state.json",
        "selected_pointers": {
            "task_info_file": task_info_file,
            "selected_feature_result_file": feature_file,
            "selected_compare_result_files": compare_files,
            "selected_fulltext_files": fulltext_locators,
        },
        "claims": task_info.get("claims", []),
        "claim_units": feature.get("claim_units", []),
        "claim_families": feature.get("claim_families", []),
        "compare_evidence": compare_evidence,
        "standardized_fulltext_locators": fulltext_locators,
        "source_sha256": _source_hashes(
            root,
            [
                task_info_file,
                feature_file,
                *compare_files,
                *fulltext_locators.values(),
            ],
        ),
    }
    return _write_packet(root, output, packet)


def build_report_packet(root: Path, output: Path) -> Path:
    root = root.resolve()
    state = _load_workspace_object(root, "workflow_state.json")
    task_info_file = "task_info.json"
    feature_file = _one_selected(state, "feature")
    judge_file = _one_selected(state, "judge")
    compare_files = contract.selected_output_files(state, "compare")
    task_info = _load_workspace_object(root, task_info_file)
    feature = _load_workspace_object(root, feature_file)
    judge = _load_workspace_object(root, judge_file)
    expected_inputs = {
        "selected_feature_result_file": feature_file,
        "selected_compare_result_files": compare_files,
    }
    for field, expected in expected_inputs.items():
        if judge.get(field) != expected:
            raise ValueError(f"selected judge {field} does not match workflow_state")
    fulltext_files = judge.get("selected_fulltext_files")
    if not isinstance(fulltext_files, dict):
        raise ValueError("selected judge selected_fulltext_files must be an object")
    allowed_fulltexts = _selected_fulltext_artifacts(root, state)
    if any(relative not in allowed_fulltexts for relative in fulltext_files.values()):
        raise ValueError("selected judge references a non-selected fetch fulltext artifact")
    fulltexts = {
        str(doc_id): _workspace_path(root, relative).read_text(encoding="utf-8")
        for doc_id, relative in fulltext_files.items()
    }
    judge_packet_file = judge.get("judge_packet_file")
    judge_packet_hash = judge.get("judge_packet_sha256")
    if (
        not isinstance(judge_packet_file, str)
        or not judge_packet_file.strip()
        or not isinstance(judge_packet_hash, str)
        or not judge_packet_hash.strip()
    ):
        raise ValueError(
            "selected judge requires non-empty judge_packet_file and judge_packet_sha256"
        )
    judge_packet = _load_workspace_object(root, judge_packet_file)
    if (
        judge_packet.get("packet_contract_version") != 1
        or judge_packet.get("packet_type") != "judge"
        or judge_packet.get("packet_sha256") != judge_packet_hash
        or judge_packet.get("packet_sha256") != contract.packet_content_sha256(judge_packet)
    ):
        raise ValueError("selected judge packet reference, contract, or hash is invalid")
    packet_errors = contract.validate_packet_source_hashes(
        root, judge_packet, "selected judge packet"
    )
    expected_judge_pointers = {
        "task_info_file": task_info_file,
        "selected_feature_result_file": feature_file,
        "selected_compare_result_files": compare_files,
        "selected_fulltext_files": fulltext_files,
    }
    if judge_packet.get("selected_pointers") != expected_judge_pointers:
        packet_errors.append(
            "selected judge packet pointers differ from current selected judge inputs"
        )
    if packet_errors:
        raise ValueError("selected judge packet validation failed:\n- " + "\n- ".join(packet_errors))
    errors = [
        *contract.validate_claim_units(feature, task_info),
        *contract.validate_claim_families(feature, task_info),
        *contract.validate_judge_result(judge, task_info, fulltexts, feature),
    ]
    if errors:
        raise ValueError("report packet validation failed:\n- " + "\n- ".join(errors))
    compare_by_file = {
        item["compare_result_file"]: item for item in _compare_evidence(root, state)
    }
    for decision in judge.get("confirmed_family_reuse", []):
        if not isinstance(decision, dict) or decision.get("status") != "accepted":
            continue
        confirmation_files = decision.get("compare_confirmation_files")
        if not isinstance(confirmation_files, list) or not confirmation_files:
            raise ValueError("accepted family reuse requires selected compare confirmations")
        for relative in confirmation_files:
            evidence = compare_by_file.get(relative)
            assessments = evidence.get("family_reuse_assessments", []) if evidence else []
            if not any(
                isinstance(item, dict)
                and item.get("family_id") == decision.get("family_id")
                and item.get("status") == "confirmed"
                and isinstance(item.get("reusable_mapping_ids"), list)
                and len(item["reusable_mapping_ids"])
                == len(decision.get("confirmed_unit_mapping_ids", []))
                and set(item.get("reusable_mapping_ids", []))
                == set(decision.get("confirmed_unit_mapping_ids", []))
                for item in assessments
            ):
                raise ValueError("judge family reuse is not confirmed by selected compare evidence")
    packet = {
        "packet_contract_version": 1,
        "packet_type": "report",
        "workflow_state_file": "workflow_state.json",
        "selected_pointers": {
            "task_info_file": task_info_file,
            "selected_feature_result_file": feature_file,
            "selected_compare_result_files": compare_files,
            "selected_judge_result_file": judge_file,
            "selected_fulltext_files": fulltext_files,
        },
        "claims": task_info.get("claims", []),
        "claim_units": feature.get("claim_units", []),
        "claim_families": feature.get("claim_families", []),
        "compare_evidence": list(compare_by_file.values()),
        "claim_correspondence_analysis": judge.get("claim_correspondence_analysis"),
        "confirmed_family_reuse": judge.get("confirmed_family_reuse"),
        "targeted_context_provenance": judge.get("targeted_context_provenance", []),
        "failed_paper_fulltexts": failed_paper_fulltexts(root, state),
        "judge_conclusions": {
            key: judge[key]
            for key in (
                "final_conclusion",
                "examination_conclusion",
                "b_group_summary",
                "not_citable_documents",
            )
            if key in judge
        },
        "source_sha256": _source_hashes(
            root,
            [
                task_info_file,
                feature_file,
                *compare_files,
                judge_file,
                *fulltext_files.values(),
            ],
        ),
    }
    return _write_packet(root, output, packet)


def _current_report_pointers(root: Path, state: dict[str, Any]) -> dict[str, Any]:
    judge_file = _one_selected(state, "judge")
    judge = _load_workspace_object(root, judge_file)
    fulltexts = judge.get("selected_fulltext_files")
    if not isinstance(fulltexts, dict):
        raise ValueError("selected judge selected_fulltext_files must be an object")
    return {
        "task_info_file": "task_info.json",
        "selected_feature_result_file": _one_selected(state, "feature"),
        "selected_compare_result_files": contract.selected_output_files(state, "compare"),
        "selected_judge_result_file": judge_file,
        "selected_fulltext_files": fulltexts,
    }


def materialize_report(root: Path, packet_path: Path, plan_path: Path, output: Path) -> Path:
    root = root.resolve()
    packet_path = _internal_workspace_path(root, packet_path)
    plan_path = _internal_workspace_path(root, plan_path)
    output = _internal_workspace_path(root, output)
    packet = load_object(packet_path)
    plan = load_object(plan_path)
    if packet.get("packet_type") != "report" or packet.get("packet_contract_version") != 1:
        raise ValueError("report packet contract is invalid")
    if packet.get("packet_sha256") != contract.packet_content_sha256(packet):
        raise ValueError("report packet hash is invalid")
    state = _load_workspace_object(root, "workflow_state.json")
    current_pointers = _current_report_pointers(root, state)
    packet_pointers = packet.get("selected_pointers")
    if not isinstance(packet_pointers, dict):
        raise ValueError("report packet selected pointers are invalid")
    pointer_labels = {
        "selected_feature_result_file": "selected feature",
        "selected_compare_result_files": "selected compare",
        "selected_judge_result_file": "selected judge",
        "selected_fulltext_files": "selected fulltext",
        "task_info_file": "task info",
    }
    for field, current in current_pointers.items():
        if packet_pointers.get(field) != current:
            raise ValueError(
                f"report packet {pointer_labels[field]} pointer is not the current workflow_state selection"
            )
    source_errors = contract.validate_packet_source_hashes(root, packet, "report packet")
    if source_errors:
        raise ValueError("report packet source validation failed:\n- " + "\n- ".join(source_errors))
    selected_plans = contract.selected_output_files(state, "report")
    plan_relative = str(plan_path.relative_to(root))
    if selected_plans != [plan_relative]:
        raise ValueError("report plan is not the current workflow_state selected report attempt")
    errors = contract.validate_report_plan(plan, packet)
    if errors:
        raise ValueError("report plan validation failed:\n- " + "\n- ".join(errors))
    task_info = _load_workspace_object(
        root, packet["selected_pointers"]["task_info_file"]
    )
    report = {
        "report_contract_version": 2,
        "claim_correspondence_contract_version": 1,
        "workflow_state_file": "workflow_state.json",
        "report_packet_file": str(packet_path.relative_to(root)),
        "selected_report_plan_file": plan_relative,
        **packet["selected_pointers"],
        "task_id": task_info.get("task_id"),
        "publication_number": task_info.get("publication_number") or task_info.get("task_id"),
        "patent_title": task_info.get("patent_title"),
        "claim_correspondence_analysis": packet["claim_correspondence_analysis"],
        "confirmed_family_reuse": packet["confirmed_family_reuse"],
        "targeted_context_provenance": packet.get("targeted_context_provenance", []),
        "report_plan": plan,
        "context_size_advisory": packet["context_size_advisory"],
        "failed_paper_fulltexts": packet.get("failed_paper_fulltexts", []),
        **packet.get("judge_conclusions", {}),
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_name(output.name + ".tmp")
    temporary.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    validation_errors = contract.validate_strict_report_file(temporary, report)
    if validation_errors:
        temporary.unlink(missing_ok=True)
        raise ValueError("materialized report validation failed:\n- " + "\n- ".join(validation_errors))
    os.replace(temporary, output)
    return output


def _output_under(root: Path, relative: str | Path) -> Path:
    return _internal_workspace_path(root, relative)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    for command in ("build-judge-packet", "build-report-packet"):
        subparser = subparsers.add_parser(command)
        subparser.add_argument("workspace", type=Path)
        subparser.add_argument("--output", required=True)
    materialize = subparsers.add_parser("materialize")
    materialize.add_argument("workspace", type=Path)
    materialize.add_argument("packet")
    materialize.add_argument("plan")
    materialize.add_argument("--output", default="report.json")
    args = parser.parse_args()
    root = args.workspace.resolve()
    if args.command == "build-judge-packet":
        print(build_judge_packet(root, _output_under(root, args.output)))
    elif args.command == "build-report-packet":
        print(build_report_packet(root, _output_under(root, args.output)))
    else:
        print(
            materialize_report(
                root,
                _output_under(root, args.packet),
                _output_under(root, args.plan),
                _output_under(root, args.output),
            )
        )


if __name__ == "__main__":
    main()
