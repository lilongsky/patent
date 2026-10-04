"""Black-box v7 coordinator acceptance tests using the isolated evidence snapshot.

The tests copy the exact production artifacts named by the immutable snapshot
manifest into a temporary checkout.  They then invoke the real coordinator,
dispatcher, result publisher, and business acceptance validators; no provider
or live project state is used.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
SNAPSHOT = ROOT / "tests" / "fixtures" / "coordinator-v7-case"
PUBLICATION = "CN116541649A"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class CoordinatorV7AcceptanceTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(
            prefix="coordinator-v7-acceptance-", dir="/private/tmp"
        )
        self.temp_root = Path(self.temp.name)
        self.checkout = self.temp_root / "checkout"
        self.workspace = self.checkout / "workspace"
        self.workspace.mkdir(parents=True)
        (self.checkout / ".git").write_text("gitdir: /tmp/acceptance-worktree\n", encoding="utf-8")

        # Run the actual scripts from a disposable checkout so their repository
        # boundary and result-template paths resolve exactly as in production.
        shutil.copytree(ROOT / "scripts", self.checkout / "scripts")
        shutil.copytree(ROOT / ".codex" / "result-templates", self.checkout / ".codex" / "result-templates")
        shutil.copytree(
            ROOT / ".agents" / "skills" / "fetch-document",
            self.checkout / ".agents" / "skills" / "fetch-document",
        )

        self.case = self.workspace / PUBLICATION
        initialized = subprocess.run(
            [
                "python3", str(self.checkout / "scripts" / "start_workflow_case.py"),
                "--workspace-root", str(self.case), "--publication-number", PUBLICATION,
            ],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(initialized.returncode, 0, initialized.stdout + initialized.stderr)
        self.state_path = self.case / "workflow_state.json"
        self.snapshot_files = self._copy_snapshot_artifacts()

    def tearDown(self) -> None:
        self.temp.cleanup()

    def _copy_snapshot_artifacts(self) -> dict[str, bytes]:
        manifest_path = SNAPSHOT / "snapshot-manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        copied: dict[str, bytes] = {}
        for relative, expected in manifest["files"].items():
            payload = (SNAPSHOT / relative).read_bytes()
            self.assertEqual(len(payload), expected["bytes"], relative)
            self.assertEqual(_sha(payload), expected["sha256"], relative)
            target = self.case / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(payload)
            copied[relative] = payload
        self.assertEqual(len(copied), 14)
        return copied

    def run_action(self, action: str, payload: dict[str, Any] | None = None, *, success: bool = True) -> dict[str, Any]:
        completed = subprocess.run(
            [
                "python3", str(self.checkout / "scripts" / "coordinator_action.py"),
                "--state", str(self.state_path), action,
                "--payload-json", json.dumps(payload or {}, ensure_ascii=False),
            ],
            capture_output=True, text=True, check=False,
        )
        if success:
            self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
            return json.loads(completed.stdout)
        self.assertNotEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        return {"error": completed.stderr.strip(), "stdout": completed.stdout}

    def run_prepare_result(self, task_key: str, attempt_id: str, mode: str) -> dict[str, Any]:
        completed = subprocess.run(
            [
                "python3", str(self.checkout / "scripts" / "prepare_agent_result.py"),
                "--task", str(self.case), "--task-key", task_key,
                "--attempt-id", attempt_id, f"--{mode}",
            ],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        return json.loads(completed.stdout)

    def run_prepare_result_rejected(self, task_key: str, attempt_id: str, mode: str) -> str:
        completed = subprocess.run(
            [
                "python3", str(self.checkout / "scripts" / "prepare_agent_result.py"),
                "--task", str(self.case), "--task-key", task_key,
                "--attempt-id", attempt_id, f"--{mode}",
            ],
            capture_output=True, text=True, check=False,
        )
        self.assertNotEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        return completed.stdout + completed.stderr

    def verify_published_result(self, task_key: str, attempt_id: str) -> dict[str, Any]:
        code = f"""
import importlib.util, json, sys
p = {str(self.checkout / 'scripts' / 'prepare_agent_result.py')!r}
s = importlib.util.spec_from_file_location('acceptance_result', p)
m = importlib.util.module_from_spec(s)
s.loader.exec_module(m)
try:
    print(json.dumps(m.verify_published_result(__import__('pathlib').Path({str(self.case)!r}), {task_key!r}, {attempt_id!r}), ensure_ascii=False))
except Exception as exc:
    print(json.dumps({{'error': str(exc), 'issues': getattr(exc, 'issues', None), 'type': type(exc).__name__}}, ensure_ascii=False))
    sys.exit(1)
