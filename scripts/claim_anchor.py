#!/usr/bin/env python3
"""Immutable claim-anchor extraction, canonicalization and hashing.

Shared by validate_reply_round and validate_reply_candidate so every
mechanical claim anchor field derives from one deterministic implementation.

CLI writes an attempt-local `claim_anchors.json` atomically.  The JSON binds
schema version, source file relative-paths and SHA-256 hashes, extracted
statement/authority claim anchors each with claim_number, canonical_text and
SHA-256 hash.  The caller must pass workspace-relative paths for the selected
case-document Markdown files and an absolute workspace root.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import importlib.util
import json
import re
import sys
import unicodedata
from pathlib import Path
from typing import Optional


_SECURITY_SPEC = importlib.util.spec_from_file_location(
    "reply_security_anchor", Path(__file__).with_name("reply_security.py")
)
assert _SECURITY_SPEC and _SECURITY_SPEC.loader
SECURITY = importlib.util.module_from_spec(_SECURITY_SPEC)
_SECURITY_SPEC.loader.exec_module(SECURITY)
_STATE_UPDATER_SPEC = importlib.util.spec_from_file_location(
    "claim_anchor_state_updater", Path(__file__).with_name("update_workflow_state.py")
)
assert _STATE_UPDATER_SPEC and _STATE_UPDATER_SPEC.loader
STATE_UPDATER = importlib.util.module_from_spec(_STATE_UPDATER_SPEC)
_STATE_UPDATER_SPEC.loader.exec_module(STATE_UPDATER)


_READ_OVERRIDES: ContextVar[dict[Path, object] | None] = ContextVar(
    "claim_anchor_read_overrides", default=None
)


@contextmanager
def read_overrides(overrides: dict[Path, object]):
    token = _READ_OVERRIDES.set(overrides)
    try:
        yield
    finally:
        _READ_OVERRIDES.reset(token)


def _read_path(path: Path, label: str = "file"):
    overrides = _READ_OVERRIDES.get()
    if overrides is not None and Path(path) in overrides:
        return overrides[Path(path)]
    return SECURITY.read_path(path, label)


# ── regex ──────────────────────────────────────────────────────────────
# Matches: 权利要求X：text | claim X: text | X、text (unlabelled Chinese)
# Label (权利要求 | claim | 编号) is mandatory in explicit-only mode unless
# the body passes the positive acceptance rule.
CLAIM_MARKER_RE = re.compile(
    r"^\s*(?:(?P<label>权利要求|claim|编号)\s*)?(?P<number>\d{1,3})"
    r"(?:(?:\s*[.．、:：)\]])\s*(?P<body>.*))?\s*$",
    re.IGNORECASE,
)

# A claims-block header is local context, not a global hint.  It deliberately
# accepts only a complete heading, so prose that merely mentions a claim does
# not turn later numbered opinions into claims.
CLAIMS_BLOCK_HEADER_RE = re.compile(
    r"^\s*(?:(?:本次|修改后|现有|原始)(?:的)?\s*)?权利要求(?:书)?"
    r"\s*(?:如下|为|是|：|:)?\s*$"
)

# Positive complete-claim markers.  Unlabelled numbered text is never
# rejected by a keyword blacklist; it must affirmatively look like a claim.
_CLAIM_STRUCTURE_RE = re.compile(
    r"^\s*(?:一种|一类|一台|一套|根据\s*权利要求\s*\d+|如\s*权利要求\s*\d+|所述\s*[一-鿿])"
    r"|(?:其特征在于|其特征为|其征在于|其中\s*(?:[,，]\s*)?所述)",
)

HIGH_COVERAGE = 0.60

SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
ANCHOR_SCHEMA_VERSION = 1


# ── hashing & canonicalisation ────────────────────────────────────────

def sha256_file(path: Path) -> str:
    """SHA-256 of a file's raw bytes."""
    return _read_path(path, "file").digest


