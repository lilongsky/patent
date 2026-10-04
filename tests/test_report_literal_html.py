"""Technical HTML literals remain visible in frozen Report evidence."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import html
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from scripts import report_semantics
from scripts import validate_workflow_contract as validator
from tests import test_coordinator_v7_acceptance as acceptance
from tests import test_pr18_review_regressions as fixtures


ROOT = Path(__file__).resolve().parents[1]
LITERALS = ["<!-- cache-key -->", "<script>calculate()</script>",
            "<span hidden>cache-key</span>"]


def _sha(value):
    return hashlib.sha256(value).hexdigest()


def _record(name, value):
    if directory := os.environ.get("REPORT_LITERAL_HTML_EVIDENCE"):
        (Path(directory) / f"{name}.json").write_text(
            json.dumps(value, ensure_ascii=False, indent=2) + "\n")


@contextmanager
def _literal_report(snippet, *, legacy_projection=False):
    case = acceptance.CoordinatorV7AcceptanceTest("runTest")
    case.setUp()
    if legacy_projection:
        # Reproduce a frozen v1 producer in the isolated checkout. Its fields
        # and legacy renderer are retained, while production defaults to v2.
        producer = case.checkout / "scripts/report_semantics.py"
        source = producer.read_text()
        assert source.count("schema_version: int = 2) -> dict:") == 1
        producer.write_text(source.replace("schema_version: int = 2) -> dict:",
                                           "schema_version: int = 1) -> dict:"))
    helper = fixtures.PR18ReviewRegressions("runTest")
    try:
        # The technical literal is installed before the Fetch/Compare source
        # is selected and before Report freezes any source pointer or hash.
        fulltext = case.case / "attempts/fetch_CN115034454A/attempt_001/fulltext.md"
        fulltext.write_text(fulltext.read_text() + "\nTechnical code example: " + snippet + "\n")
        fetch_path = fulltext.with_name("result.json")
        fetch = json.loads(fetch_path.read_text())
        fetch["char_count"] = len(fulltext.read_text())
        fetch_path.write_text(json.dumps(fetch, ensure_ascii=False, indent=2) + "\n")
        selected = case.install_legacy_selected_review_basis()["CN115034454A"]
        candidate = case.register_and_resolve_legacy_fetch_candidate("CN115034454A", selected)
        compare = case.start_compare_from_selected_fetch(
            "CN115034454A", candidate, selected["task_key"])["dispatch"]
        original_publish = case.run_prepare_result

        def publish_with_literal(key, aid, mode):
            if key == compare["task_key"] and mode == "publish":
                draft = case.case / compare["attempt_dir"] / "result.preflight.json"
                value = json.loads(draft.read_text())
                value["feature_matrix"][0].update(
                    match_status="partial", evidence_type="direct_quote", evidence_quote=snippet,
                    disclosure_location="Technical code example at end of selected fulltext",
                    reason="The exact code example supplies part of the claimed implementation only.")
                statuses = {row["feature_id"]: row["match_status"] for row in value["feature_matrix"]}
                for claim in value["claim_results"]:
                    for field, status in (("matched_feature_ids", "full"),
                                          ("equivalent_feature_ids", "equivalent"),
                                          ("partially_matched_feature_ids", "partial"),
                                          ("unmatched_feature_ids", "missing")):
                        claim[field] = [fid for fid in claim["necessary_feature_ids"]
                                        if statuses[fid] == status]
                for field, claim_field in (("matched_features", "matched_feature_ids"),
                                           ("equivalent_features", "equivalent_feature_ids"),
                                           ("partially_matched_features", "partially_matched_feature_ids"),
                                           ("unmatched_features", "unmatched_feature_ids")):
                    value[field] = list(dict.fromkeys(fid for claim in value["claim_results"]
                                                     for fid in claim[claim_field]))
                draft.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
            return original_publish(key, aid, mode)

        case.run_prepare_result = publish_with_literal
        case.publish_legacy_fetch_compare("CN115034454A", candidate, selected, compare)
        case.publish_selected_judge()
        assert validator.validate_task_workspace(case.case) == []
        dispatch = case.run_action("start", {"agent": "report", "executor": {
            "mode": "coordinator", "execution_id": "report-literal-html-regression"}})["dispatch"]
        helper._write_report_using_dispatch_only(case, dispatch)
        projection = dispatch["role_io"]["report_semantics"]
        assert projection["schema_version"] == (1 if legacy_projection else 2)
        assert projection["claims"][0]["features"][0]["evidence"][0]["evidence_quote"] == snippet
        sources = {item["path"]: (case.case / item["path"]).read_bytes()
                   for item in dispatch["selected_inputs"]}
        yield case, helper, dispatch, sources
    finally:
        helper.doCleanups()
        case.tearDown()


def _accept(case, dispatch):
    command = [sys.executable, str(case.checkout / "scripts/coordinator_action.py"),
               "--state", str(case.state_path), "accept", "--payload-json",
               json.dumps({"task_key": "report", "attempt_id": dispatch["attempt_id"]})]
    process = subprocess.run(command, capture_output=True, text=True, check=False)
    return {"command": command, "returncode": process.returncode,
            "stdout": process.stdout, "stderr": process.stderr}


@pytest.mark.parametrize("snippet", LITERALS)
def test_generated_report_literal_html_check_publish_and_independent_accept(snippet):
    with _literal_report(snippet) as (case, helper, dispatch, sources):
        draft = case.case / dispatch["draft_file"]
        projection = dispatch["role_io"]["report_semantics"]
        assert html.escape(snippet, quote=False) in draft.read_text()
        assert snippet not in draft.read_text()
        errors = []
        validator._validate_report_semantic_projection(draft.read_text(), projection, errors, "literal")
        assert errors == []
        state = case.state_path.read_bytes()
        operations = {}
        if snippet == LITERALS[0]:
            manifest = case.case / dispatch["manifest_file"]
            original_manifest = manifest.read_bytes()
            downgraded = json.loads(original_manifest)
            downgraded["report_semantics"]["schema_version"] = 1
            manifest.write_text(json.dumps(downgraded))
            for mode in ("check", "publish"):
                process = helper._report_cli(case, dispatch, mode)
                assert process.returncode != 0, process.stdout + process.stderr
                assert case.state_path.read_bytes() == state
                assert not (case.case / dispatch["output_file"]).exists()
            manifest.write_bytes(original_manifest)
        for mode in ("check", "publish"):
            process = helper._report_cli(case, dispatch, mode)
            assert process.returncode == 0, process.stdout + process.stderr
            operations[mode] = {"returncode": process.returncode,
                                "stdout": process.stdout, "stderr": process.stderr}
            assert case.state_path.read_bytes() == state
            assert sources == {p: (case.case / p).read_bytes() for p in sources}
        operations["accept"] = _accept(case, dispatch)
        assert operations["accept"]["returncode"] == 0, operations["accept"]
        assert json.loads(operations["accept"]["stdout"])["status"] == "accepted"
        assert validator.validate_task_workspace(case.case) == []
        assert sources == {p: (case.case / p).read_bytes() for p in sources}
        _record("literal-" + _sha(snippet.encode())[:12], {
            "snippet": snippet, "operations": operations, "workspace_valid": True,
            "source_sha256": {p: _sha(v) for p, v in sources.items()},
            "source_bytes_unchanged": True, "projection": projection})


@pytest.mark.parametrize("wrapper", ["comment", "hidden-element"])
def test_hidden_frozen_report_sections_remain_rejected_by_all_three_gates(wrapper):
    with _literal_report(LITERALS[0]) as (case, helper, dispatch, sources):
        draft = case.case / dispatch["draft_file"]
        text = draft.read_text()
        start = text.index("## " + report_semantics.EVIDENCE_TITLE)
        end = text.index("<!-- REPORT_END -->")
        frozen = text[start:end]
        hidden = ("<!--\n" + frozen + "-->\n" if wrapper == "comment"
                  else "<div hidden>\n" + frozen + "</div>\n")
        draft.write_text(text[:start] + hidden + text[end:])
        state = case.state_path.read_bytes()
        operations = {}
        for mode in ("check", "publish"):
            process = helper._report_cli(case, dispatch, mode)
            assert process.returncode != 0, process.stdout + process.stderr
            operations[mode] = {"returncode": process.returncode,
                                "stdout": process.stdout, "stderr": process.stderr}
            assert case.state_path.read_bytes() == state
            assert not (case.case / dispatch["output_file"]).exists()
        # Seed only the rejected candidate/manifest to exercise independent
        # coordinator acceptance without using a successful publisher gate.
        spec = importlib.util.spec_from_file_location(
            "literal_report_publisher", ROOT / "scripts/prepare_report_result.py")
        publisher = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(publisher)
        output = case.case / dispatch["output_file"]
        output.write_bytes(draft.read_bytes())
        output.with_name("report.json").write_bytes(publisher._final_manifest_bytes(
            draft.read_bytes(), (case.case / dispatch["manifest_file"]).read_bytes()))
        operations["accept"] = _accept(case, dispatch)
        assert operations["accept"]["returncode"] != 0, operations["accept"]
        assert case.state_path.read_bytes() == state
        assert sources == {p: (case.case / p).read_bytes() for p in sources}
        _record("hidden-" + wrapper, {"operations": operations,
                "state_sha256": _sha(state), "state_unchanged": True,
                "source_sha256": {p: _sha(v) for p, v in sources.items()},
                "source_bytes_unchanged": True})


def test_source_cell_escapes_literal_html_and_entities_before_adding_line_breaks():
    source = '<br> &lt; <tag key="x">a|b\\c</tag>\r\nnext'
    rendered = report_semantics._cell(source)
    assert rendered == '&lt;br&gt; &amp;lt; &lt;tag key="x"&gt;a\\|b\\\\c&lt;/tag&gt;<br>next'
    assert source == '<br> &lt; <tag key="x">a|b\\c</tag>\r\nnext'


@pytest.mark.parametrize("snippet", ["cache & key", "&lt;cache-key&gt;"])
def test_accepted_v1_report_keeps_bytes_and_hashes_when_v2_report_is_selected(snippet):
    with _literal_report(snippet, legacy_projection=True) as (case, helper, dispatch, sources):
        assert dispatch["role_io"]["report_semantics"]["schema_version"] == 1
        operations = {"old": {}, "new": {}}
        for mode in ("check", "publish"):
            process = helper._report_cli(case, dispatch, mode)
            assert process.returncode == 0, process.stdout + process.stderr
            operations["old"][mode] = {"returncode": process.returncode,
                                       "stdout": process.stdout, "stderr": process.stderr}
        operations["old"]["accept"] = _accept(case, dispatch)
        assert operations["old"]["accept"]["returncode"] == 0
        old_attempt = case.read_state()["tasks"]["report"]["attempts"][0]
        output = case.case / dispatch["output_file"]
        old_files = {output: output.read_bytes(), output.with_name("report.json"): output.with_name("report.json").read_bytes()}
        assert _sha(old_files[output]) == old_attempt["result_sha256"]
        case.run_action("intervene", {"kind": "reopen_selection", "task_key": "report",
                                      "reason": "Refresh rendering while retaining accepted history."})
        (case.checkout / "scripts/report_semantics.py").write_bytes(
            (ROOT / "scripts/report_semantics.py").read_bytes())
        assert validator.validate_task_workspace(case.case) == []
        refreshed = case.run_action("start", {"agent": "report", "executor": {
            "mode": "coordinator", "execution_id": "report-literal-html-v2-refresh"}})["dispatch"]
        assert refreshed["role_io"]["report_semantics"]["schema_version"] == 2
        helper._write_report_using_dispatch_only(case, refreshed)
        assert html.escape(snippet, quote=False) in (case.case / refreshed["draft_file"]).read_text()
        for mode in ("check", "publish"):
            process = helper._report_cli(case, refreshed, mode)
            assert process.returncode == 0, process.stdout + process.stderr
            operations["new"][mode] = {"returncode": process.returncode,
                                       "stdout": process.stdout, "stderr": process.stderr}
        operations["new"]["accept"] = _accept(case, refreshed)
        assert operations["new"]["accept"]["returncode"] == 0
        assert validator.validate_task_workspace(case.case) == []
        assert case.read_state()["tasks"]["report"]["attempts"][0] == old_attempt
        assert all(path.read_bytes() == value for path, value in old_files.items())
        assert sources == {p: (case.case / p).read_bytes() for p in sources}
        evidence_name = "history-" + _sha(snippet.encode())[:12]
        if directory := os.environ.get("REPORT_LITERAL_HTML_EVIDENCE"):
            destination = Path(directory)
            (destination / (evidence_name + "-old-report.md")).write_bytes(old_files[output])
            (destination / (evidence_name + "-old-manifest.json")).write_bytes(old_files[output.with_name("report.json")])
        _record(evidence_name, {
            "snippet": snippet, "operations": operations,
            "old_result_sha256": _sha(old_files[output]),
            "old_manifest_sha256": _sha(old_files[output.with_name("report.json")]),
            "old_attempt_unchanged": True, "old_bytes_unchanged": True,
            "source_bytes_unchanged": True, "current_schema_version": 2,
            "frozen_historical_schema_version": 1, "workspace_valid": True})


@pytest.mark.parametrize("version", [0, 3, None, True, "2"])
def test_unknown_or_invalid_projection_versions_are_rejected(version):
    with pytest.raises(ValueError, match="unsupported Report"):
        report_semantics.build_projection({}, {}, [], schema_version=version)
    for renderer in (report_semantics.evidence_markdown, report_semantics.conclusion_markdown):
        with pytest.raises(ValueError, match="unsupported Report"):
            renderer({"schema_version": version})