"""
        completed = subprocess.run(["python3", "-c", code], capture_output=True, text=True, check=False)
        detail = completed.stdout.strip() or completed.stderr.strip()
        self.assertEqual(completed.returncode, 0, detail)
        return json.loads(completed.stdout)

    def read_state(self) -> dict[str, Any]:
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def write_state(self, state: dict[str, Any]) -> None:
        self.state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def register_report_material(self) -> tuple[str, dict[str, Any]]:
        report_path = self.case / next(
            relative for relative in self.snapshot_files
            if relative.startswith("manual_inputs/review_support_document/")
        )
        registered = self.run_action(
            "register-material",
            {
                "source": str(report_path),
                "source_kind": "file",
                "source_type": "user",
                "purposes": ["document_review", "novelty_search"],
                "requested_actions": ["fetch", "compare"],
                "required_by": "user_explicit_all",
            },
        )
        state = self.read_state()
        return registered["material_id"], state

    def install_legacy_selected_review_basis(self) -> dict[str, dict[str, Any]]:
        """Bind only snapshot artifacts as already-selected contract-6 inputs."""
        state = self.read_state()
        task_info = json.loads((self.case / "task_info.json").read_text(encoding="utf-8"))
        state["prior_art_cutoff_date"] = task_info["prior_art_cutoff_date"]

        def install_selected(
            task_key: str,
            agent: str,
            relative_result: str,
            artifact_paths: list[str],
            **task_metadata: Any,
        ) -> dict[str, Any]:
            result_bytes = (self.case / relative_result).read_bytes()
            attempt = {
                "attempt_id": "attempt_001",
                "status": "completed",
                "contract_version": 6,
                "attempt_dir": str(Path(relative_result).parent),
                "output_file": relative_result,
                "input_files": [],
                "artifact_files": artifact_paths,
                "result_sha256": _sha(result_bytes),
                **task_metadata,
            }
            state["tasks"][task_key] = {
                "agent": agent,
                "status": "completed",
                "selected_attempt": "attempt_001",
                "attempts": [attempt],
                **task_metadata,
            }
            return attempt

        target_result = "attempts/target_patent/attempt_001/result.json"
        target_fulltext = "attempts/target_patent/attempt_001/fulltext.md"
        install_selected(
            "target_patent", "fetch", target_result, [target_fulltext],
            mode="target_patent", publication_number=PUBLICATION,
        )
        target_fulltext_hash = _sha((self.case / target_fulltext).read_bytes())
        state["target_patent"].update({
            "status": "success",
            "selected_f_attempt": "attempt_001",
            "selected_result_file": target_result,
            "selected_fulltext_file": target_fulltext,
            "selected_fulltext_sha256": target_fulltext_hash,
        })
        feature_result = "attempts/feature/attempt_001/result.json"
        install_selected("feature", "feature", feature_result, [])

        selected_fetches: dict[str, dict[str, Any]] = {}
        for doc_id in ("CN115034454A", "CN115659845A"):
            prefix = f"attempts/fetch_{doc_id}/attempt_001/"
            result_path = prefix + "result.json"
            fulltext = prefix + "fulltext.md"
            result = json.loads((self.case / result_path).read_text(encoding="utf-8"))
            artifacts = [fulltext]
            pdf = prefix + f"downloads/{doc_id}.pdf"
            if (self.case / pdf).is_file():
                artifacts.append(pdf)
            install_selected(
                f"fetch_{doc_id}", "fetch", result_path, artifacts,
                mode="comparative_docs", doc_id=doc_id, doc_type="patent",
                input_origin="user_publication_id",
                source_round_id="user_provided", search_goal="user_provided",
            )
            fetched = json.loads((self.case / result_path).read_text(encoding="utf-8"))
            selected_fetches[doc_id] = {
                "task_key": f"fetch_{doc_id}",
                "attempt_id": "attempt_001",
                "result_file": result_path,
                "fulltext_file": fulltext,
                "fulltext_sha256": _sha((self.case / fulltext).read_bytes()),
                "fetch_result": fetched,
            }
            state["documents"][doc_id] = {
                "doc_id": doc_id,
                "doc_type": "patent",
                "task_key": f"fetch_{doc_id}",
                "status": "success",
                "selected_f_attempt": "attempt_001",
                "selected_result_file": result_path,
                "selected_fulltext_file": fulltext,
                "selected_fulltext_sha256": selected_fetches[doc_id]["fulltext_sha256"],
                "fulltext_sha256": selected_fetches[doc_id]["fulltext_sha256"],
            }

        self.write_state(state)
        return selected_fetches

    def write_candidate_fetch_receipt(self, task_key: str, attempt_id: str) -> dict[str, Any]:
        state = self.read_state()
        task = state["tasks"][task_key]
        attempt = next(item for item in task["attempts"] if item["attempt_id"] == attempt_id)
        doc_id = attempt["doc_id"]
        old = json.loads(
            (self.case / f"attempts/fetch_{doc_id}/attempt_001/result.json").read_text(encoding="utf-8")
        )
        raw_fulltext = f"attempts/fetch_{doc_id}/attempt_001/fulltext.md"
        raw_hash = _sha((self.case / raw_fulltext).read_bytes())
        fulltext_rel = attempt["fulltext_output_file"]
        fulltext_data = (self.case / raw_fulltext).read_bytes()
        fulltext_path = self.case / fulltext_rel
        fulltext_path.parent.mkdir(parents=True, exist_ok=True)
        fulltext_path.write_bytes(fulltext_data)
        evidence = {
            "path": raw_fulltext,
            "sha256": raw_hash,
            "locator": "selected full-text publication identity and date",
        }
        result = {
            "task_key": task_key,
            "attempt_id": attempt_id,
            "task_id": PUBLICATION,
            "mode": "candidate_document",
            "status": "success",
            "method": "existing_file",
            "file_path": fulltext_rel,
            "char_count": len(fulltext_data.decode("utf-8")),
            "attempts": [{
                "source": "existing_file",
                "status": "success",
                "raw_evidence_path": raw_fulltext,
                "raw_evidence_sha256": raw_hash,
            }],
            "error_code": None,
            "error": None,
            "fetch_contract_version": 7,
            "source": attempt["source"],
            "purpose": attempt["purpose"],
            "doc_type": attempt["doc_type"],
            "doc_id": attempt["doc_id"],
            "identity_kind": attempt["identity_kind"],
            "identity_check": {
                "status": "verified",
                "observed_identity": {"kind": attempt["identity_kind"], "value": attempt["doc_id"]},
                "evidence": evidence,
            },
            "publication_date_status": "verified",
            "publication_date": old["publication_date"],
            "publication_date_evidence": evidence,
            "fulltext_sha256": _sha(fulltext_data),
        }
        result_path = self.case / attempt["output_file"]
        result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return result

    def register_and_resolve_legacy_fetch_candidate(
        self, doc_id: str, selected: dict[str, Any]
    ) -> str:
        registered = self.run_action(
            "register-material",
            {
                "source": doc_id,
                "source_kind": "reference",
                "source_type": "user",
                "purposes": ["document_review"],
                "requested_actions": ["fetch", "compare"],
                "required_by": "user_explicit_all",
            },
        )
        candidate_id = registered["candidate_ids"][0]
        result_path = selected["result_file"]
        result = selected["fetch_result"]
        self.run_action(
            "intervene",
            {
                "kind": "resolve_identity",
                "candidate_id": candidate_id,
                "reason": "the selected legacy Fetch receipt is used as controlled identity and date evidence",
                "verification": {
                    "status": "verified",
                    "resolved_identity": {"kind": "publication_number", "value": doc_id},
                    "publication_date_status": "verified",
                    "publication_date": result["publication_date"],
                    "evidence_path": result_path,
                    "evidence_sha256": _sha((self.case / result_path).read_bytes()),
                    "source": "selected legacy Fetch receipt",
                    "observed_at": "2026-09-23T00:00:00Z",
                },
            },
        )
        return candidate_id

    def start_compare_from_selected_fetch(
        self, doc_id: str, candidate_id: str, fetch_task_key: str
    ) -> dict[str, Any]:
        return self.run_action(
            "start",
            {
                "agent": "compare",
                "candidate_id": candidate_id,
                "fetch_task_key": fetch_task_key,
                "executor": {"mode": "coordinator", "execution_id": f"acceptance-compare-{doc_id}-{candidate_id}"},
            },
        )

    def publish_legacy_fetch_compare(
        self, doc_id: str, candidate_id: str, selected: dict[str, Any], dispatch: dict[str, Any],
    ) -> dict[str, Any]:
        task_key, attempt_id = dispatch["task_key"], dispatch["attempt_id"]
        self.assertTrue((self.case / dispatch["draft_file"]).is_file())
        donor_relative = f"attempts/compare_{doc_id}/attempt_001/result.preflight.json"
        donor = json.loads((self.case / donor_relative).read_text(encoding="utf-8"))
        attempt = next(
            item for item in self.read_state()["tasks"][task_key]["attempts"]
            if item["attempt_id"] == attempt_id
        )
        fetch_result = selected["fetch_result"]
        if fetch_result.get("mode") == "candidate_document":
            purpose = fetch_result["purpose"]
            source = fetch_result["source"]
            search_goal = None if purpose == "document_review" else purpose
        else:
            purpose = "document_review"
            source = {
                "provenance": "user",
                "source_material_id": None,
                "source_candidate_id": candidate_id,
                "source_round_id": None,
            }
            search_goal = None
        info = json.loads((self.case / "task_info.json").read_text(encoding="utf-8"))
        donor.update({
            "task_id": PUBLICATION,
            "task_key": task_key,
            "attempt_id": attempt_id,
            "task_info_file": "task_info.json",
            "task_info_sha256": _sha((self.case / "task_info.json").read_bytes()),
            "a_result_file": attempt["output_file"],
            "source_round_id": None,
            "search_goal": search_goal,
            "d_result_file": None,
            "h_result_file": None,
            "doc_type": "patent",
            "external_doc_id": None,
            "selected_fulltext_file": selected["fulltext_file"],
            "selected_fulltext_sha256": selected["fulltext_sha256"],
            "source": source,
            "purpose": purpose,
        })
        # Preserve the original historical Compare analysis while rebinding
        # only the task, selected legacy Fetch, and current Feature provenance.
        donor["claims_sha256"] = hashlib.sha256(
            json.dumps(info["claims"], ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        feature_file = "attempts/feature/attempt_001/result.json"
        donor["feature_result_file"] = feature_file
        donor["feature_result_sha256"] = _sha((self.case / feature_file).read_bytes())
        draft = self.case / attempt["attempt_dir"] / "result.preflight.json"
        draft.write_text(json.dumps(donor, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        published = self.run_prepare_result(task_key, attempt_id, "publish")
        self.assertEqual(published["status"], "published", published)
        verified = self.verify_published_result(task_key, attempt_id)
        self.assertEqual(verified["status"], "published", verified)
        accepted = self.run_action("accept", {"task_key": task_key, "attempt_id": attempt_id})
        self.assertEqual(accepted["status"], "accepted")
        return accepted

    def publish_selected_judge(
        self, *, legal_reference: str | None = None, expect_temporal_rejection: bool = False,
        execution_id: str = "acceptance-judge",
    ) -> dict[str, Any]:
        dispatch = self.run_action(
            "start",
            {
                "agent": "judge",
                "executor": {"mode": "coordinator", "execution_id": execution_id},
            },
        )["dispatch"]
        task_key, attempt_id = dispatch["task_key"], dispatch["attempt_id"]
        state = self.read_state()
        attempt = next(item for item in state["tasks"][task_key]["attempts"] if item["attempt_id"] == attempt_id)
        task_info = json.loads((self.case / "task_info.json").read_text(encoding="utf-8"))
        feature_file = "attempts/feature/attempt_001/result.json"
        feature = json.loads((self.case / feature_file).read_text(encoding="utf-8"))
        compare_tasks = [
            (key, task) for key, task in state["tasks"].items()
            if task.get("agent") == "compare" and task.get("selected_attempt")
        ]
        compare_files = []
        compare_hashes = []
        for key, task in compare_tasks:
            selected_attempt = task["selected_attempt"]
            record = next(item for item in task["attempts"] if item["attempt_id"] == selected_attempt)
            compare_files.append(record["output_file"])
            compare_hashes.append(_sha((self.case / record["output_file"]).read_bytes()))

        necessary_by_claim = {
            item["claim_number"]: item["necessary_feature_ids"]
            for item in feature["claim_feature_sets"]
        }
        missing_features = []
        claim_results = []
        for claim in task_info["claims"]:
            number = claim["claim_number"]
            missing = list(necessary_by_claim[number])
            for feature_id in missing:
                if feature_id not in missing_features:
                    missing_features.append(feature_id)
            refs = [legal_reference] if legal_reference is not None else []
            claim_results.append({
                "claim_number": number,
                "claims_allowable": True,
                "rejection_type": "none",
                "missing_features": missing,
                "compare_doc_ids": refs,
            })

        manifest = [
            {"path": path, "sha256": _sha((self.case / path).read_bytes())}
            for path in attempt["input_files"]
        ]
        draft_path = self.case / attempt["attempt_dir"] / "result.preflight.json"
        draft = json.loads(draft_path.read_text(encoding="utf-8"))
        draft.update({
            "task_id": task_info["publication_number"],
            "task_key": task_key,
            "attempt_id": attempt_id,
            "prior_art_cutoff_date": task_info["prior_art_cutoff_date"],
            "task_info_file": "task_info.json",
            "task_info_sha256": _sha((self.case / "task_info.json").read_bytes()),
            "claims_sha256": hashlib.sha256(json.dumps(
                task_info["claims"], ensure_ascii=False, sort_keys=True, separators=(",", ":"),
            ).encode("utf-8")).hexdigest(),
            "feature_result_file": feature_file,
            "feature_result_sha256": _sha((self.case / feature_file).read_bytes()),
            "compare_result_files": compare_files,
            "compare_result_sha256s": compare_hashes,
            "claims_allowable": True,
            "rejection_type": "none",
            "closest_prior_art_id": None,
            "secondary_prior_art_ids": [legal_reference] if legal_reference is not None else [],
            "missing_features": missing_features,
            "novelty_conclusion": "The selected comparisons do not establish every necessary feature of any claim; no novelty rejection is supported by this record.",
            "inventive_step_conclusion": "The selected comparisons do not establish a supported inventive-step rejection; the result is limited to the selected materials.",
            "input_manifest": manifest,
            "evidence_manifest": manifest,
            "claim_results": claim_results,
            "common_knowledge_evidence": [],
        })
        for field in ("legal_conclusion_ready", "conclusion_status", "evidence_search_request", "not_citable_documents"):
            draft.pop(field, None)
        draft_path.write_text(json.dumps(draft, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if expect_temporal_rejection:
            validator_code = f"""
