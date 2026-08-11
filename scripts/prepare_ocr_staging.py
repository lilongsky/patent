#!/usr/bin/env python3
"""Stage one task-local OCR input under the configured MCP workspace root."""

from __future__ import annotations

import argparse
import importlib.util
import json
import re
import secrets
import sys
from pathlib import Path


_SECURITY_SPEC = importlib.util.spec_from_file_location(
    "reply_security_ocr", Path(__file__).with_name("reply_security.py")
)
assert _SECURITY_SPEC and _SECURITY_SPEC.loader
SECURITY = importlib.util.module_from_spec(_SECURITY_SPEC)
_SECURITY_SPEC.loader.exec_module(SECURITY)


SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
STAGING_DIR_RE = re.compile(r"^[0-9a-f]{16}-[0-9a-f]{16}$")


def sha256_file(path: Path) -> str:
    return SECURITY.read_path(path, "file").digest


def _root(value: Path, label: str) -> Path:
    if not value.is_absolute():
        raise ValueError(f"{label} must be absolute")
    resolved = value.resolve()
    if not resolved.is_dir():
        raise ValueError(f"{label} must be an existing directory")
    return resolved


def _relative(root: Path, value: str, label: str) -> Path:
    try:
        return SECURITY.lexical_path(root, value)
    except SECURITY.SecurityError as exc:
        raise ValueError(f"{label} must be a relative path without '..'") from exc


def _regular_file(path: Path, label: str) -> None:
    try:
        SECURITY.read_path(path, label)
    except SECURITY.SecurityError as exc:
        raise ValueError(f"{label} is unreadable") from exc


def copy_immutable(source: Path, destination: Path, expected_sha256: str) -> None:
    """Copy once, refuse collisions, and verify the source did not change."""
    try:
        SECURITY.copy_bytes(source, destination, expected_sha256, label="immutable destination")
    except (SECURITY.SecurityError, FileExistsError) as exc:
        raise ValueError(str(exc)) from exc


def stage_input(
    source_root: Path,
    source_relative: str,
    ocr_root: Path,
    staging_prefix: str,
) -> dict:
    source_root = _root(source_root, "source_root")
    ocr_root = _root(ocr_root, "ocr_root")
    source = _relative(source_root, source_relative, "source_relative")
    try:
        source_snapshot = SECURITY.read_path(source, "source")
    except SECURITY.SecurityError as exc:
        raise ValueError(str(exc)) from exc
    digest = source_snapshot.digest
    prefix = _relative(ocr_root, staging_prefix, "staging_prefix")
    try:
        SECURITY.make_directory(ocr_root, prefix.relative_to(ocr_root), exist_ok=True)
    except SECURITY.SecurityError as exc:
        raise ValueError(str(exc)) from exc
    staging_dir = None
    for _ in range(8):
        candidate = prefix / f"{digest[:16]}-{secrets.token_hex(8)}"
        try:
            SECURITY.make_directory(
                ocr_root,
                candidate.relative_to(ocr_root),
                exist_ok=False,
            )
        except FileExistsError:
            continue
        except SECURITY.SecurityError as exc:
            raise ValueError(str(exc)) from exc
        staging_dir = candidate
        break
    if staging_dir is None:
        raise ValueError("could not allocate an isolated OCR staging directory")
    input_name = f"input{source.suffix or '.bin'}"
    staged = staging_dir / input_name
    try:
        try:
            SECURITY.copy_bytes(source, staged, digest, source_data=source_snapshot.data, label="immutable destination")
        except (SECURITY.SecurityError, FileExistsError) as exc:
            raise ValueError(str(exc)) from exc
    except Exception:
        try:
            SECURITY.remove_directory(ocr_root, staging_dir.relative_to(ocr_root), "OCR staging directory")
        except (OSError, SECURITY.SecurityError):
            pass
        raise
    relative_dir = str(staging_dir.relative_to(ocr_root))
    candidate_relative = str((staging_dir / "candidate.md").relative_to(ocr_root))
    return {
        "source_path": str(source),
        "source_relative": source_relative,
        "source_sha256": digest,
        "staged_input_path": str(staged),
        "staged_sha256": sha256_file(staged),
        "staging_relative": relative_dir,
        "candidate_relative": candidate_relative,
        "candidate_path": str(ocr_root / candidate_relative),
        "ocr_root": str(ocr_root),
    }


