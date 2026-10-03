#!/usr/bin/env python3
"""Create one immutable, local-only reply-round input manifest."""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import sys
from pathlib import Path


_SECURITY_SPEC = importlib.util.spec_from_file_location(
    "reply_security_inputs", Path(__file__).with_name("reply_security.py")
)
assert _SECURITY_SPEC and _SECURITY_SPEC.loader
SECURITY = importlib.util.module_from_spec(_SECURITY_SPEC)
_SECURITY_SPEC.loader.exec_module(SECURITY)


ROOT = Path(__file__).resolve().parents[1]
WORKSPACE = (ROOT / "workspace").resolve()
_STATE_UPDATER_SPEC = importlib.util.spec_from_file_location(
    "prepare_reply_state_updater", ROOT / "scripts" / "update_workflow_state.py"
)
assert _STATE_UPDATER_SPEC and _STATE_UPDATER_SPEC.loader
STATE_UPDATER = importlib.util.module_from_spec(_STATE_UPDATER_SPEC)
_STATE_UPDATER_SPEC.loader.exec_module(STATE_UPDATER)
REPLY_VALIDATOR_PATH = ROOT / "scripts" / "validate_reply_round.py"
REPLY_VALIDATOR_SPEC = importlib.util.spec_from_file_location("prepare_reply_validator", REPLY_VALIDATOR_PATH)
assert REPLY_VALIDATOR_SPEC and REPLY_VALIDATOR_SPEC.loader
REPLY_VALIDATOR = importlib.util.module_from_spec(REPLY_VALIDATOR_SPEC)
REPLY_VALIDATOR_SPEC.loader.exec_module(REPLY_VALIDATOR)
FETCH_VALIDATOR = REPLY_VALIDATOR.FETCH_VALIDATOR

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
    return SECURITY.read_path(path, "file").digest


def describe_file(role: str, source: Path, source_kind: str, *, content: bytes | None = None) -> dict:
    try:
        snapshot = SECURITY.read_path(source, role) if content is None else None
    except SECURITY.SecurityError as exc:
        raise ValueError(f"{role} is unreadable: {exc}") from exc
    data = snapshot.data if snapshot is not None else content
    assert data is not None
    header = data[:5]
    suffix = source.suffix.casefold()
    is_pdf = suffix == ".pdf" or header == PDF_MAGIC
    if is_pdf and header != PDF_MAGIC:
        raise ValueError(f"{role} has a .pdf suffix but does not have PDF magic")
    return {
        "role": role,
        "source_path": str(source),
        "source_kind": source_kind,
        "source_sha256": hashlib.sha256(data).hexdigest(),
        "suffix": ".pdf" if is_pdf else (source.suffix or ".bin"),
        "media_type": "application/pdf" if is_pdf else "application/octet-stream",
        "_content": data,
    }


def validate_roles(inputs: dict[str, tuple[Path, str]], notice_round: int | None) -> list[str]:
    errors: list[str] = []
    if notice_round is None:
        errors.append(
            "notice_round is required; specify the round of the uploaded previous office action, "
            "not a later auxiliary target"
        )
    elif not 0 < notice_round < 100:
        errors.append("notice_round must be 01-99")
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
    root = workspace_root.absolute()
    if not path.is_absolute():
        raise ValueError(f"{label} must be absolute")
    try:
        relative = path.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"{label} escapes case workspace") from exc
    try:
        SECURITY.relative_parts(relative)
    except SECURITY.SecurityError as exc:
        raise ValueError(f"{label} is not a safe relative path") from exc
    return path


def copy_immutable(
    source: Path,
    destination: Path,
    expected_sha256: str,
    workspace_root: Path,
    *,
    source_data: bytes | None = None,
) -> None:
    destination = validate_write_path(destination, workspace_root, "immutable input destination")
    try:
        SECURITY.copy_bytes(
            source,
            destination,
            expected_sha256,
            source_data=source_data,
            label="immutable copy",
        )
    except (SECURITY.SecurityError, FileExistsError) as exc:
        raise ValueError(str(exc)) from exc


def write_immutable(path: Path, payload: bytes, workspace_root: Path) -> bool:
    path = validate_write_path(path, workspace_root, "immutable manifest path")
    try:
        return SECURITY.install_bytes(
            path, payload, allow_existing_same=True, label="immutable manifest"
        )
    except (SECURITY.SecurityError, FileExistsError) as exc:
        raise ValueError(f"reply round already has a different immutable manifest: {path}") from exc


