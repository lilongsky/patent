"""Black-box acceptance tests for the ordinary Fetch bootstrap path.

These tests deliberately use a copied, temporary checkout.  They exercise the
coordinator-facing registration and dispatch helpers without starting a
provider or touching the repository's real ``workspace`` directory.
"""

from __future__ import annotations

import hashlib
import importlib.util
import inspect
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
START_FETCH_PATH = ROOT / "scripts" / "start_fetch_attempt.py"
DISPATCH_PATH = ROOT / "scripts" / "prepare_agent_dispatch.py"


def _load_module(path: Path, name: str):
    if not path.is_file():
        raise AssertionError(f"required coordinator helper is missing: {path}")
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


DISPATCH = _load_module(DISPATCH_PATH, "fetch_bootstrap_dispatch")
VALIDATOR = _load_module(ROOT / "scripts" / "validate_workflow_contract.py", "fetch_bootstrap_validator")
TASK_INFO_BUILDER = _load_module(ROOT / "scripts" / "build_task_info.py", "fetch_bootstrap_task_info")


class FetchBootstrapIntegrationTest(unittest.TestCase):
    """Verify the public registration boundary in an isolated case root."""

    target = "CN116541649A"
    supplied_online = "CN115034454A"
    supplied_local = "CN115659845A"

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="fetch-bootstrap-")
        self.temp_root = Path(self.tmp.name)
        self.checkout = self.temp_root / "checkout"
        self.workspace = self.checkout / "workspace"
        self.workspace.mkdir(parents=True)
        # start_workflow_case.py treats this marker as the checkout boundary.
        (self.checkout / ".git").write_text("gitdir: /tmp/fake-worktree\n", encoding="utf-8")

        # Use an actual copied checkout for bootstrap and input import.  This
        # prevents test setup from ever creating files in the source checkout.
        scripts = self.checkout / "scripts"
        scripts.mkdir()
        for source in (ROOT / "scripts").glob("*.py"):
            shutil.copy2(source, scripts / source.name)
        agents = self.checkout / ".agents"
        shutil.copytree(ROOT / ".agents", agents)

        self.external_case = self.temp_root / "external" / "workspace" / self.target
        self.external_case.mkdir(parents=True)
        self.report = self.external_case / "追加文献检索报告.md"
        self.report.write_text("# 用户补充检索报告\n\n仅作审查辅助材料。\n", encoding="utf-8")
        # The filenames intentionally contain a different kind code and an
        # unrelated sibling.  A coordinator must never discover either by
        # scanning the report's parent directory.
        self.pdf_a = self.external_case / "D2_CN115034454A.pdf"
        self.pdf_b = self.external_case / "D1_CN115659845B.pdf"
        self.pdf_a.write_bytes(b"%PDF-1.7\nsynthetic A publication\n")
        self.pdf_b.write_bytes(b"%PDF-1.7\nsynthetic B publication\n")
        self.legacy = self.external_case / "legacy-fulltext.json"
        self.legacy.write_text('{"publication_number":"CN115659845B"}\n', encoding="utf-8")
        self.external_snapshot = {
            item.name: item.read_bytes() for item in self.external_case.iterdir()
        }

        self.start_case = self.checkout / "scripts" / "start_workflow_case.py"
        self.prepare_input = self.checkout / "scripts" / "prepare_manual_input.py"
        self.start_fetch = self.checkout / "scripts" / "start_fetch_attempt.py"
        self.state: Path | None = None
        self.case: Path | None = None

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def run_cli(self, script: Path, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["python3", str(script), *args],
            cwd=cwd or self.temp_root,
            capture_output=True,
            text=True,
            check=False,
        )

    def bootstrap_case(self) -> Path:
        resolved = self.run_cli(
            self.start_case,
            "--publication-number",
            self.target,
            "--resolve-only",
            cwd=self.external_case,
        )
        self.assertEqual(resolved.returncode, 0, resolved.stdout + resolved.stderr)
        expected = (self.workspace / self.target).resolve()
        self.assertEqual(Path(resolved.stdout.strip()).resolve(), expected)
        self.assertFalse(expected.exists())

        created = self.run_cli(
            self.start_case,
            "--publication-number",
            self.target,
            cwd=self.external_case,
        )
        self.assertEqual(created.returncode, 0, created.stdout + created.stderr)
        self.case = expected
        self.state = expected / "workflow_state.json"
        self.assertTrue(self.state.is_file())
        self.assertFalse((expected / "task_info.json").exists())
        # These tests cover the retired v6 start_fetch_attempt compatibility
        # helper. Keep that contract explicit instead of registering an
        # unversioned root attempt into a v7 state and weakening its checks.
        legacy_state = self.read_state()
        legacy_state["contract_version"] = 6
        legacy_state.pop("validation_contract", None)
        legacy_state.pop("coordination", None)
        self.state.write_text(
            json.dumps(legacy_state, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        self.assertEqual(self.read_state()["contract_version"], 6)
        return expected

    def import_input(self, kind: str, source: Path) -> dict[str, Any]:
        assert self.case is not None
        completed = self.run_cli(
            self.prepare_input,
            "--workspace-root",
            str(self.case),
            "--kind",
            kind,
            "--source",
            str(source),
            cwd=self.external_case,
        )
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        return json.loads(completed.stdout)

    def load_fetch_helper(self):
        # Load the helper from the copied checkout.  Its repository boundary
        # is part of the behavior under test; loading the source checkout
        # would let an external fixture evade that boundary accidentally.
        return _load_module(self.start_fetch, "fetch_bootstrap_start")

    def start_attempt(self, *, revision: int, task_key: str, attempt_id: str, mode: str, **values: Any) -> dict[str, Any]:
        """Call the helper by named public parameters and fail loudly on drift."""
        assert self.state is not None
        helper = self.load_fetch_helper()
        function = getattr(helper, "start_attempt", None)
        if not callable(function):
            raise AssertionError("start_fetch_attempt.start_attempt is missing")

        # The implementation is allowed to use either source_path/source_sha256
        # or the more explicit support_input_* names.  The test supplies both
        # aliases, while still requiring that the helper expose all business
        # fields through its signature.
        values = {
            "state_path": self.state,
            "state_value": self.state,
            "expected_revision": revision,
            "task_key": task_key,
            "attempt_id": attempt_id,
            "mode": mode,
            **values,
        }
        if "support_input_file" in values and "source_path" not in values:
            values["source_path"] = values["support_input_file"]
        if "support_input_sha256" in values and "source_sha256" not in values:
            values["source_sha256"] = values["support_input_sha256"]
        signature = inspect.signature(function)
        accepted = {
            name: value
            for name, value in values.items()
            if name in signature.parameters
        }
        missing = [
            parameter.name
            for parameter in signature.parameters.values()
            if parameter.default is inspect.Parameter.empty
            and parameter.kind
            in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
            and parameter.name not in accepted
        ]
        if missing:
            raise AssertionError(
                "start_attempt public signature has unsupported required parameters: "
                + ", ".join(missing)
            )
        return function(**accepted)

    def dispatch(self, task_key: str, attempt_id: str) -> dict[str, Any]:
        assert self.case is not None and self.state is not None
        return DISPATCH.prepare_dispatch(
            self.state,
            workspace_root=self.case,
            task_key=task_key,
            attempt_id=attempt_id,
            record_capability=False,
        )

    def assert_common_start_envelope(self, envelope: dict[str, Any], *, task_key: str, attempt_id: str) -> None:
        """The registration helper itself must return the dispatch envelope."""
        assert self.case is not None
        for field in (
            "workspace_root", "agent", "task_id", "mode", "task_key", "attempt_id",
            "attempt_dir", "output_file", "input_files", "candidate_file",
            "fulltext_output_file",
        ):
            self.assertIn(field, envelope, field)
        self.assertEqual(envelope["workspace_root"], str(self.case.resolve()))
        self.assertEqual(envelope["agent"], "fetch")
        self.assertEqual(envelope["task_key"], task_key)
        self.assertEqual(envelope["attempt_id"], attempt_id)
        self.assertEqual(envelope["attempt_dir"], f"attempts/{task_key}/{attempt_id}")
        self.assertEqual(envelope["output_file"], f"attempts/{task_key}/{attempt_id}/result.json")
        self.assertEqual(envelope["candidate_file"], f"attempts/{task_key}/{attempt_id}/candidate.md")
        self.assertEqual(envelope["fulltext_output_file"], f"attempts/{task_key}/{attempt_id}/fulltext.md")

    def read_state(self) -> dict[str, Any]:
        assert self.state is not None
        return json.loads(self.state.read_text(encoding="utf-8"))

    def _make_selected_target(self) -> None:
        """Arrange a successful target Fetch to unlock task_info-dependent work."""
        assert self.case is not None and self.state is not None
        state = self.read_state()
        attempt = state["tasks"]["target_patent"]["attempts"][0]
        attempt_dir = self.case / attempt["attempt_dir"]
        fulltext = "## Claims\n1. 一种装置，包括处理模块。\n\n## Description\n公开文本。\n"
        fulltext_path = attempt_dir / "fulltext.md"
        fulltext_path.write_text(fulltext, encoding="utf-8")
        result = {
            "task_key": "target_patent",
            "attempt_id": "attempt_001",
            "task_id": self.target,
            "mode": "target_patent",
            "status": "success",
            "method": "public_pdf",
            "batch_id": None,
            "file_path": attempt["attempt_dir"] + "/fulltext.md",
            "char_count": len(fulltext),
            "doc_id": self.target,
            "patent_title": "Synthetic target",
            "publication_date": "20240101",
            "filing_date": "20230101",
            "priority_dates": ["20230101"],
            "claims_count": 1,
            "has_formula": False,
            "formula_count": 0,
            "attempts": [{"source": "public_pdf", "status": "success"}],
            "error_code": None,
            "error": None,
            "claims_section": {
                "status": "complete",
                "source": "selected_fulltext",
                "claim_count": 1,
                "claim_numbers": [1],
                "section_boundary": "heading",
            },
        }
        result_path = self.case / attempt["output_file"]
        result_path.write_text(json.dumps(result, ensure_ascii=False) + "\n", encoding="utf-8")
        # This is fixture preparation in a temporary root.  The production
        # selection path remains covered by the state transaction tests; direct
        # setup here keeps this acceptance test provider-free.
        attempt["status"] = "completed"
        task = state["tasks"]["target_patent"]
        task["status"] = "completed"
        task["selected_attempt"] = "attempt_001"
        task["attempts"] = [attempt]
        state["target_patent"].update({
            "status": "success",
            "selected_f_attempt": "attempt_001",
            "selected_result_file": attempt["output_file"],
            "selected_fulltext_file": attempt["attempt_dir"] + "/fulltext.md",
        })
        state["running_tasks"] = []
        state["revision"] = int(state["revision"]) + 1
        self.state.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def test_bootstrap_imports_are_explicit_and_external_siblings_are_never_selected(self):
        case = self.bootstrap_case()
        staged_a = self.import_input("patent_pdf", self.pdf_a)
        staged_b = self.import_input("patent_pdf", self.pdf_b)
        staged_report = self.import_input("review_support_document", self.report)

        self.assertEqual(staged_a["kind"], "patent_pdf")
        self.assertEqual(staged_b["kind"], "patent_pdf")
        self.assertEqual(staged_report["kind"], "review_support_document")
        self.assertTrue((case / staged_a["input_file"]).is_file())
        self.assertTrue((case / staged_b["input_file"]).is_file())
        self.assertTrue((case / staged_report["input_file"]).is_file())
        self.assertEqual(
            {item.name: item.read_bytes() for item in self.external_case.iterdir()},
            self.external_snapshot,
        )
        self.assertFalse((case / "D1_CN115659845B.pdf").exists())
        self.assertFalse((case / "legacy-fulltext.json").exists())

        # A target registration must bind to the case identity.  A publication
        # supplied by a sibling filename cannot silently replace the target.
        before = self.state.read_bytes() if self.state else b""
        with self.assertRaises((ValueError, DISPATCH.DispatchError)):
            self.start_attempt(
                revision=self.read_state()["revision"],
                task_key="target_patent",
                attempt_id="attempt_001",
                mode="target_patent",
                publication_number="CN999999999A",
            )
        self.assertEqual(self.state.read_bytes() if self.state else b"", before)

        # No registration is allowed to infer a document from the sibling
        # names.  Before target selection, only the target task may be started.
        target_envelope = self.start_attempt(
            revision=self.read_state()["revision"],
            task_key="target_patent",
            attempt_id="attempt_001",
            mode="target_patent",
            publication_number=self.target,
        )
        self.assert_common_start_envelope(
            target_envelope, task_key="target_patent", attempt_id="attempt_001"
        )
        self.assertEqual(target_envelope.get("mode"), "target_patent")
        self.assertEqual(target_envelope.get("publication_number"), self.target)
        target_dispatch = self.dispatch("target_patent", "attempt_001")
        self.assertEqual(target_dispatch["workspace_root"], str(case.resolve()))
        self.assertEqual(target_dispatch["task_id"], self.target)
        self.assertEqual(target_dispatch["doc_id"], self.target)
        self.assertEqual(target_dispatch["candidate_file"], "attempts/target_patent/attempt_001/candidate.md")
        self.assertEqual(target_dispatch["fulltext_output_file"], "attempts/target_patent/attempt_001/fulltext.md")
        self.assertNotIn(staged_a["input_file"], target_dispatch["input_files"])
        self.assertNotIn(staged_b["input_file"], target_dispatch["input_files"])
        self.assertNotIn(staged_report["input_file"], target_dispatch["input_files"])

    def test_fetch_registration_rejects_external_reference_case_root(self):
        self.bootstrap_case()
        assert self.state is not None
        foreign_state = self.external_case / "workflow_state.json"
        shutil.copy2(self.state, foreign_state)
        before = foreign_state.read_bytes()
        helper = self.load_fetch_helper()
        with self.assertRaises((ValueError, helper.FetchStartError)) as rejected:
            helper.start_attempt(
                foreign_state,
                expected_revision=0,
                attempt_id="attempt_001",
                mode="target_patent",
                publication_number=self.target,
            )
        self.assertRegex(str(rejected.exception), r"checkout|workspace|case root|external")
        self.assertEqual(foreign_state.read_bytes(), before)
        self.assertFalse((self.external_case / "attempts").exists())

    def test_fresh_target_and_review_support_running_states_pass_contract_validator(self):
        self.bootstrap_case()
        self.start_attempt(
            revision=self.read_state()["revision"],
            task_key="target_patent",
            attempt_id="attempt_001",
            mode="target_patent",
            publication_number=self.target,
        )
        staged = self.import_input("review_support_document", self.report)
        self.start_attempt(
            revision=self.read_state()["revision"],
            task_key="fetch_support_search-notes",
            attempt_id="attempt_001",
            mode="review_support_document",
            support_doc_id="search-notes",
            title="追加文献检索报告",
            source_path=staged["input_file"],
            source_sha256=staged["sha256"],
        )
        self.assertEqual(VALIDATOR.validate_task_workspace(self.case), [])

    def test_selected_target_and_comparative_running_state_pass_contract_validator(self):
        self.bootstrap_case()
        self.start_attempt(
            revision=self.read_state()["revision"],
            task_key="target_patent",
            attempt_id="attempt_001",
            mode="target_patent",
            publication_number=self.target,
        )
        self._make_selected_target()
        # Use the canonical builder so this assertion exercises the real
        # target Fetch -> task_info binding rather than a hand-shaped subset.
        payload = TASK_INFO_BUILDER.build_task_info(self.case)
        TASK_INFO_BUILDER.write_task_info(self.case, payload)
        self.start_attempt(
            revision=self.read_state()["revision"],
            task_key=f"fetch_{self.supplied_online}",
            attempt_id="attempt_001",
            mode="comparative_docs",
            doc_id=self.supplied_online,
            input_origin="user_publication_id",
            source_round_id="user_supplied",
            search_goal="novelty_search",
        )
        self.assertEqual(VALIDATOR.validate_task_workspace(self.case), [])

    def test_comparative_registration_is_target_first_and_preserves_supplied_identity(self):
        self.bootstrap_case()
        staged_a = self.import_input("patent_pdf", self.pdf_a)
        staged_b = self.import_input("patent_pdf", self.pdf_b)
        self.start_attempt(
            revision=self.read_state()["revision"],
            task_key="target_patent",
            attempt_id="attempt_001",
            mode="target_patent",
            publication_number=self.target,
        )
        before = self.state.read_bytes() if self.state else b""
        with self.assertRaises((ValueError, DISPATCH.DispatchError)) as blocked:
            self.start_attempt(
                revision=self.read_state()["revision"],
                task_key=f"fetch_{self.supplied_online}",
                attempt_id="attempt_001",
                mode="comparative_docs",
                doc_id=self.supplied_online,
                doc_type="patent",
                source_round_id="user_supplied",
                search_goal="novelty_search",
                input_origin="user_publication_id",
            )
        self.assertRegex(str(blocked.exception), r"task_info|target|selected|build")
        self.assertEqual(self.state.read_bytes() if self.state else b"", before)

        self._make_selected_target()
        selected_before = self.state.read_bytes() if self.state else b""
        with self.assertRaises((ValueError, DISPATCH.DispatchError)):
            self.start_attempt(
                revision=self.read_state()["revision"],
                task_key="target_patent",
                attempt_id="attempt_002",
                mode="target_patent",
                publication_number=self.target,
            )
        self.assertEqual(self.state.read_bytes() if self.state else b"", selected_before)
        # task_info is deliberately created only after selected target setup;
        # comparative Fetch must consume this exact registered input.
        (self.case / "task_info.json").write_text(
            json.dumps({"publication_number": self.target, "prior_art_cutoff_date": "20230101"}) + "\n",
            encoding="utf-8",
        )
        online = self.start_attempt(
            revision=self.read_state()["revision"],
            task_key=f"fetch_{self.supplied_online}",
            attempt_id="attempt_001",
            mode="comparative_docs",
            doc_id=self.supplied_online,
            doc_type="patent",
            source_round_id="user_supplied",
            search_goal="novelty_search",
            input_origin="user_publication_id",
        )
        self.assert_common_start_envelope(
            online, task_key=f"fetch_{self.supplied_online}", attempt_id="attempt_001"
        )
        self.assertEqual(online.get("doc_id"), self.supplied_online)
        self.assertEqual(online["input_origin"], "user_publication_id")
        self.assertIsInstance(online.get("doc_task"), dict)
        online_dispatch = self.dispatch(f"fetch_{self.supplied_online}", "attempt_001")
        self.assertEqual(online_dispatch["task_id"], self.target)
        self.assertEqual(online_dispatch["doc_id"], self.supplied_online)
        self.assertEqual(online_dispatch["doc_task"]["input_origin"], "user_publication_id")
        self.assertIsNone(online_dispatch["doc_task"]["batch_id"])
        self.assertIsNone(online_dispatch["doc_task"]["d_result_file"])
        self.assertEqual(online_dispatch["input_files"], ["task_info.json"])
        self.assertNotIn(staged_a["input_file"], online_dispatch["input_files"])
        self.assertNotIn(staged_b["input_file"], online_dispatch["input_files"])

        # The second user document is explicitly local.  Its exact staged path
        # is forwarded, and the filename's B kind code is not interpreted as a
        # substitute publication ID.
        local = self.start_attempt(
            revision=self.read_state()["revision"],
            task_key=f"fetch_{self.supplied_local}",
            attempt_id="attempt_001",
            mode="comparative_docs",
            doc_id=self.supplied_local,
            doc_type="patent",
            source_round_id="user_supplied",
            search_goal="novelty_search",
            input_origin="user_local_pdf",
            local_pdf_path=staged_b["input_file"],
        )
        self.assert_common_start_envelope(
            local, task_key=f"fetch_{self.supplied_local}", attempt_id="attempt_001"
        )
        self.assertEqual(local.get("doc_id"), self.supplied_local)
        local_dispatch = self.dispatch(f"fetch_{self.supplied_local}", "attempt_001")
        self.assertEqual(local_dispatch["doc_id"], self.supplied_local)
        self.assertEqual(local_dispatch["doc_task"]["input_origin"], "user_local_pdf")
        self.assertEqual(local_dispatch["doc_task"]["local_pdf_path"], staged_b["input_file"])
        self.assertEqual(local_dispatch["input_files"], ["task_info.json", staged_b["input_file"]])
        self.assertNotIn(staged_a["input_file"], local_dispatch["input_files"])

        # A failed local source is an immutable historical attempt.  The
        # coordinator must permit a new attempt to use the publication ID
        # supplied by the user instead of treating the previous source fields
        # as task-wide identity.  This is the ordinary recovery path when a
        # staged PDF cannot be fetched or parsed.
        state_before_retry = self.read_state()
        old_local_attempt = json.loads(json.dumps(
            state_before_retry["tasks"][f"fetch_{self.supplied_local}"]["attempts"][0]
        ))
        state_before_retry["tasks"][f"fetch_{self.supplied_local}"]["status"] = "failed"
        state_before_retry["tasks"][f"fetch_{self.supplied_local}"]["attempts"][0]["status"] = "failed"
        state_before_retry["running_tasks"] = [
            item for item in state_before_retry["running_tasks"]
            if item.get("task_key") != f"fetch_{self.supplied_local}"
        ]
        state_before_retry["revision"] += 1
        self.state.write_text(
            json.dumps(state_before_retry, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        retry = self.start_attempt(
            revision=self.read_state()["revision"],
            task_key=f"fetch_{self.supplied_local}",
            attempt_id="attempt_002",
            mode="comparative_docs",
            doc_id=self.supplied_local,
            doc_type="patent",
            source_round_id="user_supplied",
            search_goal="novelty_search",
            input_origin="user_publication_id",
        )
        self.assert_common_start_envelope(
            retry, task_key=f"fetch_{self.supplied_local}", attempt_id="attempt_002"
        )
        self.assertEqual(retry["doc_id"], self.supplied_local)
        self.assertEqual(retry["input_origin"], "user_publication_id")
        final_state = self.read_state()
        retry_attempts = final_state["tasks"][f"fetch_{self.supplied_local}"]["attempts"]
        self.assertEqual(retry_attempts[0], old_local_attempt | {"status": "failed"})
        self.assertEqual([item["attempt_id"] for item in retry_attempts], ["attempt_001", "attempt_002"])
        self.assertEqual(retry_attempts[1]["input_origin"], "user_publication_id")
        self.assertNotIn("local_pdf_path", retry_attempts[1])

    def test_review_support_is_separate_and_dispatches_complete_envelope(self):
        case = self.bootstrap_case()
        staged = self.import_input("review_support_document", self.report)
        digest = staged["sha256"]
        revision = self.read_state()["revision"]
        before = self.state.read_bytes() if self.state else b""
        with self.assertRaises((ValueError, DISPATCH.DispatchError)):
            self.start_attempt(
                revision=revision,
                task_key="fetch_support_search-notes",
                attempt_id="attempt_001",
                mode="review_support_document",
                support_doc_id="search-notes",
                title="追加文献检索报告",
                support_input_file=staged["input_file"],
                support_input_sha256="0" * 64,
                source_path=staged["input_file"],
                source_sha256="0" * 64,
                classification="review_support",
            )
        self.assertEqual(self.state.read_bytes() if self.state else b"", before)
        returned = self.start_attempt(
            revision=revision,
            task_key="fetch_support_search-notes",
            attempt_id="attempt_001",
            mode="review_support_document",
            support_doc_id="search-notes",
            title="追加文献检索报告",
            support_input_file=staged["input_file"],
            support_input_sha256=digest,
            source_path=staged["input_file"],
            source_sha256=digest,
            classification="review_support",
        )
        self.assert_common_start_envelope(
            returned, task_key="fetch_support_search-notes", attempt_id="attempt_001"
        )
        self.assertEqual(returned.get("mode"), "review_support_document")
        self.assertIsInstance(returned.get("review_support_task"), dict)
        self.assertEqual(returned["review_support_task"]["classification"], "review_support")
        state = self.read_state()
        task = state["tasks"]["fetch_support_search-notes"]
        attempt = task["attempts"][0]
        self.assertEqual(attempt["input_files"], [staged["input_file"]])
        self.assertEqual(attempt.get("support_doc_id"), "search-notes")
        self.assertEqual(attempt.get("source_sha256", attempt.get("support_input_sha256")), digest)
        dispatch = self.dispatch("fetch_support_search-notes", "attempt_001")
        self.assertEqual(dispatch["workspace_root"], str(case.resolve()))
        self.assertEqual(dispatch["task_id"], self.target)
        self.assertEqual(dispatch["task_key"], "fetch_support_search-notes")
        self.assertEqual(dispatch["attempt_id"], "attempt_001")
        self.assertEqual(dispatch["attempt_dir"], "attempts/fetch_support_search-notes/attempt_001")
        self.assertEqual(dispatch["output_file"], "attempts/fetch_support_search-notes/attempt_001/result.json")
        self.assertEqual(dispatch["input_files"], [staged["input_file"]])
        self.assertEqual(dispatch["mode"], "review_support_document")
        support_task = dispatch.get("review_support_task")
        self.assertIsInstance(support_task, dict)
        self.assertEqual(support_task["support_doc_id"], "search-notes")
        self.assertEqual(support_task["title"], "追加文献检索报告")
        self.assertEqual(support_task["source_path"], staged["input_file"])
        self.assertEqual(support_task["source_sha256"], digest)
        self.assertEqual(support_task["classification"], "review_support")
        self.assertEqual(dispatch["candidate_file"], "attempts/fetch_support_search-notes/attempt_001/candidate.md")
        self.assertEqual(dispatch["fulltext_output_file"], "attempts/fetch_support_search-notes/attempt_001/fulltext.md")
        self.assertNotIn("doc_id", dispatch)
        self.assertNotIn("NPL:", json.dumps(dispatch, ensure_ascii=False))
        self.assertEqual((case / staged["input_file"]).read_bytes(), self.report.read_bytes())

        # The registration helper enforces the content-addressed manual input
        # namespace.  Dispatch must repeat that boundary because a generic
        # state writer could otherwise register an arbitrary in-root file with
        # the same bytes and hash, causing the support agent to consume it.
        generic_source = case / "task_info.json"
        generic_source.write_bytes(self.report.read_bytes())
        state = self.read_state()
        support_key = "fetch_support_search-notes"
        support_attempt = state["tasks"][support_key]["attempts"][0]
        support_attempt["input_files"] = ["task_info.json"]
        support_attempt["source_path"] = "task_info.json"
        for marker in state["running_tasks"]:
            if marker.get("task_key") == support_key:
                marker["input_files"] = ["task_info.json"]
        self.state.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        with self.assertRaises((ValueError, DISPATCH.DispatchError)) as invalid_namespace:
            self.dispatch(support_key, "attempt_001")
        self.assertRegex(str(invalid_namespace.exception), r"manual_inputs|staged|source_path")

    def test_registration_rejection_is_atomic_and_previous_attempts_are_immutable(self):
        self.bootstrap_case()
        staged = self.import_input("patent_pdf", self.pdf_a)
        revision = self.read_state()["revision"]
        invalid_snapshot = self.state.read_bytes() if self.state else b""
        before_entries = sorted(path.relative_to(self.case).as_posix() for path in self.case.rglob("*")) if self.case else []
        with self.assertRaises((ValueError, DISPATCH.DispatchError)):
            self.start_attempt(
                revision=revision,
                task_key="target_patent",
                attempt_id="attempt_001",
                mode="target_patent",
                publication_number=self.target,
                local_pdf_path="manual_inputs/patent_pdf/../escape.pdf",
            )
        self.assertEqual(self.state.read_bytes() if self.state else b"", invalid_snapshot)
        self.assertEqual(
            sorted(path.relative_to(self.case).as_posix() for path in self.case.rglob("*")) if self.case else [],
            before_entries,
        )

        target = self.start_attempt(
            revision=revision,
            task_key="target_patent",
            attempt_id="attempt_001",
            mode="target_patent",
            publication_number=self.target,
        )
        state_after_first = self.read_state()
        old_attempt = json.loads(json.dumps(state_after_first["tasks"]["target_patent"]["attempts"][0]))
        old_revision = state_after_first["revision"]
        old_bytes = self.state.read_bytes() if self.state else b""
        with self.assertRaises((ValueError, DISPATCH.DispatchError)):
            self.start_attempt(
                revision=old_revision,
                task_key="target_patent",
                attempt_id="attempt_002",
                mode="target_patent",
                publication_number=self.target,
            )
        self.assertEqual(self.state.read_bytes() if self.state else b"", old_bytes)

        # A stale revision and an invalid support hash must fail before any
        # attempt directory or state field is created.
        with self.assertRaises((ValueError, DISPATCH.DispatchError)):
            self.start_attempt(
                revision=old_revision - 1,
                task_key="target_patent",
                attempt_id="attempt_002",
                mode="target_patent",
                publication_number=self.target,
            )
        self.assertEqual(self.state.read_bytes() if self.state else b"", old_bytes)
        self.assertEqual(
            state_after_first["tasks"]["target_patent"]["attempts"][0],
            old_attempt,
        )

        # The immutable old record is unchanged after a legal retry following
        # a terminal failed attempt.  Arrange only the fixture state directly.
        state = self.read_state()
        task = state["tasks"]["target_patent"]
        task["status"] = "failed"
        task["attempts"][0]["status"] = "failed"
        state["running_tasks"] = []
        state["revision"] += 1
        self.state.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
        retry_revision = self.read_state()["revision"]
        self.start_attempt(
            revision=retry_revision,
            task_key="target_patent",
            attempt_id="attempt_002",
            mode="target_patent",
            publication_number=self.target,
        )
        final = self.read_state()
        self.assertEqual(final["tasks"]["target_patent"]["attempts"][0], old_attempt | {"status": "failed"})
        self.assertEqual([item["attempt_id"] for item in final["tasks"]["target_patent"]["attempts"]], ["attempt_001", "attempt_002"])
        self.assertEqual([item["attempt_id"] for item in final["running_tasks"]], ["attempt_002"])

if __name__ == "__main__":
    unittest.main()