def restore_output(
    ocr_root: Path,
    staging_relative: str,
    candidate_relative: str,
    target_root: Path,
    target_relative: str,
    expected_sha256: str | None = None,
) -> dict:
    ocr_root = _root(ocr_root, "ocr_root")
    target_root = _root(target_root, "target_root")
    staging = _relative(ocr_root, staging_relative, "staging_relative")
    candidate = _relative(ocr_root, candidate_relative, "candidate_relative")
    try:
        candidate.relative_to(staging)
    except ValueError as exc:
        raise ValueError("candidate_relative must stay inside staging_relative") from exc
    if STAGING_DIR_RE.fullmatch(staging.name) is None:
        raise ValueError("staging_relative is not an isolated OCR directory")
    target = _relative(target_root, target_relative, "target_relative")
    try:
        candidate_snapshot = SECURITY.read_path(candidate, "staged output")
    except SECURITY.SecurityError as exc:
        raise ValueError(str(exc)) from exc
    digest = candidate_snapshot.digest
    if expected_sha256 is not None and (SHA256_RE.fullmatch(expected_sha256) is None or digest != expected_sha256):
        raise ValueError("staged output hash mismatch")
    try:
        SECURITY.copy_bytes(candidate, target, digest, source_data=candidate_snapshot.data, label="immutable destination")
    except (SECURITY.SecurityError, FileExistsError) as exc:
        raise ValueError(str(exc)) from exc
    return {
        "staged_path": str(candidate),
        "staged_sha256": digest,
        "target_path": str(target),
        "target_relative": target_relative,
        "target_sha256": sha256_file(target),
    }


def cleanup_staging(
    ocr_root: Path,
    staging_relative: str,
    expected_input_sha256: str,
    expected_output_sha256: str | None = None,
) -> dict:
    """Remove only one isolated staging directory after hash checks."""
    ocr_root = _root(ocr_root, "ocr_root")
    staging = _relative(ocr_root, staging_relative, "staging_relative")
    if STAGING_DIR_RE.fullmatch(staging.name) is None or staging == ocr_root:
        raise ValueError("staging_relative is not an isolated OCR directory")
    if SHA256_RE.fullmatch(expected_input_sha256) is None:
        raise ValueError("expected_input_sha256 must be a SHA-256 hex digest")
    input_files = [path for path in staging.iterdir() if path.name.startswith("input")]
    if len(input_files) != 1:
        raise ValueError("isolated OCR directory must contain exactly one input")
    _regular_file(input_files[0], "staged input")
    if sha256_file(input_files[0]) != expected_input_sha256:
        raise ValueError("staged input hash mismatch")
    candidate = staging / "candidate.md"
    candidate_sha256 = None
    has_candidate = False
    if candidate.exists():
        _regular_file(candidate, "staged output")
        candidate_sha256 = sha256_file(candidate)
        has_candidate = True
        if expected_output_sha256 is not None and candidate_sha256 != expected_output_sha256:
            raise ValueError("staged output hash mismatch during cleanup")
    unexpected = [path.name for path in staging.iterdir() if path.name not in {input_files[0].name, "candidate.md"}]
    if unexpected:
        raise ValueError("refusing to clean unexpected staging files")
    SECURITY.unlink_path(input_files[0], "staged input")
    if has_candidate:
        SECURITY.unlink_path(candidate, "staged output")
    SECURITY.remove_directory(ocr_root, staging.relative_to(ocr_root), "OCR staging directory")
    return {"staging_relative": staging_relative, "candidate_sha256": candidate_sha256, "cleaned": True}


def main() -> int:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="operation", required=True)

    stage = subparsers.add_parser("stage")
    stage.add_argument("--source-root", required=True, type=Path)
    stage.add_argument("--source-relative", required=True)
    stage.add_argument("--ocr-root", required=True, type=Path)
    stage.add_argument("--staging-prefix", required=True)

    restore = subparsers.add_parser("restore")
    restore.add_argument("--ocr-root", required=True, type=Path)
    restore.add_argument("--staging-relative", required=True)
    restore.add_argument("--candidate-relative", required=True)
    restore.add_argument("--target-root", required=True, type=Path)
    restore.add_argument("--target-relative", required=True)
    restore.add_argument("--expected-sha256")

    cleanup = subparsers.add_parser("cleanup")
    cleanup.add_argument("--ocr-root", required=True, type=Path)
    cleanup.add_argument("--staging-relative", required=True)
    cleanup.add_argument("--expected-input-sha256", required=True)
    cleanup.add_argument("--expected-output-sha256")

    args = parser.parse_args()
    try:
        if args.operation == "stage":
            result = stage_input(args.source_root, args.source_relative, args.ocr_root, args.staging_prefix)
        elif args.operation == "restore":
            result = restore_output(
                args.ocr_root, args.staging_relative, args.candidate_relative,
                args.target_root, args.target_relative, args.expected_sha256,
            )
        else:
            result = cleanup_staging(
                args.ocr_root, args.staging_relative,
                args.expected_input_sha256, args.expected_output_sha256,
            )
    except (OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
