#!/usr/bin/env python3
"""Validate the cross-file patent workflow contract with no dependencies."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
AGENTS = ROOT / ".claude" / "agents"
CONTROLLED_NOVELTY_REASONS = {
    "full_coverage_doc_found",
    "coverage_complete_no_more_direction",
    "stagnation_with_incomplete_coverage",
    "max_rounds_with_incomplete_coverage",
    "tool_failure",
}
TASK_INFO_FIELDS = {
    "task_id",
    "publication_number",
    "patent_title",
    "claims",
    "abstract",
    "ipc_classifications",
    "applicant_type",
    "priority_dates",
    "filing_date",
    "publication_date",
    "prior_art_cutoff_date",
    "date_boundary_status",
}
RUNNING_TASK_FIELDS = {
    "task_key", "agent", "attempt_id", "attempt_dir", "output_file",
    "input_files", "status",
}
PAPER_F_FIELDS = {
    "task_key", "attempt_id", "task_id", "mode", "doc_id",
    "external_doc_id", "source_type", "doi", "title", "status",
    "identity_check", "attempts", "error_code",
}
DATE_RE = re.compile(r"^\d{8}$")


def read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


def require(condition: bool, message: str, errors: list[str]) -> None:
    if not condition:
        errors.append(message)


def validate_contract() -> list[str]:
    errors: list[str] = []
    coordinator = read("CLAUDE.md")
    match = re.search(r"Agent\(([^)]+)\)", coordinator)
    require(match is not None, "CLAUDE.md: missing scoped Agent(...) list", errors)

    declared = {p.stem for p in AGENTS.glob("*.md")}
    callable_names = {x.strip() for x in match.group(1).split(",")} if match else set()
    require(callable_names == declared, f"agent mismatch: coordinator={sorted(callable_names)} files={sorted(declared)}", errors)

    for path in AGENTS.glob("*.md"):
        text = path.read_text(encoding="utf-8")
        name = re.search(r"^name:\s*(\S+)$", text, re.MULTILINE)
        require(name is not None and name.group(1) == path.stem, f"{path}: frontmatter name must match filename", errors)

    markers = {
        "CLAUDE.md": ["## 初始化合同", "barriers.prior_art_cutoff", "date_boundary_status"],
        ".claude/agents/fetch.md": ["mode\": \"target_patent", "`task_info.json` 由协调者"],
        ".claude/agents/pscreen.md": ["\"doc_id\": \"NPL:paper_001\"", "不预先指定后续 F/A 物理路径"],
        ".claude/agents/compare.md": ["selected F", "每次调用只处理**一个** `doc_id`"],
        ".claude/rules/workflow-state.md": ["contract_version: 3", "selected_attempt", "attempt_legacy_001"],
        ".claude/rules/attempt-recovery.md": ["task_key + attempt_id", "late_completed", "output_collision"],
        ".claude/rules/paper-branch.md": ["`novelty_search` 论文轮最多 3 轮", "`gap_search` 论文轮最多 2 轮", "paper_a_confirmation"],
    }
    for relative, expected in markers.items():
        text = read(relative)
        for marker in expected:
            require(marker in text, f"{relative}: missing contract marker {marker!r}", errors)

    for name in declared:
        text = read(f".claude/agents/{name}.md")
        for marker in ("task_key", "attempt_id", "output_file"):
            require(marker in text, f".claude/agents/{name}.md: missing attempt marker {marker!r}", errors)
    return errors


def load_json(path: Path, errors: list[str]) -> dict | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        errors.append(f"{path}: unreadable JSON: {exc}")
        return None
    if not isinstance(value, dict):
        errors.append(f"{path}: root must be an object")
        return None
    return value


def validate_paper_f_result(task_dir: Path, result_path: Path, result: dict, errors: list[str]) -> None:
    missing = sorted(PAPER_F_FIELDS - result.keys())
    require(not missing, f"{result_path}: paper F result missing {', '.join(missing)}", errors)
    if result.get("status") == "success":
        identity = result.get("identity_check")
        require(
            isinstance(identity, dict) and identity.get("status") == "passed",
            f"{result_path}: success requires passed identity_check",
            errors,
        )
        file_path = result.get("file_path")
        require(
            isinstance(file_path, str) and (task_dir / file_path).is_file(),
            f"{result_path}: success file_path is missing",
            errors,
        )


def validate_task_workspace(task_dir: Path) -> list[str]:
    errors: list[str] = []
    state_path = task_dir / "workflow_state.json"
    state = load_json(state_path, errors)
    if state is None:
        return errors

    require(state.get("contract_version", 0) >= 3, f"{state_path}: contract_version 3 migration required", errors)
    tasks = state.get("tasks")
    require(isinstance(tasks, dict), f"{state_path}: tasks must be an object", errors)

    task_attempt_ids: dict[str, set[str]] = {}
    if isinstance(tasks, dict):
        for task_key, task in tasks.items():
            if not isinstance(task, dict):
                errors.append(f"{state_path}: tasks[{task_key!r}] must be an object")
                continue
            attempts = task.get("attempts")
            require(isinstance(attempts, list) and attempts, f"{state_path}: task {task_key!r} has no attempts", errors)
            by_id: dict[str, dict] = {}
            if isinstance(attempts, list):
                for attempt in attempts:
                    if not isinstance(attempt, dict) or not isinstance(attempt.get("attempt_id"), str):
                        errors.append(f"{state_path}: task {task_key!r} has invalid attempt")
                        continue
                    attempt_id = attempt["attempt_id"]
                    require(attempt_id not in by_id, f"{state_path}: duplicate {task_key!r} {attempt_id!r}", errors)
                    by_id[attempt_id] = attempt
                    output_file = attempt.get("output_file")
                    if attempt.get("status") in {"completed", "late_completed", "superseded"}:
                        require(isinstance(output_file, str), f"{state_path}: completed attempt {task_key!r}/{attempt_id} lacks output_file", errors)
                        if isinstance(output_file, str):
                            result = load_json(task_dir / output_file, errors)
                            if result is not None:
                                require(result.get("task_key") == task_key, f"{task_dir / output_file}: task_key mismatch", errors)
                                require(result.get("attempt_id") == attempt_id, f"{task_dir / output_file}: attempt_id mismatch", errors)
                                if task.get("agent") == "fetch" and result.get("mode") == "paper_doi":
                                    validate_paper_f_result(task_dir, task_dir / output_file, result, errors)
            selected = task.get("selected_attempt")
            task_attempt_ids[task_key] = set(by_id)
            if selected is not None:
                require(selected in by_id, f"{state_path}: task {task_key!r} selects unknown attempt {selected!r}", errors)
                if selected in by_id:
                    require(
                        by_id[selected].get("status") in {"completed", "late_completed"},
                        f"{state_path}: task {task_key!r} selects non-completed attempt {selected!r}",
                        errors,
                    )

    running_tasks = state.get("running_tasks")
    require(isinstance(running_tasks, list), f"{state_path}: running_tasks must be an array", errors)
    running_seen: set[tuple[str, str]] = set()
    for running in running_tasks if isinstance(running_tasks, list) else []:
        if not isinstance(running, dict):
            errors.append(f"{state_path}: running task must be an object")
            continue
        missing = sorted(RUNNING_TASK_FIELDS - running.keys())
        require(not missing, f"{state_path}: running task missing {', '.join(missing)}", errors)
        key = (str(running.get("task_key")), str(running.get("attempt_id")))
        require(key not in running_seen, f"{state_path}: duplicate running task {key}", errors)
        require(running.get("status") == "running", f"{state_path}: running task {key} status must be running", errors)
        require(
            key[0] in task_attempt_ids and key[1] in task_attempt_ids[key[0]],
            f"{state_path}: running task {key} is not registered in tasks",
            errors,
        )
        running_seen.add(key)

    for f_result_path in sorted((task_dir / "external_fulltext_results").glob("*_f_result.json")):
        result = load_json(f_result_path, errors)
        if result is None:
            continue
        validate_paper_f_result(task_dir, f_result_path, result, errors)
    return errors


def inspect_workspace(workspace: Path) -> list[str]:
    warnings: list[str] = []
    for task_info_path in workspace.glob("*/task_info.json"):
        try:
            task_info = json.loads(task_info_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            warnings.append(f"{task_info_path}: unreadable JSON: {exc}")
            continue
        missing = sorted(TASK_INFO_FIELDS - task_info.keys())
        if missing:
            warnings.append(f"{task_info_path}: legacy task_info missing {', '.join(missing)}")
        for field in ("filing_date", "publication_date", "prior_art_cutoff_date"):
            value = task_info.get(field)
            if value is not None and not DATE_RE.fullmatch(str(value)):
                warnings.append(f"{task_info_path}: {field} must use YYYYMMDD, got {value!r}")
        for claim in task_info.get("claims", []):
            if not {"claim_number", "type", "category", "text"}.issubset(claim):
                warnings.append(f"{task_info_path}: claim uses legacy or incomplete field names")
                break

    for state_path in workspace.glob("*/workflow_state.json"):
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            warnings.append(f"{state_path}: unreadable JSON: {exc}")
            continue
        novelty = state.get("search_loops", {}).get("novelty_search", {})
        reason = novelty.get("termination_reason")
        if novelty.get("status") == "completed" and reason not in CONTROLLED_NOVELTY_REASONS:
            warnings.append(f"{state_path}: legacy novelty termination_reason={reason!r}; semantic migration required")
        if state.get("contract_version", 0) < 3:
            warnings.append(f"{state_path}: contract_version migration required")
    return warnings


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--workspace", action="store_true", help="also report legacy workspace records")
    parser.add_argument("--task", type=Path, help="strictly validate one task workspace")
    args = parser.parse_args()

    errors = validate_contract()
    for error in errors:
        print(f"ERROR: {error}")
    if errors:
        return 1

    if args.task:
        task_errors = validate_task_workspace(args.task.resolve())
        for error in task_errors:
            print(f"ERROR: {error}")
        if task_errors:
            return 1

    if args.workspace:
        for warning in inspect_workspace(ROOT / "workspace"):
            print(f"WARNING: {warning}")
    print("workflow contract: OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
