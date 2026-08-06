import asyncio
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import time
import unicodedata
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path
from typing import Callable, Literal, Mapping, Sequence, TypedDict, get_args
from urllib.parse import unquote, urlsplit

from langchain.agents.structured_output import StructuredOutputValidationError, ToolStrategy
from pydantic import ConfigDict, with_config

from .artifacts import secure_path, sha256_file
from .config import RuntimeCandidate
from .db import (
    APPLICATION_NUMBER,
    PUBLICATION_NUMBER,
    BusinessRuleError,
    case_lock,
    case_status,
    clear_selection,
    create_case,
    create_running_attempt,
    create_task,
    current_selection,
    record_route_snapshot,
    register_artifact,
    resolve_case,
    select_attempt,
    terminate_attempt,
    transaction,
    _advisory_lock,
    _workspace_root,
)
from .graph import TechnicalState, run_m2_graph
from .model_client import (
    ModelTechnicalError,
    build_model,
    invoke_model,
    technical_error_class,
)


IDENTITY_SOURCES = ("google_patents", "epo_bibliographic", "opened_web_source")
TARGET_FETCH_SOURCES = (
    "google_patents_pdf",
    "google_patents_html",
    "public_official_pdf",
    "epo_fulltext",
)
ApplicantType = Literal[
    "university", "research_institute", "enterprise", "individual", "unknown"
]
APPLICANT_TYPES = set(get_args(ApplicantType))
CLAIM_TYPES = {"independent", "dependent"}
EXECUTION_PROFILES = {"fixture", "formal"}
FIXTURE_CONFIG_HASH = hashlib.sha256(b"patent-review-m2-explicit-fixture-v1").hexdigest()
TASK_INFO_PROMPT = """Create TaskInfoSchema version 1 for the selected target patent.
Use read_file on the exact Runner-provided target_fulltext_path before answering. Do not
guess identifiers, dates, applicants, classifications, or claims. Copy every claim as one
continuous passage from the selected fulltext. Set prior_art_cutoff_date to the earliest
priority date, or filing_date when there is no priority date. applicant_type must be exactly
one of university, research_institute, enterprise, individual, or unknown. Each claim must
contain only integer claim_number and string text. Dates must be 8-digit YYYYMMDD strings.
Return only the schema."""
TASK_INFO_PROMPT_HASH = hashlib.sha256(TASK_INFO_PROMPT.encode()).hexdigest()


@with_config(ConfigDict(extra="forbid", strict=True))
class ClaimSchema(TypedDict):
    claim_number: int
    text: str


@with_config(ConfigDict(extra="forbid", strict=True))
class TaskInfoSchema(TypedDict):
    schema_version: int
    case_id: str
    publication_number: str | None
    application_number: str
    patent_title: str
    abstract: str
    ipc_classifications: list[str]
    applicants: list[str]
    applicant_type: ApplicantType
    claims: list[ClaimSchema]
    priority_dates: list[str]
    filing_date: str
    publication_date: str | None
    prior_art_cutoff_date: str


class FeatureItemSchema(TypedDict):
    feature_id: str
    feature_text: str
    source_claim: int
    source_claim_type: str
    source_claim_category: str


class FeatureResultSchema(TypedDict):
    schema_version: int
    case_id: str
    task_key: str
    selected_target_fulltext: str
    selected_task_info_file: str
    task_info_sha256: str
    features: list[FeatureItemSchema]
    claim_relations: list[dict]


class M2Error(BusinessRuleError):
    pass


class _TaskInfoValidationError(M2Error):
    pass


def _execution_routes(profile: str, routes: Mapping[str, dict] | None) -> dict[str, dict]:
    if profile not in EXECUTION_PROFILES:
        raise M2Error("execution_profile must be fixture or formal")
    if profile == "fixture":
        if routes is not None:
            raise M2Error("fixture execution cannot use formal route snapshots")
        snapshots = {}
        for role in ("coordinator", "fetch", "feature"):
            model = f"fake-{role}"
            candidate = {
                "provider": "local-fixture",
                "protocol": "openai_chat_completions",
                "model_alias": model,
                "model": model,
                "kind": "chat",
                "tier": "fixture",
                "reasoning_effort_requested": "low",
                "reasoning_effort_applied": None,
                "effort_mode": "model_tier_only",
                "capabilities": ["text", "tool_calling", "structured_output"],
                "transport": "fixture",
                "compatibility_error": None,
            }
            snapshots[role] = {
                "agent": role,
                "model_alias": model,
                "reasoning_effort_requested": "low",
                "configured_provider_priority": ["local-fixture"],
                "candidates": [candidate],
                "primary_provider": "local-fixture",
                "primary_protocol": "openai_chat_completions",
                "primary_model": model,
                "config_sha256": FIXTURE_CONFIG_HASH,
            }
        return snapshots
    if routes is None:
        raise M2Error("formal execution requires validated route snapshots")
    missing = sorted({"coordinator", "fetch", "feature"} - set(routes))
    if missing:
        raise M2Error(f"formal route snapshots are missing: {', '.join(missing)}")
    return {role: dict(routes[role]) for role in ("coordinator", "fetch", "feature")}


def _route_candidates(route_snapshot: Mapping[str, object]) -> list[dict]:
    candidates = route_snapshot.get("candidates")
    if isinstance(candidates, list) and candidates:
        return [dict(candidate) for candidate in candidates]
    legacy = [{
        "provider": route_snapshot["primary_provider"],
        "protocol": route_snapshot["primary_protocol"],
        "model_alias": route_snapshot["primary_model"],
        "model": route_snapshot["primary_model"],
        "kind": "chat",
        "tier": "legacy",
        "reasoning_effort_requested": "low",
        "reasoning_effort_applied": None,
        "effort_mode": "model_tier_only",
        "capabilities": [],
        "transport": "legacy",
        "compatibility_error": None,
    }]
    if route_snapshot.get("fallback_provider") is not None:
        legacy.append({
            "provider": route_snapshot["fallback_provider"],
            "protocol": route_snapshot["fallback_protocol"],
            "model_alias": route_snapshot["fallback_model"],
            "model": route_snapshot["fallback_model"],
            "kind": "chat",
            "tier": "legacy",
            "reasoning_effort_requested": "low",
            "reasoning_effort_applied": None,
            "effort_mode": "model_tier_only",
            "capabilities": [],
            "transport": "legacy",
            "compatibility_error": None,
        })
    return legacy


def _validate_evidence_profile(reference: object, profile: str) -> None:
    is_fixture = isinstance(reference, str) and reference.startswith("fixture://")
    if profile == "fixture" and not is_fixture:
        raise M2Error("fixture evidence_ref must use fixture://")
    if profile == "formal" and is_fixture:
        raise M2Error("formal execution cannot use fixture evidence")
    if profile == "formal":
        try:
            parsed = urlsplit(reference)
            port = parsed.port
        except (TypeError, ValueError):
            raise M2Error("formal evidence_ref must be a safe HTTPS URL") from None
        path = unquote(parsed.path)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or port not in {None, 443}
            or parsed.fragment
            or "\\" in path
            or any(part in {".", ".."} for part in path.split("/"))
        ):
            raise M2Error("formal evidence_ref must be a safe HTTPS URL")


def _now() -> str:
    return datetime.now().astimezone().isoformat()


def _identifier_kind(identifier: object) -> str:
    if not isinstance(identifier, str):
        raise M2Error("identifier must be a string")
    if PUBLICATION_NUMBER.fullmatch(identifier):
        return "publication"
    if APPLICATION_NUMBER.fullmatch(identifier):
        return "application"
    raise M2Error(f"identifier is not an exact canonical CN number: {identifier}")