import importlib.util, json
from pathlib import Path
p = {str(self.checkout / 'scripts' / 'validate_workflow_contract.py')!r}
s = importlib.util.spec_from_file_location('acceptance_judge_validator', p)
m = importlib.util.module_from_spec(s); s.loader.exec_module(m)
print(json.dumps(m.validate_judge_attempt_draft(Path({str(self.case)!r}), Path({str(draft_path)!r})), ensure_ascii=False))
"""
            validation = subprocess.run(["python3", "-c", validator_code], capture_output=True, text=True, check=False)
            self.assertEqual(validation.returncode, 0, validation.stdout + validation.stderr)
            business_errors = json.loads(validation.stdout)
            self.assertTrue(
                any("undated or ineligible document" in error for error in business_errors),
                business_errors,
            )
            errors = self.run_prepare_result_rejected(task_key, attempt_id, "publish")
            self.assertIn("business_validation", errors)
            rejected = self.run_action(
                "accept", {"task_key": task_key, "attempt_id": attempt_id}, success=False
            )
            self.assertIn("business_validation", rejected["error"])
            after_reject = self.read_state()
            self.assertIsNone(after_reject["tasks"][task_key]["selected_attempt"])
            return {"dispatch": dispatch, "rejected": rejected, "errors": business_errors}

        published = self.run_prepare_result(task_key, attempt_id, "publish")
        self.assertEqual(published["status"], "published", published)
        verified = self.verify_published_result(task_key, attempt_id)
        self.assertEqual(verified["status"], "published", verified)
        accepted = self.run_action("accept", {"task_key": task_key, "attempt_id": attempt_id})
        self.assertEqual(accepted["status"], "accepted")
        return {"dispatch": dispatch, "accepted": accepted, "result": json.loads((self.case / attempt["output_file"]).read_text(encoding="utf-8"))}

    def complete_selected_report(self, *, extra_sentence: str = "") -> dict[str, Any]:
        prior_attempts = self.read_state().get("tasks", {}).get("report", {}).get("attempts", [])
        dispatch = self.run_action(
            "start",
            {
                "agent": "report",
                "executor": {"mode": "coordinator", "execution_id": f"acceptance-report-{len(prior_attempts) + 1}"},
            },
        )["dispatch"]
        task_key, attempt_id = dispatch["task_key"], dispatch["attempt_id"]
        self.assertTrue((self.case / dispatch["manifest_file"]).is_file())
        discover_code = f"""