def _manifest_relative(root: Path, value: object) -> Path:
    """Resolve a manifest pointer while enforcing the content-addressed name."""
    if not isinstance(value, str):
        raise ValueError("manifest_file must be a task-relative path")
    try:
        path = SECURITY.lexical_path(root, value)
    except SECURITY.SecurityError as exc:
        raise ValueError(f"manifest_file is not safely task-relative: {exc}") from exc
    match = REPLY_VALIDATOR.MANIFEST_RE.fullmatch(value)
    if match is None or not match.group(2):
        raise ValueError("manifest_file must be a content-addressed reply manifest")
    return path


def register_input_manifest(
    workspace_root: Path,
    manifest_file: str | Path | dict,
    manifest_sha256: str | None = None,
    expected_revision: int | None = None,
    *,
    application_number: str | None = None,
    notice_round: int | None = None,
    status: str = "input_ready",
) -> dict:
    """Atomically register a first or early supplemental reply manifest.

    ``manifest_file`` may be the result dictionary returned by
    :func:`prepare_inputs`, which is convenient for callers that want the
    immutable copy and state registration in one flow.  Only an
    ``awaiting_input``/``input_ready`` round can be changed; all prior
    manifests and attempt records remain on disk.  A changed input role
    invalidates the selected case-document and downstream reply pointers,
    while pointers for unchanged roles are retained.
    """
    root = validate_workspace_root(Path(workspace_root))
    result = manifest_file if isinstance(manifest_file, dict) else None
    if result is not None:
        manifest_file = result.get("manifest_file")
        manifest_sha256 = result.get("manifest_sha256")
        application_number = application_number or result.get("application_number")
        notice_round = notice_round if notice_round is not None else result.get("notice_round")
    if type(notice_round) is not int or not 0 < notice_round < 100:
        raise ValueError("notice_round must be 01-99")
    if type(expected_revision) is not int or expected_revision < 0:
        raise ValueError("expected_revision must be a non-negative integer")
    if status not in {"awaiting_input", "input_ready"}:
        raise ValueError("registered input status must be awaiting_input or input_ready")
    if not isinstance(application_number, str) or not application_number.strip():
        raise ValueError("application_number is required")
    if not isinstance(manifest_sha256, str) or REPLY_VALIDATOR.valid_hash(manifest_sha256) is False:
        raise ValueError("manifest_sha256 must be a SHA-256 digest")
    round_id = f"oa_{notice_round:02d}_reply"
    manifest_path = _manifest_relative(root, manifest_file)
    snapshot = SECURITY.read_path(manifest_path, "reply input manifest")
    if snapshot.digest != manifest_sha256:
        raise ValueError("manifest SHA-256 does not match immutable file")
    manifest = SECURITY.parse_json(snapshot, "reply input manifest")
    if manifest.get("reply_round_id") != round_id:
        raise ValueError("manifest reply_round_id does not match notice_round")
    if manifest.get("application_number") != application_number.strip():
        raise ValueError("manifest application_number does not match registration")
    entries = {
        item.get("role"): item
        for item in manifest.get("inputs", [])
        if isinstance(item, dict) and isinstance(item.get("role"), str)
    }
    if not entries:
        raise ValueError("manifest inputs are empty")
    snapshot_rel = f".reply-snapshots/{manifest_sha256}.json"
    state_path = root / "workflow_state.json"
    registration: dict = {}

    def build_operations(state: dict):
        nonlocal registration
        rounds = state.get("reply_rounds")
        current = rounds.get(round_id) if isinstance(rounds, dict) else None
        if current is not None and not isinstance(current, dict):
            raise ValueError("existing reply round is malformed")
        if isinstance(current, dict):
            current_status = current.get("status")
            if current_status not in {"awaiting_input", "input_ready"}:
                raise ValueError("cannot replace inputs after substantive reply work has started")
            if current.get("application_number") != application_number.strip():
                raise ValueError("application_number conflicts with existing reply round")
            consumed_fields = {
                "selected_amendment_review", "selected_reply_precheck",
                "selected_reply_review", "selected_reply", "selected_evidence_recheck",
                "oa_task_info_file", "oa_task_info_sha256", "oa_task_info_snapshot_file",
            }
            if any(field in current for field in consumed_fields):
                raise ValueError("cannot replace inputs after substantive reply work has started")
            tasks = state.get("tasks")
            if isinstance(tasks, dict):
                prefixes = (
                    "amendment-review:", "reply-review-precheck:",
                    "reply-review:", "reply:", "reply-feature:",
                    "reply-compare:", "reply-judge:",
                )
                for task_key, task in tasks.items():
                    if not isinstance(task_key, str) or not task_key.startswith(prefixes):
                        continue
                    if not isinstance(task, dict) or task.get("reply_round_id") != round_id:
                        continue
                    attempts = task.get("attempts")
                    if isinstance(attempts, list) and any(isinstance(item, dict) for item in attempts):
                        raise ValueError("cannot replace inputs after substantive reply work has started")
        old_manifest = None
        old_entries: dict[str, dict] = {}
        if isinstance(current, dict) and isinstance(current.get("input_manifest_file"), str):
            old_path = _manifest_relative(root, current["input_manifest_file"])
            old_sha = current.get("input_manifest_sha256")
            if not REPLY_VALIDATOR.valid_hash(old_sha):
                raise ValueError("existing input manifest hash is invalid")
            old_snapshot = SECURITY.read_path(old_path, "existing reply input manifest")
            if old_snapshot.digest != old_sha:
                raise ValueError("existing input manifest hash changed")
            old_manifest = SECURITY.parse_json(old_snapshot, "existing reply input manifest")
            old_entries = {
                item.get("role"): item
                for item in old_manifest.get("inputs", [])
                if isinstance(item, dict) and isinstance(item.get("role"), str)
            }
        # Compare the complete immutable role entry.  The source digest is
        # the usual change, but identity metadata (for example a newly
        # supplied user_identity_assertion for the same PDF bytes) is also a
        # material input change and must invalidate that role's selection.
        changed_roles = set(old_entries) ^ set(entries)
        changed_roles |= {
            role for role in set(old_entries) & set(entries)
            if old_entries[role] != entries[role]
        }
        registration = {
            "round_id": round_id,
            "manifest_file": str(manifest_file),
            "manifest_sha256": manifest_sha256,
            "snapshot_file": snapshot_rel,
            "changed_roles": sorted(changed_roles),
        }
        if current is None:
            round_value = {
                "notice_round": notice_round,
                "application_number": application_number.strip(),
                "status": status,
                "input_manifest_file": str(manifest_file),
                "input_manifest_sha256": manifest_sha256,
                "input_manifest_snapshot_file": snapshot_rel,
            }
            if isinstance(rounds, dict):
                return [{"op": "add", "path": f"/reply_rounds/{round_id}", "value": round_value}]
            return [{"op": "add", "path": "/reply_rounds", "value": {round_id: round_value}}]

        operations: list[dict] = []
        if current.get("input_manifest_file") != str(manifest_file):
            operations.append({"op": "replace", "path": f"/reply_rounds/{round_id}/input_manifest_file", "value": str(manifest_file)})
        if current.get("input_manifest_sha256") != manifest_sha256:
            operations.append({"op": "replace", "path": f"/reply_rounds/{round_id}/input_manifest_sha256", "value": manifest_sha256})
        if current.get("input_manifest_snapshot_file") != snapshot_rel:
            action = "replace" if "input_manifest_snapshot_file" in current else "add"
            operations.append({"op": action, "path": f"/reply_rounds/{round_id}/input_manifest_snapshot_file", "value": snapshot_rel})
        if current.get("status") != status:
            operations.append({"op": "replace", "path": f"/reply_rounds/{round_id}/status", "value": status})
        selected_docs = current.get("selected_case_documents")
        if changed_roles:
            if isinstance(selected_docs, dict):
                for role in sorted(changed_roles):
                    if role in selected_docs:
                        operations.append({"op": "remove", "path": f"/reply_rounds/{round_id}/selected_case_documents/{role}"})
            # A material input replacement invalidates every downstream
            # selection.  The immutable attempts remain available for audit.
            for field in (
                "selected_amendment_review", "selected_reply_precheck",
                "selected_reply_review", "selected_reply", "selected_evidence_recheck",
            ):
                if field in current:
                    operations.append({"op": "remove", "path": f"/reply_rounds/{round_id}/{field}"})
            # OA citations derive from the selected office action.  Keep them
            # when a different role is supplemented, but force a fresh table
            # if the selected OA itself changed.
            if "previous_office_action" in changed_roles:
                for field in (
                    "oa_citations_file", "oa_citations_sha256",
                    "oa_citations_snapshot_file",
                ):
                    if field in current:
                        operations.append({"op": "remove", "path": f"/reply_rounds/{round_id}/{field}"})
        if not operations:
            return STATE_UPDATER._NO_STATE_CHANGE
        return operations

    def before_replace() -> None:
        SECURITY.install_bytes(
            root / snapshot_rel, snapshot.data, allow_existing_same=True,
            label="reply input manifest snapshot",
        )

    revision = STATE_UPDATER.update_state_checked(
        state_path, expected_revision, build_operations, before_replace=before_replace
    )
    registration["revision"] = revision
    registration["status"] = "reused" if revision == expected_revision else "registered"
    registration["input_manifest_file"] = str(manifest_file)
    registration["input_manifest_sha256"] = manifest_sha256
    registration["input_manifest_snapshot_file"] = snapshot_rel
    return registration


