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


class InputError(ValueError):
    """A fail-closed input-gate error."""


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
) -> dict:
    root = validate_workspace_root(workspace_root)
    _validate_identity(application_number, publication_number)
    _validate_inputs(inputs)
    records = [_describe(role, inputs[role]) for role in ROLES]

    namespace = Path("proactive_amendments") / "inputs"
    entries: list[dict] = []
    for record in records:
        copy_path = namespace / record["role"] / f"{record['copy_sha256']}{record['suffix']}"
        entries.append({
            "role": record["role"],
            "copy_path": str(copy_path),
            "copy_sha256": record["copy_sha256"],
            "media_type": record["media_type"],
            "source_kind": "user_file",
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
