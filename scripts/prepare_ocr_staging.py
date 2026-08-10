#!/usr/bin/env python3
"""Stage one task-local OCR input under the configured MCP workspace root."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import sys
import tempfile
from pathlib import Path


SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
STAGING_DIR_RE = re.compile(r"^[0-9a-f]{16}-[0-9a-f]{16}$")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _root(value: Path, label: str) -> Path:
    if not value.is_absolute():
        raise ValueError(f"{label} must be absolute")
    resolved = value.resolve()
    if not resolved.is_dir():
        raise ValueError(f"{label} must be an existing directory")
    return resolved


def _relative(root: Path, value: str, label: str) -> Path:
    relative = Path(value)
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError(f"{label} must be a relative path without '..'")
    resolved = (root / relative).resolve()
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"{label} escapes its root") from exc
    return resolved


def _regular_file(path: Path, label: str) -> None:
    try:
        mode = os.lstat(path).st_mode
    except OSError as exc:
        raise ValueError(f"{label} is unreadable") from exc
    if not stat.S_ISREG(mode):
        raise ValueError(f"{label} must be a regular file, not a symlink or directory")


def _link_once(temporary: Path, destination: Path) -> bool:
    try:
        os.link(temporary, destination)
    except FileExistsError:
        return False
    return True


def copy_immutable(source: Path, destination: Path, expected_sha256: str) -> None:
    """Copy once, refuse collisions, and verify the source did not change."""
    _regular_file(source, "source")
    if SHA256_RE.fullmatch(expected_sha256) is None:
        raise ValueError("expected_sha256 must be a SHA-256 hex digest")
    if destination.exists() or destination.is_symlink():
        if destination.is_symlink() or not destination.is_file():
            raise ValueError(f"immutable destination collision: {destination}")
        if sha256_file(destination) == expected_sha256:
            return
        raise ValueError(f"immutable destination collision: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        dir=destination.parent, prefix=f".{destination.name}.", suffix=".tmp"
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as handle, source.open("rb") as original:
            shutil.copyfileobj(original, handle)
            handle.flush()
            os.fsync(handle.fileno())
        if sha256_file(temporary) != expected_sha256 or sha256_file(source) != expected_sha256:
            raise ValueError("source changed while copying")
        if _link_once(temporary, destination):
            return
        _regular_file(destination, "immutable destination")
        if sha256_file(destination) != expected_sha256:
            raise ValueError(f"immutable destination collision: {destination}")
    finally:
        temporary.unlink(missing_ok=True)


def stage_input(
    source_root: Path,
    source_relative: str,
    ocr_root: Path,
    staging_prefix: str,
) -> dict:
    source_root = _root(source_root, "source_root")
    ocr_root = _root(ocr_root, "ocr_root")
    source = _relative(source_root, source_relative, "source_relative")
    _regular_file(source, "source")
    digest = sha256_file(source)
    prefix = _relative(ocr_root, staging_prefix, "staging_prefix")
    prefix.mkdir(parents=True, exist_ok=True)
    staging_dir = None
    for _ in range(8):
        candidate = prefix / f"{digest[:16]}-{secrets.token_hex(8)}"
        try:
            candidate.mkdir()
        except FileExistsError:
            continue
        staging_dir = candidate
        break
    if staging_dir is None:
        raise ValueError("could not allocate an isolated OCR staging directory")
    input_name = f"input{source.suffix or '.bin'}"
    staged = staging_dir / input_name
    try:
        copy_immutable(source, staged, digest)
    except Exception:
        staging_dir.rmdir()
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
    _regular_file(candidate, "staged output")
    digest = sha256_file(candidate)
    if expected_sha256 is not None and (SHA256_RE.fullmatch(expected_sha256) is None or digest != expected_sha256):
        raise ValueError("staged output hash mismatch")
    copy_immutable(candidate, target, digest)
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
    if candidate.exists():
        _regular_file(candidate, "staged output")
        candidate_sha256 = sha256_file(candidate)
        if expected_output_sha256 is not None and candidate_sha256 != expected_output_sha256:
            raise ValueError("staged output hash mismatch during cleanup")
    unexpected = [path.name for path in staging.iterdir() if path.name not in {input_files[0].name, "candidate.md"}]
    if unexpected:
        raise ValueError("refusing to clean unexpected staging files")
    input_files[0].unlink()
    if candidate.exists():
        candidate.unlink()
    staging.rmdir()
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