def prepare_inputs(
    workspace_root: Path,
    application_number: str | None,
    notice_round: int | None,
    inputs: dict[str, tuple[Path, str]],
    *,
    dry_run: bool = False,
    registered_current_claims_sha256: str | None = None,
    user_identity_assertions: dict[str, dict] | None = None,
    register_state: bool = False,
    expected_revision: int | None = None,
) -> dict:
    workspace_root = validate_workspace_root(workspace_root)
    if register_state and (type(expected_revision) is not int or expected_revision < 0):
        raise ValueError("register_state requires a non-negative expected_revision")
    errors = validate_roles(inputs, notice_round)
    if not isinstance(application_number, str) or not application_number.strip():
        errors.append("application_number is required")
    current_claims = inputs.get("current_claims")
    verified_current_claims = None
    current_claims_content: bytes | None = None
    if current_claims is not None:
        try:
            verified_current_claims = validate_selected_current_claims(
                current_claims[0], workspace_root, registered_current_claims_sha256,
                f"oa_{notice_round:02d}_reply" if type(notice_round) is int else None,
                application_number,
            )
            current_claims_content = verified_current_claims.pop("_content")
        except ValueError as exc:
            errors.append(str(exc))
    records: list[dict] = []
    assertions = user_identity_assertions or {}
    if not isinstance(assertions, dict):
        errors.append("user_identity_assertions must be an object")
        assertions = {}
    for role in assertions:
        if role not in inputs:
            errors.append(f"user_identity_assertions role is not an input: {role}")
    for role, (source, source_kind) in sorted(inputs.items()):
        if role not in ROLES and role != "current_claims":
            errors.append(f"unsupported input role: {role}")
            continue
        if source_kind not in {"user_file", "case_verified"}:
            errors.append(f"unsupported source kind for {role}: {source_kind}")
            continue
        try:
            records.append(
                describe_file(
                    role,
                    source,
                    source_kind,
                    content=current_claims_content if role == "current_claims" else None,
                )
            )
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
        assertion = assertions.get(record["role"])
        if assertion is not None:
            if record["suffix"] != ".pdf":
                raise ValueError("user_identity_assertion requires a PDF input")
            try:
                entry["user_identity_assertion"] = FETCH_VALIDATOR.bind_user_identity_assertion(
                    assertion,
                    source_copy_path=str(copy_path),
                    source_copy_sha256=record["source_sha256"],
                    case_document_role=record["role"],
                    reply_round_id=round_id,
                    application_number=application_number.strip(),
                )
            except ValueError as exc:
                raise ValueError(str(exc)) from exc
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
            Path(record["source_path"]), workspace_root / entry["copy_path"], entry["copy_sha256"], workspace_root,
            source_data=record.get("_content"),
        )
    created = write_immutable(manifest_path, payload, workspace_root)
    result = {
        "status": "imported" if created else "reused",
        "reply_round_id": round_id,
        "manifest_file": str(manifest_path.relative_to(workspace_root)),
        "manifest_sha256": manifest_sha256,
        "inputs": entries,
    }
    if register_state:
        result["registration"] = register_input_manifest(
            workspace_root,
            result,
            expected_revision=expected_revision,
            application_number=application_number,
            notice_round=notice_round,
        )
    return result


