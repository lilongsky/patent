#!/usr/bin/env python3
"""Copy one user file into a case-local, content-addressed input path."""

from __future__ import annotations

import argparse
import importlib.util
import json
import re
import sys
from pathlib import Path


_SPEC = importlib.util.spec_from_file_location(
    "manual_input_security", Path(__file__).with_name("reply_security.py")
)
assert _SPEC and _SPEC.loader
SECURITY = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(SECURITY)

ROOT = Path(__file__).resolve().parents[1]
WORKSPACE = (ROOT / "workspace").resolve()
KINDS = {"patent_pdf", "paper_fulltext", "external_document", "review_support_document", "material"}
SAFE_SUFFIX_RE = re.compile(r"^\.[a-z0-9]{1,10}$")


def validate_workspace_root(value: Path) -> Path:
    root = value.resolve()
    if not root.is_dir() or root.parent != WORKSPACE:
        raise ValueError("workspace_root must be an existing case root below this repository workspace/<case>")
    try:
        SECURITY.parse_json(
            SECURITY.read_relative(root, "workflow_state.json", "workflow state"),
            "workflow state",
        )
    except SECURITY.SecurityError as exc:
        raise ValueError("workspace_root must contain a readable workflow_state.json") from exc
    return root


def prepare_manual_input(workspace_root: Path, source: Path, kind: str) -> dict:
    workspace_root = validate_workspace_root(workspace_root)
    if kind not in KINDS:
        raise ValueError(f"unsupported input kind: {kind}")
    try:
        snapshot = SECURITY.read_path(source, "manual input")
    except SECURITY.SecurityError as exc:
        raise ValueError(str(exc)) from exc
    is_pdf = snapshot.data[:5] == b"%PDF-"
    source_suffix = source.suffix.casefold()
    if source_suffix == ".pdf" and not is_pdf:
        raise ValueError("a .pdf input must contain real PDF bytes")
    if kind == "patent_pdf" and not is_pdf:
        raise ValueError("patent_pdf requires a real PDF")
    if kind == "material":
        if is_pdf:
            suffix = ".pdf"
            media_type = "application/pdf"
        else:
            if source_suffix not in {".md", ".txt", ".html", ".htm"}:
                raise ValueError("material requires PDF, Markdown, text, or HTML")
            suffix = ".html" if source_suffix == ".htm" else source_suffix
            media_type = {".md": "text/markdown", ".txt": "text/plain", ".html": "text/html"}[suffix]
        relative = Path("manual_inputs") / "materials" / f"{snapshot.digest}{suffix}"
        try:
            created = SECURITY.install_bytes(
                workspace_root / relative,
                snapshot.data,
                allow_existing_same=True,
                label="manual input",
            )
        except SECURITY.SecurityError as exc:
            raise ValueError(str(exc)) from exc
        return {
            "status": "imported" if created else "reused",
            "kind": kind,
            "input_file": str(relative),
            "sha256": snapshot.digest,
            "media_type": media_type,
            "byte_count": len(snapshot.data),
        }
    if kind == "paper_fulltext" and not is_pdf and source_suffix not in {".md", ".txt"}:
        raise ValueError("paper_fulltext requires PDF, Markdown, or text")
    suffix = ".pdf" if is_pdf else source.suffix.casefold()
    if SAFE_SUFFIX_RE.fullmatch(suffix or "") is None:
        suffix = ".bin"
    relative = Path("manual_inputs") / kind / f"{snapshot.digest}{suffix}"
    try:
        created = SECURITY.install_bytes(
            workspace_root / relative,
            snapshot.data,
            allow_existing_same=True,
            label="manual input",
        )
    except SECURITY.SecurityError as exc:
        raise ValueError(str(exc)) from exc
    return {
        "status": "imported" if created else "reused",
        "kind": kind,
        "input_file": str(relative),
        "sha256": snapshot.digest,
        "media_type": "application/pdf" if is_pdf else "application/octet-stream",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace-root", required=True, type=Path)
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--kind", required=True, choices=sorted(KINDS))
    args = parser.parse_args()
    try:
        result = prepare_manual_input(args.workspace_root, args.source, args.kind)
    except (OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
