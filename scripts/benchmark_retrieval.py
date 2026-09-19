#!/usr/bin/env python3
"""Run a reproducible EPO Search comparison from an explicit JSON plan.

The harness calls only the checked-in EPO MCP through ``mcp_launcher.py``.
Provider-owned SearchOutput evidence and the exact MCP response are kept under
``.local/epo-probe``. A request hash is immutable, so a completed request is
reused while a changed query, cutoff, or result window makes a new call.

Plan format::

    {"case_id": "demo", "cutoff": "20260101",
     "query": "(ti=machine learning AND ab=neural network)",
     "known_relevant_publication_ids": ["US20200123456A1"],
     "max_results": 160, "start_position": 1}

``cutoff`` may be null. ``max_results`` defaults to 160 and is capped at 160.
``start_position`` is optional and defaults to 1 for an independent provider window.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import selectors
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any


SCHEMA = "epo-retrieval-benchmark-v1"
PLAN_KEYS = {"case_id", "cutoff", "query", "known_relevant_publication_ids", "max_results", "start_position"}
DEFAULT_MAX_RESULTS = 160
MAX_RESULTS = 160


class BenchmarkError(ValueError):
    pass


def _json_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def _sha(value: Any) -> str:
    return hashlib.sha256(_json_bytes(value)).hexdigest()


def _atomic(path: Path, data: str | bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temporary = Path(name)
    try:
        mode = "wb" if isinstance(data, bytes) else "w"
        if mode == "wb":
            with os.fdopen(fd, mode) as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
        else:
            with os.fdopen(fd, mode, encoding="utf-8") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _write_json(path: Path, value: Any) -> None:
    _atomic(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise BenchmarkError(f"cannot read JSON artifact {path}: {exc}") from exc


def _inside(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _case_slug(value: str) -> str:
    value = re.sub(r"[^A-Za-z0-9._-]+", "-", value).strip(".-_")[:96]
    if not value:
        raise BenchmarkError("case_id must contain a safe path character")
    return value


def _pub_id(value: str) -> str:
    return re.sub(r"[\s.\-]+", "", value).upper()


def _redact(value: str, env: dict[str, str] | None = None) -> str:
    env = env or os.environ
    for key in ("EPO_CLIENT_KEY", "EPO_CLIENT_SECRET", "EPO_ACCESS_TOKEN"):
        secret = env.get(key)
        if secret:
            value = value.replace(secret, "[REDACTED]")
    return value


def load_plan(path: Path) -> dict[str, Any]:
    plan = _read_json(path)
    if not isinstance(plan, dict):
        raise BenchmarkError("query plan must be a JSON object")
    required = PLAN_KEYS - {"max_results", "start_position"}
    missing = required - set(plan)
    unknown = set(plan) - PLAN_KEYS
    if missing:
        raise BenchmarkError("query plan is missing: " + ", ".join(sorted(missing)))
    if unknown:
        raise BenchmarkError("query plan contains unknown fields: " + ", ".join(sorted(unknown)))
    case_id, query, known = plan["case_id"], plan["query"], plan["known_relevant_publication_ids"]
    if not isinstance(case_id, str) or not case_id.strip():
        raise BenchmarkError("case_id must be a non-empty string")
    if not isinstance(query, str) or not query.strip():
        raise BenchmarkError("query must be a non-empty CQL string")
    cutoff = plan["cutoff"]
    if cutoff == "":
        cutoff = None
    if cutoff is not None:
        if not isinstance(cutoff, str) or not re.fullmatch(r"\d{8}", cutoff):
            raise BenchmarkError("cutoff must be null or YYYYMMDD")
        try:
            date = dt.datetime.strptime(cutoff, "%Y%m%d").date()
        except ValueError as exc:
            raise BenchmarkError("cutoff must be a real YYYYMMDD date") from exc
        if date < dt.date(1900, 1, 2):
            raise BenchmarkError("cutoff must be after 19000101")
    if not isinstance(known, list) or any(not isinstance(item, str) or not item.strip() for item in known):
        raise BenchmarkError("known_relevant_publication_ids must be an array of strings")
    known_ids: list[str] = []
    seen: set[str] = set()
    for item in known:
        normalised = _pub_id(item)
        if not normalised:
            raise BenchmarkError("known publication identifiers cannot be empty")
        if normalised not in seen:
            known_ids.append(item.strip())
            seen.add(normalised)
    limit = plan.get("max_results", DEFAULT_MAX_RESULTS)
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_RESULTS:
        raise BenchmarkError(f"max_results must be an integer from 1 to {MAX_RESULTS}")
    start_position = plan.get("start_position", 1)
    if isinstance(start_position, bool) or not isinstance(start_position, int) or start_position < 1:
        raise BenchmarkError("start_position must be a positive integer")
    return {"case_id": case_id.strip(), "cutoff": cutoff, "query": query.strip(), "known_relevant_publication_ids": known_ids, "max_results": limit, "start_position": start_position}


def _request(plan: dict[str, Any]) -> dict[str, Any]:
    request = {"query": plan["query"], "cutoff": plan["cutoff"] or "", "max_results": plan["max_results"]}
    if plan["start_position"] != 1:
        request["start_position"] = plan["start_position"]
    return request


def _arguments(plan: dict[str, Any], case_root: Path, evidence_path: Path) -> dict[str, Any]:
    arguments: dict[str, Any] = {"keywords": plan["query"], "max_results": plan["max_results"], "workspace_root": str(case_root), "output_file": str(evidence_path)}
    if plan["cutoff"]:
        arguments["pub_date_before"] = plan["cutoff"]
    if plan["start_position"] != 1:
        arguments["start_position"] = plan["start_position"]
    return arguments


def _validate_evidence(path: Path, plan: dict[str, Any]) -> dict[str, Any]:
    value = _read_json(path)
    request = value.get("request") if isinstance(value, dict) else None
    if not isinstance(request, dict) or not isinstance(value.get("results"), list):
        raise BenchmarkError("EPO SearchOutput is missing request/results")
    expected = {"original_keywords": plan["query"], "cutoff": plan["cutoff"] or "", "max_results": plan["max_results"], "output_path": str(path)}
    if plan["start_position"] != 1:
        expected["start_position"] = plan["start_position"]
    for field, wanted in expected.items():
        if request.get(field) != wanted:
            raise BenchmarkError(f"EPO SearchOutput request mismatch for {field}: expected {wanted!r}, got {request.get(field)!r}")
    total = value.get("total_results")
    if isinstance(total, bool) or not isinstance(total, int) or total < 0:
        raise BenchmarkError("EPO SearchOutput total_results is invalid")
    provider_calls_used = value.get("provider_calls_used", 1)
    if isinstance(provider_calls_used, bool) or not isinstance(provider_calls_used, int) or provider_calls_used < 1:
        raise BenchmarkError("EPO SearchOutput provider_calls_used is invalid")
    return value


class _MCP:
    def __init__(self, repo: Path, probe: Path, launcher: Path, binary: Path, timeout: float):
        env = dict(os.environ)
        env["MCP_CALLER_WORKSPACE_ROOT"] = str(probe)
        self.env = env
        self.proc = subprocess.Popen([sys.executable, str(launcher), "epo", "--", str(binary)], cwd=repo, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", bufsize=1)
        assert self.proc.stdin and self.proc.stdout
        self.timeout = timeout
        self.selector = selectors.DefaultSelector()
        self.selector.register(self.proc.stdout, selectors.EVENT_READ)
        self.transcript: list[dict[str, Any]] = []
        self.next_id = 1

    def call(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        request = {"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params}
        self.next_id += 1
        raw_request = json.dumps(request, ensure_ascii=False, separators=(",", ":"))
        self.transcript.append({"direction": "request", "raw": raw_request})
        try:
            self.proc.stdin.write(raw_request + "\n")
            self.proc.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            raise BenchmarkError(f"EPO MCP input closed: {exc}") from exc
        if not self.selector.select(self.timeout):
            raise BenchmarkError(f"timed out waiting for EPO MCP after {self.timeout:g}s")
        line = self.proc.stdout.readline()
        if not line:
            raise BenchmarkError("EPO MCP exited before returning a JSON-RPC response")
        raw_response = line.rstrip("\n")
        self.transcript.append({"direction": "response", "method": method, "raw": raw_response})
        try:
            response = json.loads(raw_response)
        except json.JSONDecodeError as exc:
            raise BenchmarkError(f"EPO MCP returned invalid JSON: {exc}") from exc
        if not isinstance(response, dict):
            raise BenchmarkError("EPO MCP response must be an object")
        return response

    def close(self) -> str:
        self.selector.close()
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=2)
        return _redact(self.proc.stderr.read() if self.proc.stderr else "", self.env)


def _rpc_error(response: dict[str, Any]) -> str | None:
    if isinstance(response.get("error"), dict):
        return str(response["error"].get("message") or "JSON-RPC error")
    result = response.get("result")
    if not isinstance(result, dict):
        return "JSON-RPC response is missing result"
    if result.get("isError"):
        content = result.get("content")
        if isinstance(content, list) and content and isinstance(content[0], dict):
            return str(content[0].get("text") or "MCP tool returned isError")
        return "MCP tool returned isError"
    return None


def _hits(evidence: dict[str, Any], known: list[str]) -> tuple[list[dict[str, Any]], list[str]]:
    by_id: dict[str, list[dict[str, Any]]] = {}
    for index, item in enumerate(evidence["results"], 1):
        if isinstance(item, dict) and isinstance(item.get("id"), str):
            by_id.setdefault(_pub_id(item["id"]), []).append({"requested_publication_id": "", "publication_id": item["id"], "rank": item.get("rank", index), "title": item.get("title", "")})
    hits: list[dict[str, Any]] = []
    missing: list[str] = []
    for requested in known:
        matches = by_id.get(_pub_id(requested), [])
        if matches:
            hits.extend({**match, "requested_publication_id": requested} for match in matches)
        else:
            missing.append(requested)
    return hits, missing


def _summary(plan: dict[str, Any], request: dict[str, Any], digest: str, evidence_path: Path, raw_path: Path, transcript_path: Path, evidence: dict[str, Any] | None, calls: list[dict[str, Any]], errors: list[str], elapsed_ms: float, reused: bool, run_path: Path, probe_root: Path, stderr_path: Path | None) -> dict[str, Any]:
    if evidence is None:
        total, results, hits, missing, status, provider_calls_used = None, [], [], plan["known_relevant_publication_ids"], "error", None
        continuation_error = None
    else:
        results, total = evidence["results"], evidence["total_results"]
        hits, missing = _hits(evidence, plan["known_relevant_publication_ids"])
        raw_status = evidence.get("status")
        status = "provider_failure" if raw_status == "failed" else "partial" if raw_status == "partial" else "ok"
        provider_calls_used = evidence.get("provider_calls_used", 1)
        continuation_error = evidence.get("continuation_error")
    result: dict[str, Any] = {
        "schema_version": SCHEMA, "case_id": plan["case_id"], "request": request, "request_sha256": digest,
        "evidence_file": str(evidence_path), "raw_response_file": str(raw_path), "transcript_file": str(transcript_path),
        "evidence_reused": reused, "status": status, "total_results": total, "returned_docs": len(results),
        "returned_doc_ids": [item.get("id") for item in results if isinstance(item, dict) and isinstance(item.get("id"), str)],
        "known_relevant_publication_ids": plan["known_relevant_publication_ids"], "known_relevant_hits": hits,
        "known_relevant_hit_count": len(hits), "known_relevant_missing": missing, "errors": errors, "calls": calls,
        "call_count": len(calls), "search_call_count": sum(item.get("method") == "tools/call" for item in calls),
        "provider_calls_used": provider_calls_used,
        "duration_ms": elapsed_ms, "summary_file": str(run_path),
    }
    if continuation_error:
        result["continuation_error"] = continuation_error
    if evidence is not None and "retrieved_through" in evidence:
        result["retrieved_through"] = evidence["retrieved_through"]
    if stderr_path:
        result["stderr_file"] = str(stderr_path)
    for key in ("evidence_file", "raw_response_file", "transcript_file", "stderr_file"):
        if key in result:
            result[key + "_relative"] = str(Path(result[key]).relative_to(probe_root))
    return result


def run_benchmark(plan: dict[str, Any], *, repo_root: Path, probe_root: Path, launcher: Path, server_command: Path, timeout_seconds: float) -> dict[str, Any]:
    repo_root, probe_root = repo_root.resolve(), probe_root.resolve()
    launcher, server_command = launcher.resolve(), server_command.resolve()
    allowed_root = (repo_root / ".local" / "epo-probe").resolve()
    if not _inside(probe_root, allowed_root):
        raise BenchmarkError(f"probe_root must stay under {allowed_root}")
    if not launcher.is_file():
        raise BenchmarkError(f"MCP launcher does not exist: {launcher}")
    if not server_command.is_file() or not os.access(server_command, os.X_OK):
        raise BenchmarkError(f"EPO MCP binary is not executable: {server_command}")
    if timeout_seconds <= 0:
        raise BenchmarkError("timeout_seconds must be positive")
    case_root = probe_root / "workspace" / _case_slug(plan["case_id"])
    case_root.mkdir(parents=True, exist_ok=True)
    sentinel = case_root / "workflow_state.json"
    if not sentinel.exists():
        _atomic(sentinel, "{}\n")
    evidence_dir = case_root / "evidence"
    evidence_dir.mkdir(exist_ok=True)
    request = _request(plan)
    digest = _sha({"schema_version": SCHEMA, "request": request})
    evidence_path = (evidence_dir / f"{digest}.json").resolve()
    raw_path = (evidence_dir / f"{digest}.rpc-response.jsonl").resolve()
    transcript_path = (evidence_dir / f"{digest}.transcript.jsonl").resolve()
    manifest_path = (evidence_dir / f"{digest}.manifest.json").resolve()
    files = [evidence_path, raw_path, transcript_path, manifest_path]
    if any(path.exists() for path in files) and not all(path.exists() for path in files):
        raise BenchmarkError(f"incomplete immutable evidence set for {digest}")

    started = time.monotonic()
    evidence: dict[str, Any] | None = None
    calls: list[dict[str, Any]] = []
    errors: list[str] = []
    reused = all(path.exists() for path in files)
    stderr_path: Path | None = None
    if reused:
        manifest = _read_json(manifest_path)
        if not isinstance(manifest, dict) or manifest.get("request") != request:
            raise BenchmarkError("immutable evidence manifest does not match this request")
        evidence = _validate_evidence(evidence_path, plan)
        if manifest.get("evidence_sha256") != hashlib.sha256(evidence_path.read_bytes()).hexdigest():
            raise BenchmarkError("immutable evidence hash does not match manifest")
    else:
        client: _MCP | None = None
        try:
            client = _MCP(repo_root, probe_root, launcher, server_command, timeout_seconds)
            t0 = time.monotonic()
            init_error = _rpc_error(client.call("initialize", {}))
            calls.append({"method": "initialize", "ok": init_error is None, "elapsed_ms": round((time.monotonic() - t0) * 1000, 3)})
            if init_error:
                raise BenchmarkError(f"EPO MCP initialize failed: {init_error}")
            t0 = time.monotonic()
            tool_response = client.call("tools/call", {"name": "search_patents", "arguments": _arguments(plan, case_root, evidence_path)})
            tool_error = _rpc_error(tool_response)
            calls.append({"method": "tools/call", "tool": "search_patents", "ok": tool_error is None, "elapsed_ms": round((time.monotonic() - t0) * 1000, 3)})
            if tool_error:
                errors.append(_redact(tool_error, client.env))
            if evidence_path.exists():
                evidence = _validate_evidence(evidence_path, plan)
            elif not tool_error:
                errors.append("search response succeeded but wrote no EPO evidence")
        except BenchmarkError as exc:
            errors.append(_redact(str(exc)))
        finally:
            if client is not None:
                stderr = client.close()
                tool_raw = next((item["raw"] + "\n" for item in reversed(client.transcript) if item.get("method") == "tools/call" and item.get("direction") == "response"), "")
                _atomic(raw_path, tool_raw)
                _atomic(transcript_path, "".join(json.dumps(item, ensure_ascii=False, separators=(",", ":")) + "\n" for item in client.transcript))
                if stderr:
                    stderr_path = evidence_dir / f"{digest}.stderr.log"
                    _atomic(stderr_path, stderr)
                if evidence is not None:
                    _write_json(manifest_path, {"schema_version": SCHEMA, "request": request, "request_sha256": digest, "evidence_sha256": hashlib.sha256(evidence_path.read_bytes()).hexdigest()})

    run_dir = probe_root / "runs" / _case_slug(plan["case_id"])
    run_dir.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    run_path = run_dir / f"{stamp}-{digest[:12]}.json"
    suffix = 1
    while run_path.exists():
        run_path = run_dir / f"{stamp}-{digest[:12]}-{suffix}.json"
        suffix += 1
    summary = _summary(plan, request, digest, evidence_path, raw_path, transcript_path, evidence, calls, errors, round((time.monotonic() - started) * 1000, 3), reused, run_path, probe_root, stderr_path)
    _write_json(run_path, summary)
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", required=True, type=Path)
    parser.add_argument("--server-command", required=True, type=Path)
    parser.add_argument("--repo-root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--probe-root", type=Path)
    parser.add_argument("--launcher", type=Path)
    parser.add_argument("--timeout-seconds", type=float, default=180.0)
    args = parser.parse_args(argv)
    try:
        repo = args.repo_root.resolve()
        plan = load_plan(args.plan.resolve())
        summary = run_benchmark(plan, repo_root=repo, probe_root=(args.probe_root or repo / ".local" / "epo-probe").resolve(), launcher=(args.launcher or repo / "scripts" / "mcp_launcher.py").resolve(), server_command=args.server_command, timeout_seconds=args.timeout_seconds)
    except BenchmarkError as exc:
        print(json.dumps({"schema_version": SCHEMA, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if not summary["errors"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