def sha256_text(value: str) -> str:
    """SHA-256 of a UTF-8 encoded string."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def normalize_claim_text(value: str) -> str:
    """NFKC normalise then collapse all whitespace to single spaces."""
    return " ".join(unicodedata.normalize("NFKC", value).split())


def _claim_body(value: str) -> str:
    """Strip the leading ``number + separator`` from a claim-line."""
    match = re.match(r"^\s*\d{1,3}\s*[.．、:：)\]]\s*(.*)$", value)
    return match.group(1) if match else value


# ── positive-rule helpers ─────────────────────────────────────────────

def _has_claim_structure(body_text: str) -> bool:
    """Return True if *body_text* follows general Chinese patent claim syntax."""
    return bool(body_text and _CLAIM_STRUCTURE_RE.search(body_text))


def _claim_tokens(value: str) -> set[str]:
    """Return stable Chinese bigrams and alphanumeric words for coverage."""
    text = normalize_claim_text(_claim_body(value)).lower()
    tokens = set(re.findall(r"[a-z0-9]+", text))
    for run in re.findall(r"[一-鿿]+", text):
        if len(run) == 1:
            tokens.add(run)
        else:
            tokens.update(run[index:index + 2] for index in range(len(run) - 1))
    return tokens


def _token_coverage(candidate: str, authority: str) -> float:
    """Fraction of authority claim tokens present in the candidate claim."""
    auth = _claim_tokens(authority)
    if not auth:
        return 0.0
    cand = _claim_tokens(candidate)
    return len(auth & cand) / len(auth)


def _find_multi_claim_numbers(text: str, authority_numbers: set) -> set:
    """Return claim numbers that appear in a contiguous multi-claim sequence
    (at least 2 adjacent unlabelled claim-numbered lines whose numbers are
    all in *authority_numbers*)."""
    markers: list[tuple[int, int]] = []
    for i, line in enumerate(text.splitlines()):
        m = CLAIM_MARKER_RE.fullmatch(line)
        if m and not m.group("label"):
            try:
                num = int(m.group("number"))
                markers.append((i, num))
            except ValueError:
                pass

    multi: set = set()
    cursor = 0
    while cursor < len(markers):
        _, num = markers[cursor]
        if num not in authority_numbers:
            cursor += 1
            continue
        # look ahead for consecutive claim numbers
        seq = [num]
        end = cursor + 1
        expected = num + 1
        while end < len(markers):
            previous_line, _ = markers[end - 1]
            next_line, next_num = markers[end]
            if (
                next_line == previous_line + 1
                and next_num == expected
                and next_num in authority_numbers
            ):
                seq.append(next_num)
                end += 1
                expected += 1
            else:
                break
        if len(seq) >= 2:
            multi.update(seq)
        cursor = end if end > cursor + 1 else cursor + 1
    return multi


# ── claim extraction ──────────────────────────────────────────────────

def extract_complete_claims(
    text: str,
    *,
    explicit_only: bool = False,
    authority_claims: dict[int, str] | None = None,
) -> dict[int, str]:
    """Return ``{claim_number: canonical_text}`` for every complete claim block.

    ``explicit_only=True`` (applicant-statement) with ``authority_claims``:
    labelled claims (``权利要求`` / ``claim`` / ``编号``) are always accepted.
    Unlabelled ``数字、`` lines are accepted only if their number exists in
    *authority_claims*, have positive complete-claim syntax, and either occur
    in the same local paragraph as a claims-block heading/explicitly labelled
    claim or have high authority-token coverage (or an adjacent sequential
    multi-claim block).  This is deliberately a positive rule: numbered
    opinions are rejected because they do not satisfy a claim path, not because
    a list of argument opening words happened to match.

    ``explicit_only=False`` (authority‑files): any numbered line starts a claim.
    Multi‑line claims are accumulated until the next claim marker.
    The canonical form is ``"{number}. {body}"`` where *body* strips the leading
    number+separator from the first line and joins continuation lines with a
    single space.
    """
    authority_numbers: set = set()
    if explicit_only and authority_claims is not None:
        authority_numbers = set(authority_claims)

    # Pre-compute adjacent unlabelled multi-claim sequences.  Local claims-block
    # context is tracked below and resets on a paragraph boundary.
    multi_claim_numbers: set = set()
    if explicit_only:
        if authority_numbers:
            multi_claim_numbers = _find_multi_claim_numbers(text, authority_numbers)

    claims: dict[int, str] = {}
    number: Optional[int] = None
    body: list[str] = []
    in_claim_block = False

    def _finish() -> None:
        nonlocal number
        if number is None:
            return
        normalized = normalize_claim_text(" ".join(body))
        if normalized:
            claims[number] = f"{number}. {normalize_claim_text(_claim_body(normalized))}"

    for line in text.splitlines():
        norm_line = normalize_claim_text(line)
        if not norm_line:
            _finish()
            number = None
            body = []
            in_claim_block = False
            continue
        if explicit_only and CLAIMS_BLOCK_HEADER_RE.fullmatch(norm_line):
            _finish()
            number = None
            body = []
            in_claim_block = True
            continue
        match = CLAIM_MARKER_RE.fullmatch(line)
        if match:
            label_matched = bool(match.group("label"))
            if not explicit_only or label_matched:
                # labelled claim (or authority mode): always starts a claim
                _finish()
                number = int(match.group("number"))
                body = [match.group("body") or ""]
                in_claim_block = explicit_only
            else:
                # explicit-only mode, unlabelled numbered line
                body_text = match.group("body") or ""
                claim_num = int(match.group("number"))
                if (
                    claim_num in authority_numbers
                    and _has_claim_structure(body_text)
                    and (
                        in_claim_block
                        or _token_coverage(body_text, authority_claims.get(claim_num, "")) >= HIGH_COVERAGE
                        or claim_num in multi_claim_numbers
                    )
                ):
                    _finish()
                    number = claim_num
                    body = [body_text]
                    in_claim_block = True
                else:
                    # Neither labelled nor passing positive rule — reject
                    _finish()
                    number = None
                    body = []
                    in_claim_block = False
        elif number is not None and norm_line:
            body.append(norm_line)
        else:
            in_claim_block = False
    _finish()
    return claims


# ── anchor payload builder ────────────────────────────────────────────

def build_anchor_payload(
    statement_path: Path,
    authority_path: Path,
    workspace_root: Path,
    *,
    statement_snapshot=None,
    authority_snapshot=None,
) -> dict:
    """Build a ``claim_anchors.json`` payload from two normalized Markdown
    case-document files.

    Raises ``ValueError`` when a statement claim number is not present in
    the authority claims (containment check).
    """
    statement_snapshot = statement_snapshot or _read_path(statement_path, "applicant_statement")
    authority_snapshot = authority_snapshot or _read_path(authority_path, "authority")
    statement_text = SECURITY.decode_text(statement_snapshot, "applicant_statement")
    authority_text = SECURITY.decode_text(authority_snapshot, "authority")

    authority_claims = extract_complete_claims(authority_text, explicit_only=False)
    statement_claims = extract_complete_claims(
        statement_text, explicit_only=True, authority_claims=authority_claims,
    )

    missing = sorted(set(statement_claims) - set(authority_claims))
    if missing:
        raise ValueError(
            f"statement claims {missing} not present in authority claims"
        )

    return {
        "schema_version": ANCHOR_SCHEMA_VERSION,
        "source": {
            "applicant_statement": {
                "relative_path": str(statement_path.relative_to(workspace_root)),
                "source_sha256": statement_snapshot.digest,
            },
            "authority": {
                "relative_path": str(authority_path.relative_to(workspace_root)),
                "source_sha256": authority_snapshot.digest,
            },
        },
        "statement_complete_claim_anchors": [
            {
                "claim_number": num,
                "canonical_text": statement_claims[num],
                "hash": sha256_text(statement_claims[num]),
            }
            for num in sorted(statement_claims)
        ],
        "authority_claim_anchors": [
            {
                "claim_number": num,
                "canonical_text": authority_claims[num],
                "hash": sha256_text(authority_claims[num]),
            }
            for num in sorted(authority_claims)
        ],
    }


# ── atomic write ──────────────────────────────────────────────────────

def write_atomically(path: Path, payload: dict) -> None:
    """Create JSON atomically and refuse to replace an existing artifact."""
    content = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    content_bytes = content.encode("utf-8")
    SECURITY.install_bytes(path, content_bytes, allow_existing_same=False, label="claim_anchors.json")


# ── CLI ───────────────────────────────────────────────────────────────

def _reject_symlink_escape(root: Path, candidate: Path, label: str) -> Path:
    """Resolve *candidate* under *root* and reject every symlink on the path,
    including the final component and its canonical resolution."""
    root = root.resolve()

    try:
        if candidate.is_symlink():
            raise SystemExit(f"ERROR: {label} is a symlink: {candidate}")
    except OSError:
        pass

    for part in candidate.parents:
        if part == root:
            break
        try:
            if part.is_symlink():
                raise SystemExit(f"ERROR: {label} contains symlink in parent: {part}")
        except OSError:
            pass

    resolved = candidate.resolve()
    try:
        resolved.relative_to(root)
    except ValueError:
        raise SystemExit(f"ERROR: {label} escapes workspace: {candidate}")

    for part in resolved.parents:
        if part == root or not part.exists():
            break
        try:
            if part.is_symlink():
                raise SystemExit(f"ERROR: {label} contains symlink: {part}")
        except OSError:
            pass

    return resolved


def _require_no_symlink(path: Path, label: str) -> None:
    """Fail if *path* itself is a symlink."""
    try:
        if path.is_symlink():
            raise SystemExit(f"ERROR: {label} is a symlink: {path}")
    except OSError:
        pass


def _selected_case_document_source(
    state: dict,
    workspace_root: Path,
    round_id: str,
    role: str,
) -> tuple[str, str, object] | None:
    rounds = state.get("reply_rounds")
    pointers = rounds.get(round_id, {}).get("selected_case_documents") if isinstance(rounds, dict) else None
    pointer = pointers.get(role) if isinstance(pointers, dict) else None
    if not isinstance(pointer, dict):
        raise ValueError(f"selected case-document {role} is required")
    expected_key = f"case-document:{round_id.replace('_reply', '')}:{role}"
    if pointer.get("task_key") != expected_key:
        raise ValueError(f"selected case-document {role} task identity is invalid")
    file_path = pointer.get("file_path")
    file_sha256 = pointer.get("file_sha256")
    if not isinstance(file_path, str) or not SHA256_RE.fullmatch(file_sha256 or ""):
        raise ValueError(f"selected case-document {role} file binding is invalid")
    tasks = state.get("tasks")
    task = tasks.get(expected_key) if isinstance(tasks, dict) else None
    attempt_id = pointer.get("attempt_id")
    attempts = task.get("attempts") if isinstance(task, dict) else None
    matches = [
        item for item in attempts if isinstance(item, dict) and item.get("attempt_id") == attempt_id
    ] if isinstance(attempts, list) else []
    if len(matches) != 1 or task.get("selected_attempt") != attempt_id or matches[0].get("status") not in {"completed", "late_completed"}:
        raise ValueError(f"selected case-document {role} attempt identity is invalid")
    if matches[0].get("output_file") != pointer.get("result_file"):
        raise ValueError(f"selected case-document {role} result binding is invalid")
    snapshot_file = pointer.get("file_snapshot_file")
    parts = Path(snapshot_file).parts if isinstance(snapshot_file, str) else ()
    if len(parts) != 2 or parts[0] != ".reply-snapshots" or parts[1] not in {
        f"{file_sha256}{suffix}" for suffix in (".json", ".md", ".txt", ".pdf", ".bin")
    }:
        raise ValueError(f"selected case-document {role} snapshot binding is required and invalid")
    snapshot_path = workspace_root / snapshot_file
    snapshot = _read_path(snapshot_path, f"selected case-document {role}")
    if snapshot.digest != file_sha256:
        raise ValueError(f"selected case-document {role} file SHA-256 mismatch")
    try:
        original_path = SECURITY.lexical_path(workspace_root, file_path)
        original = _read_path(original_path, f"selected case-document {role} original")
    except SECURITY.SecurityError as exc:
        raise ValueError(f"selected case-document {role} original is unreadable: {exc}") from exc
    if original.digest != file_sha256 or original.data != snapshot.data:
        raise ValueError(f"selected case-document {role} original and snapshot contents differ")
    return file_path, file_sha256, snapshot


def cli_main() -> int:
    parser = argparse.ArgumentParser(description="Create immutable claim_anchors.json")
    parser.add_argument(
        "--task-key", required=True, type=str,
        help="registered amendment-review task key (e.g. amendment-review:oa_03)",
    )
    parser.add_argument(
        "--attempt-id", required=True, type=str,
        help="registered attempt id (e.g. attempt_001)",
    )
    parser.add_argument(
        "--attempt-dir", required=True, type=Path,
        help="workspace-relative amendment-review attempt directory; "
             "output is always <attempt_dir>/claim_anchors.json",
    )
    parser.add_argument(
        "--applicant-statement", required=True, type=Path,
        help="workspace-relative path to selected applicant_statement normalized Markdown",
    )
    parser.add_argument(
        "--authority", required=True, type=Path,
        help="workspace-relative path to selected authority (amended_claims or current_claims) normalized Markdown",
    )
    parser.add_argument(
        "--workspace", required=True, type=Path,
        help="absolute workspace root",
    )
    args = parser.parse_args()

    # ── validate workspace root ─────────────────────────────────────
    workspace_root = args.workspace.resolve()
    if not workspace_root.is_dir():
        print(f"ERROR: workspace root is not a directory: {workspace_root}", file=sys.stderr)
        return 1

    # ── load and validate against workflow_state.json ──────────────
    task_key = args.task_key
    attempt_id = args.attempt_id

    # Require amendment-review:oa_NN pattern
    task_match = re.fullmatch(r"^amendment-review:oa_(\d{2})$", task_key)
    if not task_match:
        print(f"ERROR: --task-key must be amendment-review:oa_NN, got {task_key!r}", file=sys.stderr)
        return 1
    oa_num = task_match.group(1)
    if re.fullmatch(r"attempt_\d{3}", attempt_id) is None:
        print(f"ERROR: --attempt-id must be attempt_NNN, got {attempt_id!r}", file=sys.stderr)
        return 1

    state_path = workspace_root / "workflow_state.json"
    try:
        payload, _mode = STATE_UPDATER.read_state_readonly(state_path)
        state = json.loads(payload.decode("utf-8"))
        if not isinstance(state, dict):
            raise ValueError("workflow_state.json root is not an object")
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError, SECURITY.SecurityError) as exc:
        print(f"ERROR: cannot read workflow_state.json: {exc}", file=sys.stderr)
        return 1

    # Validate task is registered and running
    tasks = state.get("tasks")
    if not isinstance(tasks, dict) or task_key not in tasks:
        print(f"ERROR: task {task_key!r} is not registered in workflow_state.json", file=sys.stderr)
        return 1

    task = tasks[task_key]
    if not isinstance(task, dict):
        print(f"ERROR: task {task_key!r} record is invalid", file=sys.stderr)
        return 1
    if task.get("agent") != "amendment-review":
        print(f"ERROR: task {task_key!r} agent is not amendment-review", file=sys.stderr)
        return 1
    if task.get("status") != "running":
        print(f"ERROR: task {task_key!r} status is {task.get('status')!r}, expected running", file=sys.stderr)
        return 1

    # Locate and validate the registered attempt
    attempts = task.get("attempts")
    if not isinstance(attempts, list):
        print(f"ERROR: task {task_key!r} has no attempts array", file=sys.stderr)
        return 1
    matches = [item for item in attempts if isinstance(item, dict) and item.get("attempt_id") == attempt_id]
    if len(matches) != 1:
        print(f"ERROR: attempt {attempt_id!r} is missing or duplicated in task {task_key!r}", file=sys.stderr)
        return 1
    attempt = matches[0]
    if attempt is None:
        print(f"ERROR: attempt {attempt_id!r} not found in task {task_key!r}", file=sys.stderr)
        return 1
    if attempt.get("status") != "running":
        print(f"ERROR: attempt {attempt_id!r} status is {attempt.get('status')!r}, expected running", file=sys.stderr)
        return 1

    registered_attempt_dir = attempt.get("attempt_dir")
    if not isinstance(registered_attempt_dir, str) or not registered_attempt_dir:
        print(f"ERROR: attempt {attempt_id!r} has no attempt_dir", file=sys.stderr)
        return 1

    # Registered attempt_dir must match pattern attempts/amendment_review_oa_NN/attempt_NNN
    expected_pattern = f"attempts/amendment_review_oa_{oa_num}/{attempt_id}"
    if registered_attempt_dir != expected_pattern:
        print(
            f"ERROR: registered attempt_dir {registered_attempt_dir!r} does not match "
            f"expected pattern {expected_pattern!r}", file=sys.stderr,
        )
        return 1

    # --attempt-dir must equal the registered path
    attempt_dir_rel = Path(str(args.attempt_dir))
    if attempt_dir_rel.is_absolute():
        print(f"ERROR: --attempt-dir must be workspace-relative", file=sys.stderr)
        return 1
    if str(attempt_dir_rel) != registered_attempt_dir:
        print(
            f"ERROR: --attempt-dir {str(attempt_dir_rel)!r} does not match "
            f"registered {registered_attempt_dir!r}", file=sys.stderr,
        )
        return 1

    # Validate source path arguments
    statement_rel = Path(str(args.applicant_statement))
    authority_rel = Path(str(args.authority))
    if statement_rel.is_absolute() or authority_rel.is_absolute():
        print(f"ERROR: --applicant-statement and --authority must be workspace-relative", file=sys.stderr)
        return 1

    # Resolve paths and validate containment
    attempt_dir = _reject_symlink_escape(
        workspace_root, workspace_root / attempt_dir_rel, "--attempt-dir"
    )
    output_path = _reject_symlink_escape(
        workspace_root, attempt_dir / "claim_anchors.json", "output"
    )
    _require_no_symlink(output_path, "output")

    statement_path = _reject_symlink_escape(
        workspace_root, workspace_root / statement_rel, "--applicant-statement"
    )
    authority_path = _reject_symlink_escape(
        workspace_root, workspace_root / authority_rel, "--authority"
    )

    # Attempt directory must already exist (coordinator creates it)
    if not attempt_dir.is_dir():
        print(f"ERROR: attempt directory does not exist: {attempt_dir_rel}", file=sys.stderr)
        return 1

    # Reject existing output — never overwrite
    try:
        if _read_path(output_path, "claim_anchors.json") is not None:
            print(f"ERROR: claim_anchors.json already exists in attempt directory — refusing to overwrite", file=sys.stderr)
            return 1
    except SECURITY.SecurityError:
        if output_path.exists() or output_path.is_symlink():
            print(f"ERROR: claim_anchors.json already exists or is unsafe", file=sys.stderr)
            return 1

    # Source files must be regular .md files
    if not statement_path.suffix.casefold() == ".md":
        print(f"ERROR: applicant_statement must be .md", file=sys.stderr)
        return 1
    if not authority_path.suffix.casefold() == ".md":
        print(f"ERROR: authority must be .md", file=sys.stderr)
        return 1

    try:
        round_id = f"oa_{oa_num}_reply"
        selected = state.get("reply_rounds", {}).get(round_id) if isinstance(state.get("reply_rounds"), dict) else None
        if not isinstance(selected, dict):
            raise ValueError("reply round is not registered")
        applicant = _selected_case_document_source(state, workspace_root, round_id, "applicant_statement")
        authority_roles = [role for role in ("amended_claims", "current_claims") if isinstance(selected.get("selected_case_documents"), dict) and role in selected["selected_case_documents"]]
        if len(authority_roles) != 1:
            raise ValueError("selected case-document authority must be exactly amended_claims or current_claims")
        authority = _selected_case_document_source(state, workspace_root, round_id, authority_roles[0])
        assert applicant is not None and authority is not None
        if str(args.applicant_statement) != applicant[0] or str(args.authority) != authority[0]:
            raise ValueError("CLI source paths must exactly match selected case-document paths")
        statement_snapshot = applicant[2]
        authority_snapshot = authority[2]
        payload = build_anchor_payload(
            statement_path,
            authority_path,
            workspace_root,
            statement_snapshot=statement_snapshot,
            authority_snapshot=authority_snapshot,
        )
    except (ValueError, SECURITY.SecurityError) as exc:
        print(f"ERROR: containment check failed: {exc}", file=sys.stderr)
        return 1

    try:
        write_atomically(output_path, payload)
    except (OSError, ValueError, SECURITY.SecurityError) as exc:
        print(f"ERROR: cannot write claim_anchors.json: {exc}", file=sys.stderr)
        return 1

    print(f"claim_anchors.json written: {output_path.relative_to(workspace_root)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(cli_main())