def parse_input(value: str) -> tuple[str, Path]:
    role, separator, raw_path = value.partition("=")
    if not separator or not role or not raw_path:
        raise argparse.ArgumentTypeError("--input must use role=/absolute/path")
    return role, Path(raw_path)


def parse_user_identity_assertion(value: str) -> tuple[str, dict]:
    role, separator, payload = value.partition("=")
    if not separator or not role or not payload:
        raise argparse.ArgumentTypeError(
            "--user-identity-assertion must use role=<JSON object>"
        )
    try:
        assertion = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise argparse.ArgumentTypeError("user identity assertion must be valid JSON") from exc
    if not isinstance(assertion, dict):
        raise argparse.ArgumentTypeError("user identity assertion must be a JSON object")
    return role, assertion


def registered_claims_path(value: str, workspace_root: Path) -> Path:
    path = Path(value)
    try:
        return SECURITY.lexical_path(workspace_root, path)
    except SECURITY.SecurityError as exc:
        raise ValueError("registered_current_claims escapes workspace_root") from exc


def validate_selected_current_claims(
    path: Path,
    workspace_root: Path,
    expected_sha256: str | None,
    target_round_id: str | None,
    application_number: str | None,
) -> dict:
    """Reuse the exact authoritative claims selected in a prior round."""
    try:
        snapshot = SECURITY.read_path(path, "registered_current_claims")
    except SECURITY.SecurityError as exc:
        raise ValueError(f"registered_current_claims is unreadable: {exc}") from exc
    try:
        relative = str(snapshot.path.relative_to(workspace_root))
    except ValueError as exc:
        raise ValueError("registered_current_claims escapes workspace_root") from exc
    if not isinstance(expected_sha256, str) or len(expected_sha256) != 64 or any(
        character not in "0123456789abcdef" for character in expected_sha256
    ):
        raise ValueError("registered_current_claims_sha256 must be the selected normalized file SHA-256")
    if snapshot.digest != expected_sha256:
        raise ValueError("registered_current_claims_sha256 does not match the supplied file")
    state_path = workspace_root / "workflow_state.json"
    try:
        payload, _mode = STATE_UPDATER.read_state_readonly(state_path)
        state = SECURITY.parse_json(
            SECURITY.Snapshot(state_path, (), "", payload),
            "workflow_state.json",
        )
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError, SECURITY.SecurityError) as exc:
        raise ValueError("registered_current_claims requires workflow_state with a selected current_claims case-document") from exc
    rounds = state.get("reply_rounds") if isinstance(state, dict) else None
    if not isinstance(rounds, dict):
        raise ValueError("registered_current_claims requires a selected current_claims case-document")
    target_match = REPLY_VALIDATOR.ROUND_RE.fullmatch(target_round_id) if isinstance(target_round_id, str) else None
    for round_id, round_state in rounds.items():
        if not isinstance(round_id, str) or not isinstance(round_state, dict):
            continue
        if round_id == target_round_id or not FETCH_VALIDATOR.application_numbers_equal(
            round_state.get("application_number"), application_number
        ):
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
        pointers = round_state.get("selected_case_documents")
        if errors or not isinstance(pointers, dict):
            continue
        # An amendment accepted as this round's authoritative text is the
        # current text for a later unchanged reply.  Keep its source role and
        # immutable selection identity rather than relabeling the old result.
        source_role = "amended_claims" if isinstance(pointers.get("amended_claims"), dict) else "current_claims"
        pointer = pointers.get(source_role)
        if normalized.get(source_role) == relative and isinstance(pointer, dict):
            if pointer.get("file_sha256") != expected_sha256:
                continue
            return {
                "reply_round_id": round_id,
                "source_role": source_role,
                "task_key": pointer.get("task_key"),
                "attempt_id": pointer.get("attempt_id"),
                "result_file": pointer.get("result_file"),
                "result_sha256": pointer.get("result_sha256"),
                "file_path": relative,
                "file_sha256": expected_sha256,
                "_content": snapshot.data,
            }
    raise ValueError("registered_current_claims must exactly match a completed selected current_claims case-document or selected amended_claims case-document")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--workspace-root", required=True, type=Path)
    parser.add_argument("--application-number")
    parser.add_argument(
        "--notice-round",
        type=int,
        help="round of the uploaded previous office action (01-99), not a later auxiliary target",
    )
    parser.add_argument("--input", action="append", default=[], type=parse_input)
    parser.add_argument("--registered-current-claims")
    parser.add_argument("--registered-current-claims-sha256")
    parser.add_argument(
        "--user-identity-assertion",
        action="append",
        default=[],
        type=parse_user_identity_assertion,
        help="record an existing user confirmation for a PDF: role=<JSON object>",
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--register-state", action="store_true",
        help="atomically register the immutable manifest in workflow_state.json",
    )
    parser.add_argument("--expected-revision", type=int)
    args = parser.parse_args()
    inputs: dict[str, tuple[Path, str]] = {}
    try:
        root = validate_workspace_root(args.workspace_root)
        for role, path in args.input:
            if role in inputs:
                raise ValueError(f"duplicate input role: {role}")
            inputs[role] = (path, "user_file")
        user_identity_assertions: dict[str, dict] = {}
        for role, assertion in args.user_identity_assertion:
            if role in user_identity_assertions:
                raise ValueError(f"duplicate user identity assertion role: {role}")
            user_identity_assertions[role] = assertion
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
            user_identity_assertions=user_identity_assertions,
            register_state=args.register_state,
            expected_revision=args.expected_revision,
        )
    except ValueError as exc:
        print(f"input gate blocked: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
