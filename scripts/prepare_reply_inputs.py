#!/usr/bin/env python3
"""Create one immutable, local-only reply-round input manifest."""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import shutil
import stat
import sys
import tempfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
WORKSPACE = (ROOT / "workspace").resolve()
REPLY_VALIDATOR_PATH = ROOT / "scripts" / "validate_reply_round.py"
REPLY_VALIDATOR_SPEC = importlib.util.spec_from_file_location("prepare_reply_validator", REPLY_VALIDATOR_PATH)
assert REPLY_VALIDATOR_SPEC and REPLY_VALIDATOR_SPEC.loader
REPLY_VALIDATOR = importlib.util.module_from_spec(REPLY_VALIDATOR_SPEC)
REPLY_VALIDATOR_SPEC.loader.exec_module(REPLY_VALIDATOR)

ROLES = {
    "previous_office_action",
    "applicant_statement",
    "amended_claims",
    "unchanged_declaration",
    "original_publication",
    "original_claims",
    "original_description",
    "original_drawings",
    "original_abstract",
    "original_abstract_drawings",
}
BASE_ROLES = {"previous_office_action", "applicant_statement"}
PDF_MAGIC = b"%PDF-"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def require_regular_file(path: Path, label: str) -> None:
    if not path.is_absolute():
        raise ValueError(f"{label} must be an absolute path")
    try:
        mode = os.lstat(path).st_mode
    except OSError as exc:
        raise ValueError(f"{label} is unreadable: {exc}") from exc
    if not stat.S_ISREG(mode):
        raise ValueError(f"{label} must be a regular file, not a symlink or directory")


def describe_file(role: str, source: Path, source_kind: str) -> dict:
    require_regular_file(source, role)
    with source.open("rb") as handle:
        header = handle.read(5)
    suffix = source.suffix.casefold()
    is_pdf = suffix == ".pdf" or header == PDF_MAGIC
    if is_pdf and header != PDF_MAGIC:
        raise ValueError(f"{role} has a .pdf suffix but does not have PDF magic")
    return {
        "role": role,
        "source_path": str(source),
        "source_kind": source_kind,
        "source_sha256": sha256_file(source),
        "suffix": ".pdf" if is_pdf else (source.suffix or ".bin"),
        "media_type": "application/pdf" if is_pdf else "application/octet-stream",
    }


def validate_roles(inputs: dict[str, tuple[Path, str]], notice_round: int | None) -> list[str]:
    errors: list[str] = []
    if notice_round is None:
        errors.append("notice_round is required; do not guess which office action is being answered")
    elif not 1 < notice_round < 100:
        errors.append("notice_round must be 02-99; the first office action cannot enter reply flow")
    missing = sorted(BASE_ROLES - set(inputs))
    if missing:
        errors.append("missing required inputs: " + ", ".join(missing))
    changed = "amended_claims" in inputs
    unchanged = "unchanged_declaration" in inputs
    if changed == unchanged:
        errors.append("provide exactly one of amended_claims or unchanged_declaration")
    if unchanged:
        current = inputs.get("current_claims")
        if current is None or current[1] != "case_verified":
            errors.append("unchanged_declaration requires registered_current_claims from the case")
    if "current_claims" in inputs and not unchanged:
        errors.append("registered_current_claims is only valid with unchanged_declaration")
    parts = {"original_claims", "original_description"}
    if "original_publication" not in inputs and not parts <= set(inputs):
        errors.append("provide original_publication or both original_claims and original_description")
    return errors


def validate_workspace_root(workspace_root: Path) -> Path:
    """Accept only an existing case root directly below the project workspace."""
    root = workspace_root.resolve()
    if not root.is_dir() or root.parent != WORKSPACE:
        raise ValueError("workspace_root must be an existing case root below this repository workspace/<case>")
    return root


def validate_write_path(path: Path, workspace_root: Path, label: str) -> Path:
    """Reject escapes and every pre-existing symlink on the write path."""
    root = workspace_root.resolve()
    if not path.is_absolute():
        raise ValueError(f"{label} must be absolute")
    try:
        relative = path.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"{label} escapes case workspace") from exc
    current = root
    for part in relative.parts[:-1]:
        current /= part
        if current.is_symlink():
            raise ValueError(f"{label} has an untrusted symlink parent")
        if current.exists() and not current.is_dir():
            raise ValueError(f"{label} parent is not a directory")
    if path.is_symlink():
        raise ValueError(f"{label} is an untrusted symlink")
    resolved = path.resolve()
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"{label} escapes case workspace") from exc
    return resolved


def _link_once(temporary: Path, destination: Path) -> bool:
    try:
        os.link(temporary, destination)
    except FileExistsError:
        return False
    return True


