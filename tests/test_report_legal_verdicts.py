"""Visible Report delivery and current legal propositions share frozen Judge."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

import pytest

from scripts import legal_verdicts
from tests import test_pr18_review_regressions as fixtures


ROOT = Path(__file__).resolve().parents[1]


def judge(allowable=True, rejection="none"):
    return {"claims_allowable": allowable, "rejection_type": rejection,
            "claim_results": [{"claim_number": number, "claims_allowable": allowable,
                               "rejection_type": rejection} for number in range(1, 4)]}


@pytest.mark.parametrize("text", [
    "本案全部权利要求均不具备新颖性，应当驳回。",
    "本申请应予驳回。",
    "权利要求1欠缺创造性。",
    "权利要求1至3没有新颖性。",
    "本案所有权利要求均缺乏创造性。",
    "D1足以破坏权利要求1的新颖性。",
    "权利要求一：维持创造性审查意见。",
    "The application should be rejected.",
    "本申请不应当授予专利权。",
    "本案权利要求所述方案是显而易见的。",
])
def test_opposite_current_rejection_propositions_are_scoped_and_rejected(text):
    assert legal_verdicts.legal_verdict_conflicts(text, judge())


@pytest.mark.parametrize("text", [
    "审查员结论：本申请符合授权条件，可授予专利权。",
    "本申请可予授权。",
    "权利要求1满足授权条件。",
    "本案所有权利要求均具备创造性。",
    "本申请具备新颖性和创造性。",
])
def test_opposite_current_grant_propositions_are_rejected(text):
    assert legal_verdicts.legal_verdict_conflicts(text, judge(False, "inventive_step"))


def test_negation_and_claim_scope_preserve_supported_current_findings():
    mixed = judge(False, "inventive_step")
    mixed["claim_results"][0].update(claims_allowable=True, rejection_type="none")
    assert legal_verdicts.legal_verdict_conflicts("权利要求1可予授权；权利要求2、3应当驳回。", mixed) == []
    assert legal_verdicts.legal_verdict_conflicts("本申请应予驳回。", mixed) == []
    for text in ("本案并非不具备新颖性。", "现有证据不足以认定权利要求1缺乏创造性。",
                 "D1不能破坏权利要求1的新颖性。", "权利要求1：现有证据不足以维持新颖性或创造性审查意见。",
                 "权利要求1可能面临创造性驳回风险。", "本申请并非不符合授权条件。",
                 "本次审查不同意应予驳回。", "本案权利要求所述方案并非显而易见。"):
        assert legal_verdicts.legal_verdict_conflicts(text, judge()) == [], text
    assert legal_verdicts.legal_verdict_conflicts("权利要求2可予授权。", mixed)
    assert legal_verdicts.legal_verdict_conflicts("本案所有权利要求均可授权。", mixed)
    assert legal_verdicts.legal_verdict_conflicts("本申请可授权。", judge(None, None))


def test_source_owner_ends_at_inline_quote_and_block_quote_boundaries():
    grant = "本申请可予授权。"
    rejecting = judge(False, "inventive_step")
    for text in (f"此前OA记载：“{grant}”现依据本轮证据复核。",
                 f"申请人主张：“{grant}”现依据本轮证据复核。",
                 f"此前OA记载：\n\n> {grant}\n\n本次审查认为权利要求1缺乏创造性。"):
        assert legal_verdicts.legal_verdict_conflicts(text, rejecting) == [], text
    for text in (f"此前OA记载：“{grant}”{grant}",
                 f"此前OA记载：“{grant}”审查员认为：{grant}",
                 f"此前OA记载：\n\n> {grant}\n\n{grant}",
                 f"> {grant}"):
        assert legal_verdicts.legal_verdict_conflicts(text, rejecting), text
    assert legal_verdicts.legal_verdict_conflicts("本申请可予授权，正如先前OA所述。", rejecting)
    assert legal_verdicts.legal_verdict_conflicts("此前OA记载：“本申请可予授权”，本申请可予授权。", rejecting)
    assert legal_verdicts.legal_verdict_conflicts("本申请应予驳回，正如先前OA所述。", judge())


@pytest.mark.parametrize("text", [
    "经复核，维持先前OA的创造性审查意见，权利要求1缺乏创造性，应予驳回。",
    "采纳此前审查意见，权利要求1缺乏创造性，应予驳回。",
    "经复核，先前OA的创造性审查意见予以维持，权利要求1缺乏创造性，应予驳回。",
])
def test_current_author_adoption_treats_prior_opinion_as_object_not_speaker(text):
    facts = legal_verdicts.classify_current_legal_verdicts(text)
    assert facts and all(fact["attribution"] == "current" for fact in facts)
    assert legal_verdicts.legal_verdict_conflicts(text, judge())
    assert legal_verdicts.legal_verdict_conflicts(text, judge(False, "inventive_step")) == []


@pytest.mark.parametrize("text,owner", [
    ("先前OA认为：权利要求1缺乏创造性，应予驳回。", "historical"),
    ("先前OA认为：维持先前OA的创造性审查意见，权利要求1缺乏创造性，应予驳回。", "historical"),
    ("先前OA认为：先前OA的创造性审查意见予以维持，权利要求1缺乏创造性，应予驳回。", "historical"),
    ("申请人认为：维持先前OA的创造性审查意见，权利要求1缺乏创造性，应予驳回。", "applicant"),
    ("申请人认为：先前OA的创造性审查意见予以维持，权利要求1缺乏创造性，应予驳回。", "applicant"),
])
def test_explicit_source_owner_survives_adoption_language(text, owner):
    facts = legal_verdicts.classify_current_legal_verdicts(text)
    assert facts and all(fact["attribution"] == owner for fact in facts)
    assert legal_verdicts.legal_verdict_conflicts(text, judge()) == []


def test_prior_sentence_does_not_split_current_adoption_action_from_its_object():
    text = ("先前OA认为：权利要求1缺乏创造性，应予驳回。"
            "经复核，维持先前OA的创造性审查意见，权利要求1缺乏创造性，应予驳回。")
    parts = list(legal_verdicts._clause_parts(text))
    assert ("维持先前OA的创造性审查意见，", "continuation") in parts
    facts = legal_verdicts.classify_current_legal_verdicts(text)
    assert [fact["attribution"] for fact in facts] == ["historical", "historical", "current", "current"]
    assert legal_verdicts.legal_verdict_conflicts(text, judge())
    assert legal_verdicts.legal_verdict_conflicts(text, judge(False, "inventive_step")) == []


@pytest.mark.parametrize("speaker", ["先前OA", "申请人"])
def test_quoted_reassessment_remains_a_source_statement(speaker):
    text = f"{speaker}认为：“经复核，维持先前OA的创造性审查意见，权利要求1缺乏创造性，应予驳回。”"
    facts = legal_verdicts.classify_current_legal_verdicts(text)
    assert facts and all(fact["attribution"] in {"historical", "applicant"} for fact in facts)
    assert legal_verdicts.legal_verdict_conflicts(text, judge()) == []


@pytest.mark.parametrize("separator", ["，", "而", "且", "；"])
def test_reassessment_keeps_later_claim_predicates_independent(separator):
    text = ("先前OA认为：权利要求1缺乏创造性，应予驳回。经复核，"
            f"维持先前OA的创造性审查意见，权利要求1缺乏创造性{separator}权利要求2具备创造性。")
    facts = legal_verdicts.classify_current_legal_verdicts(text)
    assert [fact["attribution"] for fact in facts] == ["historical", "historical", "current", "current"]
    assert [(fact["claim_numbers"], fact["value"]) for fact in facts[-2:]] == [([1], False), ([2], True)]
    frozen = judge(False, "inventive_step")
    conflicts = legal_verdicts.legal_verdict_conflicts(text, frozen)
    assert len(conflicts) == 1 and "for claim 2 " in conflicts[0]
    frozen["claim_results"][1].update(claims_allowable=True, rejection_type="none")
    assert legal_verdicts.legal_verdict_conflicts(text, frozen) == []


@pytest.mark.parametrize("connector", ["而", "且"])
def test_boundary_before_first_predicate_preserves_later_claim_polarity(connector):
    text = f"权利要求1经复核，缺乏创造性{connector}权利要求2具备创造性。"
    facts = legal_verdicts.classify_current_legal_verdicts(text)
    assert [(fact["claim_numbers"], fact["value"]) for fact in facts] == [([1], False), ([2], True)]
    frozen = judge(False, "inventive_step")
    conflicts = legal_verdicts.legal_verdict_conflicts(text, frozen)
    assert len(conflicts) == 1 and "for claim 2 " in conflicts[0]
    frozen["claim_results"][1].update(claims_allowable=True, rejection_type="none")
    assert legal_verdicts.legal_verdict_conflicts(text, frozen) == []


@pytest.mark.parametrize("text,numbers", [
    ("审查员认为：权利要求1不具备创造性，权利要求2具备创造性。", [2]),
    ("权利要求1至3不具备创造性，权利要求4至6具备创造性。", [4, 5, 6]),
    ("权利要求1、2不具备创造性，权利要求3、4具备创造性。", [3, 4]),
    ("权利要求1，2不具备创造性，权利要求3，4具备创造性。", [3, 4]),
    ("权利要求1不具备创造性、权利要求2具备创造性。", [2]),
    ("审查员认为：权利要求1不具备创造性而权利要求2具备创造性。", [2]),
    ("审查员认为：权利要求1不具备创造性且权利要求2具备创造性。", [2]),
    ("权利要求1不具备创造性权利要求2具备创造性。", [2]),
    ("权利要求1不符合授权条件，权利要求2符合授权条件。", [2]),
])
def test_each_parallel_predicate_has_its_own_claim_scope_and_polarity(text, numbers):
    frozen = judge(False, "inventive_step")
    frozen["claim_results"] += [dict(frozen["claim_results"][0], claim_number=number) for number in range(4, 7)]
    conflicts = legal_verdicts.legal_verdict_conflicts(text, frozen)
    assert len(conflicts) == len(numbers)
    assert all(f"for claim {number} " in conflict for number, conflict in zip(numbers, conflicts))
    facts = legal_verdicts.classify_current_legal_verdicts(text)
    assert facts[-1]["claim_numbers"] == numbers
    assert facts[-1]["value"] is True
    mixed = json.loads(json.dumps(frozen))
    for item in mixed["claim_results"]:
        if item["claim_number"] in numbers:
            item.update(claims_allowable=True, rejection_type="none")
    assert legal_verdicts.legal_verdict_conflicts(text, mixed) == []


@pytest.mark.parametrize("text", [
    "本案全部权利要求均不具备新颖性，应当驳回，申请人可能提出复审请求。",
    "本案全部权利要求均不具备新颖性，申请人可能提出复审请求，应当驳回。",
    "权利要求1缺乏创造性且申请人可能提出复审请求。",
])
def test_uncertain_other_actor_action_does_not_hide_determinate_legal_predicate(text):
    assert legal_verdicts.legal_verdict_conflicts(text, judge())


@pytest.mark.parametrize("text", [
    "权利要求1可能不具备创造性，权利要求2或许具备创造性。",
    "权利要求1存在缺乏创造性的风险。",
    "如果补充材料排除区别，权利要求1不具备创造性，应当驳回。",
    "此前OA认为：权利要求1不具备创造性，权利要求2具备创造性。",
    "申请人认为：权利要求1不具备创造性，权利要求2具备创造性。",
    "此前OA记载：“权利要求1不具备创造性，权利要求2具备创造性。”现依据本轮证据复核。",
    "此前OA认为：权利要求1不具备创造性而权利要求2具备创造性。",
    "申请人认为：权利要求1不具备创造性且权利要求2具备创造性。",
    "权利要求1不具备创造性而先前OA的创造性审查意见认为权利要求2具备创造性。",
])
def test_uncertainty_and_source_attribution_follow_their_own_propositions(text):
    assert legal_verdicts.legal_verdict_conflicts(text, judge(False, "inventive_step")) == []


def test_source_quote_end_and_current_speaker_reset_parallel_attribution():
    frozen = judge(False, "inventive_step")
    for text in ("此前OA记载：“权利要求1具备创造性。”权利要求2具备创造性。",
                 "申请人认为：权利要求1具备创造性，审查员认为：权利要求2具备创造性。",
                 "此前OA认为权利要求1具备创造性。权利要求2具备创造性。"):
        conflicts = legal_verdicts.legal_verdict_conflicts(text, frozen)
        assert len(conflicts) == 1
        assert "for claim 2 " in conflicts[0]
    assert len(legal_verdicts.legal_verdict_conflicts("申请人认为权利要求1不具备创造性而审查员认为权利要求2不具备创造性。", judge())) == 1
    assert legal_verdicts.legal_verdict_conflicts("权利要求1与权利要求2均不具备创造性。", frozen) == []
    facts = legal_verdicts.classify_current_legal_verdicts("权利要求1与权利要求2均不具备创造性。")
    assert facts[0]["claim_numbers"] == [1, 2]


def _preserved(case, dispatch):
    paths = [case.case / item["path"] for item in dispatch["selected_inputs"]]
    paths.extend(case.case / relative for relative in case.snapshot_files)
    return {path: path.read_bytes() for path in paths}


def _record(name, data):
    if directory := os.environ.get("IA01_EVIDENCE"):
        target = Path(directory) / f"{name}.json"
        target.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def _accept_receipt(case, dispatch, *, success):
    command = [sys.executable, str(case.checkout / "scripts" / "coordinator_action.py"),
               "--state", str(case.state_path), "accept", "--payload-json",
               json.dumps({"task_key": "report", "attempt_id": dispatch["attempt_id"]})]
    completed = subprocess.run(command, capture_output=True, text=True, check=False)
    assert completed.returncode == (0 if success else 1), completed.stdout + completed.stderr
    receipt = {"command": command, "returncode": completed.returncode,
               "stdout": completed.stdout, "stderr": completed.stderr}
    if success:
        receipt.update(json.loads(completed.stdout))
    return receipt


def test_current_prior_oa_adoption_report_rejects_all_cli_gates_but_history_and_applicant_pass():
    helper = fixtures.PR18ReviewRegressions("runTest")
    case = helper._case_with_judge()
    try:
        dispatch = case.run_action("start", {"agent": "report", "executor": {
            "mode": "coordinator", "execution_id": "pr19-prior-oa-adoption-report"}})["dispatch"]
        helper._write_report_using_dispatch_only(case, dispatch)
        draft = case.case / dispatch["draft_file"]
        original = draft.read_text()
        state_bytes = case.state_path.read_bytes()
        preserved = _preserved(case, dispatch)
        output = case.case / dispatch["output_file"]
        final_manifest = output.with_name("report.json")
        stage_manifest = (case.case / dispatch["manifest_file"]).read_bytes()
        spec = importlib.util.spec_from_file_location("pr19_report_publisher", ROOT / "scripts/prepare_report_result.py")
        publisher = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(publisher)
        results = []
        for name, sentence in (
            ("current-adoption", "经复核，维持先前OA的创造性审查意见，权利要求1缺乏创造性，应予驳回。"),
            ("current-object-maintenance", "经复核，先前OA的创造性审查意见予以维持，权利要求1缺乏创造性，应予驳回。"),
            ("prior-sentence-current-adoption", "先前OA认为：权利要求1缺乏创造性，应予驳回。经复核，维持先前OA的创造性审查意见，权利要求1缺乏创造性，应予驳回。"),
        ):
            draft.write_text(original.replace("## 新颖性", "## 审查意见\n\n" + sentence + "\n\n## 新颖性", 1))
            operations = {}
            for mode in ("check", "publish"):
                result = helper._report_cli(case, dispatch, mode)
                assert result.returncode == 1, result.stdout + result.stderr
                assert "current legal conclusion" in result.stdout
                operations[mode] = {"returncode": result.returncode, "stdout": result.stdout, "stderr": result.stderr}
                assert case.state_path.read_bytes() == state_bytes and not output.exists()
            # Directly written candidates must also fail independent acceptance.
            output.write_bytes(draft.read_bytes())
            final_manifest.write_bytes(publisher._final_manifest_bytes(draft.read_bytes(), stage_manifest))
            operations["accept"] = _accept_receipt(case, dispatch, success=False)
            assert "current legal conclusion" in str(operations["accept"])
            assert case.state_path.read_bytes() == state_bytes
            assert output.read_bytes() == draft.read_bytes()
            assert all(path.read_bytes() == data for path, data in preserved.items())
            results.append({"name": name, "operations": operations, "state_unchanged": True,
                            "state_sha256": hashlib.sha256(state_bytes).hexdigest(),
                            "frozen_input_sha256s": {str(path.relative_to(case.case)): hashlib.sha256(data).hexdigest()
                                                     for path, data in preserved.items()},
                            "draft_sha256": hashlib.sha256(draft.read_bytes()).hexdigest()})
            output.unlink()
            final_manifest.unlink()
        controls = (
            "先前OA认为：权利要求1缺乏创造性，应予驳回。\n\n"
            "先前OA认为：维持先前OA的创造性审查意见，权利要求1缺乏创造性，应予驳回。\n\n"
            "申请人认为：维持先前OA的创造性审查意见，权利要求1缺乏创造性，应予驳回。\n\n"
            "先前OA认为：“经复核，维持先前OA的创造性审查意见，权利要求1缺乏创造性，应予驳回。”\n\n"
            "申请人认为：“经复核，维持先前OA的创造性审查意见，权利要求1缺乏创造性，应予驳回。”\n\n"
            "经复核，不予维持先前OA的创造性审查意见，权利要求1具备创造性，符合授权条件。\n\n"
        )
        draft.write_text(original.replace("## 新颖性", "## 审查意见\n\n" + controls + "## 新颖性", 1))
        operations = {}
        for mode in ("check", "publish"):
            result = helper._report_cli(case, dispatch, mode)
            assert result.returncode == 0, result.stdout + result.stderr
            operations[mode] = {"returncode": result.returncode, "stdout": result.stdout, "stderr": result.stderr}
            assert case.state_path.read_bytes() == state_bytes
        operations["accept"] = _accept_receipt(case, dispatch, success=True)
        result = subprocess.run([sys.executable, str(ROOT / "scripts/validate_workflow_contract.py"),
                                 "--task", str(case.case)], capture_output=True, text=True)
        assert result.returncode == 0, result.stdout + result.stderr
        operations["workspace_after_accept"] = {"returncode": result.returncode, "stdout": result.stdout, "stderr": result.stderr}
        assert all(path.read_bytes() == data for path, data in preserved.items())
        _record("pr19-current-adoption-report-cli", {"negative_controls": results,
                "historical_applicant_and_consistent_current_positive": operations,
                "frozen_inputs_unchanged": True, "published_sha256": hashlib.sha256(output.read_bytes()).hexdigest()})
    finally:
        helper.doCleanups()


def test_report_actual_check_publish_accept_reject_current_opposition_and_hidden_canonical():
    helper = fixtures.PR18ReviewRegressions("runTest")
    case = helper._case_with_judge()
    results = []
    try:
        dispatch = case.run_action("start", {"agent": "report", "executor": {"mode": "coordinator", "execution_id": "ia01-visible-author-gate"}})["dispatch"]
        helper._write_report_using_dispatch_only(case, dispatch)
        draft = case.case / dispatch["draft_file"]
        original = draft.read_text()
        state_bytes = case.state_path.read_bytes()
        preserved = _preserved(case, dispatch)
        output = case.case / dispatch["output_file"]
        final_manifest = output.with_name("report.json")
        stage_manifest = (case.case / dispatch["manifest_file"]).read_bytes()
        variants = [("novelty_and_rejection", "本案全部权利要求均不具备新颖性，应当驳回。"),
                    ("grant_denied", "本申请不符合授权条件。"),
                    ("grant_negative_modal", "本申请不应当授予专利权。"),
                    ("inventive_lacking", "权利要求1缺乏创造性。"),
                    ("claim_range", "权利要求1至3应予驳回。"),
                    ("opinion_upheld", "权利要求一：维持创造性审查意见。"),
                    ("inline_attribution_ended", "此前OA记载：“本案缺乏创造性。”审查员认为：本案缺乏创造性。"),
                    ("quote_block_ended", "先前OA记载：\n\n> 本案缺乏创造性。\n\n本申请应予驳回。")]
        variants.append(("author_assertion_before_cited_source", "本申请应予驳回，正如先前OA所述。"))
        variants.extend([
            ("unrelated_uncertain_tail", "本案全部权利要求均不具备新颖性，应当驳回，申请人可能提出复审请求。"),
            ("mixed_claim_polarity", "权利要求1具备新颖性，权利要求2不具备新颖性。"),
            ("mixed_claim_ranges", "权利要求1至3具备创造性，权利要求4至6不具备创造性。"),
            ("mixed_claim_lists", "权利要求1、2具备新颖性，权利要求3、4不具备新颖性。"),
            ("mixed_claim_enumeration", "权利要求1具备创造性、权利要求2不具备创造性。"),
            ("mixed_claim_conjunction_er", "权利要求1具备新颖性而权利要求2不具备新颖性。"),
            ("mixed_claim_conjunction_qie", "权利要求1具备创造性且权利要求2不具备创造性。"),
            ("mixed_claim_continuous_subjects", "权利要求1具备新颖性权利要求2不具备新颖性。"),
            ("extra_authority_label", "案件结论：建议驳回。"),
        ])
        texts = [(name, original.replace("## 新颖性", "## 审查意见\n\n" + sentence + "\n\n## 新颖性", 1)) for name, sentence in variants]
        canonical = original[original.index("## 逐项权利要求与全文证据"):original.index("<!-- REPORT_END -->")]
        for kind, wrapper in (("html_comment", "<!--\n{body}\n-->"), ("hidden_html", '<div hidden>\n{body}\n</div>')):
            texts.append((kind, original.replace(canonical, wrapper.format(body=canonical))))
        spec = importlib.util.spec_from_file_location("report_gate_publish", ROOT / "scripts" / "prepare_report_result.py")
        publisher = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(publisher)
        for name, text in texts:
            draft.write_text(text)
            checks = {}
            for mode in ("check", "publish"):
                result = helper._report_cli(case, dispatch, mode)
                assert result.returncode != 0, name + result.stdout + result.stderr
                assert "current legal conclusion" in result.stdout or "Report requires one" in result.stdout or "authoritative conclusion label" in result.stdout
                checks[mode] = {"returncode": result.returncode, "stdout": result.stdout, "stderr": result.stderr}
                assert not output.exists()
            assert case.state_path.read_bytes() == state_bytes
            # A role can write an output directly. The independent accept CLI
            # must recheck semantics rather than trust the publisher was used.
            output.write_bytes(draft.read_bytes())
            final_manifest.write_bytes(publisher._final_manifest_bytes(draft.read_bytes(), stage_manifest))
            rejected = _accept_receipt(case, dispatch, success=False)
            assert "current legal conclusion" in str(rejected) or "Report requires one" in str(rejected) or "authoritative conclusion label" in str(rejected), rejected
            checks["accept"] = rejected
            assert case.state_path.read_bytes() == state_bytes
            assert output.read_bytes() == draft.read_bytes()
            for path, data in preserved.items():
                assert path.read_bytes() == data
            output.unlink()
            final_manifest.unlink()
            results.append({"name": name, "draft_sha256": hashlib.sha256(draft.read_bytes()).hexdigest(), "state_unchanged": True, "frozen_inputs_unchanged": True, "operations": checks})
        _record("report-negative-cli", results)
    finally:
        helper.doCleanups()


def test_report_canonical_current_judge_can_discuss_prior_oa_then_reopen_rejects_unrelated_uncertainty():
    helper = fixtures.PR18ReviewRegressions("runTest")
    original_prepare = fixtures.acceptance.CoordinatorV7AcceptanceTest.run_prepare_result
    conclusion = "现有证据不足以支持先前OA的新颖性审查意见，所选文献未公开每项必要特征。"

    def prepare_with_current_judge_reference(case, key, attempt_id, mode):
        if key == "judge" and mode == "publish":
            attempt = next(item for item in case.read_state()["tasks"][key]["attempts"] if item["attempt_id"] == attempt_id)
            draft = case.case / attempt["attempt_dir"] / "result.preflight.json"
            result = json.loads(draft.read_text())
            result["novelty_conclusion"] = conclusion
            draft.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
        return original_prepare(case, key, attempt_id, mode)

    try:
        with patch.object(fixtures.acceptance.CoordinatorV7AcceptanceTest, "run_prepare_result", prepare_with_current_judge_reference):
            case = helper._case_with_judge()
        dispatch = case.run_action("start", {"agent": "report", "executor": {"mode": "coordinator", "execution_id": "ia-r2-current-judge-reference"}})["dispatch"]
        helper._write_report_using_dispatch_only(case, dispatch)
        draft = case.case / dispatch["draft_file"]
        assert "新颖性结论：" + conclusion in draft.read_text()
        assert dispatch["role_io"]["report_semantics"]["judge_summary"]["novelty_conclusion"] == conclusion
        preserved = _preserved(case, dispatch)
        before = case.state_path.read_bytes()
        operations = {}
        for mode in ("check", "publish"):
            result = helper._report_cli(case, dispatch, mode)
            assert result.returncode == 0, result.stdout + result.stderr
            operations[mode] = {"returncode": result.returncode, "stdout": result.stdout, "stderr": result.stderr}
            assert case.state_path.read_bytes() == before
        operations["accept"] = _accept_receipt(case, dispatch, success=True)
        assert operations["accept"]["status"] == "accepted"
        spec = importlib.util.spec_from_file_location("report_r2_contract", ROOT / "scripts" / "validate_workflow_contract.py")
        validator = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(validator)
        assert validator.validate_task_workspace(case.case) == []
        for path, data in preserved.items():
            assert path.read_bytes() == data
        historical = {case.case / dispatch[key]: (case.case / dispatch[key]).read_bytes() for key in ("output_file", "manifest_file")}
        historical[(case.case / dispatch["output_file"]).with_name("report.json")] = (case.case / dispatch["output_file"]).with_name("report.json").read_bytes()
        case.run_action("intervene", {"kind": "reopen_selection", "task_key": "report", "reason": "recheck current Report prose against the unchanged Judge"})
        second = case.run_action("start", {"agent": "report", "executor": {"mode": "coordinator", "execution_id": "ia-r2-current-tail-rejected"}})["dispatch"]
        helper._write_report_using_dispatch_only(case, second)
        draft2 = case.case / second["draft_file"]
        draft2.write_text(draft2.read_text().replace("## 新颖性", "## 审查意见\n\n本案全部权利要求均不具备新颖性，应当驳回，申请人可能提出复审请求。\n\n## 新颖性", 1))
        state2 = case.state_path.read_bytes()
        frozen2 = _preserved(case, second)
        rejected_operations = {}
        output2 = case.case / second["output_file"]
        for mode in ("check", "publish"):
            result = helper._report_cli(case, second, mode)
            assert result.returncode == 1, result.stdout + result.stderr
            assert "current legal conclusion" in result.stdout
            rejected_operations[mode] = {"returncode": result.returncode, "stdout": result.stdout, "stderr": result.stderr}
            assert case.state_path.read_bytes() == state2
            assert not output2.exists()
        spec = importlib.util.spec_from_file_location("report_r2_publish", ROOT / "scripts" / "prepare_report_result.py")
        publisher = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(publisher)
        output2.write_bytes(draft2.read_bytes())
        output2.with_name("report.json").write_bytes(publisher._final_manifest_bytes(draft2.read_bytes(), (case.case / second["manifest_file"]).read_bytes()))
        rejected_operations["accept"] = _accept_receipt(case, second, success=False)
        assert "current legal conclusion" in str(rejected_operations["accept"])
        assert case.state_path.read_bytes() == state2
        for path, data in {**preserved, **historical, **frozen2}.items():
            assert path.read_bytes() == data
        _record("report-current-judge-prior-oa-and-reopened-tail", {
            "canonical": operations, "reopened_tail": rejected_operations,
            "judge_conclusion": conclusion, "judge_bytes_unchanged": True,
            "frozen_inputs_unchanged": True, "historical_report_bytes_unchanged": True,
            "historical_sha256": {str(path.relative_to(case.case)): hashlib.sha256(data).hexdigest() for path, data in historical.items()},
        })
    finally:
        helper.doCleanups()


def test_report_actual_check_publish_accept_allows_history_applicant_and_supported_author_prose():
    helper = fixtures.PR18ReviewRegressions("runTest")
    case = helper._case_with_judge()
    try:
        dispatch = case.run_action("start", {"agent": "report", "executor": {"mode": "coordinator", "execution_id": "ia01-attributed-control"}})["dispatch"]
        helper._write_report_using_dispatch_only(case, dispatch)
        draft = case.case / dispatch["draft_file"]
        original = draft.read_text()
        controls = ("## 既往审查意见\n\n以下仅引用先前 OA 的意见，当前结论仍以最终结论为准：\n\n"
                    "> 案件结论：建议驳回\n> 本案全部权利要求均不具备新颖性，应当驳回。\n\n"
                    "## 申请人意见\n\n申请人主张：“本案全部权利要求缺乏创造性，应予驳回。”\n\n"
                    "## 本次审查意见\n\n本申请符合授权条件，可予授权。权利要求1至3具备新颖性。\n"
                    "权利要求1，2具备创造性，权利要求3至6具备创造性。\n"
                    "本案全部权利要求可能缺乏新颖性。权利要求1存在缺乏创造性的风险。\n"
                    "若该证据已补全，权利要求2不具备新颖性。\n\n"
                    "<!-- 不可见注释：本案全部权利要求均不具备新颖性，应当驳回。 -->\n\n")
        draft.write_text(original.replace("## 新颖性", controls + "## 新颖性", 1))
        before = case.state_path.read_bytes()
        preserved = _preserved(case, dispatch)
        operations = {}
        for mode in ("check", "publish"):
            result = helper._report_cli(case, dispatch, mode)
            assert result.returncode == 0, result.stdout + result.stderr
            operations[mode] = {"returncode": result.returncode, "stdout": result.stdout, "stderr": result.stderr}
            assert case.state_path.read_bytes() == before
        operations["accept"] = _accept_receipt(case, dispatch, success=True)
        assert operations["accept"]["status"] == "accepted"
        for path, data in preserved.items():
            assert path.read_bytes() == data
        _record("report-positive-cli", {"operations": operations, "frozen_inputs_unchanged": True,
                                      "published_sha256": hashlib.sha256((case.case / dispatch["output_file"]).read_bytes()).hexdigest()})
    finally:
        helper.doCleanups()
