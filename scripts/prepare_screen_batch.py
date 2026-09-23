#!/usr/bin/env python3
"""Plan and materialize one immutable Screen candidate batch.

The coordinator owns task registration and ``input_files``.  This helper only
reads the selected Search snapshot, creates the registered Screen attempt
directory if needed, and writes ``candidate_input.json``; it never edits
workflow state. ``--plan`` does not create directories or files.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
from pathlib import Path
from typing import Any


POLICY = "screen_batches_320_v1"
BATCH_SIZE = 80
MAX_CANDIDATES = 320
# Search v4's raw EPO items carry publication date alongside the fields needed
# to rank a candidate.  Preserve the optional status markers when a compatible
# orderedPN/raw input supplies them as well; Screen uses them for unavailable
# evidence routing.  This also keeps the result stable when orderedPN contains
# only candidate IDs.
CANDIDATE_METADATA_FIELDS = (
    "publication_date",
    "publication_date_unavailable",
    "status",
)


class BatchError(RuntimeError):
    pass


def read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BatchError(f"cannot read JSON {path}: {exc}") from exc


def _candidate_id(item: object) -> str | None:
    if isinstance(item, str):
        return item.strip() or None
    if isinstance(item, dict):
        for field in ("candidate_key", "id", "doc_id", "publication_number", "pn"):
            value = item.get(field)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return None


def _round_for_task(state: dict, task_key: str | None, requested_round_id: str | None = None) -> tuple[str, dict]:
    rounds = state.get("rounds")
    matches: list[tuple[str, dict]] = []
    if isinstance(rounds, dict):
        for candidate_round_id, round_state in rounds.items():
            if not isinstance(round_state, dict) or round_state.get("epo_candidate_policy") != POLICY:
                continue
            if requested_round_id is not None and candidate_round_id != requested_round_id:
                continue
            keys = round_state.get("screen_task_keys")
            if task_key is None or (isinstance(keys, list) and task_key in keys):
                matches.append((candidate_round_id, round_state))
    if len(matches) != 1:
        label = task_key or "<unspecified>"
        raise BatchError(f"{label}: expected exactly one {POLICY} round, found {len(matches)}")
    return matches[0]


def _selected_search(root: Path, state: dict, round_id: str, round_state: dict) -> tuple[str, str, dict, dict, Path, Path]:
    search_key = round_state.get("search_task_key")
    tasks = state.get("tasks")
    search_task = tasks.get(search_key) if isinstance(tasks, dict) and isinstance(search_key, str) else None
    if not isinstance(search_task, dict) or search_task.get("agent") != "search":
        raise BatchError(f"{round_id}: search_task_key is not a registered Search task")
    attempt_id = search_task.get("selected_attempt")
    attempts = search_task.get("attempts")
    attempt = next((item for item in attempts if isinstance(item, dict) and item.get("attempt_id") == attempt_id), None) if isinstance(attempts, list) else None
    if not isinstance(attempt_id, str) or not isinstance(attempt, dict):
        raise BatchError(f"{round_id}: Search task has no selected attempt")
    if attempt.get("status") not in {"completed", "late_completed"}:
        raise BatchError(f"{round_id}: selected Search attempt is not completed")
    result_file = attempt.get("output_file")
    attempt_dir_value = attempt.get("attempt_dir")
    if not isinstance(result_file, str) or not isinstance(attempt_dir_value, str):
        raise BatchError(f"{round_id}: selected Search attempt paths are invalid")
    result_path = (root / result_file).resolve()
    attempt_dir = (root / attempt_dir_value).resolve()
    if root not in result_path.parents or root not in attempt_dir.parents:
        raise BatchError(f"{round_id}: selected Search paths escape task root")
    result = read_json(result_path)
    if not isinstance(result, dict) or result.get("round_id") != round_id or result.get("task_key") != search_key or result.get("attempt_id") != attempt_id:
        raise BatchError(f"{round_id}: selected Search result identity is invalid")
    return search_key, attempt_id, search_task, attempt, result_path, attempt_dir


def _raw_records(root: Path, result: dict, attempt_dir: Path) -> dict[str, dict]:
    records: dict[str, dict] = {}
    search_queries = result.get("search_queries")
    epo_queries = search_queries.get("epo") if isinstance(search_queries, dict) else None
    for query in epo_queries if isinstance(epo_queries, list) else []:
        if not isinstance(query, dict) or query.get("accepted") is not True:
            continue
        pointer = next((query.get(field) for field in ("evidence_file", "log_file") if isinstance(query.get(field), str) and query.get(field)), None)
        if not isinstance(pointer, str):
            continue
        path = (root / pointer).resolve()
        if attempt_dir not in path.parents or not path.is_file():
            continue
        raw = read_json(path)
        for item in raw.get("results", []) if isinstance(raw, dict) else []:
            candidate_id = _candidate_id(item)
            if candidate_id and candidate_id not in records and isinstance(item, dict):
                record = {
                    "candidate_key": candidate_id,
                    "id": candidate_id,
                    "title": item.get("title", ""),
                    "abstract": item.get("abstract", ""),
                    "rank": item.get("rank"),
                    "query_id": query.get("query_id"),
                    "evidence_file": pointer,
                }
                for field in CANDIDATE_METADATA_FIELDS:
                    if field in item:
                        record[field] = item[field]
                records[candidate_id] = record
    return records


def ordered_candidates(root: Path, result: dict, attempt_dir: Path) -> list[dict]:
    """Extract the selected Search stable PN order, deduplicated once."""
    raw_records = _raw_records(root, result, attempt_dir)
    authoritative_ids = list(raw_records)
    ordered_field = "orderedPN" if "orderedPN" in result else "ordered_pn" if "ordered_pn" in result else None
    if ordered_field is not None:
        declared = result.get(ordered_field)
        if not isinstance(declared, list):
            raise BatchError(f"{ordered_field} must be an array when present")
        declared_ids = []
        for index, entry in enumerate(declared):
            candidate_id = _candidate_id(entry)
            if not candidate_id:
                raise BatchError(f"{ordered_field}[{index}] must carry a publication number")
            if candidate_id in declared_ids:
                raise BatchError(f"{ordered_field} contains duplicate candidate {candidate_id!r}")
            declared_ids.append(candidate_id)
        if declared_ids != authoritative_ids:
            raise BatchError(
                f"{ordered_field} must exactly match the ordered accepted Search raw candidates"
            )

    # Candidate content and provenance always come from the accepted raw EPO
    # records.  An orderedPN list is only a consistency assertion; its dict
    # metadata cannot override the raw title, abstract, rank, or source.
    candidates = [dict(raw_records[candidate_id]) for candidate_id in authoritative_ids]
    for candidate_id, record in zip(authoritative_ids, candidates):
        if not isinstance(record.get("title"), str) or not isinstance(record.get("abstract"), str):
            raise BatchError(f"raw candidate {candidate_id!r} lacks complete title/abstract strings")
        if not isinstance(record.get("query_id"), str) or not isinstance(record.get("evidence_file"), str):
            raise BatchError(f"raw candidate {candidate_id!r} lacks Search provenance")
        if not isinstance(record.get("rank"), int):
            raise BatchError(f"raw candidate {candidate_id!r} lacks a valid rank")
    if not candidates:
        raise BatchError("selected Search contains no orderedPN candidates")
    if len(candidates) > MAX_CANDIDATES:
        raise BatchError(f"selected Search contains {len(candidates)} unique candidates; maximum is {MAX_CANDIDATES}")
    return candidates


def _batch_sizes(count: int) -> list[int]:
    return [min(BATCH_SIZE, count - start) for start in range(0, count, BATCH_SIZE)]


def _screen_index(round_state: dict, task_key: str) -> int:
    keys = round_state.get("screen_task_keys")
    if not isinstance(keys, list) or task_key not in keys:
        raise BatchError(f"{task_key}: not present in round.screen_task_keys")
    if not 1 <= len(keys) <= 4 or len(keys) != len(set(keys)):
        raise BatchError("screen_task_keys must contain one to four unique tasks")
    return keys.index(task_key)


def prepare(
    root: Path, task_key: str, attempt_id: str, *, plan: bool = False,
    round_id: str | None = None, preview_attempt_dir: str | None = None,
    state_override: dict | None = None,
) -> dict:
    root = root.resolve()
    state = state_override if state_override is not None else read_json(root / "workflow_state.json")
    if not isinstance(state, dict):
        raise BatchError("workflow_state.json must be an object")
    round_id, round_state = _round_for_task(state, None if plan and not task_key else task_key, round_id)
    search_key, search_attempt_id, _search_task, _search_attempt, search_path, search_attempt_dir = _selected_search(root, state, round_id, round_state)
    candidates = ordered_candidates(root, read_json(search_path), search_attempt_dir)
    sizes = _batch_sizes(len(candidates))
    if plan:
        return {
            "epo_candidate_policy": POLICY,
            "round_id": round_id,
            "search_task_key": search_key,
            "search_attempt_id": search_attempt_id,
            "candidate_count": len(candidates),
            "batch_count": len(sizes),
            "batch_sizes": sizes,
        }
    if not task_key or not attempt_id:
        raise BatchError("--task-key and --attempt-id are required unless --plan is used")
    batch_index = _screen_index(round_state, task_key)
    tasks = state.get("tasks")
    screen_task = tasks.get(task_key) if isinstance(tasks, dict) else None
    attempts = screen_task.get("attempts") if isinstance(screen_task, dict) else None
    attempt = next((item for item in attempts if isinstance(item, dict) and item.get("attempt_id") == attempt_id), None) if isinstance(attempts, list) else None
    if preview_attempt_dir is not None:
        attempt = {"attempt_dir": preview_attempt_dir, "input_files": []}
    elif not isinstance(screen_task, dict) or screen_task.get("agent") != "screen" or not isinstance(attempt, dict):
        raise BatchError(f"{task_key}/{attempt_id}: Screen attempt is not registered")
    attempt_dir_value = attempt.get("attempt_dir")
    if not isinstance(attempt_dir_value, str) or not attempt_dir_value or Path(attempt_dir_value).is_absolute() or ".." in Path(attempt_dir_value).parts:
        raise BatchError(f"{task_key}/{attempt_id}: attempt_dir is invalid")
    attempt_dir = (root / attempt_dir_value).resolve()
    if root not in attempt_dir.parents:
        raise BatchError(f"{task_key}/{attempt_id}: attempt_dir is outside task root")
    batch_count = len(sizes)
    if not 1 <= batch_count <= 4:
        raise BatchError(f"candidate count {len(candidates)} requires invalid batch count {batch_count}")
    if len(round_state.get("screen_task_keys", [])) != batch_count:
        raise BatchError(f"round has {len(round_state.get('screen_task_keys', []))} Screen tasks but Search requires {batch_count}")
    start = batch_index * BATCH_SIZE
    selected = candidates[start:start + BATCH_SIZE]
    rankings = [
        {
            "provider": "epo",
            "query_id": item["query_id"],
            "candidate_key": item["candidate_key"],
            "rank": item["rank"],
            "evidence_file": item["evidence_file"],
        }
        for item in selected
    ]
    payload = {
        "schema_version": "screen-candidate-input-v1",
        "epo_candidate_policy": POLICY,
        "round_id": round_id,
        "search_task_key": search_key,
        "search_attempt_id": search_attempt_id,
        "screen_task_key": task_key,
        "screen_attempt_id": attempt_id,
        "batch_index": batch_index,
        "batch_count": batch_count,
        "total_candidate_count": len(candidates),
        "candidate_count": len(selected),
        "candidate_rankings": rankings,
        "candidates": selected,
        "search_diagnostics": read_json(search_path).get("query_diagnostics", {}),
        "search_result_file": str(search_path.relative_to(root)),
    }
    output_path = attempt_dir / "candidate_input.json"
    payload_bytes = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    if preview_attempt_dir is not None:
        return {
            "candidate_input_file": str(output_path.relative_to(root)),
            "search_result_file": str(search_path.relative_to(root)),
            "candidate_input_sha256": hashlib.sha256(payload_bytes).hexdigest(),
            "candidate_input_bytes": payload_bytes,
            "candidate_count": len(selected),
            "batch_index": batch_index,
            "batch_count": batch_count,
        }

    # Materialization is immutable.  A repeated call with the exact same
    # payload is idempotent; a different payload is always a contract error,
    # especially after the Screen attempt has become terminal or selected.
    if output_path.is_symlink():
        raise BatchError(f"{task_key}/{attempt_id}: candidate_input.json must not be a symlink")
    terminal_statuses = {"completed", "failed", "blocked", "abandoned", "terminalized"}
    terminal_or_selected = (
        screen_task.get("selected_attempt") is not None
        or screen_task.get("status") in terminal_statuses
        or attempt.get("status") in terminal_statuses
    )
    if output_path.exists():
        if not output_path.is_file():
            raise BatchError(f"{task_key}/{attempt_id}: candidate_input.json is not a regular file")
        try:
            existing_bytes = output_path.read_bytes()
        except OSError as exc:
            raise BatchError(f"{task_key}/{attempt_id}: cannot read existing candidate_input.json: {exc}") from exc
        if existing_bytes != payload_bytes:
            raise BatchError(f"{task_key}/{attempt_id}: candidate_input.json already exists with different content")
    elif terminal_or_selected:
        raise BatchError(f"{task_key}/{attempt_id}: terminal/selected Screen attempt cannot materialize candidate_input.json")
    else:
        # Inputs are prepared before Screen starts and runs its own --init.
        # Create only the path registered above, after all batch checks pass.
        attempt_dir.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(payload_bytes)
    input_files = list(dict.fromkeys([
        *attempt.get("input_files", []),
        str(search_path.relative_to(root)),
        str(output_path.relative_to(root)),
    ]))
    return {
        "candidate_input_file": str(output_path.relative_to(root)),
        "search_result_file": str(search_path.relative_to(root)),
        "input_files": input_files,
        "candidate_count": len(selected),
        "batch_index": batch_index,
        "batch_count": batch_count,
        "batch_sizes": sizes,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task", type=Path, required=True)
    parser.add_argument("--task-key")
    parser.add_argument("--attempt-id")
    parser.add_argument("--round-id")
    parser.add_argument("--plan", action="store_true")
    args = parser.parse_args(argv)
    try:
        output = prepare(args.task.resolve(), args.task_key or "", args.attempt_id or "", plan=args.plan, round_id=args.round_id)
    except (BatchError, OSError, ValueError) as exc:
        print(json.dumps({"error": str(exc), "failure_class": "screen_batch_input_invalid"}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps(output, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