def copy_immutable(source: Path, destination: Path, expected_sha256: str, workspace_root: Path) -> None:
    destination = validate_write_path(destination, workspace_root, "immutable input destination")
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination = validate_write_path(destination, workspace_root, "immutable input destination")
    if destination.exists():
        if destination.is_file() and sha256_file(destination) == expected_sha256:
            return
        raise ValueError(f"immutable copy collision: {destination}")
    descriptor, temporary_name = tempfile.mkstemp(
        dir=destination.parent,
        prefix=f".{destination.name}.",
        suffix=".tmp",
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as handle, source.open("rb") as original:
            shutil.copyfileobj(original, handle)
            handle.flush()
            os.fsync(handle.fileno())
        if sha256_file(temporary) != expected_sha256:
            raise ValueError(f"source changed while copying: {source}")
        if not _link_once(temporary, destination):
            destination = validate_write_path(destination, workspace_root, "immutable input destination")
            if not destination.is_file() or sha256_file(destination) != expected_sha256:
                raise ValueError(f"immutable copy collision: {destination}")
    finally:
        temporary.unlink(missing_ok=True)


def write_immutable(path: Path, payload: bytes, workspace_root: Path) -> bool:
    path = validate_write_path(path, workspace_root, "immutable manifest path")
    if path.exists():
        if path.read_bytes() != payload:
            raise ValueError(f"reply round already has a different immutable manifest: {path}")
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path = validate_write_path(path, workspace_root, "immutable manifest path")
    descriptor, temporary_name = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        if not _link_once(temporary, path):
            path = validate_write_path(path, workspace_root, "immutable manifest path")
            if not path.is_file() or path.read_bytes() != payload:
                raise ValueError(f"reply round already has a different immutable manifest: {path}")
            return False
    finally:
        temporary.unlink(missing_ok=True)
    return True


def prepare_inputs(
    workspace_root: Path,
    application_number: str | None,
    notice_round: int | None,
    inputs: dict[str, tuple[Path, str]],
    *,
    dry_run: bool = False,
    registered_current_claims_sha256: str | None = None,
) -> dict:
    workspace_root = validate_workspace_root(workspace_root)
    errors = validate_roles(inputs, notice_round)
    if not isinstance(application_number, str) or not application_number.strip():
        errors.append("application_number is required")
    current_claims = inputs.get("current_claims")
    verified_current_claims = None
    if current_claims is not None:
        try:
            verified_current_claims = validate_selected_current_claims(
                current_claims[0], workspace_root, registered_current_claims_sha256,
                f"oa_{notice_round:02d}_reply" if type(notice_round) is int else None,
                application_number,
            )
        except ValueError as exc:
            errors.append(str(exc))
    records: list[dict] = []
    for role, (source, source_kind) in sorted(inputs.items()):
        if role not in ROLES and role != "current_claims":
            errors.append(f"unsupported input role: {role}")
            continue
        if source_kind not in {"user_file", "case_verified"}:
            errors.append(f"unsupported source kind for {role}: {source_kind}")
            continue
        try:
            records.append(describe_file(role, source, source_kind))
        except ValueError as exc:
            errors.append(str(exc))
    if errors:
        raise ValueError("; ".join(errors))
    assert notice_round is not None
    round_id = f"oa_{notice_round:02d}_reply"
    prefix = Path("reply_rounds") / round_id / "inputs"
    entries = []
    for record in records:
        copy_path = prefix / record["role"] / f"{record['source_sha256']}{record['suffix']}"
        entry = {
            "role": record["role"],
            "source_kind": record["source_kind"],
            "source_sha256": record["source_sha256"],
            "copy_path": str(copy_path),
            "copy_sha256": record["source_sha256"],
            "media_type": record["media_type"],
        }
        if record["role"] == "current_claims":
            entry["verified_case_document"] = verified_current_claims
        entries.append(entry)
    manifest = {
        "schema_version": 1,
        "reply_round_id": round_id,
        "application_number": application_number.strip(),
        "notice_round": notice_round,
        "inputs": entries,
    }
    payload = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    manifest_sha256 = hashlib.sha256(payload).hexdigest()
    manifest_path = (
        workspace_root / "reply_rounds" / round_id / "input_manifests" / f"{manifest_sha256}.json"
    )
    if dry_run:
        return {
            "status": "ready_to_import",
            "reply_round_id": round_id,
            "manifest_file": str(manifest_path.relative_to(workspace_root)),
            "manifest_sha256": manifest_sha256,
            "inputs": entries,
        }
    for entry in entries:
        validate_write_path(workspace_root / entry["copy_path"], workspace_root, "immutable input destination")
    validate_write_path(manifest_path, workspace_root, "immutable manifest path")
    for record, entry in zip(records, entries, strict=True):
        copy_immutable(
            Path(record["source_path"]), workspace_root / entry["copy_path"], entry["copy_sha256"], workspace_root
        )
    created = write_immutable(manifest_path, payload, workspace_root)
    return {
        "status": "imported" if created else "reused",
        "reply_round_id": round_id,
        "manifest_file": str(manifest_path.relative_to(workspace_root)),
        "manifest_sha256": manifest_sha256,
        "inputs": entries,
    }


def parse_input(value: str) -> tuple[str, Path]:
    role, separator, raw_path = value.partition("=")
    if not separator or not role or not raw_path:
        raise argparse.ArgumentTypeError("--input must use role=/absolute/path")
    return role, Path(raw_path)


def registered_claims_path(value: str, workspace_root: Path) -> Path:
    path = Path(value)
    if path.is_absolute():
        raise ValueError("registered_current_claims must be task-relative")
    resolved = (workspace_root / path).resolve()
    try:
        resolved.relative_to(workspace_root)
    except ValueError as exc:
        raise ValueError("registered_current_claims escapes workspace_root") from exc
    return resolved


def validate_selected_current_claims(
    path: Path,
    workspace_root: Path,
    expected_sha256: str | None,
    target_round_id: str | None,
    application_number: str | None,
) -> dict:
    """Accept unchanged claims only when a selected case-document already verified this exact file."""
    try:
        require_regular_file(path, "registered_current_claims")
    except ValueError as exc:
        raise ValueError(str(exc)) from exc
    path = path.resolve()
    try:
        relative = str(path.relative_to(workspace_root))
    except ValueError as exc:
        raise ValueError("registered_current_claims escapes workspace_root") from exc
    if not isinstance(expected_sha256, str) or len(expected_sha256) != 64 or any(
        character not in "0123456789abcdef" for character in expected_sha256
    ):
        raise ValueError("registered_current_claims_sha256 must be the selected normalized file SHA-256")
    if sha256_file(path) != expected_sha256:
        raise ValueError("registered_current_claims_sha256 does not match the supplied file")
    state_path = workspace_root / "workflow_state.json"
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("registered_current_claims requires workflow_state with a selected current_claims case-document") from exc
    rounds = state.get("reply_rounds") if isinstance(state, dict) else None
    if not isinstance(rounds, dict):
        raise ValueError("registered_current_claims requires a selected current_claims case-document")
    target_match = REPLY_VALIDATOR.ROUND_RE.fullmatch(target_round_id) if isinstance(target_round_id, str) else None
    for round_id, round_state in rounds.items():
        if not isinstance(round_id, str) or not isinstance(round_state, dict):
            continue
        if round_id == target_round_id or round_state.get("application_number") != application_number:
            continue
        origin_match = REPLY_VALIDATOR.ROUND_RE.fullmatch(round_id)
        if (
            target_match is None
            or origin_match is None
            or int(origin_match.group(1)) >= int(target_match.group(1))
        ):
            continue
        errors: list[str] = []
        manifest, _hashes = REPLY_VALIDATOR.validate_manifest(
            workspace_root, round_id, round_state, errors
        )
        if manifest is None:
            continue
        normalized = REPLY_VALIDATOR.validate_selected_case_documents(
            workspace_root, state, round_id, round_state, manifest, require_all=False, errors=errors
        )
        pointer = round_state.get("selected_case_documents", {}).get("current_claims") if isinstance(round_state.get("selected_case_documents"), dict) else None
        if not errors and normalized.get("current_claims") == relative and isinstance(pointer, dict):
            return {
                "reply_round_id": round_id,
                "task_key": pointer.get("task_key"),
                "attempt_id": pointer.get("attempt_id"),
                "result_file": pointer.get("result_file"),
                "file_path": relative,
                "file_sha256": expected_sha256,
            }
    raise ValueError("registered_current_claims must exactly match a completed selected current_claims case-document")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--workspace-root", required=True, type=Path)
    parser.add_argument("--application-number")
    parser.add_argument("--notice-round", type=int)
    parser.add_argument("--input", action="append", default=[], type=parse_input)
    parser.add_argument("--registered-current-claims")
    parser.add_argument("--registered-current-claims-sha256")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    inputs: dict[str, tuple[Path, str]] = {}
    try:
        root = validate_workspace_root(args.workspace_root)
        for role, path in args.input:
            if role in inputs:
                raise ValueError(f"duplicate input role: {role}")
            inputs[role] = (path, "user_file")
        if args.registered_current_claims:
            if "current_claims" in inputs:
                raise ValueError("current_claims must use --registered-current-claims")
            inputs["current_claims"] = (
                registered_claims_path(args.registered_current_claims, root), "case_verified"
            )
        elif args.registered_current_claims_sha256:
            raise ValueError("--registered-current-claims-sha256 requires --registered-current-claims")
        result = prepare_inputs(
            root, args.application_number, args.notice_round, inputs, dry_run=args.dry_run,
            registered_current_claims_sha256=args.registered_current_claims_sha256,
        )
    except ValueError as exc:
        print(f"input gate blocked: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
