from __future__ import annotations

import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "benchmark_retrieval", ROOT / "scripts" / "benchmark_retrieval.py"
)
BENCHMARK = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(BENCHMARK)


def _fake_epo_server(path: Path, count_path: Path) -> Path:
    path.write_text(
        """#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

count_path = Path(os.environ["FAKE_EPO_COUNT"])
count = int(count_path.read_text() or "0") if count_path.exists() else 0
for line in sys.stdin:
    request = json.loads(line)
    method = request.get("method")
    if method == "initialize":
        response = {
            "jsonrpc": "2.0",
            "id": request["id"],
            "result": {"protocolVersion": "2024-11-05"},
        }
    elif method == "tools/call":
        arguments = request["params"]["arguments"]
        count += 1
        count_path.write_text(str(count))
        output = Path(arguments["output_file"])
        output.parent.mkdir(parents=True, exist_ok=True)
        evidence = {
            "evidence_schema_version": 3,
            "query_id": "fake-query",
            "request": {
                "original_keywords": arguments["keywords"],
                "normalized_cql": arguments["keywords"],
                "cutoff": arguments.get("pub_date_before", ""),
                "max_results": arguments["max_results"],
                "output_path": arguments["output_file"],
            },
            "query_sha256": "fake-query-sha",
            "request_sha256": "fake-request-sha",
            "results": [
                {"id": "US123456789A1", "title": "Known title", "abstract": "Known abstract", "rank": 1},
                {"id": "EP999999999A1", "title": "Other title", "abstract": "Other abstract", "rank": 2},
            ],
            "total_results": 42,
            "range": "1-2",
        }
        if "start_position" in arguments:
            evidence["request"]["start_position"] = arguments["start_position"]
            evidence["retrieved_through"] = 42
            evidence["provider_calls_used"] = 1
        if arguments["max_results"] > 100:
            evidence["provider_calls_used"] = 2
        output.write_text(json.dumps(evidence), encoding="utf-8")
        response = {
            "jsonrpc": "2.0",
            "id": request["id"],
            "result": {"content": [{"type": "text", "text": json.dumps({"total_results": 42, "saved_to": str(output)})}]},
        }
    else:
        response = {"jsonrpc": "2.0", "id": request["id"], "error": {"message": "unknown"}}
    sys.stdout.write(json.dumps(response) + "\\n")
    sys.stdout.flush()
""".strip()
        + "\n",
        encoding="utf-8",
    )
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def _fixture(tmp_path: Path) -> tuple[Path, Path, Path, Path]:
    repo = tmp_path / "checkout"
    (repo / "scripts").mkdir(parents=True)
    shutil.copy2(ROOT / "scripts" / "mcp_launcher.py", repo / "scripts" / "mcp_launcher.py")
    probe = repo / ".local" / "epo-probe"
    count_path = tmp_path / "fake-count"
    fake = _fake_epo_server(tmp_path / "fake-epo.py", count_path)
    return repo, probe, fake, count_path


def _plan(path: Path, *, query: str = "(ti=known AND ab=abstract)", known=None, max_results: int = 3, start_position: int = 1) -> Path:
    path.write_text(
        json.dumps({
            "case_id": "case-one",
            "cutoff": "20260101",
            "query": query,
            "known_relevant_publication_ids": ["US123456789A1"] if known is None else known,
            "max_results": max_results,
            "start_position": start_position,
        }),
        encoding="utf-8",
    )
    return path


def test_plan_validation_requires_explicit_semantic_fields(tmp_path):
    plan_path = tmp_path / "plan.json"
    plan_path.write_text(
        json.dumps({"case_id": "x", "query": "ti=x", "known_relevant_publication_ids": []}),
        encoding="utf-8",
    )
    with pytest.raises(BENCHMARK.BenchmarkError, match="missing.*cutoff"):
        BENCHMARK.load_plan(plan_path)

    plan_path.write_text(
        json.dumps({
            "case_id": "x",
            "cutoff": None,
            "query": "ti=x",
            "known_relevant_publication_ids": [],
            "unexpected": 1,
        }),
        encoding="utf-8",
    )
    with pytest.raises(BENCHMARK.BenchmarkError, match="unknown field"):
        BENCHMARK.load_plan(plan_path)

    plan_path.write_text(
        json.dumps({
            "case_id": "x",
            "cutoff": None,
            "query": "ti=x",
            "known_relevant_publication_ids": [],
        }),
        encoding="utf-8",
    )
    assert BENCHMARK.load_plan(plan_path)["max_results"] == 160


