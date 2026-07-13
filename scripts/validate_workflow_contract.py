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
        ".claude/agents/pscreen.md": ["\"doc_id\": \"NPL:paper_001\"", "a_results/NPL_paper_001.json"],
        ".claude/agents/compare.md": ["a_result_file", "NPL_{external_doc_id}.json"],
        ".claude/rules/workflow-state.md": ["contract_version: 2", "revalidation_required"],
        ".claude/rules/paper-branch.md": ["`novelty_search` 论文轮最多 3 轮", "`gap_search` 论文轮最多 2 轮", "paper_a_confirmation"],
    }
    for relative, expected in markers.items():
        text = read(relative)
        for marker in expected:
            require(marker in text, f"{relative}: missing contract marker {marker!r}", errors)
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
        if state.get("contract_version", 0) < 2:
            warnings.append(f"{state_path}: contract_version migration required")
    return warnings


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--workspace", action="store_true", help="also report legacy workspace records")
    args = parser.parse_args()

    errors = validate_contract()
    for error in errors:
        print(f"ERROR: {error}")
    if errors:
        return 1

    if args.workspace:
        for warning in inspect_workspace(ROOT / "workspace"):
            print(f"WARNING: {warning}")
    print("workflow contract: OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