import importlib.util, json
from pathlib import Path
p = {str(self.checkout / 'scripts' / 'prepare_report_manifest.py')!r}
s = importlib.util.spec_from_file_location('acceptance_report_manifest_discover', p)
m = importlib.util.module_from_spec(s); s.loader.exec_module(m)
print(json.dumps(m.discover_follow_up_context(Path({str(self.case)!r}), {attempt_id!r}), ensure_ascii=False))
"""
        discovered = subprocess.run(["python3", "-c", discover_code], capture_output=True, text=True, check=False)
        self.assertEqual(discovered.returncode, 0, discovered.stdout + discovered.stderr)
        follow_context = json.loads(discovered.stdout)
        follow_up = follow_context["follow_up_search"]
        if follow_up["required"]:
            targets = follow_context["target_features"]
            self.assertTrue(targets)
            follow_up = {
                "required": True,
                "reason": follow_up["reason"],
                "suggestions": [{
                    "target_features": targets,
                    "search_purpose": "supplementary patent search",
                    "query_zh": "TACD:((区域 OR 地区) S (碳排放 OR 电力))",
                    "query_en": "TACD:((regional OR area) 2W (carbon OR electricity))",
                }],
            }
        base = json.dumps({"follow_up_search": follow_up}, ensure_ascii=False)
        prepare_code = f"""