def test_real_protocol_result_distinguishes_total_window_and_known_hit(tmp_path, monkeypatch):
    repo, probe, fake, count_path = _fixture(tmp_path)
    monkeypatch.setenv("FAKE_EPO_COUNT", str(count_path))
    plan_path = _plan(tmp_path / "plan.json")
    plan = BENCHMARK.load_plan(plan_path)
    summary = BENCHMARK.run_benchmark(
        plan,
        repo_root=repo,
        probe_root=probe,
        launcher=repo / "scripts" / "mcp_launcher.py",
        server_command=fake,
        timeout_seconds=10,
    )

    assert summary["status"] == "ok"
    assert summary["total_results"] == 42
    assert summary["returned_docs"] == 2
    assert summary["known_relevant_hit_count"] == 1
    assert summary["known_relevant_hits"][0]["publication_id"] == "US123456789A1"
    assert summary["search_call_count"] == 1
    assert summary["provider_calls_used"] == 1
    assert summary["evidence_reused"] is False
    assert int(count_path.read_text()) == 1
    assert Path(summary["evidence_file"]).is_file()
    assert Path(summary["raw_response_file"]).read_text(encoding="utf-8").strip()


def test_summary_uses_raw_provider_call_count_separately_from_mcp_call_count(tmp_path, monkeypatch):
    repo, probe, fake, count_path = _fixture(tmp_path)
    monkeypatch.setenv("FAKE_EPO_COUNT", str(count_path))
    plan = BENCHMARK.load_plan(_plan(tmp_path / "plan.json", max_results=160))
    summary = BENCHMARK.run_benchmark(
        plan,
        repo_root=repo,
        probe_root=probe,
        launcher=repo / "scripts" / "mcp_launcher.py",
        server_command=fake,
        timeout_seconds=10,
    )

    assert summary["status"] == "ok"
    assert summary["provider_calls_used"] == 2
    assert summary["search_call_count"] == 1
    assert int(count_path.read_text()) == 1


def test_incremental_plan_binds_start_position_without_reusing_initial_request(tmp_path, monkeypatch):
    repo, probe, fake, count_path = _fixture(tmp_path)
    monkeypatch.setenv("FAKE_EPO_COUNT", str(count_path))
    plan = BENCHMARK.load_plan(_plan(tmp_path / "plan.json", max_results=160, start_position=161))
    summary = BENCHMARK.run_benchmark(
        plan,
        repo_root=repo,
        probe_root=probe,
        launcher=repo / "scripts" / "mcp_launcher.py",
        server_command=fake,
        timeout_seconds=10,
    )

    assert summary["status"] == "ok"
    assert summary["request"]["start_position"] == 161
    assert summary["provider_calls_used"] == 2
    assert summary["search_call_count"] == 1
    assert int(count_path.read_text()) == 1


def test_incremental_single_range_records_absolute_window_metadata(tmp_path, monkeypatch):
    repo, probe, fake, count_path = _fixture(tmp_path)
    monkeypatch.setenv("FAKE_EPO_COUNT", str(count_path))
    plan = BENCHMARK.load_plan(_plan(tmp_path / "plan.json", max_results=80, start_position=161))
    summary = BENCHMARK.run_benchmark(
        plan,
        repo_root=repo,
        probe_root=probe,
        launcher=repo / "scripts" / "mcp_launcher.py",
        server_command=fake,
        timeout_seconds=10,
    )

    assert summary["status"] == "ok"
    assert summary["request"]["start_position"] == 161
    assert summary["provider_calls_used"] == 1
    assert summary["retrieved_through"] == 42
    assert summary["search_call_count"] == 1
    assert int(count_path.read_text()) == 1


def test_identical_request_reuses_evidence_but_new_query_calls_provider(tmp_path, monkeypatch):
    repo, probe, fake, count_path = _fixture(tmp_path)
    monkeypatch.setenv("FAKE_EPO_COUNT", str(count_path))
    plan_path = _plan(tmp_path / "plan.json")
    plan = BENCHMARK.load_plan(plan_path)
    first = BENCHMARK.run_benchmark(
        plan,
        repo_root=repo,
        probe_root=probe,
        launcher=repo / "scripts" / "mcp_launcher.py",
        server_command=fake,
        timeout_seconds=10,
    )
    second = BENCHMARK.run_benchmark(
        plan,
        repo_root=repo,
        probe_root=probe,
        launcher=repo / "scripts" / "mcp_launcher.py",
        server_command=fake,
        timeout_seconds=10,
    )
    assert first["request_sha256"] == second["request_sha256"]
    assert second["evidence_reused"] is True
    assert second["call_count"] == 0
    assert int(count_path.read_text()) == 1

    changed_plan = BENCHMARK.load_plan(
        _plan(tmp_path / "changed.json", query="(ti=other AND ab=abstract)")
    )
    changed = BENCHMARK.run_benchmark(
        changed_plan,
        repo_root=repo,
        probe_root=probe,
        launcher=repo / "scripts" / "mcp_launcher.py",
        server_command=fake,
        timeout_seconds=10,
    )
    assert changed["evidence_reused"] is False
    assert int(count_path.read_text()) == 2
