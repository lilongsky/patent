#!/usr/bin/env python3
"""Strictly check one explicit report draft and return its byte-bound receipt.

Report uses the default, state-free check. The coordinator uses --with-state
before delivery. Neither mode selects an attempt, publishes a report, or
replaces the subsequent checked state transaction and final case acceptance.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def _load(name: str, leaf: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / leaf)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


SECURITY = _load("check_report_draft_security", "reply_security.py")
VALIDATOR = _load("check_report_draft_validator", "validate_workflow_contract.py")


def check_report_draft(task_dir: Path, report_file: str, *, with_state: bool = False) -> dict:
    if not task_dir.is_absolute():
        raise ValueError("task directory must be absolute")
    parts = SECURITY.relative_parts(report_file)
    if len(parts) != 4 or parts[:2] != ("attempts", "report") or parts[-1] not in {"report.md", "report.preflight.md"}:
        raise ValueError("report must be an explicit attempt-local report.md or report.preflight.md")
    report = SECURITY.read_relative(task_dir, report_file, "report draft")
    manifest_name = "report.preflight.json" if Path(report_file).name == "report.preflight.md" else "report.json"
    manifest_file = str(Path(report_file).with_name(manifest_name))
    manifest = SECURITY.read_relative(task_dir, manifest_file, "report manifest")
    state_snapshot = SECURITY.read_relative(task_dir, "workflow_state.json", "workflow state") if with_state else None
    state = SECURITY.parse_json(state_snapshot, "workflow state") if state_snapshot else None
    errors: list[str] = []
    VALIDATOR.validate_report_markdown(
        report.path,
        errors,
        state=state,
        task_dir=task_dir,
        strict=True,
        manifest_path=manifest.path,
    )
    # A receipt never claims to describe a report/state changed during checking.
    SECURITY.verify(report, "report draft")
    SECURITY.verify(manifest, "report manifest")
    if state_snapshot:
        SECURITY.verify(state_snapshot, "workflow state")
    return {
        "status": "valid" if not errors else "invalid",
        "valid": not errors,
        "strict": True,
        "state_checked": with_state,
        "state_revision": state.get("revision") if state else None,
        "state_sha256": state_snapshot.digest if state_snapshot else None,
        "report_file": report_file,
        "report_sha256": report.digest,
        "report_bytes": len(report.data),
        "manifest_file": manifest_file,
        "manifest_sha256": manifest.digest,
        "errors": errors,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task", required=True, type=Path)
    parser.add_argument("--report-file", required=True)
    parser.add_argument("--with-state", action="store_true")
    args = parser.parse_args(argv)
    try:
        result = check_report_draft(args.task, args.report_file, with_state=args.with_state)
    except (ValueError, OSError) as exc:
        result = {"status": "invalid", "valid": False, "errors": [str(exc)]}
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return 0 if result["valid"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