def _normalized_text(value: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", value))


def _identity_from_evidence(
    requested_identifier: str,
    evidence: object,
    *,
    extracted_text: str | None = None,
    execution_profile: str,
) -> tuple[str, tuple[str, ...]]:
    _identifier_kind(requested_identifier)
    if not isinstance(evidence, dict) or evidence.get("status") not in {"confirmed", "success"}:
        raise M2Error("identity evidence did not confirm one exact number")
    if evidence.get("conflict") is True:
        raise M2Error("identity evidence conflicts and requires user review")
    matches = evidence.get("matches")
    if matches is not None and (not isinstance(matches, list) or len(matches) != 1):
        raise M2Error("identity evidence must contain exactly one match")

    publication = evidence.get("publication_number")
    application = evidence.get("application_number")
    identifiers = tuple(value for value in (publication, application) if value is not None)
    if not identifiers:
        raise M2Error("identity evidence contains no CN publication or application number")
    for identifier in identifiers:
        _identifier_kind(identifier)
    if publication is not None and _identifier_kind(publication) != "publication":
        raise M2Error("publication_number is not an exact publication number")
    if application is not None and _identifier_kind(application) != "application":
        raise M2Error("application_number is not an exact application number")
    if requested_identifier not in identifiers:
        raise M2Error("identity evidence does not match the requested identifier")

    if extracted_text is None:
        evidence_ref = evidence.get("evidence_ref")
        if not isinstance(evidence_ref, str) or not evidence_ref.strip():
            raise M2Error("identity confirmation requires an opened-source evidence_ref")
        _validate_evidence_profile(evidence_ref, execution_profile)
        parsed = urlsplit(evidence_ref)
        if parsed.hostname == "patents.google.com" and publication is not None:
            if parsed.query or parsed.path != f"/patent/{publication}/en":
                raise M2Error("Google identity evidence_ref does not match publication_number")
    else:
        method = evidence.get("method")
        if execution_profile == "fixture" and method != "fixture_ocr":
            raise M2Error("fixture PDF processing must declare method=fixture_ocr")
        if execution_profile == "formal" and (
            not isinstance(method, str) or method.startswith("fixture")
        ):
            raise M2Error("formal PDF processing requires a non-fixture method")
        normalized = _normalized_text(extracted_text).upper()
        if any(_normalized_text(identifier).upper() not in normalized for identifier in identifiers):
            raise M2Error("PDF text does not contain every confirmed exact identifier")
    return publication or application, tuple(dict.fromkeys(identifiers))


def _case_paths(workspace_root: Path, identifier: str) -> tuple[str, Path, Path]:
    resolved = resolve_case(workspace_root, identifier)
    if resolved is None:
        raise M2Error(f"case not found: {identifier}")
    case_id, case_workspace = resolved
    return case_id, case_workspace, case_workspace / "workflow.sqlite"


def _aliases(database: Path, case_id: str) -> set[str]:
    with closing(sqlite3.connect(database)) as connection:
        return {
            row[0]
            for row in connection.execute(
                "SELECT alias FROM case_aliases WHERE case_id = ?", (case_id,)
            )
        }


def _ensure_task(
    database: Path,
    case_id: str,
    task_key: str,
    role: str,
    route_snapshot: Mapping[str, object],
) -> int:
    with closing(sqlite3.connect(database)) as connection:
        task = connection.execute(
            "SELECT role FROM tasks WHERE case_id = ? AND task_key = ?", (case_id, task_key)
        ).fetchone()
        routes = connection.execute(
            """
            SELECT execution_version, config_sha256 FROM route_snapshots
            WHERE case_id = ? AND task_key = ? ORDER BY execution_version
            """,
            (case_id, task_key),
        ).fetchall()
    if task is None:
        create_task(database, case_id, task_key, role)
    elif task[0] != role:
        raise M2Error(f"task role mismatch for {task_key}")
    candidates = _route_candidates(route_snapshot)
    expected = [
        (
            position, candidate["provider"], candidate["protocol"],
            candidate["model_alias"], candidate["model"], candidate["kind"],
            candidate["tier"], candidate["reasoning_effort_requested"],
            candidate["reasoning_effort_applied"], candidate["effort_mode"],
            json.dumps(candidate["capabilities"], ensure_ascii=False, separators=(",", ":")),
            candidate["transport"], candidate["compatibility_error"],
        )
        for position, candidate in enumerate(candidates, 1)
    ]
    with closing(sqlite3.connect(database)) as connection:
        for execution_version, config_sha256 in routes:
            if config_sha256 != route_snapshot["config_sha256"]:
                continue
            existing = connection.execute(
                """
                SELECT position, provider, protocol, model_alias, model, kind, tier,
                       reasoning_effort_requested, reasoning_effort_applied, effort_mode,
                       capabilities_json, transport, compatibility_error
                FROM route_candidates
                WHERE case_id = ? AND task_key = ? AND execution_version = ?
                ORDER BY position
                """,
                (case_id, task_key, execution_version),
            ).fetchall()
            if existing == expected:
                return int(execution_version)
    execution_version = int(routes[-1][0]) + 1 if routes else 1
    record_route_snapshot(
        database,
        case_id,
        task_key,
        execution_version,
        primary_provider=str(route_snapshot["primary_provider"]),
        primary_protocol=str(route_snapshot["primary_protocol"]),
        primary_model=str(route_snapshot["primary_model"]),
        fallback_provider=route_snapshot.get("fallback_provider"),
        fallback_protocol=route_snapshot.get("fallback_protocol"),
        fallback_model=route_snapshot.get("fallback_model"),
        config_sha256=str(route_snapshot["config_sha256"]),
        candidates=candidates,
    )
    return execution_version


def _start_attempt(
    database: Path,
    case_workspace: Path,
    case_id: str,
    task_key: str,
    role: str,
    route_snapshot: Mapping[str, object],
    *,
    execution_mode: str = "run",
    source_attempt_id: str | None = None,
    candidate_position: int = 1,
) -> tuple[str, str]:
    execution_version = _ensure_task(database, case_id, task_key, role, route_snapshot)
    with closing(sqlite3.connect(database)) as connection:
        identifiers = [
            row[0]
            for row in connection.execute(
                "SELECT attempt_id FROM attempts WHERE case_id = ? AND task_key = ?",
                (case_id, task_key),
            )
        ]
    number = max(
        (int(match.group(1)) for value in identifiers if (match := re.fullmatch(r"attempt_(\d+)", value))),
        default=0,
    ) + 1
    while True:
        attempt_id = f"attempt_{number:03d}"
        attempt_dir = f"attempts/{task_key.replace(':', '_')}/{attempt_id}"
        directory = case_workspace / attempt_dir
        if not directory.exists():
            directory.mkdir(parents=True)
            break
        number += 1
    create_running_attempt(
        database,
        case_workspace,
        case_id,
        task_key,
        attempt_id,
        execution_version,
        attempt_dir,
        capacity_acquired=True,
        execution_mode=execution_mode,
        source_attempt_id=source_attempt_id,
        candidate_position=candidate_position,
    )
    return attempt_id, attempt_dir


def _register_bytes(
    database: Path,
    case_workspace: Path,
    case_id: str,
    task_key: str,
    attempt_id: str,
    attempt_dir: str,
    filename: str,
    kind: str,
    payload: bytes,
) -> dict:
    final = f"{attempt_dir}/{filename}"
    name = Path(filename)
    temporary = f"{attempt_dir}/{(name.parent / ('.' + name.name + '.tmp')).as_posix()}"
    temporary_path = case_workspace / temporary
    temporary_path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path.write_bytes(payload)
    artifact = register_artifact(
        database,
        case_workspace,
        case_id,
        task_key,
        attempt_id,
        temporary,
        final,
        kind,
        hashlib.sha256(payload).hexdigest(),
    )
    os.chmod(case_workspace / artifact["relative_path"], 0o444)
    return artifact


def _register_json(
    database: Path,
    case_workspace: Path,
    case_id: str,
    task_key: str,
    attempt_id: str,
    attempt_dir: str,
    filename: str,
    kind: str,
    value: dict,
) -> dict:
    payload = (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode()
    return _register_bytes(
        database,
        case_workspace,
        case_id,
        task_key,
        attempt_id,
        attempt_dir,
        filename,
        kind,
        payload,
    )


def _registered_artifact(
    database: Path,
    case_workspace: Path,
    case_id: str,
    relative_path: str,
    expected_sha256: str | None = None,
) -> dict:
    with closing(sqlite3.connect(database)) as connection:
        connection.row_factory = sqlite3.Row
        row = connection.execute(
            """
            SELECT task_key, attempt_id, relative_path, kind, sha256, size_bytes,
                   validation_status
            FROM artifacts WHERE case_id = ? AND relative_path = ?
            """,
            (case_id, relative_path),
        ).fetchone()
    if row is None or row["validation_status"] != "passed":
        raise M2Error(f"artifact is not registered and validated: {relative_path}")
    actual = sha256_file(secure_path(case_workspace, relative_path, must_exist=True))
    if actual != (row["sha256"], row["size_bytes"]):
        raise M2Error(f"artifact hash mismatch: {relative_path}")
    if expected_sha256 is not None and row["sha256"] != expected_sha256:
        raise M2Error(f"artifact selection hash mismatch: {relative_path}")
    return dict(row)


def _selection_json(
    database: Path,
    case_workspace: Path,
    case_id: str,
    task_key: str,
) -> tuple[dict, dict] | None:
    selection = current_selection(database, case_id, task_key)
    if selection is None:
        return None
    _registered_artifact(
        database,
        case_workspace,
        case_id,
        selection["artifact_path"],
        selection["artifact_sha256"],
    )
    try:
        value = json.loads((case_workspace / selection["artifact_path"]).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise M2Error(f"selected {task_key} result is unreadable") from error
    if not isinstance(value, dict):
        raise M2Error(f"selected {task_key} result must be an object")
    return selection, value


def _update_case(database: Path, case_id: str, status: str, phase: str) -> None:
    with transaction(database) as connection:
        connection.execute(
            "UPDATE cases SET status = ?, phase = ? WHERE case_id = ?",
            (status, phase, case_id),
        )


def _record_identity(
    database: Path,
    case_workspace: Path,
    case_id: str,
    requested_identifier: str,
    source: str,
    evidence: dict,
    route_snapshot: Mapping[str, object],
    execution_profile: str,
) -> None:
    attempt_id, attempt_dir = _start_attempt(
        database,
        case_workspace,
        case_id,
        "case-identity",
        "coordinator",
        route_snapshot,
    )
    result = {
        "schema_version": 1,
        "case_id": case_id,
        "requested_identifier": requested_identifier,
        "source": source,
        "publication_number": evidence.get("publication_number"),
        "application_number": evidence.get("application_number"),
        "evidence_ref": evidence["evidence_ref"],
        "execution_profile": execution_profile,
        "status": "confirmed",
    }
    artifact = _register_json(
        database,
        case_workspace,
        case_id,
        "case-identity",
        attempt_id,
        attempt_dir,
        "result.json",
        "identity_result",
        result,
    )
    terminate_attempt(database, case_id, "case-identity", attempt_id, "completed")
    select_attempt(
        database,
        case_workspace,
        case_id,
        "case-identity",
        attempt_id,
        artifact["relative_path"],
        artifact["sha256"],
        actor="coordinator",
        expected_role="coordinator",
    )


def create_case_from_identifier(
    workspace_root: Path,
    identifier: str,
    identity_sources: Mapping[str, Callable[[str], object]],
    *,
    execution_profile: str = "fixture",
    routes: Mapping[str, dict] | None = None,
) -> dict:
    _identifier_kind(identifier)
    route_snapshots = _execution_routes(execution_profile, routes)
    existing = resolve_case(workspace_root, identifier)
    if existing is not None:
        return case_status(workspace_root, identifier)
    if not identity_sources:
        return {
            "status": "blocked_configuration",
            "barrier": "identity_adapters_missing",
            "required_adapters": list(IDENTITY_SOURCES),
            "requested_identifier": identifier,
            "workspace_created": False,
        }
    tried = []
    for source in IDENTITY_SOURCES:
        resolver = identity_sources.get(source)
        if resolver is None:
            if execution_profile == "formal":
                return {
                    "status": "blocked_configuration",
                    "barrier": "identity_adapter_missing",
                    "required_adapter": source,
                    "requested_identifier": identifier,
                    "sources_tried": tried,
                    "workspace_created": False,
                }
            continue
        tried.append(source)
        evidence = resolver(identifier)
        if evidence is None or (isinstance(evidence, dict) and evidence.get("status") == "failed"):
            continue
        case_id, aliases = _identity_from_evidence(
            identifier, evidence, execution_profile=execution_profile
        )
        created = create_case(workspace_root, case_id, identifier, aliases)
        case_workspace = workspace_root / case_id
        with case_lock(case_workspace):
            _record_identity(
                case_workspace / "workflow.sqlite",
                case_workspace,
                case_id,
                identifier,
                source,
                evidence,
                route_snapshots["coordinator"],
                execution_profile,
            )
        return {**created, "confirmation_source": source}
    return {
        "status": "needs_pdf",
        "requested_identifier": identifier,
        "sources_tried": tried,
        "workspace_created": False,
    }


def _record_tool_start(
    database: Path,
    case_id: str,
    task_key: str,
    attempt_id: str,
    call_seq: int,
    source: str,
    *,
    execution_profile: str,
    args: dict | None = None,
) -> None:
    with transaction(database) as connection:
        connection.execute(
            """
            INSERT INTO tool_calls(
                case_id, task_key, attempt_id, call_seq, tool_call_id,
                tool_name, status, started_at, args_json
            ) VALUES (?, ?, ?, ?, ?, ?, 'running', ?, ?)
            """,
            (
                case_id,
                task_key,
                attempt_id,
                call_seq,
                f"{attempt_id}:{call_seq}",
                source,
                _now(),
                json.dumps(
                    {"case_id": case_id, "execution_profile": execution_profile, **(args or {})},
                    sort_keys=True,
                ),
            ),
        )


def _record_tool_end(
    database: Path,
    case_id: str,
    task_key: str,
    attempt_id: str,
    call_seq: int,
    response: object,
    *,
    validation_error: str | None = None,
    error_class: str | None = None,
) -> None:
    succeeded = (
        validation_error is None
        and isinstance(response, dict)
        and response.get("status") == "success"
    )
    summary = {
        "status": response.get("status") if succeeded else "failed",
        "error": validation_error or response.get("error"),
    } if isinstance(response, dict) else {"status": "failed", "error": "invalid response"}
    with transaction(database) as connection:
        connection.execute(
            """
            UPDATE tool_calls
            SET status = ?, finished_at = ?, result_summary_json = ?, error_class = ?
            WHERE case_id = ? AND task_key = ? AND attempt_id = ? AND call_seq = ?
            """,
            (
                "completed" if succeeded else "failed",
                _now(),
                json.dumps(summary, ensure_ascii=False, sort_keys=True),
                None
                if succeeded
                else error_class
                or ("fetch_validation_failed" if validation_error else "source_failed"),
                case_id,
                task_key,
                attempt_id,
                call_seq,
            ),
        )


def _record_tool_artifact(
    database: Path,
    case_id: str,
    task_key: str,
    attempt_id: str,
    call_seq: int,
    artifact: Mapping[str, object],
) -> None:
    with transaction(database) as connection:
        row = connection.execute(
            """
            SELECT result_summary_json FROM tool_calls
            WHERE case_id = ? AND task_key = ? AND attempt_id = ? AND call_seq = ?
              AND status = 'completed'
            """,
            (case_id, task_key, attempt_id, call_seq),
        ).fetchone()
        if row is None:
            return
        summary = json.loads(row[0])
        summary["size_bytes"] = int(artifact["size_bytes"])
        connection.execute(
            """
            UPDATE tool_calls
            SET result_summary_json = ?, artifact_path = ?, artifact_sha256 = ?
            WHERE case_id = ? AND task_key = ? AND attempt_id = ? AND call_seq = ?
              AND status = 'completed'
            """,
            (
                json.dumps(summary, ensure_ascii=False, sort_keys=True),
                artifact["relative_path"],
                artifact["sha256"],
                case_id,
                task_key,
                attempt_id,
                call_seq,
            ),
        )


def _record_model_start(
    database: Path,
    case_id: str,
    task_key: str,
    attempt_id: str,
    call_seq: int,
    route_snapshot: Mapping[str, object],
    prompt_sha256: str,
    *,
    candidate_position: int = 1,
) -> float:
    candidates = _route_candidates(route_snapshot)
    if candidate_position < 1 or candidate_position > len(candidates):
        raise M2Error("model candidate position is outside the route snapshot")
    candidate = candidates[candidate_position - 1]
    if candidate["compatibility_error"] is not None or candidate["model"] is None:
        raise M2Error("model candidate is technically incompatible")
    with transaction(database) as connection:
        connection.execute(
            """
            INSERT INTO model_calls(
                case_id, task_key, attempt_id, call_seq, provider, protocol, model,
                route_step, status, prompt_sha256, config_sha256, started_at,
                transport, candidate_position, reasoning_effort_requested,
                reasoning_effort_applied, effort_mode
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'running', ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                case_id,
                task_key,
                attempt_id,
                call_seq,
                candidate["provider"],
                candidate["protocol"],
                candidate["model"],
                "primary" if candidate_position == 1 else "fallback",
                prompt_sha256,
                route_snapshot["config_sha256"],
                _now(),
                candidate["transport"],
                candidate_position,
                candidate["reasoning_effort_requested"],
                candidate["reasoning_effort_applied"],
                candidate["effort_mode"],
            ),
        )
    return time.monotonic()


def _record_model_end(
    database: Path,
    case_id: str,
    task_key: str,
    attempt_id: str,
    call_seq: int,
    started: float,
    *,
    error_class: str | None = None,
) -> None:
    with transaction(database) as connection:
        connection.execute(
            """
            UPDATE model_calls
            SET status = ?, duration_ms = ?, error_class = ?, finished_at = ?
            WHERE case_id = ? AND task_key = ? AND attempt_id = ? AND call_seq = ?
            """,
            (
                "failed" if error_class else "completed",
                max(0, round((time.monotonic() - started) * 1000)),
                error_class,
                _now(),
                case_id,
                task_key,
                attempt_id,
                call_seq,
            ),
        )


def _runtime_candidate_pairs(
    route_snapshot: Mapping[str, object],
    runtime_candidates: Sequence[RuntimeCandidate],
) -> list[tuple[int, dict, RuntimeCandidate]]:
    public = _route_candidates(route_snapshot)
    if len(public) != len(runtime_candidates):
        raise M2Error("private model candidates do not match the frozen route")
    pairs = []
    for position, (snapshot, runtime) in enumerate(
        zip(public, runtime_candidates, strict=True), 1
    ):
        if runtime.config_sha256 != route_snapshot["config_sha256"] or (
            snapshot["provider"], snapshot["protocol"], snapshot["model_alias"],
            snapshot["model"], snapshot["reasoning_effort_requested"],
            snapshot["reasoning_effort_applied"], snapshot["effort_mode"],
            snapshot["transport"], snapshot["compatibility_error"],
        ) != (
            runtime.provider, runtime.protocol, runtime.model_alias, runtime.model,
            runtime.reasoning_effort_requested, runtime.reasoning_effort_applied,
            runtime.effort_mode, runtime.transport, runtime.compatibility_error,
        ):
            raise M2Error("private model candidates do not match the frozen route")
        pairs.append((position, snapshot, runtime))
    return pairs


def _record_model_configuration_failure(
    database: Path,
    case_id: str,
    task_key: str,
    attempt_id: str,
    route_snapshot: Mapping[str, object],
    prompt_sha256: str,
    candidate_position: int,
) -> None:
    candidate = _route_candidates(route_snapshot)[candidate_position - 1]
    timestamp = _now()
    with transaction(database) as connection:
        connection.execute(
            """
            INSERT INTO model_calls(
                case_id, task_key, attempt_id, call_seq, provider, protocol, model,
                route_step, status, prompt_sha256, config_sha256, started_at,
                duration_ms, error_class, finished_at, transport, candidate_position,
                reasoning_effort_requested, reasoning_effort_applied, effort_mode
            ) VALUES (?, ?, ?, 1, ?, ?, ?, ?, 'failed', ?, ?, ?, 0,
                      'model_configuration_failed', ?, ?, ?, ?, ?, ?)
            """,
            (
                case_id,
                task_key,
                attempt_id,
                candidate["provider"],
                candidate["protocol"],
                candidate["model"] or candidate["model_alias"],
                "primary" if candidate_position == 1 else "fallback",
                prompt_sha256,
                route_snapshot["config_sha256"],
                timestamp,
                timestamp,
                candidate["transport"],
                candidate_position,
                candidate["reasoning_effort_requested"],
                candidate["reasoning_effort_applied"],
                candidate["effort_mode"],
            ),
        )


def _record_model_attempt_failure(
    database: Path,
    case_id: str,
    task_key: str,
    attempt_id: str,
    route_snapshot: Mapping[str, object],
    prompt_sha256: str,
    candidate_position: int,
    error_class: str,
) -> None:
    with transaction(database) as connection:
        connection.execute(
            """
            UPDATE model_calls
            SET status = 'failed', duration_ms = COALESCE(duration_ms, 0),
                error_class = ?, finished_at = ?
            WHERE case_id = ? AND task_key = ? AND attempt_id = ? AND status = 'running'
            """,
            (error_class, _now(), case_id, task_key, attempt_id),
        )
        count = connection.execute(
            """
            SELECT count(*) FROM model_calls
            WHERE case_id = ? AND task_key = ? AND attempt_id = ?
            """,
            (case_id, task_key, attempt_id),
        ).fetchone()[0]
    if count == 0:
        if error_class == "model_configuration_failed":
            _record_model_configuration_failure(
                database,
                case_id,
                task_key,
                attempt_id,
                route_snapshot,
                prompt_sha256,
                candidate_position,
            )
            return
        started = _record_model_start(
            database,
            case_id,
            task_key,
            attempt_id,
            1,
            route_snapshot,
            prompt_sha256,
            candidate_position=candidate_position,
        )
        _record_model_end(
            database,
            case_id,
            task_key,
            attempt_id,
            1,
            started,
            error_class=error_class,
        )


def _invoke_candidate_model(
    database: Path,
    case_workspace: Path,
    case_id: str,
    task_key: str,
    role: str,
    route_snapshot: Mapping[str, object],
    prompt_sha256: str,
    context: dict,
    *,
    fixed_invoke: Callable[[dict], object] | None,
    runtime_candidates: Sequence[RuntimeCandidate] | None,
    factory: Callable[[object, Path], Callable[[dict], object]],
) -> tuple[object, str, str]:
    public = _route_candidates(route_snapshot)
    if fixed_invoke is not None:
        if public[0]["compatibility_error"] is not None:
            raise M2Error("model execution adapter is not configured")
        candidates = [(1, public[0], None)]
    elif runtime_candidates is not None:
        candidates = _runtime_candidate_pairs(route_snapshot, runtime_candidates)
    else:
        raise M2Error("model execution adapter is not configured")

    for position, candidate, runtime in candidates:
        attempt_id, attempt_dir = _start_attempt(
            database,
            case_workspace,
            case_id,
            task_key,
            role,
            route_snapshot,
            candidate_position=position,
        )
        attempt_context = {
            **context,
            "_candidate": candidate,
            "_candidate_position": position,
            "_database": database,
            "_attempt_id": attempt_id,
            "_attempt_dir": attempt_dir,
            "_route_snapshot": route_snapshot,
        }
        started = None
        try:
            invoke = fixed_invoke
            if invoke is None:
                try:
                    invoke = factory(build_model(runtime), case_workspace)
                except ModelTechnicalError:
                    raise
                except Exception:
                    raise ModelTechnicalError("model_construction_failed") from None
            if not getattr(invoke, "_records_model_calls", False):
                started = _record_model_start(
                    database,
                    case_id,
                    task_key,
                    attempt_id,
                    1,
                    route_snapshot,
                    prompt_sha256,
                    candidate_position=position,
                )
            value = invoke(attempt_context)
        except ModelTechnicalError as error:
            if started is not None:
                _record_model_end(
                    database,
                    case_id,
                    task_key,
                    attempt_id,
                    1,
                    started,
                    error_class=error.error_class,
                )
            _record_model_attempt_failure(
                database,
                case_id,
                task_key,
                attempt_id,
                route_snapshot,
                prompt_sha256,
                position,
                error.error_class,
            )
            terminate_attempt(
                database,
                case_id,
                task_key,
                attempt_id,
                "failed",
                error_class=error.error_class,
            )
            continue
        except _TaskInfoValidationError as error:
            _record_model_attempt_failure(
                database,
                case_id,
                task_key,
                attempt_id,
                route_snapshot,
                prompt_sha256,
                position,
                "task_info_validation_failed",
            )
            terminate_attempt(
                database,
                case_id,
                task_key,
                attempt_id,
                "failed",
                error_class="task_info_validation_failed",
            )
            raise M2Error(str(error)) from None
        except Exception:
            error_class = (
                "model_invocation_failed"
                if fixed_invoke is not None else "model_output_failed"
            )
            if started is not None:
                _record_model_end(
                    database,
                    case_id,
                    task_key,
                    attempt_id,
                    1,
                    started,
                    error_class=error_class,
                )
            _record_model_attempt_failure(
                database,
                case_id,
                task_key,
                attempt_id,
                route_snapshot,
                prompt_sha256,
                position,
                error_class,
            )
            terminate_attempt(
                database,
                case_id,
                task_key,
                attempt_id,
                "failed",
                error_class=(
                    {"feature": "feature_agent_failed", "task-info": "task_info_builder_failed"}
                    .get(task_key, error_class)
                    if fixed_invoke is not None else error_class
                ),
            )
            if fixed_invoke is not None:
                raise
            raise M2Error(f"{task_key} model returned no valid structured output") from None
        if started is not None:
            _record_model_end(
                database, case_id, task_key, attempt_id, 1, started
            )
        return value, attempt_id, attempt_dir
    raise M2Error(f"all {task_key} model candidates failed technically")


def _validate_fetch_response(
    case_id: str,
    aliases: set[str],
    source: str,
    response: object,
    execution_profile: str,
) -> dict:
    if not isinstance(response, dict) or response.get("status") != "success":
        raise M2Error("fetch source did not return success")
    publication = response.get("publication_number")
    application = response.get("application_number")
    observed = {value for value in (publication, application) if value is not None}
    if not observed or not observed <= aliases or case_id not in aliases:
        raise M2Error("target Fetch identity does not exactly match a registered case alias")
    for identifier in observed:
        _identifier_kind(identifier)
    if response.get("complete") is not True:
        raise M2Error("target Fetch fulltext is incomplete")
    fulltext = response.get("fulltext")
    if not isinstance(fulltext, str) or not fulltext.strip():
        raise M2Error("target Fetch returned no fulltext")
    if any(_normalized_text(identifier).upper() not in _normalized_text(fulltext).upper() for identifier in observed):
        raise M2Error("target Fetch fulltext does not contain its exact identifier")
    if not isinstance(response.get("evidence_ref"), str) or not response["evidence_ref"].strip():
        raise M2Error("target Fetch requires an evidence_ref")
    _validate_evidence_profile(response["evidence_ref"], execution_profile)

    source_format = response.get("source_format")
    if source == "google_patents_html":
        sections = response.get("sections")
        if source_format != "html" or not isinstance(sections, dict):
            raise M2Error("Google HTML Fetch requires complete structured sections")
        for name in ("abstract", "description", "claims"):
            section = sections.get(name)
            if not isinstance(section, str) or not section.strip():
                raise M2Error(f"Google HTML Fetch is missing {name}")
            if _normalized_text(section) not in _normalized_text(fulltext):
                raise M2Error(f"Google HTML fulltext does not continuously contain {name}")
        if execution_profile == "formal":
            parsed = urlsplit(response["evidence_ref"])
            if (
                parsed.hostname != "patents.google.com"
                or parsed.query
                or publication is None
                or parsed.path != f"/patent/{publication}/en"
            ):
                raise M2Error("Google HTML evidence_ref does not match publication_number")
    elif source_format != "pdf":
        raise M2Error("PDF Fetch sources must declare source_format=pdf")
    elif (
        not isinstance(response.get("raw_pdf"), bytes)
        or not response["raw_pdf"].startswith(b"%PDF-")
        or not isinstance(response.get("extracted_text"), str)
        or not response["extracted_text"].strip()
    ):
        raise M2Error("PDF Fetch requires immutable PDF bytes and extracted/OCR text")
    elif source == "google_patents_pdf" and execution_profile == "formal":
        parsed = urlsplit(response["evidence_ref"])
        if (
            parsed.hostname not in {"patents.google.com", "patentimages.storage.googleapis.com"}
            or parsed.query
            or publication is None
            or not parsed.path.endswith(f"/{publication}.pdf")
        ):
            raise M2Error("Google PDF evidence_ref does not match publication_number")
    return response


def _select_fetch_result(
    database: Path,
    case_workspace: Path,
    case_id: str,
    attempt_id: str,
    artifact: dict,
) -> None:
    result = json.loads((case_workspace / artifact["relative_path"]).read_text(encoding="utf-8"))
    current = _selection_json(database, case_workspace, case_id, "target-fetch")
    changed = current is not None and (
        current[1].get("fulltext_path"), current[1].get("fulltext_sha256")
    ) != (result.get("fulltext_path"), result.get("fulltext_sha256"))
    if changed and current_selection(database, case_id, "feature") is not None:
        clear_selection(database, case_id, "feature", actor="coordinator")
    terminate_attempt(database, case_id, "target-fetch", attempt_id, "completed")
    select_attempt(
        database,
        case_workspace,
        case_id,
        "target-fetch",
        attempt_id,
        artifact["relative_path"],
        artifact["sha256"],
        actor="coordinator",
        expected_role="fetch",
    )
    _update_case(database, case_id, "active", "target_fetched")


def _selected_target(
    database: Path,
    case_workspace: Path,
    case_id: str,
) -> tuple[dict, str] | None:
    selected = _selection_json(database, case_workspace, case_id, "target-fetch")
    if selected is None:
        return None
    selection, result = selected
    if (
        result.get("case_id") != case_id
        or result.get("attempt_id") != selection["attempt_id"]
        or result.get("status") != "success"
    ):
        raise M2Error("selected target Fetch result is invalid")
    fulltext_path = result.get("fulltext_path")
    fulltext_sha256 = result.get("fulltext_sha256")
    if not isinstance(fulltext_path, str) or not isinstance(fulltext_sha256, str):
        raise M2Error("selected target fulltext pointer is missing")
    _registered_artifact(database, case_workspace, case_id, fulltext_path, fulltext_sha256)
    try:
        fulltext = (case_workspace / fulltext_path).read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        raise M2Error("selected target fulltext is unreadable") from error
    if not fulltext.strip():
        raise M2Error("selected target fulltext is empty")
    observed = {
        value
        for value in (result.get("publication_number"), result.get("application_number"))
        if value is not None
    }
    if not observed or not observed <= _aliases(database, case_id):
        raise M2Error("selected target fulltext identity is not a registered alias")
    return result, fulltext


def _reuse_fetch(
    database: Path,
    case_workspace: Path,
    case_id: str,
    source_attempt_id: str,
    source_result: dict,
    route_snapshot: Mapping[str, object],
    execution_profile: str,
) -> dict:
    _selected_target_from_result(database, case_workspace, case_id, source_result)
    attempt_id, attempt_dir = _start_attempt(
        database,
        case_workspace,
        case_id,
        "target-fetch",
        "fetch",
        route_snapshot,
        execution_mode="reuse",
        source_attempt_id=source_attempt_id,
    )
    result = {
        **source_result,
        "attempt_id": attempt_id,
        "execution_mode": "reuse",
        "source_attempt_id": source_attempt_id,
        "source": "same_case_verified_artifact",
        "execution_profile": execution_profile,
    }
    artifact = _register_json(
        database,
        case_workspace,
        case_id,
        "target-fetch",
        attempt_id,
        attempt_dir,
        "result.json",
        "fetch_result",
        result,
    )
    _select_fetch_result(database, case_workspace, case_id, attempt_id, artifact)
    return {"status": "target_fetch_selected", "attempt_id": attempt_id, "execution_mode": "reuse"}


def _selected_target_from_result(
    database: Path,
    case_workspace: Path,
    case_id: str,
    result: dict,
) -> None:
    if result.get("case_id") != case_id or result.get("status") != "success":
        raise M2Error("reused target Fetch result is invalid")
    path = result.get("fulltext_path")
    sha256 = result.get("fulltext_sha256")
    if not isinstance(path, str) or not isinstance(sha256, str):
        raise M2Error("reused target fulltext pointer is missing")
    _registered_artifact(database, case_workspace, case_id, path, sha256)


def _latest_valid_fetch(
    database: Path,
    case_workspace: Path,
    case_id: str,
    execution_profile: str,
) -> tuple[str, dict] | None:
    with closing(sqlite3.connect(database)) as connection:
        rows = connection.execute(
            """
            SELECT a.attempt_id, f.relative_path
            FROM attempts AS a
            JOIN artifacts AS f USING(case_id, task_key, attempt_id)
            WHERE a.case_id = ? AND a.task_key = 'target-fetch'
              AND a.status = 'completed' AND f.kind = 'fetch_result'
            ORDER BY a.started_at DESC
            """,
            (case_id,),
        ).fetchall()
    for attempt_id, path in rows:
        try:
            result = json.loads((case_workspace / path).read_text(encoding="utf-8"))
            if result.get("execution_profile") != execution_profile:
                continue
            _selected_target_from_result(database, case_workspace, case_id, result)
            return attempt_id, result
        except (M2Error, OSError, UnicodeError, json.JSONDecodeError):
            continue
    return None


def _online_fetch_history(
    database: Path,
    case_id: str,
) -> tuple[set[str], dict[str, dict], bool]:
    with closing(sqlite3.connect(database)) as connection:
        exhausted = connection.execute(
            """
            SELECT 1 FROM attempts
            WHERE case_id = ? AND task_key = 'target-fetch'
              AND status = 'failed' AND error_class = 'sources_exhausted'
            LIMIT 1
            """,
            (case_id,),
        ).fetchone() is not None
        rows = connection.execute(
            """
            SELECT tool_name, status, result_summary_json, error_class
            FROM tool_calls
            WHERE case_id = ? AND task_key = 'target-fetch'
            ORDER BY started_at, attempt_id, call_seq
            """,
            (case_id,),
        ).fetchall()
    called = set()
    receipts = {}
    for source, status, summary_json, error_class in rows:
        if source not in TARGET_FETCH_SOURCES:
            continue
        called.add(source)
        if source in receipts:
            continue
        try:
            summary = json.loads(summary_json) if summary_json else {}
        except json.JSONDecodeError:
            summary = {}
        receipt = {
            "source": source,
            "status": summary.get("status") or status,
        }
        error = summary.get("error") or error_class
        if error:
            receipt["error"] = error
        receipts[source] = receipt
    return called, receipts, exhausted


def _run_online_fetch(
    database: Path,
    case_workspace: Path,
    case_id: str,
    fetch_sources: Mapping[str, Callable[[dict], object]],
    route_snapshot: Mapping[str, object],
    execution_profile: str,
) -> dict:
    reusable = _latest_valid_fetch(
        database, case_workspace, case_id, execution_profile
    )
    if reusable is not None:
        return _reuse_fetch(
            database,
            case_workspace,
            case_id,
            *reusable,
            route_snapshot,
            execution_profile,
        )
    called_sources, receipts, exhausted = _online_fetch_history(database, case_id)
    if exhausted:
        _update_case(database, case_id, "waiting_user", "awaiting_target_pdf")
        return {"status": "waiting_user_pdf", "reason": "online_fetch_not_repeated"}

    attempt_id, attempt_dir = _start_attempt(
        database,
        case_workspace,
        case_id,
        "target-fetch",
        "fetch",
        route_snapshot,
    )
    aliases = _aliases(database, case_id)
    call_seq = 0
    for source in TARGET_FETCH_SOURCES:
        if source in called_sources:
            continue
        if source == "epo_fulltext" and case_id.startswith("CN"):
            receipts[source] = {
                "source": source,
                "status": "skipped",
                "reason": "cn_not_supported",
            }
            continue
        fetch = fetch_sources.get(source)
        if fetch is None:
            if execution_profile == "formal":
                _register_json(
                    database,
                    case_workspace,
                    case_id,
                    "target-fetch",
                    attempt_id,
                    attempt_dir,
                    "result.json",
                    "fetch_result",
                    {
                        "schema_version": 1,
                        "case_id": case_id,
                        "task_key": "target-fetch",
                        "attempt_id": attempt_id,
                        "status": "blocked_configuration",
                        "execution_mode": "run",
                        "execution_profile": execution_profile,
                        "required_adapter": source,
                        "receipts": [
                            receipts[name]
                            for name in TARGET_FETCH_SOURCES
                            if name in receipts
                        ],
                    },
                )
                terminate_attempt(
                    database,
                    case_id,
                    "target-fetch",
                    attempt_id,
                    "failed",
                    error_class="adapter_unavailable",
                )
                _update_case(database, case_id, "active", "blocked_adapter")
                return {
                    "status": "blocked_configuration",
                    "barrier": "fetch_adapter_missing",
                    "required_adapter": source,
                }
            receipts[source] = {
                "source": source,
                "status": "failed",
                "error": "adapter_unavailable",
            }
            continue
        call_seq += 1
        _record_tool_start(
            database,
            case_id,
            "target-fetch",
            attempt_id,
            call_seq,
            source,
            execution_profile=execution_profile,
            args={"aliases": sorted(aliases)},
        )
        try:
            response = fetch({"case_id": case_id, "aliases": sorted(aliases), "source": source})
        except Exception as error:
            response = {"status": "failed", "error": f"{type(error).__name__}: {error}"}
        receipt = {
            "source": source,
            "status": response.get("status") if isinstance(response, dict) else "failed",
            "error": response.get("error") if isinstance(response, dict) else "invalid response",
        }
        receipts[source] = receipt
        if not isinstance(response, dict) or response.get("status") != "success":
            _record_tool_end(
                database, case_id, "target-fetch", attempt_id, call_seq, response
            )
            continue
        try:
            response = _validate_fetch_response(
                case_id, aliases, source, response, execution_profile
            )
        except M2Error as error:
            receipt.update(status="failed", error=str(error))
            _record_tool_end(
                database,
                case_id,
                "target-fetch",
                attempt_id,
                call_seq,
                response,
                validation_error=str(error),
            )
            continue
        _record_tool_end(database, case_id, "target-fetch", attempt_id, call_seq, response)

        original = None
        raw_pdf = response.get("raw_pdf")
        if raw_pdf is not None:
            if not isinstance(raw_pdf, bytes) or not raw_pdf.startswith(b"%PDF-"):
                receipt.update(status="failed", error="invalid PDF payload")
                continue
            original = _register_bytes(
                database, case_workspace, case_id, "target-fetch", attempt_id,
                attempt_dir, "inputs/original.pdf", "original_pdf", raw_pdf,
            )
        extracted = None
        if isinstance(response.get("extracted_text"), str):
            extracted = _register_bytes(
                database, case_workspace, case_id, "target-fetch", attempt_id,
                attempt_dir, "extracted_text.md", "extracted_text", response["extracted_text"].encode(),
            )
        fulltext = _register_bytes(
            database, case_workspace, case_id, "target-fetch", attempt_id,
            attempt_dir, "fulltext.md", "target_fulltext", response["fulltext"].encode(),
        )
        _record_tool_artifact(
            database, case_id, "target-fetch", attempt_id, call_seq, fulltext
        )
        result = {
            "schema_version": 1,
            "case_id": case_id,
            "task_key": "target-fetch",
            "attempt_id": attempt_id,
            "status": "success",
            "execution_mode": "run",
            "execution_profile": execution_profile,
            "source": source,
            "source_format": response["source_format"],
            "evidence_ref": response["evidence_ref"],
            "publication_number": response.get("publication_number"),
            "application_number": response.get("application_number"),
            "original_pdf_path": original["relative_path"] if original else None,
            "original_pdf_sha256": original["sha256"] if original else None,
            "extracted_text_path": extracted["relative_path"] if extracted else None,
            "extracted_text_sha256": extracted["sha256"] if extracted else None,
            "fulltext_path": fulltext["relative_path"],
            "fulltext_sha256": fulltext["sha256"],
            "receipts": [
                receipts[name] for name in TARGET_FETCH_SOURCES if name in receipts
            ],
        }
        artifact = _register_json(
            database, case_workspace, case_id, "target-fetch", attempt_id,
            attempt_dir, "result.json", "fetch_result", result,
        )
        _select_fetch_result(database, case_workspace, case_id, attempt_id, artifact)
        return {"status": "target_fetch_selected", "attempt_id": attempt_id}

    result = {
        "schema_version": 1,
        "case_id": case_id,
        "task_key": "target-fetch",
        "attempt_id": attempt_id,
        "status": "needs_pdf",
        "execution_mode": "run",
        "execution_profile": execution_profile,
        "receipts": [receipts[name] for name in TARGET_FETCH_SOURCES if name in receipts],
    }
    _register_json(
        database, case_workspace, case_id, "target-fetch", attempt_id,
        attempt_dir, "result.json", "fetch_result", result,
    )
    terminate_attempt(
        database, case_id, "target-fetch", attempt_id, "failed", error_class="sources_exhausted"
    )
    _update_case(database, case_id, "waiting_user", "awaiting_target_pdf")
    return {"status": "waiting_user_pdf", "attempt_id": attempt_id}


def _validate_pdf(path: Path) -> tuple[str, int]:
    if path.is_symlink() or not path.is_file():
        raise M2Error("PDF input must be a regular non-symlink file")
    sha256, size = sha256_file(path)
    if size < 8 or not path.read_bytes()[:5] == b"%PDF-":
        raise M2Error("input file is not a PDF")
    return sha256, size


@contextmanager
def _pdf_snapshot(pdf_path: Path):
    path = Path(pdf_path)
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise M2Error("PDF input must be a regular non-symlink file")
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except M2Error:
        raise
    except OSError as error:
        raise M2Error("PDF input must be a regular non-symlink file") from error
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise M2Error("PDF input must be a regular non-symlink file")
        with tempfile.TemporaryDirectory(prefix="patent-pdf-input-") as directory:
            snapshot = Path(directory) / "original.pdf"
            with os.fdopen(descriptor, "rb", closefd=False) as source, snapshot.open("xb") as target:
                shutil.copyfileobj(source, target)
            os.chmod(snapshot, 0o444)
            _validate_pdf(snapshot)
            yield snapshot
    finally:
        os.close(descriptor)


def _existing_pdf_result(
    database: Path,
    case_workspace: Path,
    case_id: str,
    pdf_sha256: str,
    execution_profile: str,
) -> tuple[str, dict] | None:
    with closing(sqlite3.connect(database)) as connection:
        rows = connection.execute(
            """
            SELECT a.attempt_id, r.relative_path
            FROM attempts AS a
            JOIN artifacts AS p USING(case_id, task_key, attempt_id)
            JOIN artifacts AS r USING(case_id, task_key, attempt_id)
            WHERE a.case_id = ? AND a.task_key = 'target-fetch'
              AND a.status = 'completed' AND p.kind = 'original_pdf' AND p.sha256 = ?
              AND r.kind = 'fetch_result'
            ORDER BY a.started_at DESC
            """,
            (case_id, pdf_sha256),
        ).fetchall()
    for attempt_id, path in rows:
        try:
            result = json.loads((case_workspace / path).read_text(encoding="utf-8"))
            if result.get("execution_profile") != execution_profile:
                continue
            _selected_target_from_result(database, case_workspace, case_id, result)
            return attempt_id, result
        except (M2Error, OSError, UnicodeError, json.JSONDecodeError):
            continue
    return None


def _ingest_pdf(
    database: Path,
    case_workspace: Path,
    case_id: str,
    pdf_path: Path,
    pdf_processor: Callable[[Path], object],
    route_snapshot: Mapping[str, object],
    execution_profile: str,
    *,
    processed: object | None = None,
) -> dict:
    pdf_sha256, _ = _validate_pdf(pdf_path)
    reusable = _existing_pdf_result(
        database, case_workspace, case_id, pdf_sha256, execution_profile
    )
    if reusable is not None:
        return _reuse_fetch(
            database,
            case_workspace,
            case_id,
            *reusable,
            route_snapshot,
            execution_profile,
        )

    attempt_id, attempt_dir = _start_attempt(
        database,
        case_workspace,
        case_id,
        "target-fetch",
        "fetch",
        route_snapshot,
    )
    original = _register_bytes(
        database,
        case_workspace,
        case_id,
        "target-fetch",
        attempt_id,
        attempt_dir,
        "inputs/original.pdf",
        "original_pdf",
        pdf_path.read_bytes(),
    )
    _record_tool_start(
        database,
        case_id,
        "target-fetch",
        attempt_id,
        1,
        "pdf_processor",
        execution_profile=execution_profile,
        args={"input_sha256": pdf_sha256},
    )
    try:
        result_value = pdf_processor(pdf_path) if processed is None else processed
        if not isinstance(result_value, dict):
            raise M2Error("PDF processor must return one structured result")
        extracted_text = result_value.get("extracted_text")
        fulltext = result_value.get("fulltext")
        if not isinstance(extracted_text, str) or not extracted_text.strip():
            raise M2Error("PDF processor returned no text extraction/OCR artifact")
        if not isinstance(fulltext, str) or not fulltext.strip():
            raise M2Error("PDF processor returned no normalized fulltext")
        canonical, identifiers = _identity_from_evidence(
            case_id if case_id in {
                result_value.get("publication_number"), result_value.get("application_number")
            } else next(iter(_aliases(database, case_id))),
            result_value,
            extracted_text=extracted_text,
            execution_profile=execution_profile,
        )
        del canonical
        if not set(identifiers) <= _aliases(database, case_id):
            raise M2Error("PDF identity does not exactly match registered case aliases")
    except Exception as error:
        _record_tool_end(
            database,
            case_id,
            "target-fetch",
            attempt_id,
            1,
            {"status": "failed", "error": type(error).__name__},
        )
        _register_json(
            database,
            case_workspace,
            case_id,
            "target-fetch",
            attempt_id,
            attempt_dir,
            "result.json",
            "fetch_result",
            {
                "schema_version": 1,
                "case_id": case_id,
                "task_key": "target-fetch",
                "attempt_id": attempt_id,
                "status": "failed",
                "execution_mode": "run",
                "execution_profile": execution_profile,
                "source": "user_pdf",
                "original_pdf_path": original["relative_path"],
                "original_pdf_sha256": original["sha256"],
                "error": f"{type(error).__name__}: {error}",
            },
        )
        terminate_attempt(
            database, case_id, "target-fetch", attempt_id, "failed", error_class="invalid_pdf_result"
        )
        raise

    extracted = _register_bytes(
        database, case_workspace, case_id, "target-fetch", attempt_id,
        attempt_dir, "extracted_text.md", "extracted_text", extracted_text.encode(),
    )
    normalized = _register_bytes(
        database, case_workspace, case_id, "target-fetch", attempt_id,
        attempt_dir, "fulltext.md", "target_fulltext", fulltext.encode(),
    )
    _record_tool_end(
        database,
        case_id,
        "target-fetch",
        attempt_id,
        1,
        {"status": "success"},
    )
    _record_tool_artifact(
        database, case_id, "target-fetch", attempt_id, 1, normalized
    )
    result = {
        "schema_version": 1,
        "case_id": case_id,
        "task_key": "target-fetch",
        "attempt_id": attempt_id,
        "status": "success",
        "execution_mode": "run",
        "execution_profile": execution_profile,
        "source": "user_pdf",
        "source_format": "pdf",
        "method": result_value.get("method", "local_pdf_text_or_ocr"),
        "publication_number": result_value.get("publication_number"),
        "application_number": result_value.get("application_number"),
        "original_pdf_path": original["relative_path"],
        "original_pdf_sha256": original["sha256"],
        "extracted_text_path": extracted["relative_path"],
        "extracted_text_sha256": extracted["sha256"],
        "fulltext_path": normalized["relative_path"],
        "fulltext_sha256": normalized["sha256"],
        "receipts": [{"source": "local_pdf", "status": "success"}],
    }
    artifact = _register_json(
        database, case_workspace, case_id, "target-fetch", attempt_id,
        attempt_dir, "result.json", "fetch_result", result,
    )
    _select_fetch_result(database, case_workspace, case_id, attempt_id, artifact)
    return {"status": "target_fetch_selected", "attempt_id": attempt_id, "execution_mode": "run"}


def create_case_from_pdf(
    workspace_root: Path,
    identifier: str,
    pdf_path: Path,
    pdf_processor: Callable[[Path], object],
    *,
    execution_profile: str = "fixture",
    routes: Mapping[str, dict] | None = None,
) -> dict:
    _identifier_kind(identifier)
    route_snapshots = _execution_routes(execution_profile, routes)
    with _pdf_snapshot(pdf_path) as temporary_pdf:
        existing = resolve_case(workspace_root, identifier)
        if existing is not None:
            case_id, case_workspace = existing
            with case_lock(case_workspace):
                fetch = _ingest_pdf(
                    case_workspace / "workflow.sqlite",
                    case_workspace,
                    case_id,
                    temporary_pdf,
                    pdf_processor,
                    route_snapshots["fetch"],
                    execution_profile,
                )
            return {
                **case_status(workspace_root, identifier),
                "target_fetch_status": fetch["status"],
            }
        root = _workspace_root(workspace_root)
        with tempfile.TemporaryDirectory(
            prefix=".bootstrap-", dir=root
        ) as staging_directory:
            processed = pdf_processor(temporary_pdf)
            if not isinstance(processed, dict):
                raise M2Error("PDF bootstrap processor must return one structured result")
            extracted = processed.get("extracted_text")
            if not isinstance(extracted, str) or not extracted.strip():
                raise M2Error("PDF bootstrap produced no text extraction/OCR artifact")
            if not isinstance(processed.get("fulltext"), str) or not processed["fulltext"].strip():
                raise M2Error("PDF bootstrap produced no normalized fulltext")
            case_id, aliases = _identity_from_evidence(
                identifier,
                processed,
                extracted_text=extracted,
                execution_profile=execution_profile,
            )
            staging_root = Path(staging_directory)
            create_case(staging_root, case_id, identifier, aliases)
            case_workspace = staging_root / case_id
            with case_lock(case_workspace):
                fetch = _ingest_pdf(
                    case_workspace / "workflow.sqlite",
                    case_workspace,
                    case_id,
                    temporary_pdf,
                    pdf_processor,
                    route_snapshots["fetch"],
                    execution_profile,
                    processed=processed,
                )
            with _advisory_lock(root / ".case-registration.lock", nonblocking=False):
                if any(resolve_case(root, value) is not None for value in aliases):
                    raise M2Error("PDF identifiers were registered by another case during bootstrap")
                formal_workspace = root / case_id
                if formal_workspace.exists():
                    raise M2Error(f"case workspace already exists: {case_id}")
                os.replace(case_workspace, formal_workspace)
    return {**case_status(root, case_id), "target_fetch_status": fetch["status"]}


def provide_pdf(
    workspace_root: Path,
    identifier: str,
    pdf_path: Path,
    pdf_processor: Callable[[Path], object],
    *,
    execution_profile: str = "fixture",
    routes: Mapping[str, dict] | None = None,
) -> dict:
    route_snapshots = _execution_routes(execution_profile, routes)
    with _pdf_snapshot(pdf_path) as snapshot:
        case_id, case_workspace, database = _case_paths(workspace_root, identifier)
        with case_lock(case_workspace):
            return _ingest_pdf(
                database,
                case_workspace,
                case_id,
                snapshot,
                pdf_processor,
                route_snapshots["fetch"],
                execution_profile,
            )


def _date(value: object, field: str, *, nullable: bool = False) -> str | None:
    if value is None and nullable:
        return None
    if not isinstance(value, str) or not re.fullmatch(r"\d{8}", value):
        raise M2Error(f"{field} must be YYYYMMDD")
    try:
        datetime.strptime(value, "%Y%m%d")
    except ValueError as error:
        raise M2Error(f"{field} is not a real date") from error
    return value


def _string_list(value: object, field: str, *, allow_empty: bool = True) -> list[str]:
    if not isinstance(value, list) or (not allow_empty and not value):
        raise M2Error(f"{field} must be a {'non-empty ' if not allow_empty else ''}list")
    if any(not isinstance(item, str) or not item.strip() for item in value):
        raise M2Error(f"{field} must contain non-empty strings")
    if len(value) != len(set(value)):
        raise M2Error(f"{field} must not contain duplicates")
    return value


def validate_task_info(
    case_id: str,
    aliases: set[str],
    value: object,
    selected_fulltext: str,
) -> TaskInfoSchema:
    required = {
        "schema_version", "case_id", "publication_number", "application_number",
        "patent_title", "abstract", "ipc_classifications", "applicants", "applicant_type",
        "claims", "priority_dates", "filing_date", "publication_date",
        "prior_art_cutoff_date",
    }
    if not isinstance(value, dict) or set(value) != required:
        raise M2Error("TaskInfoSchema fields do not exactly match schema_version 1")
    if value["schema_version"] != 1 or value["case_id"] != case_id:
        raise M2Error("TaskInfoSchema identity mismatch")
    publication = value["publication_number"]
    application = value["application_number"]
    if publication is not None and (
        not isinstance(publication, str)
        or _identifier_kind(publication) != "publication"
        or publication not in aliases
    ):
        raise M2Error("TaskInfoSchema publication_number is not a registered alias")
    if (
        not isinstance(application, str)
        or _identifier_kind(application) != "application"
        or application not in aliases
    ):
        raise M2Error("TaskInfoSchema application_number is not a registered alias")
    for field in ("patent_title", "abstract"):
        if not isinstance(value[field], str) or not value[field].strip():
            raise M2Error(f"TaskInfoSchema {field} must be non-empty")
    _string_list(value["ipc_classifications"], "ipc_classifications")
    _string_list(value["applicants"], "applicants", allow_empty=False)
    if value["applicant_type"] not in APPLICANT_TYPES:
        raise M2Error("TaskInfoSchema applicant_type is invalid")

    claims = value["claims"]
    if not isinstance(claims, list) or not claims:
        raise M2Error("TaskInfoSchema claims must be non-empty")
    previous = 0
    normalized_fulltext = _normalized_text(selected_fulltext)
    for claim in claims:
        if not isinstance(claim, dict) or set(claim) != {"claim_number", "text"}:
            raise M2Error("each claim must contain only claim_number and text")
        number = claim["claim_number"]
        text = claim["text"]
        if not isinstance(number, int) or isinstance(number, bool) or number <= previous:
            raise M2Error("claim numbers must be unique and strictly increasing")
        if not isinstance(text, str) or not text.strip():
            raise M2Error("claim text must be non-empty")
        if _normalized_text(text) not in normalized_fulltext:
            raise M2Error(f"claim {number} is not a continuous match in selected target fulltext")
        previous = number

    priority_dates = _string_list(value["priority_dates"], "priority_dates")
    for priority in priority_dates:
        _date(priority, "priority_dates")
    filing_date = _date(value["filing_date"], "filing_date")
    _date(value["publication_date"], "publication_date", nullable=True)
    cutoff = min(priority_dates) if priority_dates else filing_date
    if value["prior_art_cutoff_date"] != cutoff:
        raise M2Error("prior_art_cutoff_date must equal earliest priority_date, otherwise filing_date")
    return json.loads(json.dumps(value, ensure_ascii=False))


def _read_agent_file(
    case_workspace: Path,
    context: Mapping[str, object],
    task_key: str,
    call_seq: int,
    relative_path: str,
) -> str:
    telemetry = context.get("_database") is not None
    if telemetry:
        _record_tool_start(
            context["_database"],
            context["case_id"],
            task_key,
            context["_attempt_id"],
            call_seq,
            "read_file",
            execution_profile=context["execution_profile"],
            args={"relative_path": relative_path},
        )
    try:
        path = secure_path(case_workspace, relative_path, must_exist=True)
        if not path.is_file():
            raise M2Error(f"{task_key} read_file requires a regular file")
        text = path.read_text(encoding="utf-8")
    except Exception:
        if telemetry:
            _record_tool_end(
                context["_database"],
                context["case_id"],
                task_key,
                context["_attempt_id"],
                call_seq,
                {"status": "failed", "error": "read_failed"},
                error_class="artifact_read_failed",
            )
        raise
    if telemetry:
        sha256, size = sha256_file(path)
        _record_tool_end(
            context["_database"],
            context["case_id"],
            task_key,
            context["_attempt_id"],
            call_seq,
            {"status": "success"},
        )
        _record_tool_artifact(
            context["_database"],
            context["case_id"],
            task_key,
            context["_attempt_id"],
            call_seq,
            {"relative_path": relative_path, "sha256": sha256, "size_bytes": size},
        )
    return text


def _model_callbacks(context: Mapping[str, object], task_key: str, prompt_sha256: str) -> list:
    if context.get("_database") is None:
        return []
    from langchain_core.callbacks import BaseCallbackHandler

    class Telemetry(BaseCallbackHandler):
        def __init__(self) -> None:
            self.call_seq = 0
            self.started = {}

        def on_chat_model_start(self, _serialized, _messages, *, run_id, **_kwargs):
            self.call_seq += 1
            self.started[run_id] = (
                self.call_seq,
                _record_model_start(
                    context["_database"],
                    context["case_id"],
                    task_key,
                    context["_attempt_id"],
                    self.call_seq,
                    context["_route_snapshot"],
                    prompt_sha256,
                    candidate_position=context["_candidate_position"],
                ),
            )

        def on_llm_end(self, _response, *, run_id, **_kwargs):
            call = self.started.pop(run_id, None)
            if call is not None:
                _record_model_end(
                    context["_database"],
                    context["case_id"],
                    task_key,
                    context["_attempt_id"],
                    *call,
                )

        def on_llm_error(self, error, *, run_id, **_kwargs):
            call = self.started.pop(run_id, None)
            if call is not None:
                _record_model_end(
                    context["_database"],
                    context["case_id"],
                    task_key,
                    context["_attempt_id"],
                    *call,
                    error_class=technical_error_class(error) or "model_invocation_failed",
                )

    return [Telemetry()]


def create_langchain_task_info_builder(
    model: object, case_workspace: Path
) -> Callable[[dict], object]:
    from langchain.agents import create_agent
    import langsmith as ls

    active_context: dict = {}
    tool_call_seq = 0
    validation_seq = 0

    def read_file(relative_path: str) -> str:
        """Read one UTF-8 text artifact from this case workspace."""
        nonlocal tool_call_seq
        tool_call_seq += 1
        return _read_agent_file(
            case_workspace,
            active_context,
            "task-info",
            tool_call_seq,
            relative_path,
        )

    graph = create_agent(
        model=model,
        tools=[read_file],
        system_prompt=TASK_INFO_PROMPT,
        response_format=ToolStrategy(TaskInfoSchema, handle_errors=False),
        checkpointer=False,
        store=None,
        name="task-info",
    )

    def invoke(context: dict) -> object:
        nonlocal active_context, tool_call_seq, validation_seq
        active_context = context
        tool_call_seq = 0
        validation_seq = 0
        message = {
            key: context[key]
            for key in (
                "case_id", "aliases", "target_fetch_result",
                "target_fulltext_path", "target_fulltext_sha256",
            )
        }
        callbacks = _model_callbacks(context, "task-info", TASK_INFO_PROMPT_HASH)
        with ls.tracing_context(enabled=False):
            for repair in range(2):
                payload = {
                    "messages": [{"role": "user", "content": json.dumps(message)}]
                }
                try:
                    result = invoke_model(
                        lambda: graph.invoke(payload, {"callbacks": callbacks})
                        if callbacks else graph.invoke(payload)
                    )
                    break
                except StructuredOutputValidationError as error:
                    validation_seq += 1
                    source = error.source
                    while source is not None and not hasattr(source, "errors"):
                        source = source.__cause__
                    fields = sorted({
                        ".".join(map(str, item["loc"]))
                        for item in (
                            source.errors(
                                include_url=False,
                                include_context=False,
                                include_input=False,
                            )
                            if source is not None else []
                        )
                    }) or ["unknown"]
                    feedback = (
                        f"TaskInfoSchema validation failed for field(s): {', '.join(fields)}. "
                        "applicant_type must be one lowercase string exactly equal to one of: "
                        "university, research_institute, enterprise, individual, unknown. "
                        "Dates must be 8-digit YYYYMMDD strings; each claim must contain only "
                        "integer claim_number and string text. Return one corrected object only."
                    )
                    raw = json.dumps(
                        error.ai_message.tool_calls,
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                        default=str,
                    ).encode()
                    _register_json(
                        context["_database"],
                        case_workspace,
                        context["case_id"],
                        "task-info",
                        context["_attempt_id"],
                        context["_attempt_dir"],
                        f"validation_feedback_{validation_seq:03d}.json",
                        "validation_summary",
                        {
                            "schema_version": 1,
                            "status": "rejected",
                            "error_class": "task_info_schema_validation_failed",
                            "fields": fields,
                            "feedback": feedback,
                            "output_sha256": hashlib.sha256(raw).hexdigest(),
                        },
                    )
                    if repair:
                        raise _TaskInfoValidationError(
                            "TaskInfoSchema repair remained invalid"
                        ) from None
                    message["validation_feedback"] = feedback
        if not isinstance(result, dict) or "structured_response" not in result:
            raise M2Error("TaskInfo Agent returned no structured_response")
        return result["structured_response"]

    invoke._records_model_calls = True
    return invoke


def _materialize_task_info(
    database: Path,
    case_workspace: Path,
    case_id: str,
    task_info_builder: Callable[[dict], object] | None,
    route_snapshot: Mapping[str, object],
    execution_profile: str,
    runtime_candidates: Sequence[RuntimeCandidate] | None = None,
) -> dict | None:
    target = _selected_target(database, case_workspace, case_id)
    if target is None:
        raise M2Error("selected target fulltext is required before TaskInfo")
    fetch_result, fulltext = target
    aliases = _aliases(database, case_id)
    existing = _selection_json(database, case_workspace, case_id, "task-info")
    if existing is not None:
        selection, value = existing
        validated = validate_task_info(case_id, aliases, value, fulltext)
        root = case_workspace / "task_info.json"
        if not root.is_file() or sha256_file(root)[0] != selection["artifact_sha256"]:
            raise M2Error("materialized task_info.json does not match selected TaskInfo")
        return validated
    if task_info_builder is None and runtime_candidates is None:
        return None
    value, attempt_id, attempt_dir = _invoke_candidate_model(
        database,
        case_workspace,
        case_id,
        "task-info",
        "coordinator",
        route_snapshot,
        TASK_INFO_PROMPT_HASH,
        {
            "case_id": case_id,
            "workspace": str(case_workspace),
            "aliases": sorted(aliases),
            "target_fetch_result": fetch_result,
            "target_fulltext_path": fetch_result["fulltext_path"],
            "target_fulltext_sha256": fetch_result["fulltext_sha256"],
            "execution_profile": execution_profile,
        },
        fixed_invoke=task_info_builder,
        runtime_candidates=runtime_candidates,
        factory=create_langchain_task_info_builder,
    )
    try:
        validated = validate_task_info(case_id, aliases, value, fulltext)
        payload = (
            json.dumps(validated, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        ).encode()
        expected_sha256 = hashlib.sha256(payload).hexdigest()
        root = case_workspace / "task_info.json"
        if root.exists() and sha256_file(root)[0] != expected_sha256:
            raise M2Error("immutable task_info.json already exists with different content")
        artifact = _register_json(
            database, case_workspace, case_id, "task-info", attempt_id,
            attempt_dir, "result.json", "task_info", validated,
        )
    except Exception:
        terminate_attempt(
            database, case_id, "task-info", attempt_id, "failed",
            error_class="task_info_validation_failed",
        )
        raise
    terminate_attempt(database, case_id, "task-info", attempt_id, "completed")
    if not root.exists():
        temporary = case_workspace / ".task_info.json.tmp"
        shutil.copyfile(case_workspace / artifact["relative_path"], temporary)
        os.replace(temporary, root)
        os.chmod(root, 0o444)
    if sha256_file(root)[0] != artifact["sha256"]:
        raise M2Error("materialized task_info.json hash mismatch")
    select_attempt(
        database, case_workspace, case_id, "task-info", attempt_id,
        artifact["relative_path"], artifact["sha256"], actor="coordinator",
        expected_role="coordinator", required_task_keys=["target-fetch"],
    )
    _update_case(database, case_id, "active", "task_info_ready")
    return validated


def _feature_prompt() -> str:
    installed = Path(__file__).with_name("prompts") / "feature.md"
    path = installed if installed.is_file() else Path(__file__).parents[2] / "agents" / "prompts" / "feature.md"
    try:
        return path.read_text(encoding="utf-8")
    except OSError as error:
        raise M2Error(f"cannot load Feature prompt: {path}") from error


def create_langchain_feature_agent(model: object, case_workspace: Path) -> Callable[[dict], object]:
    from langchain.agents import create_agent
    import langsmith as ls

    active_context: dict = {}
    tool_call_seq = 0

    def read_file(relative_path: str) -> str:
        """Read one UTF-8 text artifact from this case workspace."""
        nonlocal tool_call_seq
        tool_call_seq += 1
        return _read_agent_file(
            case_workspace, active_context, "feature", tool_call_seq, relative_path
        )

    graph = create_agent(
        model=model,
        tools=[read_file],
        system_prompt=_feature_prompt(),
        response_format=FeatureResultSchema,
        checkpointer=False,
        store=None,
        name="feature",
    )

    def invoke(context: dict) -> object:
        nonlocal active_context, tool_call_seq
        active_context = context
        tool_call_seq = 0
        message = {
            key: context[key]
            for key in (
                "case_id", "task_info_path", "task_info_sha256",
                "target_fulltext_path", "target_fulltext_sha256",
            )
        }
        callbacks = _model_callbacks(
            context,
            "feature",
            hashlib.sha256(_feature_prompt().encode()).hexdigest(),
        )
        with ls.tracing_context(enabled=False):
            payload = {"messages": [{"role": "user", "content": json.dumps(message)}]}
            result = invoke_model(
                lambda: graph.invoke(payload, {"callbacks": callbacks})
                if callbacks else graph.invoke(payload)
            )
        if not isinstance(result, dict) or "structured_response" not in result:
            raise M2Error("Feature Agent returned no structured_response")
        return result["structured_response"]

    invoke._records_model_calls = True
    return invoke


def _validate_feature_result(
    case_id: str,
    value: object,
    task_info: TaskInfoSchema,
    target_fulltext_path: str,
    task_info_sha256: str,
) -> dict:
    required = {
        "schema_version", "case_id", "task_key", "selected_target_fulltext",
        "selected_task_info_file", "task_info_sha256", "features", "claim_relations",
    }
    if not isinstance(value, dict) or set(value) != required:
        raise M2Error("Feature result fields do not exactly match schema_version 1")
    if (
        value["schema_version"] != 1
        or value["case_id"] != case_id
        or value["task_key"] != "feature"
        or value["selected_target_fulltext"] != target_fulltext_path
        or value["selected_task_info_file"] != "task_info.json"
        or value["task_info_sha256"] != task_info_sha256
    ):
        raise M2Error("Feature result selected inputs do not match Runner inputs")
    features = value["features"]
    if not isinstance(features, list) or not features:
        raise M2Error("Feature result requires at least one feature")
    claim_numbers = {claim["claim_number"] for claim in task_info["claims"]}
    feature_ids = set()
    fields = {
        "feature_id", "feature_text", "source_claim", "source_claim_type",
        "source_claim_category",
    }
    for feature in features:
        if not isinstance(feature, dict) or set(feature) != fields:
            raise M2Error("Feature entries do not match the structured result contract")
        feature_id = feature["feature_id"]
        if not isinstance(feature_id, str) or not re.fullmatch(r"F[1-9]\d*", feature_id):
            raise M2Error("feature_id must use F<number>")
        if feature_id in feature_ids:
            raise M2Error("feature_id must be unique")
        feature_ids.add(feature_id)
        if not isinstance(feature["feature_text"], str) or not feature["feature_text"].strip():
            raise M2Error("feature_text must be non-empty")
        if feature["source_claim"] not in claim_numbers:
            raise M2Error("Feature source_claim is not present in TaskInfo")
        if feature["source_claim_type"] not in CLAIM_TYPES:
            raise M2Error("Feature source_claim_type is invalid")
        if (
            not isinstance(feature["source_claim_category"], str)
            or not feature["source_claim_category"].strip()
        ):
            raise M2Error("Feature source_claim_category must be non-empty")
    if not isinstance(value["claim_relations"], list):
        raise M2Error("Feature claim_relations must be an array")
    return json.loads(json.dumps(value, ensure_ascii=False))


def _run_feature(
    database: Path,
    case_workspace: Path,
    case_id: str,
    feature_agent: Callable[[dict], object] | None,
    route_snapshot: Mapping[str, object],
    execution_profile: str,
    runtime_candidates: Sequence[RuntimeCandidate] | None = None,
) -> dict | None:
    target = _selected_target(database, case_workspace, case_id)
    task_selection = _selection_json(database, case_workspace, case_id, "task-info")
    root = case_workspace / "task_info.json"
    if target is None or task_selection is None or not root.is_file():
        raise M2Error("selected target fulltext and valid task_info.json are required before Feature")
    fetch_result, fulltext = target
    task_selected, task_value = task_selection
    task_info = validate_task_info(case_id, _aliases(database, case_id), task_value, fulltext)
    root_sha256, _ = sha256_file(root)
    if root_sha256 != task_selected["artifact_sha256"]:
        raise M2Error("task_info.json hash does not match selected TaskInfo")
    existing = _selection_json(database, case_workspace, case_id, "feature")
    if existing is not None:
        _, result = existing
        _validate_feature_result(
            case_id, result, task_info, fetch_result["fulltext_path"], root_sha256
        )
        return result
    if feature_agent is None and runtime_candidates is None:
        return None
    prompt_sha256 = hashlib.sha256(_feature_prompt().encode()).hexdigest()
    feature_value, attempt_id, attempt_dir = _invoke_candidate_model(
        database,
        case_workspace,
        case_id,
        "feature",
        "feature",
        route_snapshot,
        prompt_sha256,
        {
            "case_id": case_id,
            "workspace": str(case_workspace),
            "prompt": _feature_prompt(),
            "task_info_path": "task_info.json",
            "task_info_sha256": root_sha256,
            "target_fulltext_path": fetch_result["fulltext_path"],
            "target_fulltext_sha256": fetch_result["fulltext_sha256"],
            "execution_profile": execution_profile,
        },
        fixed_invoke=feature_agent,
        runtime_candidates=runtime_candidates,
        factory=create_langchain_feature_agent,
    )
    try:
        validated = _validate_feature_result(
            case_id, feature_value, task_info,
            fetch_result["fulltext_path"], root_sha256,
        )
    except Exception:
        terminate_attempt(
            database, case_id, "feature", attempt_id, "failed",
            error_class="feature_validation_failed",
        )
        raise
    try:
        artifact = _register_json(
            database, case_workspace, case_id, "feature", attempt_id,
            attempt_dir, "result.json", "feature_result", validated,
        )
    except Exception:
        terminate_attempt(
            database, case_id, "feature", attempt_id, "failed",
            error_class="feature_artifact_failed",
        )
        raise
    terminate_attempt(database, case_id, "feature", attempt_id, "completed")
    select_attempt(
        database, case_workspace, case_id, "feature", attempt_id,
        artifact["relative_path"], artifact["sha256"], actor="coordinator",
        expected_role="feature", required_task_keys=["target-fetch", "task-info"],
    )
    _update_case(database, case_id, "active", "feature_selected")
    return validated


def _interrupt_running(database: Path, case_id: str) -> None:
    with closing(sqlite3.connect(database)) as connection:
        rows = connection.execute(
            "SELECT task_key, attempt_id FROM attempts WHERE case_id = ? AND status = 'running'",
            (case_id,),
        ).fetchall()
    for task_key, attempt_id in rows:
        with transaction(database) as connection:
            connection.execute(
                """
                UPDATE tool_calls
                SET status = 'interrupted', finished_at = ?, error_class = 'runner_interrupted'
                WHERE case_id = ? AND task_key = ? AND attempt_id = ? AND status = 'running'
                """,
                (_now(), case_id, task_key, attempt_id),
            )
            connection.execute(
                """
                UPDATE model_calls
                SET status = 'failed', finished_at = ?, error_class = 'runner_interrupted'
                WHERE case_id = ? AND task_key = ? AND attempt_id = ? AND status = 'running'
                """,
                (_now(), case_id, task_key, attempt_id),
            )
        terminate_attempt(
            database, case_id, task_key, attempt_id, "failed", error_class="runner_interrupted"
        )


def _technical_state(
    database: Path,
    case_id: str,
    node_position: str,
    *,
    task_key: str = "",
    waiting_input_type: str = "",
) -> TechnicalState:
    selection = current_selection(database, case_id, task_key) if task_key else None
    with closing(sqlite3.connect(database)) as connection:
        latest = (
            connection.execute(
                """
                SELECT attempt_id FROM attempts
                WHERE case_id = ? AND task_key = ?
                ORDER BY started_at DESC, attempt_id DESC LIMIT 1
                """,
                (case_id, task_key),
            ).fetchone()
            if task_key
            else None
        )
    return {
        "case_id": case_id,
        "task_id": task_key,
        "attempt_id": selection["attempt_id"] if selection else (latest[0] if latest else ""),
        "artifact_path": selection["artifact_path"] if selection else "",
        "waiting_input_type": waiting_input_type,
        "node_position": node_position,
    }


def _coordinate_m2(
    database: Path,
    case_workspace: Path,
    case_id: str,
    fetch_sources: Mapping[str, Callable[[dict], object]],
    task_info_available: bool,
    feature_available: bool,
    execution_profile: str,
) -> TechnicalState:
    if _selection_json(database, case_workspace, case_id, "feature") is not None:
        return _technical_state(database, case_id, "complete", task_key="feature")

    target = _selected_target(database, case_workspace, case_id)
    if target is None:
        called, _, exhausted = _online_fetch_history(database, case_id)
        if exhausted:
            return _technical_state(
                database,
                case_id,
                "waiting",
                task_key="target-fetch",
                waiting_input_type="user_pdf",
            )
        if execution_profile == "formal":
            pending = next(
                (
                    source
                    for source in TARGET_FETCH_SOURCES
                    if source not in called
                    and not (source == "epo_fulltext" and case_id.startswith("CN"))
                ),
                None,
            )
            if pending is not None and pending not in fetch_sources:
                return _technical_state(
                    database,
                    case_id,
                    "blocked",
                    task_key="target-fetch",
                    waiting_input_type=f"fetch_adapter:{pending}",
                )
        return _technical_state(database, case_id, "target_fetch", task_key="target-fetch")

    if target[0].get("execution_profile") != execution_profile:
        raise M2Error("selected target Fetch belongs to a different execution profile")
    if _selection_json(database, case_workspace, case_id, "task-info") is None:
        if not task_info_available:
            return _technical_state(
                database,
                case_id,
                "blocked",
                task_key="task-info",
                waiting_input_type="task_info_model",
            )
        return _technical_state(database, case_id, "task_info", task_key="task-info")
    if not feature_available:
        return _technical_state(
            database,
            case_id,
            "blocked",
            task_key="feature",
            waiting_input_type="feature_model",
        )
    return _technical_state(database, case_id, "feature", task_key="feature")


def run_case(
    workspace_root: Path,
    identifier: str,
    *,
    fetch_sources: Mapping[str, Callable[[dict], object]],
    task_info_builder: Callable[[dict], object] | None = None,
    feature_agent: Callable[[dict], object] | None = None,
    resume: bool = False,
    feature_only: bool = False,
    execution_profile: str = "fixture",
    routes: Mapping[str, dict] | None = None,
    runtime_candidates: Mapping[str, Sequence[RuntimeCandidate]] | None = None,
) -> dict:
    route_snapshots = _execution_routes(execution_profile, routes)
    if execution_profile == "fixture" and runtime_candidates is not None:
        raise M2Error("fixture execution cannot use private runtime candidates")
    task_info_runtime = (
        runtime_candidates.get("coordinator") if runtime_candidates is not None else None
    ) or None
    feature_runtime = (
        runtime_candidates.get("feature") if runtime_candidates is not None else None
    ) or None
    case_id, case_workspace, database = _case_paths(workspace_root, identifier)
    with case_lock(case_workspace):
        if resume:
            _interrupt_running(database, case_id)
        if feature_only:
            result = _run_feature(
                database,
                case_workspace,
                case_id,
                feature_agent,
                route_snapshots["feature"],
                execution_profile,
                feature_runtime,
            )
            return {"case_id": case_id, "status": "feature_selected", "feature": result}
        initial = _technical_state(database, case_id, "coordinator")

        def target_fetch_node(_state: TechnicalState) -> TechnicalState:
            _run_online_fetch(
                database,
                case_workspace,
                case_id,
                fetch_sources,
                route_snapshots["fetch"],
                execution_profile,
            )
            return _technical_state(
                database, case_id, "coordinator", task_key="target-fetch"
            )

        def task_info_node(_state: TechnicalState) -> TechnicalState:
            _materialize_task_info(
                database,
                case_workspace,
                case_id,
                task_info_builder,
                route_snapshots["coordinator"],
                execution_profile,
                task_info_runtime,
            )
            return _technical_state(
                database, case_id, "coordinator", task_key="task-info"
            )

        def feature_node(_state: TechnicalState) -> TechnicalState:
            _run_feature(
                database,
                case_workspace,
                case_id,
                feature_agent,
                route_snapshots["feature"],
                execution_profile,
                feature_runtime,
            )
            return _technical_state(
                database, case_id, "coordinator", task_key="feature"
            )

        final = asyncio.run(
            run_m2_graph(
                database,
                case_id,
                initial,
                coordinator=lambda _state: _coordinate_m2(
                    database,
                    case_workspace,
                    case_id,
                    fetch_sources,
                    task_info_builder is not None or task_info_runtime is not None,
                    feature_agent is not None or feature_runtime is not None,
                    execution_profile,
                ),
                target_fetch=target_fetch_node,
                task_info=task_info_node,
                feature=feature_node,
                resume=resume,
            )
        )
        waiting = final["waiting_input_type"]
        if final["node_position"] == "complete":
            return {"case_id": case_id, "status": "feature_selected"}
        if waiting == "user_pdf":
            return {"case_id": case_id, "status": "waiting_user_pdf"}
        if waiting == "task_info_model":
            return {"case_id": case_id, "status": "blocked_task_info_builder"}
        if waiting == "feature_model":
            return {"case_id": case_id, "status": "blocked_feature_agent"}
        return {
            "case_id": case_id,
            "status": "blocked_configuration",
            "barrier": waiting,
        }
