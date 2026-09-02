#!/usr/bin/env python3
"""Convert successful PatSnap P002 materialize evidence into an EPO handoff.

This module is deliberately local and stdlib-only.  It reads immutable P002
evidence; it never contacts either provider and it never overwrites output.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import sys
import unicodedata
from pathlib import Path
from typing import Iterable


SCHEMA_VERSION = "patsnap-publication-number-handoff-v1"
_PUBLICATION_RE = re.compile(r"^([A-Z]{2})([0-9]{1,15})([A-Z][0-9]?)$")
_JPWO_REPUBLICATION_RE = re.compile(r"^JP(?P<canonical>WO(?:[0-9]{8}|[0-9]{10})A1)$")
_ID_FIELDS = ("patent_id", "patentId", "id")
_PN_FIELDS = ("pn", "patent_number", "patentNumber", "publication_number", "publicationNumber")


class ConversionError(ValueError):
    pass


_DIRECTORY_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
_READ_FLAGS = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)


def _absolute_path(path: Path | str) -> Path:
    return Path(os.path.abspath(os.fspath(path)))


def _canonical_root_path(path: Path | str) -> Path:
    """Canonicalize only a caller-declared workspace/task root."""
    return Path(os.path.realpath(_absolute_path(path)))


def _system_alias_path(path: Path | str) -> Path:
    """Keep direct internal-writer calls usable under macOS /var and /tmp."""
    absolute = _absolute_path(path)
    if len(absolute.parts) < 2:
        return absolute
    prefix = Path(os.sep) / absolute.parts[1]
    if prefix.name not in {"var", "tmp"} or not prefix.is_symlink():
        return absolute
    target = Path(os.path.realpath(prefix))
    if target.parent != Path("/private") or target.name != prefix.name:
        raise OSError("unsafe system path alias")
    return target.joinpath(*absolute.parts[2:])


def _open_directory(path: Path | str) -> int:
    """Open every path component without following any symlink."""
    absolute = _system_alias_path(path)
    fd = os.open(os.sep, _DIRECTORY_FLAGS)
    try:
        for component in absolute.parts[1:]:
            child_fd = os.open(component, _DIRECTORY_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child_fd
        return fd
    except BaseException:
        os.close(fd)
        raise


def _open_relative_directory(parent_fd: int, relative: Path | str) -> int:
    relative_path = Path(relative)
    if relative_path.is_absolute() or ".." in relative_path.parts:
        raise OSError("relative directory contains traversal")
    fd = os.dup(parent_fd)
    try:
        for component in relative_path.parts:
            child_fd = os.open(component, _DIRECTORY_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child_fd
        return fd
    except BaseException:
        os.close(fd)
        raise


def _open_relative_file(parent_fd: int, relative: Path | str) -> int:
    relative_path = Path(relative)
    if relative_path.is_absolute() or not relative_path.parts or ".." in relative_path.parts:
        raise OSError("relative file contains traversal")
    directory_fd = os.dup(parent_fd)
    try:
        for component in relative_path.parts[:-1]:
            child_fd = os.open(component, _DIRECTORY_FLAGS, dir_fd=directory_fd)
            os.close(directory_fd)
            directory_fd = child_fd
        return os.open(relative_path.parts[-1], _READ_FLAGS, dir_fd=directory_fd)
    finally:
        os.close(directory_fd)


def _verify_directory(path: Path | str, fd: int) -> tuple[int, int]:
    held = os.fstat(fd)
    current = os.stat(_absolute_path(path), follow_symlinks=False)
    if (
        not stat.S_ISDIR(held.st_mode)
        or not stat.S_ISDIR(current.st_mode)
        or (held.st_dev, held.st_ino) != (current.st_dev, current.st_ino)
    ):
        raise OSError("held directory no longer names the configured directory")
    return held.st_dev, held.st_ino


def _entry_identity(parent_fd: int, name: str) -> tuple[int, int] | None:
    try:
        info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise OSError("entry is not a regular file")
    return info.st_dev, info.st_ino


def _remove_owned_entry_fd(parent_fd: int, name: str, identity: tuple[int, int]) -> None:
    try:
        info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except (FileNotFoundError, OSError):
        return
    if not stat.S_ISREG(info.st_mode) or (info.st_dev, info.st_ino) != identity:
        return
    try:
        os.unlink(name, dir_fd=parent_fd)
    except OSError:
        pass


def _remove_owned_file_fd(parent_fd: int, name: str, identity: tuple[int, int]) -> None:
    try:
        info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except (FileNotFoundError, OSError):
        return
    if info.st_nlink != 1:
        return
    _remove_owned_entry_fd(parent_fd, name, identity)


def _read_json_fd(fd: int, label: str) -> object:
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise ConversionError(f"{label}: evidence must be a single-link regular file")
        chunks = []
        while True:
            chunk = os.read(fd, max(1, before.st_size - sum(map(len, chunks))))
            if not chunk:
                break
            chunks.append(chunk)
        after = os.fstat(fd)
    except ConversionError:
        raise
    except OSError as exc:
        raise ConversionError(f"{label}: single-fd read failed: {exc}") from exc
    finally:
        os.close(fd)
    raw = b"".join(chunks)
    if (
        (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino)
        or after.st_nlink != 1
        or len(raw) != before.st_size
        or after.st_size != before.st_size
    ):
        raise ConversionError(f"{label}: file identity changed during read")
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ConversionError(f"cannot read JSON evidence {label}: {exc}") from exc


def _clean_publication_number(value: object) -> str:
    if not isinstance(value, str):
        raise ConversionError("publication number must be a string")
    if any(ord(char) < 32 for char in value):
        raise ConversionError("publication number contains control characters")
    return re.sub(r"[\s.\-]+", "", unicodedata.normalize("NFKC", value).strip().upper())


def is_jpwo_republication_alias(value: object) -> bool:
    try:
        return _JPWO_REPUBLICATION_RE.fullmatch(_clean_publication_number(value)) is not None
    except ConversionError:
        return False


def _is_exact_wo_publication(value: object) -> bool:
    try:
        normalized = _clean_publication_number(value)
    except ConversionError:
        return False
    return normalized.startswith("WO") and _PUBLICATION_RE.fullmatch(normalized) is not None


def normalize_publication_number(value: object) -> str:
    normalized = _clean_publication_number(value)
    jpwo = _JPWO_REPUBLICATION_RE.fullmatch(normalized)
    if jpwo is not None:
        return jpwo.group("canonical")
    match = _PUBLICATION_RE.fullmatch(normalized)
    if match is None:
        raise ConversionError(f"invalid or ambiguous publication number: {value!r}")
    return "".join(match.groups())


def _one_alias(item: dict, fields: tuple[str, ...], label: str) -> str | None:
    values = []
    for field in fields:
        if field not in item:
            continue
        value = item[field]
        if not isinstance(value, str) or not value.strip():
            raise ConversionError(f"{label}: {field} must be a non-empty string")
        values.append((field, value.strip()))
    if not values:
        return None
    first = values[0][1]
    if any(value != first for _, value in values[1:]):
        raise ConversionError(f"{label}: aliased identity fields disagree")
    return first


def publication_number_from_result(item: object, label: str = "result") -> str:
    if not isinstance(item, dict):
        raise ConversionError(f"{label} must be an object")
    values = []
    for field in _PN_FIELDS:
        if field in item:
            value = item[field]
            if not isinstance(value, str) or not value.strip():
                raise ConversionError(f"{label}: {field} must be a non-empty string")
            values.append((field, normalize_publication_number(value)))
    if not values:
        raise ConversionError(f"{label}: publication number is required")
    first = values[0][1]
    if any(value != first for _, value in values[1:]):
        raise ConversionError(f"{label}: publication number aliases disagree")
    return first


def _patent_id_from_result(item: dict, label: str) -> str | None:
    value = _one_alias(item, _ID_FIELDS, label)
    if value is None:
        return None
    return unicodedata.normalize("NFKC", value).strip().casefold()


def _read_json(path: Path) -> object:
    try:
        with path.open("r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        raise ConversionError(f"cannot read JSON evidence {path}: {exc}") from exc


def _evidence_results(evidence: object, label: str) -> list[object]:
    if not isinstance(evidence, dict):
        raise ConversionError(f"{label}: evidence must be an object")
    if evidence.get("provider") != "patsnap" or evidence.get("tool") != "search_patents":
        raise ConversionError(f"{label}: evidence is not PatSnap P002")
    if evidence.get("call_role") != "materialize":
        raise ConversionError(f"{label}: only materialize evidence is accepted")
    response = evidence.get("response")
    if not isinstance(response, dict) or response.get("error") or response.get("http_status") not in range(200, 300):
        raise ConversionError(f"{label}: P002 response was not successful")
    try:
        envelope = json.loads(response.get("body", ""))
    except (TypeError, json.JSONDecodeError) as exc:
        raise ConversionError(f"{label}: P002 response body is invalid") from exc
    if not isinstance(envelope, dict) or envelope.get("status") is not True or envelope.get("error_code") != 0:
        raise ConversionError(f"{label}: P002 provider envelope is unsuccessful")
    data = envelope.get("data")
    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        raise ConversionError(f"{label}: P002 results are missing")
    return data["results"]


def _candidate_key(patent_id: str | None, publication_number: str) -> str:
    return f"patent_id:{patent_id}" if patent_id is not None else f"pn:{publication_number.casefold()}"


def identity_for_candidate(candidate: dict, occurrences: Iterable[dict]) -> dict:
    """Bind an enriched identity to the selected PN and its unique key."""
    if candidate["candidate_key"].startswith("patent_id:"):
        expected_id = candidate["candidate_key"].split(":", 1)[1]
        for occurrence in occurrences:
            identity = occurrence.get("identity")
            if isinstance(identity, dict):
                raw_id = identity.get("patent_id")
                patent_id = _patent_id_from_result({"patent_id": raw_id}, "candidate identity") if raw_id is not None else None
                if patent_id == expected_id:
                    return {"patent_id": identity["patent_id"], "pn": candidate["publication_number"]}
        raise ConversionError(f"candidate key is not bound to selected P002 occurrences: {candidate['candidate_key']}")
    return {"pn": candidate["publication_number"]}


def _publication_root(publication_number: str) -> str:
    match = _PUBLICATION_RE.fullmatch(publication_number)
    if match is None:
        raise ConversionError(f"invalid publication number root: {publication_number!r}")
    return f"{match.group(1)}{match.group(2)}"


def _is_a_kind(publication_number: str) -> bool:
    match = _PUBLICATION_RE.fullmatch(publication_number)
    return match is not None and match.group(3).startswith("A")


def expected_candidates(occurrences: Iterable[dict]) -> list[dict]:
    """Return the deterministic patent_id-then-publication projection."""
    records = []
    raw_occurrences = list(occurrences)
    if any(not isinstance(occurrence, dict) for occurrence in raw_occurrences):
        raise ConversionError("occurrence must be an object")
    for occurrence in raw_occurrences:
        if not isinstance(occurrence, dict):
            raise ConversionError("occurrence must be an object")
        item = occurrence.get("item", occurrence)
        if not isinstance(item, dict):
            raise ConversionError("occurrence result must be an object")
        label = str(occurrence.get("label", "P002 result"))
        publication_number = publication_number_from_result(item, label)
        patent_id = _patent_id_from_result(item, label)
        raw_publication_numbers = [
            item[field]
            for field in _PN_FIELDS
            if field in item and isinstance(item[field], str) and item[field].strip()
        ]
        provenance = {
            "language": occurrence.get("language"),
            "query_id": occurrence.get("query_id"),
            "evidence_file": occurrence.get("evidence_file"),
            "result_index": occurrence.get("result_index"),
        }
        if not isinstance(provenance["language"], str) or provenance["language"] not in {"zh", "en"}:
            raise ConversionError(f"{label}: language must be zh or en")
        if not isinstance(provenance["query_id"], str) or not provenance["query_id"]:
            raise ConversionError(f"{label}: query_id is required")
        if not isinstance(provenance["evidence_file"], str) or not provenance["evidence_file"]:
            raise ConversionError(f"{label}: evidence_file is required")
        if not isinstance(provenance["result_index"], int) or provenance["result_index"] < 0:
            raise ConversionError(f"{label}: result_index is required")
        records.append({
            "publication_number": publication_number,
            "patent_id": patent_id,
            "source_aliases": {
                "jpwo_republication": any(is_jpwo_republication_alias(value) for value in raw_publication_numbers),
                "exact_wo_publication": any(_is_exact_wo_publication(value) for value in raw_publication_numbers),
            },
            "provenance": provenance,
            "label": label,
            "order": len(records),
        })

    patent_ids_by_publication: dict[str, set[str]] = {}
    for record in records:
        if record["patent_id"] is not None:
            patent_ids_by_publication.setdefault(record["publication_number"], set()).add(record["patent_id"])
    for publication_number, patent_ids in patent_ids_by_publication.items():
        if len(patent_ids) > 1:
            records_for_publication = [record for record in records if record["publication_number"] == publication_number]
            jpwo_ids = {
                record["patent_id"]
                for record in records_for_publication
                if record["source_aliases"]["jpwo_republication"] and record["patent_id"] is not None
            }
            exact_wo_ids = {
                record["patent_id"]
                for record in records_for_publication
                if record["source_aliases"]["exact_wo_publication"] and record["patent_id"] is not None
            }
            classified_ids = {
                record["patent_id"]
                for record in records_for_publication
                if record["patent_id"] is not None
                and (record["source_aliases"]["jpwo_republication"] or record["source_aliases"]["exact_wo_publication"])
            }
            if not (len(jpwo_ids) == 1 and len(exact_wo_ids) == 1 and classified_ids == patent_ids):
                raise ConversionError(f"normalized publication number {publication_number!r} maps to multiple patent_id values")

    components: list[list[dict]] = []
    component_by_identity: dict[str, int] = {}
    for record in records:
        patent_id = record["patent_id"]
        matching = {component_by_identity[patent_id]} if patent_id is not None and patent_id in component_by_identity else set()
        if not matching:
            components.append([record])
        else:
            component_index = min(matching)
            merged = [record]
            for index in sorted(matching):
                merged.extend(components[index])
            components[component_index] = sorted(merged, key=lambda item: item["order"])
            for index in sorted(matching - {component_index}, reverse=True):
                components.pop(index)
        component_by_identity = {}
        for index, component in enumerate(components):
            for item in component:
                value = item["patent_id"]
                if value is not None:
                    component_by_identity[value] = index

    entries: list[dict] = []
    for group in components:
        a_record = next((record for record in group if _is_a_kind(record["publication_number"])), group[0])
        patent_ids = {record["patent_id"] for record in group if record["patent_id"] is not None}
        direct_patent_id = (
            next(iter(patent_ids))
            if patent_ids and len(patent_ids) == 1 and all(record["patent_id"] is not None for record in group)
            else None
        )
        entries.append({
            "publication_number": a_record["publication_number"],
            "patent_ids": patent_ids,
            "direct_patent_id": direct_patent_id,
            "records": group,
            "first_index": group[0]["order"],
        })
    entries.sort(key=lambda entry: entry["first_index"])

    by_root: dict[str, list[dict]] = {}
    for entry in entries:
        by_root.setdefault(_publication_root(entry["publication_number"]), []).append(entry)

    candidates: list[dict] = []
    candidate_keys: set[str] = set()
    for grouped_root in by_root.values():
        by_publication: dict[str, list[dict]] = {}
        for entry in grouped_root:
            by_publication.setdefault(entry["publication_number"], []).append(entry)
        publications = list(by_publication)
        a_publications = [publication for publication in publications if _is_a_kind(publication)]
        for publication_number in a_publications or publications:
            grouped_entries = by_publication[publication_number]
            grouped_records = [record for entry in grouped_entries for record in entry["records"]]
            selected_records = [record for record in grouped_records if record["publication_number"] == publication_number]
            primary = next((record for record in selected_records if record["provenance"]["language"] == "zh"), selected_records[0])
            supplemental = []
            seen_provenance = {tuple(primary["provenance"].items())}
            for record in grouped_records:
                provenance = record["provenance"]
                key = tuple(provenance.items())
                if key in seen_provenance:
                    continue
                seen_provenance.add(key)
                supplemental.append(provenance)
            patent_id = grouped_entries[0]["direct_patent_id"] if len(grouped_entries) == 1 else None
            candidate_key = _candidate_key(patent_id, publication_number)
            if candidate_key in candidate_keys:
                raise ConversionError(f"candidate key is not unique: {candidate_key}")
            candidate_keys.add(candidate_key)
            candidates.append({
                "candidate_key": candidate_key,
                "publication_number": publication_number,
                "primary_provenance": primary["provenance"],
                "supplemental_provenance": supplemental,
            })
    return candidates


def _safe_attempt_path(workspace_root: Path, attempt_dir: Path, output_file: Path) -> Path:
    root = _absolute_path(workspace_root)
    attempt = _absolute_path(attempt_dir)
    output = _absolute_path(output_file)
    if not attempt.is_dir() or attempt.is_symlink():
        raise ConversionError("attempt directory is not a real directory")
    try:
        attempt.relative_to(root)
    except ValueError as exc:
        raise ConversionError("attempt directory must be inside workspace") from exc
    try:
        output.relative_to(attempt)
    except ValueError as exc:
        raise ConversionError("handoff output must be inside the current attempt") from exc
    current = attempt
    while True:
        if current.is_symlink():
            raise ConversionError("handoff path contains a symlink")
        if current == root or current.parent == current:
            break
        current = current.parent
    parent = output.parent
    current = parent
    while True:
        if not current.is_dir() or current.is_symlink():
            raise ConversionError("handoff path must use existing real directories")
        if current == attempt or current.parent == current:
            break
        current = current.parent
    if output.exists() or output.is_symlink():
        raise ConversionError("handoff output must be new")
    return output


def _write_new(
    path: Path,
    payload: bytes,
    *,
    parent_fd: int | None = None,
    guard_paths: tuple[tuple[Path, int], ...] = (),
) -> None:
    path = _absolute_path(path)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    owned_parent_fd = parent_fd is None
    if owned_parent_fd:
        try:
            parent_fd = _open_directory(path.parent)
        except OSError as exc:
            raise ConversionError(f"cannot safely open handoff parent: {exc}") from exc
    assert parent_fd is not None
    fd = -1
    identity: tuple[int, int] | None = None
    try:
        _verify_directory(path.parent, parent_fd)
        for guard_path, guard_fd in guard_paths:
            _verify_directory(guard_path, guard_fd)
        fd = os.open(path.name, flags, 0o600, dir_fd=parent_fd)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ConversionError("handoff output is not a private regular file")
        identity = info.st_dev, info.st_ino
        with os.fdopen(fd, "wb") as handle:
            fd = -1
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        _verify_directory(path.parent, parent_fd)
        for guard_path, guard_fd in guard_paths:
            _verify_directory(guard_path, guard_fd)
        os.fsync(parent_fd)
        if _entry_identity(parent_fd, path.name) != identity:
            raise ConversionError("handoff output identity changed before completion")
    except ConversionError:
        if identity is not None:
            _remove_owned_file_fd(parent_fd, path.name, identity)
        raise
    except OSError as exc:
        if identity is not None:
            _remove_owned_file_fd(parent_fd, path.name, identity)
        raise ConversionError(f"cannot publish handoff: {exc}") from exc
    finally:
        if fd >= 0:
            os.close(fd)
        if owned_parent_fd:
            os.close(parent_fd)


def validate_handoff(handoff: object, expected: list[dict]) -> None:
    if not isinstance(handoff, dict) or set(handoff) != {"schema_version", "candidates"}:
        raise ConversionError("handoff schema is invalid")
    if handoff.get("schema_version") != SCHEMA_VERSION or handoff.get("candidates") != expected:
        raise ConversionError("handoff candidates do not match P002 evidence")


def convert(workspace_root: Path | str, attempt_dir: Path | str, calls: Iterable[dict], output_file: Path | str) -> dict:
    workspace = _absolute_path(workspace_root)
    canonical_workspace = _canonical_root_path(workspace)
    attempt = _absolute_path(attempt_dir)
    output = _safe_attempt_path(workspace, attempt, Path(output_file))
    workspace_fd = attempt_fd = output_parent_fd = -1
    try:
        workspace_fd = _open_directory(canonical_workspace)
        attempt_fd = _open_relative_directory(workspace_fd, attempt.relative_to(workspace))
        _verify_directory(canonical_workspace, workspace_fd)
        _verify_directory(attempt, attempt_fd)
        output_parent_fd = _open_relative_directory(attempt_fd, output.parent.relative_to(attempt))
        _verify_directory(output.parent, output_parent_fd)

        occurrences = []
        validated_calls = list(calls)
        for call_index, call in enumerate(validated_calls):
            if not isinstance(call, dict):
                raise ConversionError(f"call {call_index} must be an object")
        seen_evidence_files: set[str] = set()
        saw_english = False
        for call_index, call in enumerate(validated_calls):
            evidence_file = call.get("evidence_file")
            if not isinstance(evidence_file, str) or not evidence_file:
                raise ConversionError(f"call {call_index}: evidence_file is required")
            if evidence_file in seen_evidence_files:
                raise ConversionError(f"call {call_index}: evidence_file is duplicated")
            seen_evidence_files.add(evidence_file)
            language = call.get("language")
            if language not in {"zh", "en"}:
                raise ConversionError(f"call {call_index}: language must be zh or en")
            if language == "en":
                saw_english = True
            elif saw_english:
                raise ConversionError("canonical P002 calls must place all zh calls before en calls")
            evidence_relative = Path(evidence_file)
            if evidence_relative.is_absolute() or ".." in evidence_relative.parts:
                raise ConversionError(f"call {call_index}: evidence path is unsafe")
            evidence_path = _absolute_path(workspace / evidence_relative)
            try:
                relative_to_attempt = evidence_path.relative_to(attempt)
            except ValueError as exc:
                raise ConversionError(f"call {call_index}: evidence is outside current attempt") from exc
            try:
                evidence_fd = _open_relative_file(attempt_fd, relative_to_attempt)
                evidence = _read_json_fd(evidence_fd, evidence_file)
            except ConversionError:
                raise
            except OSError as exc:
                raise ConversionError(f"call {call_index}: evidence path is unsafe: {exc}") from exc
            results = _evidence_results(evidence, evidence_file)
            query_id = call.get("query_id")
            if not isinstance(query_id, str) or not query_id:
                raise ConversionError(f"call {call_index}: language and query_id are required")
            for result_index, item in enumerate(results):
                occurrences.append({
                    "item": item,
                    "language": language,
                    "query_id": query_id,
                    "evidence_file": evidence_file,
                    "result_index": result_index,
                    "label": f"{evidence_file} results[{result_index}]",
                })
        candidates = expected_candidates(occurrences)
        handoff = {"schema_version": SCHEMA_VERSION, "candidates": candidates}
        payload = (json.dumps(handoff, ensure_ascii=False, indent=2, sort_keys=False) + "\n").encode("utf-8")
        _write_new(
            output,
            payload,
            parent_fd=output_parent_fd,
            guard_paths=((canonical_workspace, workspace_fd), (attempt, attempt_fd), (output.parent, output_parent_fd)),
        )
        return handoff
    except ConversionError:
        raise
    except (OSError, ValueError) as exc:
        raise ConversionError(f"cannot safely bind workspace: {exc}") from exc
    finally:
        for fd in (output_parent_fd, attempt_fd, workspace_fd):
            if fd >= 0:
                os.close(fd)


def _parse_call(raw: str) -> dict:
    try:
        value = json.loads(Path(raw[1:]).read_text(encoding="utf-8") if raw.startswith("@") else raw)
    except (OSError, json.JSONDecodeError) as exc:
        raise ConversionError(f"invalid --call: {exc}") from exc
    if not isinstance(value, dict):
        raise ConversionError("--call must contain a JSON object")
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--workspace-root", required=True, type=Path)
    parser.add_argument("--attempt-dir", required=True, type=Path)
    parser.add_argument("--call", action="append", default=[], help="JSON call metadata, or @path to JSON")
    parser.add_argument("--calls-file", type=Path)
    parser.add_argument("--output-file", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        calls = [_parse_call(raw) for raw in args.call]
        if args.calls_file is not None:
            loaded = _read_json(args.calls_file)
            if not isinstance(loaded, list):
                raise ConversionError("--calls-file must contain a JSON array")
            calls.extend(loaded)
        convert(args.workspace_root, args.attempt_dir, calls, args.output_file)
    except ConversionError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