import importlib.util, json
from pathlib import Path
p = {str(self.checkout / 'scripts' / 'prepare_report_manifest.py')!r}
s = importlib.util.spec_from_file_location('acceptance_report_manifest_prepare', p)
m = importlib.util.module_from_spec(s); s.loader.exec_module(m)
base = json.loads({base!r})
print(json.dumps(m.prepare_current_report_manifest(
    Path({str(self.case)!r}), {attempt_id!r},
    manifest_file={dispatch['manifest_file']!r},
    follow_up_search=base["follow_up_search"],
), ensure_ascii=False))
"""
        prepared = subprocess.run(["python3", "-c", prepare_code], capture_output=True, text=True, check=False)
        self.assertEqual(prepared.returncode, 0, prepared.stdout + prepared.stderr)
        report_manifest = json.loads((self.case / dispatch["manifest_file"]).read_text(encoding="utf-8"))
        lines = [
            "# Patent analysis report", "",
            "## 新颖性", "",
            "已审查两件既有专利。它们公开了部分相近内容，但现有对比结果没有证明完整公开全部必要特征。",
            "",
            "## 创造性", "",
            "所选材料不足以支持创造性驳回；该判断只限于当前已审查材料。",
            "",
            "## 检索", "",
            "本回放复用了已选 Fetch 全文，完成了 Compare、Judge 和材料义务记录；未模拟 Search、Screen 或 provider 检索。",
            extra_sentence,
            "",
        ]
        if follow_up["required"]:
            suggestion = report_manifest["follow_up_search"]["suggestions"][0]
            lines.extend([
                "### 后续检索建议", "",
                f"#### {suggestion['search_purpose']}", "",
                f"目标特征：{'、'.join(suggestion['target_features'])}", "",
                "中文检索式：", "", "```text", suggestion["query_zh"], "```", "",
                "英文检索式：", "", "```text", suggestion["query_en"], "```", "",
            ])
        from scripts import report_semantics
        projection = dispatch["role_io"]["report_semantics"]
        lines.extend(["", report_semantics.evidence_markdown(projection), "",
                      report_semantics.conclusion_markdown(projection), "", "<!-- REPORT_END -->", ""])
        (self.case / dispatch["draft_file"]).write_text("\n".join(lines), encoding="utf-8")
        check = subprocess.run(
            [
                "python3", str(self.checkout / "scripts" / "prepare_report_result.py"),
                "--task", str(self.case), "--task-key", task_key,
                "--attempt-id", attempt_id, "check",
            ],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
        self.assertEqual(json.loads(check.stdout)["status"], "valid")
        accepted = self.run_action("accept", {"task_key": task_key, "attempt_id": attempt_id})
        self.assertEqual(accepted["status"], "accepted")
        self.assertTrue((self.case / "report.md").is_file())
        self.assertTrue((self.case / "report.json").is_file())
        self.assertEqual((self.case / "report.md").read_bytes(), (self.case / dispatch["output_file"]).read_bytes())
        self.assertEqual((self.case / "report.json").read_bytes(), (self.case / dispatch["manifest_file"]).read_bytes())
        return {"dispatch": dispatch, "follow_up": follow_up, "accepted": accepted}

    def write_local_paper_fetch_receipt(
        self, dispatch: dict[str, Any], candidate_id: str, normalized_file: str, normalized_sha256: str,
        normalized_text: str, publication_date: str,
    ) -> dict[str, Any]:
        task_key, attempt_id = dispatch["task_key"], dispatch["attempt_id"]
        state = self.read_state()
        attempt = next(item for item in state["tasks"][task_key]["attempts"] if item["attempt_id"] == attempt_id)
        fulltext_rel = attempt["fulltext_output_file"]
        fulltext_bytes = normalized_text.encode("utf-8")
        fulltext_path = self.case / fulltext_rel
        fulltext_path.parent.mkdir(parents=True, exist_ok=True)
        fulltext_path.write_bytes(fulltext_bytes)
        identity_evidence = {
            "path": normalized_file,
            "sha256": normalized_sha256,
            "locator": "title, authors, and publication date in the local normalized paper",
        }
        result = {
            "task_key": task_key,
            "attempt_id": attempt_id,
            "task_id": PUBLICATION,
            "mode": "candidate_document",
            "status": "success",
            "method": "existing_file",
            "file_path": fulltext_rel,
            "char_count": len(normalized_text),
            "attempts": [{
                "source": "existing_file",
                "status": "success",
                "raw_evidence_path": normalized_file,
                "raw_evidence_sha256": normalized_sha256,
            }],
            "error_code": None,
            "error": None,
            "fetch_contract_version": 7,
            "source": attempt["source"],
            "purpose": attempt["purpose"],
            "doc_type": "paper",
            "doc_id": attempt["doc_id"],
            "identity_kind": "bibliographic",
            "identity_check": {
                "status": "verified",
                "observed_identity": {"kind": "bibliographic", "value": attempt["doc_id"]},
                "evidence": identity_evidence,
            },
            "publication_date_status": "verified",
            "publication_date": publication_date,
            "publication_date_evidence": identity_evidence,
            "fulltext_sha256": _sha(fulltext_bytes),
        }
        result_path = self.case / attempt["output_file"]
        result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return result

    def publish_all_missing_paper_compare(
        self, candidate_id: str, dispatch: dict[str, Any], *, purpose: str = "novelty_search"
    ) -> dict[str, Any]:
        task_key, attempt_id = dispatch["task_key"], dispatch["attempt_id"]
        attempt = next(item for item in self.read_state()["tasks"][task_key]["attempts"] if item["attempt_id"] == attempt_id)
        donor_path = self.case / "attempts/compare_CN115034454A/attempt_001/result.preflight.json"
        donor = json.loads(donor_path.read_text(encoding="utf-8"))
        state = self.read_state()
        document = state["documents"][candidate_id]
        feature_file = "attempts/feature/attempt_001/result.json"
        feature = json.loads((self.case / feature_file).read_text(encoding="utf-8"))
        feature_ids = [item["id"] for item in feature["atomic_features"]]
        candidate = state["coordination"]["candidates"][candidate_id]
        donor.update({
            "task_id": PUBLICATION,
            "task_key": task_key,
            "attempt_id": attempt_id,
            "task_info_file": "task_info.json",
            "task_info_sha256": _sha((self.case / "task_info.json").read_bytes()),
            "claims_sha256": hashlib.sha256(json.dumps(
                json.loads((self.case / "task_info.json").read_text(encoding="utf-8"))["claims"],
                ensure_ascii=False, sort_keys=True, separators=(",", ":"),
            ).encode("utf-8")).hexdigest(),
            "feature_result_file": feature_file,
            "feature_result_sha256": _sha((self.case / feature_file).read_bytes()),
            "doc_id": candidate["identity_resolution"]["resolved_identity"]["value"],
            "a_result_file": attempt["output_file"],
            "source_round_id": None,
            "search_goal": None if purpose == "document_review" else purpose,
            "d_result_file": None,
            "h_result_file": None,
            "doc_type": "paper",
            "external_doc_id": None,
            "selected_fulltext_file": document["selected_fulltext_file"],
            "selected_fulltext_sha256": document.get("selected_fulltext_sha256", document["fulltext_sha256"]),
            "source": {
                "provenance": "user",
                "source_material_id": candidate["material_id"],
                "source_candidate_id": candidate_id,
                "source_round_id": None,
            },
            "purpose": purpose,
            "feature_found": False,
            "confidence": 0,
            "quote_from_text": "",
            "reasoning": "The selected local paper was checked against every selected claim feature; none was disclosed.",
            "matched_features": [],
            "unmatched_features": feature_ids,
            "equivalent_features": [],
            "partially_matched_features": [],
            "feature_matrix": [{
                **row,
                "match_status": "missing",
                "disclosure_location": "not disclosed in the selected paper full text",
                "evidence_type": "none",
                "evidence_quote": "",
                "reason": "No disclosure of this claim feature was found in the selected paper full text.",
            } for row in donor["feature_matrix"]],
            "claim_results": [{
                "claim_number": row["claim_number"],
                "necessary_feature_ids": row["necessary_feature_ids"],
                "matched_feature_ids": [],
                "equivalent_feature_ids": [],
                "partially_matched_feature_ids": [],
                "unmatched_feature_ids": row["necessary_feature_ids"],
            } for row in donor["claim_results"]],
            "d1_candidate_strength": "low",
            "distinguishing_features_if_d1": [],
            "novelty_destroyed": False,
            "inventive_step_concern": False,
            "inventive_step_reason": "No overlap was identified; no separate inventive-step concern is supported by this paper.",
        })
        draft = self.case / attempt["attempt_dir"] / "result.preflight.json"
        draft.write_text(json.dumps(donor, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        published = self.run_prepare_result(task_key, attempt_id, "publish")
        self.assertEqual(published["status"], "published", published)
        verified = self.verify_published_result(task_key, attempt_id)
        self.assertEqual(verified["status"], "published", verified)
        accepted = self.run_action("accept", {"task_key": task_key, "attempt_id": attempt_id})
        self.assertEqual(accepted["status"], "accepted")
        return accepted

    def test_no_doi_local_pdf_normalization_accepts_without_evidence_identity(self) -> None:
        source = self.temp_root / "paper-full-text-with-no-id.pdf"
        original = b"%PDF-1.7\ncontrolled local PDF bytes; no DOI or publication number\n"
        source.write_bytes(original)

        registered = self.run_action(
            "register-material",
            {
                "source": str(source),
                "source_kind": "file",
                "source_type": "user",
                "purposes": ["document_review", "novelty_search"],
                "requested_actions": ["resolve", "fetch", "compare"],
                "required_by": "user_explicit_all",
            },
        )
        material_id = registered["material_id"]
        state = self.read_state()
        material = state["coordination"]["materials"][material_id]
        self.assertEqual((self.case / material["path"]).read_bytes(), original)
        self.assertEqual(material["purposes"], ["document_review", "novelty_search"])
        self.assertEqual(state["coordination"]["candidates"], {})
        self.assertEqual(state["documents"], {})

        started = self.run_action(
            "start",
            {
                "agent": "fetch",
                "mode": "material_normalization",
                "material_id": material_id,
                "purpose": "document_review",
                "executor": {"mode": "coordinator", "execution_id": "acceptance-normalize-1"},
            },
        )
        dispatch = started["dispatch"]
        self.assertEqual(dispatch["mode"], "material_normalization")
        self.assertEqual(dispatch["role_io"]["source"]["source_material_id"], material_id)
        self.assertIsNone(dispatch["role_io"]["source"]["source_candidate_id"])
        self.assertEqual(dispatch["role_io"]["purpose"], "document_review")
        self.assertFalse(any(task.startswith(("pscreen", "search", "screen")) for task in self.read_state()["tasks"]))

        task_key, attempt_id = dispatch["task_key"], dispatch["attempt_id"]
        attempt = self.read_state()["tasks"][task_key]["attempts"][0]
        fulltext_rel = attempt["fulltext_output_file"]
        normalized = "# Extracted local document\n\nTitle: Unresolved paper without DOI\n"
        (self.case / fulltext_rel).write_text(normalized, encoding="utf-8")
        normalized_hash = _sha(normalized.encode("utf-8"))
        result = {
            "task_key": task_key,
            "attempt_id": attempt_id,
            "task_id": PUBLICATION,
            "mode": "material_normalization",
            "status": "success",
            "method": "existing_file",
            "file_path": fulltext_rel,
            "char_count": len(normalized),
            "attempts": [{
                "source": "existing_file",
                "status": "success",
                "raw_evidence_path": material["path"],
                "raw_evidence_sha256": material["sha256"],
            }],
            "error_code": None,
            "error": None,
            "fetch_contract_version": 7,
            "source": attempt["source"],
            "purpose": "document_review",
            "fulltext_sha256": normalized_hash,
        }
        result_path = self.case / attempt["output_file"]
        result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        accepted = self.run_action("accept", {"task_key": task_key, "attempt_id": attempt_id})
        self.assertEqual(accepted["status"], "accepted")

        final_state = self.read_state()
        final_material = final_state["coordination"]["materials"][material_id]
        self.assertEqual(final_material["normalization"]["normalized_file"], fulltext_rel)
        self.assertEqual(final_material["normalization"]["normalized_sha256"], normalized_hash)
        self.assertNotIn("identity_resolution", final_material)
        self.assertEqual(final_state["documents"], {})
        self.assertEqual(final_state["coordination"]["candidates"], {})
        obligation = next(iter(final_state["coordination"]["obligations"].values()))
        self.assertEqual(obligation["status"], "blocked")
        self.assertEqual(obligation["required_by"], "user_explicit_all")
        self.assertEqual((self.case / material["path"]).read_bytes(), original)

    def test_material_citation_direct_patent_fetch_accepts_without_search_or_pscreen(self) -> None:
        material_id, state = self.register_report_material()
        candidate_id = next(
            key for key, value in state["coordination"]["candidates"].items()
            if value["observed_identity"] == {"kind": "publication_number", "value": "CN115034454A"}
        )
        before = {
            path: _sha((self.case / path).read_bytes())
            for path in (
                "attempts/fetch_CN115034454A/attempt_001/result.json",
                "attempts/fetch_CN115034454A/attempt_001/fulltext.md",
            )
        }
        started = self.run_action(
            "start",
            {
                "agent": "fetch",
                "candidate_id": candidate_id,
                "purpose": "novelty_search",
                "executor": {"mode": "coordinator", "execution_id": "acceptance-candidate-fetch"},
            },
        )
        dispatch = started["dispatch"]
        self.assertEqual(dispatch["task_key"], f"fetch_candidate_{candidate_id}")
        self.assertEqual(dispatch["fetch_contract_version"], 7)
        self.assertEqual(dispatch["mode"], "candidate_document")
        self.assertEqual(dispatch["doc_type"], "patent")
        self.assertEqual(dispatch["doc_id"], "CN115034454A")
        self.assertEqual(dispatch["identity_kind"], "publication_number")
        self.assertEqual(dispatch["role_io"]["source"]["provenance"], "material_citation")
        self.assertEqual(dispatch["role_io"]["source"]["source_material_id"], material_id)
        self.assertEqual(dispatch["role_io"]["source"]["source_candidate_id"], candidate_id)
        self.assertIsNone(dispatch["role_io"]["source"]["source_round_id"])
        state = self.read_state()
        self.assertFalse(any(task.startswith(("pscreen", "search", "screen")) for task in state["tasks"]))
        self.assertEqual(state["rounds"], {})
        receipt = self.write_candidate_fetch_receipt(dispatch["task_key"], dispatch["attempt_id"])
        accepted = self.run_action("accept", {"task_key": dispatch["task_key"], "attempt_id": dispatch["attempt_id"]})
        self.assertEqual(accepted["status"], "accepted")
        final = self.read_state()
        self.assertEqual(final["documents"][candidate_id]["selected_f_attempt"], dispatch["attempt_id"])
        self.assertEqual(final["documents"][candidate_id]["selected_result_file"], dispatch["output_file"])
        self.assertEqual(final["documents"][candidate_id]["selected_fulltext_file"], receipt["file_path"])
        self.assertEqual(final["coordination"]["candidates"][candidate_id]["identity_resolution"]["status"], "unverified")
        self.assertEqual(final["coordination"]["obligations"][f"obl_{candidate_id}_fetch"]["status"], "fulfilled")
        for path, digest in before.items():
            self.assertEqual(_sha((self.case / path).read_bytes()), digest, path)

    def test_two_legacy_fetches_bind_through_judge_report_and_phase_settlement(self) -> None:
        selected_fetches = self.install_legacy_selected_review_basis()
        originals = {
            path: _sha((self.case / path).read_bytes())
            for selected in selected_fetches.values()
            for path in (selected["result_file"], selected["fulltext_file"])
        }
        accepted = []
        for doc_id, selected in selected_fetches.items():
            candidate_id = self.register_and_resolve_legacy_fetch_candidate(doc_id, selected)
            started = self.start_compare_from_selected_fetch(
                doc_id, candidate_id, selected["task_key"]
            )
            dispatch = started["dispatch"]
            self.assertEqual(dispatch["task_key"], f"compare_candidate_{candidate_id}")
            self.assertIsNone(dispatch["role_io"].get("source_round_id"))
            self.assertFalse(any(task.startswith(("pscreen", "search", "screen")) for task in self.read_state()["tasks"]))
            task = self.read_state()["tasks"][dispatch["task_key"]]
            attempt = task["attempts"][0]
            self.assertEqual(attempt["contract_version"], 7)
            self.assertEqual(attempt["source_fetch_task_key"], selected["task_key"])
            self.assertTrue(any(
                item["kind"] == "comparative_fulltext"
                and item["path"] == selected["fulltext_file"]
                and item["sha256"] == selected["fulltext_sha256"]
                for item in dispatch["role_io"]["selected_inputs"]
            ))
            accepted.append(self.publish_legacy_fetch_compare(doc_id, candidate_id, selected, dispatch))

        state = self.read_state()
        self.assertEqual(len(accepted), 2)
        compare_tasks = [
            (key, task) for key, task in state["tasks"].items()
            if task.get("agent") == "compare" and task.get("selected_attempt")
        ]
        self.assertEqual(len(compare_tasks), 2)
        for path, digest in originals.items():
            self.assertEqual(_sha((self.case / path).read_bytes()), digest, path)

        judge = self.publish_selected_judge()
        self.assertEqual(len(judge["result"]["compare_result_files"]), 2)
        self.assertTrue((self.case / judge["result"]["compare_result_files"][0]).is_file())
        report = self.complete_selected_report()
        self.assertEqual(report["accepted"]["status"], "accepted")
        settlement = self.run_action("settle", {"full_completion": True})
        self.assertEqual(settlement["status"], "phase_result", settlement)
        self.assertFalse(settlement["full_completion_ready"])
        self.assertTrue(any("_fetch" in item for item in settlement["required_obligations"]))

        # A new user-explicit candidate is processed after the report.  Its
        # accepted Compare changes the evidence revision, so the selected
        # Judge and Report become stale and full completion remains blocked.
        post_report_source = self.temp_root / "post-report-citation.md"
        post_report_source.write_text(
            "# Additional source after the report\n\nThe cited publication is CN115034454A.\n",
            encoding="utf-8",
        )
        added = self.run_action(
            "register-material",
            {
                "source": str(post_report_source),
                "source_kind": "file",
                "source_type": "user",
                "purposes": ["document_review", "novelty_search"],
                "requested_actions": ["fetch", "compare"],
                "required_by": "user_explicit_all",
            },
        )
        added_candidate = added["candidate_ids"][0]
        fetch_dispatch = self.run_action(
            "start",
            {
                "agent": "fetch",
                "candidate_id": added_candidate,
                "purpose": "document_review",
                "executor": {"mode": "coordinator", "execution_id": "acceptance-post-report-fetch"},
            },
        )["dispatch"]
        fetch_receipt = self.write_candidate_fetch_receipt(
            fetch_dispatch["task_key"], fetch_dispatch["attempt_id"]
        )
        self.assertEqual(
            self.run_action("accept", {"task_key": fetch_dispatch["task_key"], "attempt_id": fetch_dispatch["attempt_id"]})["status"],
            "accepted",
        )
        fetched_result = json.loads((self.case / fetch_dispatch["output_file"]).read_text(encoding="utf-8"))
        self.run_action(
            "intervene",
            {
                "kind": "resolve_identity",
                "candidate_id": added_candidate,
                "reason": "the selected v7 Fetch verifies this exact publication and its date",
                "verification": {
                    "status": "verified",
                    "resolved_identity": {"kind": "publication_number", "value": "CN115034454A"},
                    "publication_date_status": "verified",
                    "publication_date": fetched_result["publication_date"],
                    "evidence_path": fetch_dispatch["output_file"],
                    "evidence_sha256": _sha((self.case / fetch_dispatch["output_file"]).read_bytes()),
                    "source": "selected v7 candidate Fetch receipt",
                    "observed_at": "2026-09-23T00:00:00Z",
                },
            },
        )
        added_selected = {
            "task_key": fetch_dispatch["task_key"],
            "attempt_id": fetch_dispatch["attempt_id"],
            "result_file": fetch_dispatch["output_file"],
            "fulltext_file": fetch_receipt["file_path"],
            "fulltext_sha256": _sha((self.case / fetch_receipt["file_path"]).read_bytes()),
            "fetch_result": fetched_result,
        }
        added_compare = self.start_compare_from_selected_fetch(
            "CN115034454A", added_candidate, fetch_dispatch["task_key"]
        )["dispatch"]
        self.publish_legacy_fetch_compare("CN115034454A", added_candidate, added_selected, added_compare)
        after_new_compare = self.run_action("settle", {"full_completion": True})
        self.assertEqual(after_new_compare["status"], "phase_result", after_new_compare)
        self.assertIn("stale_judge:judge/attempt_001", after_new_compare["blockers"])
        self.assertIn("stale_report:report/attempt_001", after_new_compare["blockers"])

    def test_local_no_doi_paper_controlled_normalization_resolves_fetches_and_compares(self) -> None:
        self.install_legacy_selected_review_basis()
        source = self.temp_root / "local-paper.pdf"
        original = b"%PDF-1.7\ncontrolled paper bytes; identity appears only after normalization\n"
        source.write_bytes(original)
        registered = self.run_action(
            "register-material",
            {
                "source": str(source),
                "source_kind": "file",
                "source_type": "user",
                "purposes": ["document_review", "novelty_search"],
            },
        )
        material_id = registered["material_id"]
        initial = self.read_state()["coordination"]["materials"][material_id]
        self.assertEqual((self.case / initial["path"]).read_bytes(), original)
        self.assertEqual(initial["media_type"], "application/pdf")

        normalization = self.run_action(
            "start",
            {
                "agent": "fetch",
                "mode": "material_normalization",
                "material_id": material_id,
                "purpose": "document_review",
                "executor": {"mode": "coordinator", "execution_id": "acceptance-paper-normalize"},
            },
        )["dispatch"]
        attempt = next(
            item for item in self.read_state()["tasks"][normalization["task_key"]]["attempts"]
            if item["attempt_id"] == normalization["attempt_id"]
        )
        normalized = (
            "# A Local Study of Energy Forecasting Without DOI\n\n"
            "Authors: Q. Researcher; L. Engineer\n"
            "Publication date: 2021-06-15\n"
            "Abstract: This local research article evaluates energy forecasts.\n"
            "\n# A Future Controlled Study Published After the Case Cutoff\n\n"
            "Authors: R. Example; S. Example\n"
            "Publication date: 2025-06-15\n"
            "Abstract: This controlled record is intentionally after the task cutoff.\n"
        )
        normalized_path = attempt["fulltext_output_file"]
        normalized_bytes = normalized.encode("utf-8")
        normalized_sha = _sha(normalized_bytes)
        (self.case / normalized_path).write_bytes(normalized_bytes)
        normalization_result = {
            "task_key": normalization["task_key"],
            "attempt_id": normalization["attempt_id"],
            "task_id": PUBLICATION,
            "mode": "material_normalization",
            "status": "success",
            "method": "existing_file",
            "file_path": normalized_path,
            "char_count": len(normalized),
            "attempts": [{
                "source": "existing_file",
                "status": "success",
                "raw_evidence_path": initial["path"],
                "raw_evidence_sha256": initial["sha256"],
            }],
            "error_code": None,
            "error": None,
            "fetch_contract_version": 7,
            "source": attempt["source"],
            "purpose": "document_review",
            "fulltext_sha256": normalized_sha,
        }
        (self.case / attempt["output_file"]).write_text(
            json.dumps(normalization_result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        self.assertEqual(
            self.run_action("accept", {"task_key": normalization["task_key"], "attempt_id": normalization["attempt_id"]})["status"],
            "accepted",
        )
        material = self.read_state()["coordination"]["materials"][material_id]
        self.assertEqual(material["normalization"]["normalized_file"], normalized_path)
        self.assertEqual(material["normalization"]["normalized_sha256"], normalized_sha)

        title = "A Local Study of Energy Forecasting Without DOI"
        start = normalized.index(title)
        end = start + len(title)
        span = {
            "unit": "unicode_codepoint",
            "start": start,
            "end": end,
            "start_line": 1,
            "start_column": start + 1,
            "end_line": 1,
            "end_column": end + 1,
        }
        identity = {
            "kind": "bibliographic",
            "value": title,
            "title": title,
            "authors": ["Q. Researcher", "L. Engineer"],
            "year": 2021,
        }
        candidate_id = "cand_" + hashlib.sha256(json.dumps(
            {"material_id": material_id, "source_span": span, "observed_identity": identity},
            ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        ).encode("utf-8")).hexdigest()[:16]
        candidate = {
            "candidate_id": candidate_id,
            "material_id": material_id,
            "source_artifact": {
                "kind": "material_normalization",
                "path": normalized_path,
                "sha256": normalized_sha,
            },
            "source_span": span,
            "quote": title,
            "observed_identity": identity,
            "candidate_kind": "bibliographic",
            "doc_type_hint": "paper",
            "disposition": "proceed",
            "reason": "local normalized paper contains title, authors, and publication year; identity remains unverified",
            "identity_resolution": {"status": "unverified"},
            "requested_actions": ["fetch", "compare"],
            "required_by": "user_explicit_all",
            "provenance": "user",
        }
        candidate_registered = self.run_action("register-candidate", candidate)
        self.assertEqual(candidate_registered["candidate_id"], candidate_id)
        self.run_action(
            "intervene",
            {
                "kind": "resolve_identity",
                "candidate_id": candidate_id,
                "reason": "the normalized local paper itself displays this title, author list, and publication date",
                "verification": {
                    "status": "verified",
                    "resolved_identity": identity,
                    "publication_date_status": "verified",
                    "publication_date": "20210615",
                    "evidence_path": normalized_path,
                    "evidence_sha256": normalized_sha,
                    "source": "accepted local material normalization",
                    "observed_at": "2026-09-23T00:00:00Z",
                },
            },
        )
        resolved_state = self.read_state()
        obligations = resolved_state["coordination"]["obligations"]
        self.assertEqual(obligations[f"obl_{candidate_id}_fetch"]["status"], "required")
        self.assertEqual(obligations[f"obl_{candidate_id}_compare"]["status"], "required")
        self.assertIn(f"start:fetch_candidate:{candidate_id}", self.run_action("inspect")["ready"])
        fetch_dispatch = self.run_action(
            "start",
            {
                "agent": "fetch",
                "candidate_id": candidate_id,
                "purpose": "novelty_search",
                "executor": {"mode": "coordinator", "execution_id": "acceptance-local-paper-fetch"},
            },
        )["dispatch"]
        self.assertEqual(fetch_dispatch["doc_type"], "paper")
        self.assertEqual(fetch_dispatch["identity_kind"], "bibliographic")
        self.assertEqual(fetch_dispatch["doc_id"], title)
        self.assertEqual(fetch_dispatch["role_io"]["source"]["source_candidate_id"], candidate_id)
        after_fetch_start = self.read_state()
        self.assertFalse(any(task.startswith(("pscreen", "search", "screen")) for task in after_fetch_start["tasks"]))
        self.write_local_paper_fetch_receipt(
            fetch_dispatch, candidate_id, normalized_path, normalized_sha, normalized, "20210615"
        )
        self.assertEqual(
            self.run_action("accept", {"task_key": fetch_dispatch["task_key"], "attempt_id": fetch_dispatch["attempt_id"]})["status"],
            "accepted",
        )
        after_fetch = self.read_state()
        self.assertEqual(after_fetch["documents"][candidate_id]["doc_type"], "paper")
        self.assertEqual(after_fetch["coordination"]["obligations"][f"obl_{candidate_id}_fetch"]["status"], "fulfilled")
        self.assertEqual(_sha((self.case / initial["path"]).read_bytes()), _sha(original))

        compare_dispatch = self.run_action(
            "start",
            {
                "agent": "compare",
                "candidate_id": candidate_id,
                "executor": {"mode": "coordinator", "execution_id": "acceptance-local-paper-compare"},
            },
        )["dispatch"]
        self.assertEqual(compare_dispatch["task_key"], f"compare_candidate_{candidate_id}")
        self.assertEqual(compare_dispatch["role_io"]["purpose"], "novelty_search")
        self.assertEqual(compare_dispatch["role_io"]["source"]["source_material_id"], material_id)
        self.assertFalse(any(task.startswith(("pscreen", "search", "screen")) for task in self.read_state()["tasks"]))
        self.publish_all_missing_paper_compare(candidate_id, compare_dispatch)
        final = self.read_state()
        self.assertEqual(final["coordination"]["candidates"][candidate_id]["identity_resolution"]["status"], "verified")
        self.assertEqual(final["coordination"]["obligations"][f"obl_{candidate_id}_compare"]["status"], "fulfilled")

        # A selected document_review can be compared even when its verified
        # publication date is after the case cutoff.  Judge must still reject
        # any attempt to cite that readable comparison as legal prior art.
        future_title = "A Future Controlled Study Published After the Case Cutoff"
        future_start = normalized.index(future_title)
        future_end = future_start + len(future_title)
        future_line_start = normalized.rfind("\n", 0, future_start) + 1
        future_span = {
            "unit": "unicode_codepoint",
            "start": future_start,
            "end": future_end,
            "start_line": normalized.count("\n", 0, future_start) + 1,
            "start_column": future_start - future_line_start + 1,
            "end_line": normalized.count("\n", 0, future_end) + 1,
            "end_column": future_end - future_line_start + 1,
        }
        future_identity = {
            "kind": "bibliographic",
            "value": future_title,
            "title": future_title,
            "authors": ["R. Example", "S. Example"],
            "year": 2025,
        }
        future_candidate_id = "cand_" + hashlib.sha256(json.dumps(
            {"material_id": material_id, "source_span": future_span, "observed_identity": future_identity},
            ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        ).encode("utf-8")).hexdigest()[:16]
        future_candidate = {
            "candidate_id": future_candidate_id,
            "material_id": material_id,
            "source_artifact": {
                "kind": "material_normalization",
                "path": normalized_path,
                "sha256": normalized_sha,
            },
            "source_span": future_span,
            "quote": future_title,
            "observed_identity": future_identity,
            "candidate_kind": "bibliographic",
            "doc_type_hint": "paper",
            "disposition": "proceed",
            "reason": "controlled normalized text supplies a specific bibliographic identity for the temporal-admissibility test",
            "identity_resolution": {"status": "unverified"},
            "provenance": "user",
        }
        self.run_action("register-candidate", future_candidate)
        self.run_action(
            "intervene",
            {
                "kind": "resolve_identity",
                "candidate_id": future_candidate_id,
                "reason": "the controlled normalized text records this title, author list, and post-cutoff date",
                "verification": {
                    "status": "verified",
                    "resolved_identity": future_identity,
                    "publication_date_status": "verified",
                    "publication_date": "20250615",
                    "evidence_path": normalized_path,
                    "evidence_sha256": normalized_sha,
                    "source": "accepted controlled material normalization",
                    "observed_at": "2026-09-23T00:00:00Z",
                },
            },
        )
        future_fetch = self.run_action(
            "start",
            {
                "agent": "fetch",
                "candidate_id": future_candidate_id,
                "purpose": "document_review",
                "executor": {"mode": "coordinator", "execution_id": "acceptance-future-paper-fetch"},
            },
        )["dispatch"]
        future_receipt = self.write_local_paper_fetch_receipt(
            future_fetch, future_candidate_id, normalized_path, normalized_sha, normalized, "20250615"
        )
        self.assertEqual(
            self.run_action("accept", {"task_key": future_fetch["task_key"], "attempt_id": future_fetch["attempt_id"]})["status"],
            "accepted",
        )
        self.assertEqual(future_receipt["publication_date"], "20250615")
        future_compare = self.run_action(
            "start",
            {
                "agent": "compare",
                "candidate_id": future_candidate_id,
                "executor": {"mode": "coordinator", "execution_id": "acceptance-future-paper-compare"},
            },
        )["dispatch"]
        self.assertEqual(future_compare["role_io"]["purpose"], "document_review")
        self.publish_all_missing_paper_compare(
            future_candidate_id, future_compare, purpose="document_review"
        )
        temporal = self.publish_selected_judge(
            legal_reference=future_title, expect_temporal_rejection=True
        )
        self.assertTrue(any(
            "claim 1 cannot adopt an undated or ineligible document as prior art" in error
            for error in temporal["errors"]
        ))


if __name__ == "__main__":
    unittest.main()
