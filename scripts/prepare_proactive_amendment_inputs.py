#!/usr/bin/env python3
"""Stage the two immutable inputs used by a proactive-amendment review.

This importer is deliberately independent from ``reply_rounds``.  It only
copies the publication text and the complete amended claims into a
case-local, content-addressed namespace and writes a manifest.  Workflow
state/attempt selection remains the coordinator's responsibility.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
WORKSPACE = (ROOT / "workspace").resolve()
PDF_MAGIC = b"%PDF-"
SAFE_SUFFIX_RE = re.compile(r"^\.[a-z0-9]{1,10}$")
PUBLICATION_RE = re.compile(r"^CN\d+A$", re.IGNORECASE)
# Existing case manifests treat application_number as an identity token and
# leave jurisdiction/format checks to the target Fetch identity contract.  Do
# not introduce a narrower 13-digit gate at this input boundary.
APPLICATION_RE = re.compile(r"^[A-Z0-9]{1,32}$")
ROLES = ("amended_claims", "public_text")
SOURCE_KINDS = {"user_file", "selected_target_fetch"}
SELECTED_TARGET_PUBLIC_SOURCES = {"google_patents_pdf", "local_public_pdf"}
_PROVENANCE_TOKEN = object()


class InputError(ValueError):
    """A fail-closed input-gate error."""


class _SelectedTargetProvenance:
    """Internal proof returned only after selected-target checks complete."""

    __slots__ = (
        "task_key", "attempt_id", "result_file", "file", "sha256",
        "publication_number", "application_number", "token",
    )

    def __init__(
        self,
        *,
        task_key: str,
        attempt_id: str,
        result_file: str,
        file: str,
        sha256: str,
        publication_number: str,
        application_number: str | None,
        token: object,
    ) -> None:
        for name, value in (
            ("task_key", task_key), ("attempt_id", attempt_id),
            ("result_file", result_file), ("file", file), ("sha256", sha256),
            ("publication_number", publication_number),
            ("application_number", application_number), ("token", token),
        ):
            object.__setattr__(self, name, value)

    def __setattr__(self, name: str, value: object) -> None:
        if hasattr(self, name):
            raise AttributeError("selected-target provenance is immutable")
        object.__setattr__(self, name, value)

    def as_dict(self) -> dict:
        return {
            "task_key": self.task_key,
            "attempt_id": self.attempt_id,
            "result_file": self.result_file,
            "file": self.file,
            "sha256": self.sha256,
            "publication_number": self.publication_number,
            "application_number": self.application_number,
        }


def _load_security():
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "proactive_amendment_security", Path(__file__).with_name("reply_security.py")
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


SECURITY = _load_security()


def validate_workspace_root(workspace_root: Path) -> Path:
    root = workspace_root.resolve()
    if not root.is_dir() or root.parent != WORKSPACE:
        raise InputError(
            "workspace_root must be an existing case root below this repository workspace/<case>"
        )
    state = root / "workflow_state.json"
    if not state.is_file():
        raise InputError("workspace_root must contain workflow_state.json")
    try:
        SECURITY.parse_json(SECURITY.read_path(state, "workflow state"), "workflow state")
    except SECURITY.SecurityError as exc:
        raise InputError(f"workflow_state.json is unreadable: {exc}") from exc
    return root


def _safe_suffix(source: Path, data: bytes) -> str:
    suffix = ".pdf" if data[:5] == PDF_MAGIC else source.suffix.casefold()
    if not suffix or SAFE_SUFFIX_RE.fullmatch(suffix) is None:
        return ".bin"
    return suffix


def _describe(role: str, source: Path) -> dict:
    try:
        snapshot = SECURITY.read_path(source, role)
    except SECURITY.SecurityError as exc:
        raise InputError(f"{role} is unreadable: {exc}") from exc
    data = snapshot.data
    suffix = source.suffix.casefold()
    is_pdf = data[:5] == PDF_MAGIC
    if role == "public_text" and not is_pdf:
        raise InputError("public_text must be a PDF because target Fetch uses local_public_pdf")
    if suffix == ".pdf" and not is_pdf:
        raise InputError(f"{role} has a .pdf suffix but does not have PDF magic")
    # A PDF-looking payload must never be silently staged as text under a
    # non-PDF suffix.  This also catches renamed/bogus PDF inputs early.
    if data.startswith(b"%PDF") and not is_pdf:
        raise InputError(f"{role} is not a valid PDF payload")
    if not data:
        raise InputError(f"{role} is empty")
    if not is_pdf:
        try:
            data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise InputError(f"{role} must be UTF-8 text or a PDF") from exc
    digest = hashlib.sha256(data).hexdigest()
    return {
        "role": role,
        "source_path": str(source),
        "source_sha256": digest,
        "copy_sha256": digest,
        "suffix": _safe_suffix(source, data),
        "media_type": "application/pdf" if is_pdf else "text/plain",
        "is_pdf": is_pdf,
        "_content": data,
    }


def _validate_identity(application_number: str | None, publication_number: str | None) -> None:
    if application_number is None and publication_number is None:
        raise InputError("provide application_number or publication_number")
    if application_number is not None:
        normalized = re.sub(r"[^A-Za-z0-9]", "", application_number).upper()
        if normalized.startswith("CN"):
            normalized = normalized[2:]
        if APPLICATION_RE.fullmatch(normalized) is None:
            raise InputError("application_number must be a non-empty alphanumeric identity token")
    if publication_number is not None:
        normalized = re.sub(r"[^A-Za-z0-9]", "", publication_number).upper()
        if PUBLICATION_RE.fullmatch(normalized) is None:
            raise InputError("publication_number must be a CN A publication number")


def _normalize_identity(value: object) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", value).upper() if isinstance(value, str) else ""


def _normalize_publication_identity(value: object) -> str:
    return _normalize_identity(value)


def _normalize_application_identity(value: object) -> str:
    normalized = _normalize_identity(value)
    if normalized.startswith("CN"):
        normalized = normalized[2:]
    # Google Patents renders a CN application as CN<application>A.  The
    # trailing A is a publication suffix, not part of the application token.
    if normalized.endswith("A") and normalized[:-1].isdigit():
        normalized = normalized[:-1]
    return normalized


def _validate_inputs(inputs: dict[str, Path]) -> None:
    if set(inputs) != set(ROLES):
        missing = sorted(set(ROLES) - set(inputs))
        extra = sorted(set(inputs) - set(ROLES))
        details = []
        if missing:
            details.append("missing " + ", ".join(missing))
        if extra:
            details.append("unsupported " + ", ".join(extra))
        raise InputError("; ".join(details))
    for role, path in inputs.items():
        if not path.is_absolute():
            raise InputError(f"{role} source must be an absolute path")


def _validate_source_kinds(source_kinds: dict[str, str] | None) -> dict[str, str]:
    values = {role: "user_file" for role in ROLES}
    if source_kinds is None:
        return values
    if set(source_kinds) - set(ROLES):
        raise InputError("source_kinds contains an unsupported role")
    for role, kind in source_kinds.items():
        if kind not in SOURCE_KINDS:
            raise InputError(f"{role} source_kind is invalid")
        if role != "public_text" and kind != "user_file":
            raise InputError("only public_text may reuse a selected target source")
        values[role] = kind
    return values


def _require_selected_target_provenance(
    root: Path,
    public_text: Path,
    public_record: dict,
    provenance: object,
) -> None:
    if not isinstance(provenance, _SelectedTargetProvenance) or provenance.token is not _PROVENANCE_TOKEN:
        raise InputError(
            "public_text source_kind=selected_target_fetch requires verified selected-target provenance"
        )
    try:
        expected_path = root / provenance.file
        SECURITY.relative_parts(provenance.file)
    except (TypeError, SECURITY.SecurityError) as exc:
        raise InputError("selected-target provenance path is invalid") from exc
    if public_text != expected_path:
        raise InputError(
            "selected_target_fetch public_text must be the verified selected-target PDF path"
        )
    if public_record.get("copy_sha256") != provenance.sha256:
        raise InputError("selected-target provenance does not match public_text bytes")


def _write_immutable(path: Path, data: bytes, root: Path, label: str) -> bool:
    try:
        relative = path.relative_to(root)
        SECURITY.relative_parts(relative)
        return SECURITY.install_bytes(path, data, allow_existing_same=True, label=label)
    except (ValueError, SECURITY.SecurityError) as exc:
        raise InputError(f"{label} path is unsafe: {exc}") from exc


def prepare_inputs(
    workspace_root: Path,
    application_number: str | None,
    publication_number: str | None,
    inputs: dict[str, Path],
    *,
    dry_run: bool = False,
    source_kinds: dict[str, str] | None = None,
    _selected_target_provenance: _SelectedTargetProvenance | None = None,
) -> dict:
    root = validate_workspace_root(workspace_root)
    _validate_identity(application_number, publication_number)
    _validate_inputs(inputs)
    source_kinds = _validate_source_kinds(source_kinds)
    if source_kinds["public_text"] == "selected_target_fetch" and not isinstance(
        _selected_target_provenance, _SelectedTargetProvenance
    ):
        raise InputError(
            "public_text source_kind=selected_target_fetch requires verified selected-target provenance"
        )
    records = [_describe(role, inputs[role]) for role in ROLES]
    if source_kinds["public_text"] == "selected_target_fetch":
        _require_selected_target_provenance(
            root,
            inputs["public_text"],
            records[ROLES.index("public_text")],
            _selected_target_provenance,
        )

    namespace = Path("proactive_amendments") / "inputs"
    entries: list[dict] = []
    for record in records:
        copy_path = namespace / record["role"] / f"{record['copy_sha256']}{record['suffix']}"
        entries.append({
            "role": record["role"],
            "copy_path": str(copy_path),
            "copy_sha256": record["copy_sha256"],
            "media_type": record["media_type"],
            "source_kind": source_kinds[record["role"]],
        })

    manifest = {
        "schema_version": 1,
        "mode": "proactive_amendment",
        "application_number": application_number.strip() if isinstance(application_number, str) else None,
        "publication_number": publication_number.strip().upper() if isinstance(publication_number, str) else None,
        "inputs": entries,
    }

    payload = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    manifest_sha256 = hashlib.sha256(payload).hexdigest()
    manifest_path = root / "proactive_amendments" / "input_manifests" / f"{manifest_sha256}.json"
    if dry_run:
        return {
            "status": "ready_to_import",
            "mode": "proactive_amendment",
            "manifest_file": str(manifest_path.relative_to(root)),
            "manifest_sha256": manifest_sha256,
            "inputs": entries,
        }

    for record, entry in zip(records, entries, strict=True):
        destination = root / entry["copy_path"]
        try:
            SECURITY.copy_bytes(
                Path(record["source_path"]), destination, record["copy_sha256"],
                source_data=record["_content"], label="proactive amendment input",
            )
        except (SECURITY.SecurityError, FileExistsError) as exc:
            raise InputError(str(exc)) from exc
    created = _write_immutable(manifest_path, payload, root, "proactive amendment manifest")
    return {
        "status": "imported" if created else "reused",
        "mode": "proactive_amendment",
        "manifest_file": str(manifest_path.relative_to(root)),
        "manifest_sha256": manifest_sha256,
        "inputs": entries,
    }


def _selected_target_public_source(
    root: Path,
    application_number: str | None,
    publication_number: str | None,
) -> _SelectedTargetProvenance:
    """Resolve one verified public PDF from the selected target Fetch.

    A claims-only upload is not itself an identity proof.  This function only
    permits pairing it after the case already has a completed, selected target
    Fetch with matching publication/application identity and an explicitly
    registered PDF artifact or staged input.  It never scans the attempt
    directory; all candidate paths must come from the state attempt record.
    """
    try:
        state_snapshot = SECURITY.read_path(root / "workflow_state.json", "workflow state")
        state = SECURITY.parse_json(state_snapshot, "workflow state")
    except SECURITY.SecurityError as exc:
        raise InputError(f"workflow_state.json is unreadable: {exc}") from exc

    target = state.get("target_patent")
    if not isinstance(target, dict):
        raise InputError("a selected target patent is required to pair claims-only input")
    task_key = target.get("task_key") or "target_patent"
    if task_key not in {"target_patent", "fetch:target"}:
        raise InputError("selected target task key is invalid")
    selected_attempt_id = target.get("selected_f_attempt")
    selected_result_file = target.get("selected_result_file") or target.get("result_file")
    if not isinstance(selected_attempt_id, str) or not selected_attempt_id:
        raise InputError("a completed selected target attempt is required")
    if not isinstance(selected_result_file, str) or not selected_result_file:
        raise InputError("selected target result_file is required")

    tasks = state.get("tasks")
    task = tasks.get(task_key) if isinstance(tasks, dict) else None
    attempts = task.get("attempts") if isinstance(task, dict) else None
    selected_attempt = next(
        (
            attempt for attempt in attempts
            if isinstance(attempt, dict)
            and attempt.get("attempt_id") == selected_attempt_id
        ),
        None,
    ) if isinstance(attempts, list) else None
    if (
        not isinstance(task, dict)
        or task.get("status") != "completed"
        or task.get("selected_attempt") != selected_attempt_id
        or not isinstance(selected_attempt, dict)
        or selected_attempt.get("status") not in {"completed", "late_completed"}
        or selected_attempt.get("output_file") != selected_result_file
    ):
        raise InputError("selected target Fetch is not completed and selected")
    try:
        SECURITY.validate_root_selected_attempt(
            root,
            task_key,
            selected_attempt_id,
            selected_attempt.get("attempt_dir"),
            selected_result_file,
        )
    except SECURITY.SecurityError as exc:
        raise InputError(f"selected target attempt paths are invalid: {exc}") from exc

    try:
        result_snapshot = SECURITY.read_relative(root, selected_result_file, "selected target result")
        result = SECURITY.parse_json(result_snapshot, "selected target result")
    except SECURITY.SecurityError as exc:
        raise InputError(f"selected target result is unreadable: {exc}") from exc
    if result.get("task_key") != task_key or result.get("status") != "success":
        raise InputError("selected target result is not a successful target Fetch")
    if result.get("attempt_id") != selected_attempt_id:
        raise InputError("selected target result attempt mismatch")

    resolved_publication = result.get("resolved_publication_number") or result.get("doc_id")
    if not isinstance(resolved_publication, str) or not PUBLICATION_RE.fullmatch(_normalize_publication_identity(resolved_publication)):
        raise InputError("selected target has no verified CN publication identity")
    if publication_number is not None and _normalize_publication_identity(publication_number) != _normalize_publication_identity(resolved_publication):
        raise InputError("requested publication does not match selected target")

    selected_application = result.get("observed_application_number") or result.get("requested_application_number")
    if application_number is not None:
        if not isinstance(selected_application, str) or not selected_application.strip():
            raise InputError("requested application cannot be paired without selected-target application identity")
        if _normalize_application_identity(application_number) != _normalize_application_identity(selected_application):
            raise InputError("requested application does not match selected target")

    result_attempts = result.get("attempts")
    successful_public = [
        attempt for attempt in result_attempts
        if isinstance(attempt, dict)
        and attempt.get("status") == "success"
        and attempt.get("source") in SELECTED_TARGET_PUBLIC_SOURCES
    ] if isinstance(result_attempts, list) else []
    if not successful_public:
        raise InputError("selected target has no successful public-PDF acquisition")

    # State is the only authority for attempt artifacts.  Do not glob/scan the
    # directory: use exactly the paths registered in artifact_files/input_files.
    artifact_files = selected_attempt.get("artifact_files")
    input_files = selected_attempt.get("input_files")
    refs: list[tuple[str, str]] = []
    for source_name, values in (("artifact_files", artifact_files), ("input_files", input_files)):
        if not isinstance(values, list):
            continue
        for value in values:
            if isinstance(value, str) and value.casefold().endswith(".pdf") and (value, source_name) not in refs:
                refs.append((value, source_name))
    if len(refs) != 1:
        raise InputError("selected target must register exactly one public PDF artifact/input")
    pdf_rel, registered_as = refs[0]
    try:
        relative_parts = SECURITY.relative_parts(pdf_rel)
        if registered_as == "artifact_files":
            attempt_dir = selected_attempt.get("attempt_dir")
            if not isinstance(attempt_dir, str) or not attempt_dir:
                raise InputError("selected target PDF artifact requires a valid attempt directory")
            attempt_dir_parts = SECURITY.relative_parts(attempt_dir)
            if attempt_dir_parts != relative_parts[:len(attempt_dir_parts)]:
                raise InputError("selected target PDF artifact must stay inside its attempt directory")
        elif not (pdf_rel.startswith("manual_inputs/patent_pdf/") or pdf_rel.startswith("proactive_amendments/inputs/public_text/")):
            raise InputError("selected target PDF input is not a staged public-PDF path")
        pdf_snapshot = SECURITY.read_relative(root, pdf_rel, "selected target public PDF")
    except SECURITY.SecurityError as exc:
        raise InputError(f"selected target public PDF path is unsafe: {exc}") from exc
    if pdf_snapshot.data[:5] != PDF_MAGIC:
        raise InputError("selected target public PDF artifact is not a PDF")
    if registered_as == "input_files":
        # An input path may be a claims-only upload from an earlier failed
        # local attempt.  Accept it only when the selected result explicitly
        # records the same bytes as a successful local public-PDF fetch.
        bound_local = [
            attempt for attempt in successful_public
            if attempt.get("source") == "local_public_pdf"
            and attempt.get("source_copy_path") == pdf_rel
            and attempt.get("source_copy_sha256") == pdf_snapshot.digest
        ]
        if len(bound_local) != 1 or result.get("method") != "public_pdf":
            raise InputError("selected target PDF input is not bound to a successful local public-PDF fetch")
    return _SelectedTargetProvenance(
        task_key=task_key,
        attempt_id=selected_attempt_id,
        result_file=selected_result_file,
        file=pdf_rel,
        sha256=pdf_snapshot.digest,
        publication_number=_normalize_publication_identity(resolved_publication),
        application_number=application_number,
        token=_PROVENANCE_TOKEN,
    )


def prepare_inputs_from_selected_target(
    workspace_root: Path,
    application_number: str | None,
    publication_number: str | None,
    amended_claims: Path,
    *,
    dry_run: bool = False,
) -> dict:
    """Pair claims-only input with an already verified target public PDF.

    This is an explicit recovery/import path for a claims-only PDF that cannot
    prove its own identity.  It returns a ready-to-register proactive review
    basis but deliberately does not mutate workflow_state.json; the coordinator
    must register fresh target/amended-claims attempts and selected pointers.
    """
    root = validate_workspace_root(workspace_root)
    _validate_identity(application_number, publication_number)
    if not isinstance(amended_claims, Path) or not amended_claims.is_absolute():
        raise InputError("amended_claims source must be an absolute path")
    public_source = _selected_target_public_source(root, application_number, publication_number)
    public_path = root / public_source.file
    if public_path == amended_claims.resolve():
        raise InputError("amended_claims must not reuse the selected target public PDF")
    prepared = prepare_inputs(
        root,
        application_number,
        public_source.publication_number,
        {"public_text": public_path, "amended_claims": amended_claims},
        dry_run=dry_run,
        source_kinds={"public_text": "selected_target_fetch", "amended_claims": "user_file"},
        _selected_target_provenance=public_source,
    )
    entries = {entry["role"]: entry for entry in prepared["inputs"]}
    prepared["public_text_source"] = public_source.as_dict()
    prepared["review_basis"] = {
        "mode": "proactive_amendment",
        "application_number": application_number.strip() if isinstance(application_number, str) else None,
        "publication_number": public_source.publication_number,
        "input_manifest_file": prepared["manifest_file"],
        "input_manifest_sha256": prepared["manifest_sha256"],
        "public_text": {
            "path": entries["public_text"]["copy_path"],
            "sha256": entries["public_text"]["copy_sha256"],
        },
        "amended_claims": {
            "path": entries["amended_claims"]["copy_path"],
            "sha256": entries["amended_claims"]["copy_sha256"],
        },
        "article_33": {"status": "not_reviewed"},
    }
    return prepared


def parse_input(value: str) -> tuple[str, Path]:
    role, separator, raw_path = value.partition("=")
    if not separator or role not in ROLES or not raw_path:
        raise argparse.ArgumentTypeError("--input must use public_text=/absolute/path or amended_claims=/absolute/path")
    return role, Path(raw_path)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace-root", required=True, type=Path)
    parser.add_argument("--application-number")
    parser.add_argument("--publication-number")
    parser.add_argument("--input", action="append", default=[], type=parse_input)
    parser.add_argument("--public-text", type=Path, help="alias for --input public_text=...")
    parser.add_argument("--amended-claims", type=Path, help="alias for --input amended_claims=...")
    parser.add_argument(
        "--reuse-selected-target-public-text",
        action="store_true",
        help="pair amended claims with the already selected target Fetch PDF",
    )
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    inputs: dict[str, Path] = {}
    try:
        for role, path in args.input:
            if role in inputs:
                raise InputError(f"duplicate input role: {role}")
            inputs[role] = path
        for role, path in (("public_text", args.public_text), ("amended_claims", args.amended_claims)):
            if path is not None:
                if role in inputs:
                    raise InputError(f"duplicate input role: {role}")
                inputs[role] = path
        if args.reuse_selected_target_public_text:
            if "public_text" in inputs:
                raise InputError("--reuse-selected-target-public-text cannot be combined with public_text input")
            amended_claims = inputs.get("amended_claims")
            if amended_claims is None:
                raise InputError("--reuse-selected-target-public-text requires amended_claims input")
            result = prepare_inputs_from_selected_target(
                args.workspace_root,
                args.application_number,
                args.publication_number,
                amended_claims,
                dry_run=args.dry_run,
            )
        else:
            result = prepare_inputs(
                args.workspace_root, args.application_number, args.publication_number,
                inputs, dry_run=args.dry_run,
            )
    except (InputError, OSError) as exc:
        print(f"proactive amendment input gate blocked: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
