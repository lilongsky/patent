import hashlib
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def load_module(name, relative):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


PREPARER = load_module("reply_entrypoint_preparer", "scripts/prepare_reply_inputs.py")
EVIDENCE = load_module("reply_entrypoint_evidence", "scripts/reply_evidence.py")
TASK_INFO = load_module("reply_entrypoint_task_info", "scripts/build_reply_task_info.py")
VALIDATOR = load_module("reply_entrypoint_validator", "scripts/validate_reply_round.py")
CLAIM_ANCHOR = load_module("reply_entrypoint_claim_anchor", "scripts/claim_anchor.py")
ROUND_FIXTURE = load_module(
    "reply_entrypoint_round_fixture", "tests/test_validate_reply_round.py"
)


class ReplyInputRegistrationTest(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.workspace = (Path(self.tempdir.name) / "workspace").resolve()
        self.case = self.workspace / "CN2024000001A"
        self.case.mkdir(parents=True)
        self.source = self.workspace / "source"
        self.source.mkdir()
        self.previous_workspace = PREPARER.WORKSPACE
        PREPARER.WORKSPACE = self.workspace

    def tearDown(self):
        PREPARER.WORKSPACE = self.previous_workspace
        self.tempdir.cleanup()

    def write_source(self, name, content):
        path = self.source / name
        path.write_bytes(content)
        return path

    def inputs(self, statement=b"reply v1"):
        return {
            "previous_office_action": (
                self.write_source("oa.pdf", b"%PDF-1.7\nD1 CN112527848A\nD2 CN112699134A"),
                "user_file",
            ),
            "applicant_statement": (
                self.write_source("statement.pdf", b"%PDF-1.7\n" + statement),
                "user_file",
            ),
            "amended_claims": (
                self.write_source("claims.txt", b"1. amended device"),
                "user_file",
            ),
            "original_claims": (
                self.write_source("original_claims.txt", b"1. original device"),
                "user_file",
            ),
            "original_description": (
                self.write_source("description.txt", b"description"),
                "user_file",
            ),
        }

    def read_state(self):
        return json.loads((self.case / "workflow_state.json").read_text(encoding="utf-8"))

    def test_first_registration_and_changed_role_supplement_keep_old_manifest(self):
        # The public CLI performs both immutable import and the locked state
        # registration.  A changed material role gets a new manifest while
        # the old manifest and unchanged input copies remain available.
        with tempfile.TemporaryDirectory(dir=ROOT / "workspace") as cli_case_dir:
            cli_case = Path(cli_case_dir)
            (cli_case / "workflow_state.json").write_text(
                json.dumps({"revision": 0}), encoding="utf-8"
            )

            def run_cli(input_values, expected_revision):
                command = [
                    sys.executable,
                    str(ROOT / "scripts/prepare_reply_inputs.py"),
                    "--workspace-root", str(cli_case),
                    "--application-number", "CN2024000001A",
                    "--notice-round", "3",
                    "--register-state", "--expected-revision", str(expected_revision),
                ]
                for role, (path, _kind) in sorted(input_values.items()):
                    command.extend(("--input", f"{role}={path}"))
                completed = subprocess.run(command, check=True, capture_output=True, text=True)
                return json.loads(completed.stdout)

            first = run_cli(self.inputs(), 0)
            self.assertEqual(first["registration"]["revision"], 1)
            state = json.loads((cli_case / "workflow_state.json").read_text(encoding="utf-8"))
            round_state = state["reply_rounds"]["oa_03_reply"]
            self.assertEqual(round_state["input_manifest_file"], first["manifest_file"])
            self.assertEqual(
                round_state["input_manifest_snapshot_file"],
                f".reply-snapshots/{first['manifest_sha256']}.json",
            )
            old_manifest = cli_case / first["manifest_file"]
            self.assertTrue(old_manifest.is_file())

            second_inputs = self.inputs(statement=b"reply v2")
            second = run_cli(second_inputs, 1)
            self.assertNotEqual(second["manifest_file"], first["manifest_file"])
            self.assertEqual(second["registration"]["revision"], 2)
            state = json.loads((cli_case / "workflow_state.json").read_text(encoding="utf-8"))
            round_state = state["reply_rounds"]["oa_03_reply"]
            self.assertEqual(round_state["input_manifest_file"], second["manifest_file"])
            self.assertEqual(
                second["registration"]["changed_roles"], ["applicant_statement"]
            )
            self.assertTrue(old_manifest.is_file())
            self.assertTrue((cli_case / second["manifest_file"]).is_file())

    def test_same_bytes_with_new_identity_assertion_is_a_changed_role(self):
        state_path = self.case / "workflow_state.json"
        state_path.write_text(json.dumps({"revision": 0}), encoding="utf-8")
        assertion = {
            "basis_type": "prior_user_explanation",
            "document_type": "applicant_statement",
            "case_association": "same_case_workspace",
            "statement": "The uploaded statement belongs to this case.",
        }
        first = PREPARER.prepare_inputs(
            self.case, "CN2024000001A", 3, self.inputs(),
            user_identity_assertions={"applicant_statement": assertion},
        )
        PREPARER.register_input_manifest(
            self.case, first, expected_revision=0,
            application_number="CN2024000001A", notice_round=3,
        )
        changed_assertion = dict(assertion)
        changed_assertion["statement"] = "The same bytes have a new identity basis."
        second = PREPARER.prepare_inputs(
            self.case, "CN2024000001A", 3, self.inputs(),
            user_identity_assertions={"applicant_statement": changed_assertion},
        )
        self.assertNotEqual(second["manifest_sha256"], first["manifest_sha256"])
        registered = PREPARER.register_input_manifest(
            self.case, second, expected_revision=1,
            application_number="CN2024000001A", notice_round=3,
        )
        self.assertEqual(registered["changed_roles"], ["applicant_statement"])


class ReplyEvidenceRegistrationTest(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.case = (Path(self.tempdir.name) / "workspace" / "CN2024000001A").resolve()
        self.case.mkdir(parents=True)

    def tearDown(self):
        self.tempdir.cleanup()

    def test_selected_oa_citations_are_bound_to_normalized_source(self):
        source = self.case / "attempts/case_document_oa_03_previous_office_action/attempt_001/artifacts/normalized.md"
        source.parent.mkdir(parents=True)
        source.write_text(
            "审查意见\nD1: CN112527848A\nD2: CN112699134A\n",
            encoding="utf-8",
        )
        source_rel = str(source.relative_to(self.case))
        source_sha = hashlib.sha256(source.read_bytes()).hexdigest()
        state = {
            "revision": 0,
            "documents": {
                "CN999999999A": {"selected_f_attempt": "attempt_001"},
            },
            "reply_rounds": {
                "oa_03_reply": {
                    "notice_round": 3,
                    "application_number": "CN2024000001A",
                    "status": "input_ready",
                    "selected_case_documents": {
                        "previous_office_action": {
                            "file_path": source_rel,
                            "file_sha256": source_sha,
                        },
                    },
                },
            },
        }
        state_path = self.case / "workflow_state.json"
        state_path.write_text(json.dumps(state), encoding="utf-8")

        registered = EVIDENCE.register_citations(
            self.case, notice_round=3, expected_revision=0
        )
        self.assertEqual(registered["revision"], 1)
        self.assertEqual(
            [(item["label"], item["publication_number"]) for item in registered["citations"]],
            [("D1", "CN112527848A"), ("D2", "CN112699134A")],
        )
        self.assertEqual(
            [(item["source_line"], item["source_text"]) for item in registered["citations"]],
            [(2, "D1: CN112527848A"), (3, "D2: CN112699134A")],
        )
        table_path = self.case / registered["oa_citations_file"]
        table = json.loads(table_path.read_text(encoding="utf-8"))
        self.assertEqual(table["source_file"], source_rel)
        self.assertEqual(table["source_sha256"], source_sha)
        self.assertEqual(
            hashlib.sha256(table_path.read_bytes()).hexdigest(),
            registered["oa_citations_sha256"],
        )

        # The root literature entry is deliberately unrelated.  Reply
        # resolution follows the immutable OA table and cannot substitute it.
        errors = []
        state = json.loads(state_path.read_text(encoding="utf-8"))
        selected = VALIDATOR.selected_reply_prior_art_doc_ids(
            self.case,
            state,
            "oa_03_reply",
            state["reply_rounds"]["oa_03_reply"],
            errors,
        )
        self.assertEqual(selected, {"CN112527848A", "CN112699134A"})
        self.assertEqual(errors, [])


class ReplyTaskInfoBuildTest(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.case = (Path(self.tempdir.name) / "workspace" / "CN2024000001A").resolve()
        self.case.mkdir(parents=True)
        self.round_id = "oa_03_reply"
        self.claim_text = "\n".join(
            f"{number}. A device with feature {number}."
            for number in range(1, 7)
        ) + "\n"
        self.claim_source = self.case / "attempts/case_document_oa_03_amended_claims/attempt_001/artifacts/normalized.md"
        self.claim_source.parent.mkdir(parents=True)
        self.claim_source.write_text("Claims\n" + self.claim_text, encoding="utf-8")
        self.statement_source = self.case / "attempts/case_document_oa_03_applicant_statement/attempt_001/artifacts/normalized.md"
        self.statement_source.parent.mkdir(parents=True)
        statement_claims = "\n".join(
            f"Claim {number}: A device with feature {number}."
            for number in range(1, 7)
        ) + "\n"
        self.statement_source.write_text("Applicant statement\n" + statement_claims, encoding="utf-8")
        self.amendment_dir = self.case / "attempts/amendment_review_oa_03/attempt_001"
        self.amendment_dir.mkdir(parents=True)

    def tearDown(self):
        self.tempdir.cleanup()

    def sha(self, path):
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def write_result(self, path, payload):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload), encoding="utf-8")
        return self.sha(path)

    def make_fixture(self):
        claim_rel = str(self.claim_source.relative_to(self.case))
        claim_sha = self.sha(self.claim_source)
        statement_rel = str(self.statement_source.relative_to(self.case))
        statement_sha = self.sha(self.statement_source)
        claims = TASK_INFO.BUILDER.extract_claims(self.claim_source.read_text(encoding="utf-8"))
        anchor = CLAIM_ANCHOR.build_anchor_payload(
            self.statement_source, self.claim_source, self.case
        )
        anchor_path = self.amendment_dir / "claim_anchors.json"
        CLAIM_ANCHOR.write_atomically(anchor_path, anchor)
        anchor_rel = str(anchor_path.relative_to(self.case))
        anchor_sha = self.sha(anchor_path)

        claim_result_path = self.claim_source.parents[1] / "result.json"
        claim_result = {
            "task_key": "case-document:oa_03:amended_claims",
            "attempt_id": "attempt_001",
            "file_path": claim_rel,
            "file_sha256": claim_sha,
            "status": "success",
        }
        claim_result_sha = self.write_result(claim_result_path, claim_result)
        statement_result_path = self.statement_source.parents[1] / "result.json"
        statement_result = {
            "task_key": "case-document:oa_03:applicant_statement",
            "attempt_id": "attempt_001",
            "file_path": statement_rel,
            "file_sha256": statement_sha,
            "status": "success",
        }
        statement_result_sha = self.write_result(statement_result_path, statement_result)
        amendment_result_path = self.amendment_dir / "result.json"
        amendment_result = {
            "task_key": "amendment-review:oa_03",
            "attempt_id": "attempt_001",
            "reply_round_id": self.round_id,
            "claims_basis": {
                "kind": "authoritative",
                "claims_sha256": TASK_INFO.sha256_json(claims),
                "source_input_hashes": [claim_sha],
            },
            "claim_anchor_file": anchor_rel,
            "claim_anchor_sha256": anchor_sha,
            "statement_complete_claim_numbers": list(range(1, 7)),
        }
        amendment_result_sha = self.write_result(amendment_result_path, amendment_result)
        amendment_rel = str(amendment_result_path.relative_to(self.case))

        def pointer(task_key, attempt_dir, result_file, result_sha, **extra):
            value = {
                "task_key": task_key,
                "attempt_id": "attempt_001",
                "result_file": result_file,
                "result_sha256": result_sha,
            }
            value.update(extra)
            return value

        state = {
            "revision": 0,
            "tasks": {
                "case-document:oa_03:amended_claims": {
                    "agent": "fetch",
                    "reply_round_id": self.round_id,
                    "selected_attempt": "attempt_001",
                    "attempts": [{
                        "attempt_id": "attempt_001",
                        "status": "completed",
                        "attempt_dir": str(claim_result_path.parent.relative_to(self.case)),
                        "output_file": str(claim_result_path.relative_to(self.case)),
                        "result_sha256": claim_result_sha,
                    }],
                },
                "case-document:oa_03:applicant_statement": {
                    "agent": "fetch",
                    "reply_round_id": self.round_id,
                    "selected_attempt": "attempt_001",
                    "attempts": [{
                        "attempt_id": "attempt_001",
                        "status": "completed",
                        "attempt_dir": str(statement_result_path.parent.relative_to(self.case)),
                        "output_file": str(statement_result_path.relative_to(self.case)),
                        "result_sha256": statement_result_sha,
                    }],
                },
                "amendment-review:oa_03": {
                    "agent": "amendment-review",
                    "reply_round_id": self.round_id,
                    "selected_attempt": "attempt_001",
                    "attempts": [{
                        "attempt_id": "attempt_001",
                        "status": "completed",
                        "attempt_dir": str(self.amendment_dir.relative_to(self.case)),
                        "output_file": amendment_rel,
                        "result_sha256": amendment_result_sha,
                        "claim_anchor_file": anchor_rel,
                        "claim_anchor_sha256": anchor_sha,
                    }],
                },
            },
            "reply_rounds": {
                self.round_id: {
                    "notice_round": 3,
                    "application_number": "CN2024000001A",
                    "status": "amendment_reviewed",
                    "selected_case_documents": {
                        "amended_claims": pointer(
                            "case-document:oa_03:amended_claims",
                            str(claim_result_path.parent.relative_to(self.case)),
                            str(claim_result_path.relative_to(self.case)),
                            claim_result_sha,
                            file_path=claim_rel,
                            file_sha256=claim_sha,
                        ),
                        "applicant_statement": pointer(
                            "case-document:oa_03:applicant_statement",
                            str(statement_result_path.parent.relative_to(self.case)),
                            str(statement_result_path.relative_to(self.case)),
                            statement_result_sha,
                            file_path=statement_rel,
                            file_sha256=statement_sha,
                        ),
                    },
                    "selected_amendment_review": pointer(
                        "amendment-review:oa_03",
                        str(self.amendment_dir.relative_to(self.case)),
                        amendment_rel,
                        amendment_result_sha,
                        claim_anchor_file=anchor_rel,
                        claim_anchor_sha256=anchor_sha,
                    ),
                },
            },
        }
        root_task_info = {
            "task_id": "CN2024000001A",
            "publication_number": "CN2024000001A",
            "patent_title": "Root title",
            "claims": [{"claim_number": n, "text": f"root claim {n}"} for n in range(1, 11)],
            "abstract": "root abstract",
            "ipc_classifications": ["A01B"],
            "applicant_type": "enterprise",
            "priority_dates": ["20190101"],
            "filing_date": "20200101",
            "publication_date": "20210101",
            "prior_art_cutoff_date": "20190101",
            "date_boundary_status": "known",
            "target_fetch": {"publication_number": "CN2024000001A"},
        }
        root_path = self.case / "task_info.json"
        root_path.write_text(json.dumps(root_task_info), encoding="utf-8")
        return state, root_task_info, amendment_result_path, anchor_path

    def test_builds_six_claim_round_task_info_idempotently_and_rejects_source_conflict(self):
        state, root_task_info, amendment_result_path, anchor_path = self.make_fixture()
        state_path = self.case / "workflow_state.json"
        state_path.write_text(json.dumps(state), encoding="utf-8")
        root_before = (self.case / "task_info.json").read_bytes()

        first = TASK_INFO.build_reply_task_info(
            self.case, notice_round=3, expected_revision=0
        )
        self.assertEqual(first["revision"], 1)
        task_info_path = self.case / first["oa_task_info_file"]
        generated = json.loads(task_info_path.read_text(encoding="utf-8"))
        self.assertEqual([claim["claim_number"] for claim in generated["claims"]], list(range(1, 7)))
        self.assertEqual((self.case / "task_info.json").read_bytes(), root_before)
        generated_sha = hashlib.sha256(task_info_path.read_bytes()).hexdigest()
        self.assertEqual(generated_sha, first["oa_task_info_sha256"])
        self.assertEqual(first["oa_task_info_snapshot_file"], f".reply-snapshots/{generated_sha}.json")

        before_stale = state_path.read_bytes()
        with self.assertRaisesRegex(ValueError, "expected revision"):
            TASK_INFO.build_reply_task_info(
                self.case, notice_round=3, expected_revision=0
            )
        self.assertEqual(state_path.read_bytes(), before_stale)

        repeated = TASK_INFO.build_reply_task_info(
            self.case, notice_round=3, expected_revision=1
        )
        self.assertEqual(repeated["revision"], 1)
        self.assertEqual(repeated["oa_task_info_sha256"], first["oa_task_info_sha256"])
        state_after_repeat = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(state_after_repeat["revision"], 1)

        before_conflict = state_path.read_bytes()
        claim_source_before = self.claim_source.read_bytes()
        self.claim_source.write_bytes(claim_source_before + b"\nchanged")
        with self.assertRaisesRegex(ValueError, "file SHA-256 changed"):
            TASK_INFO.build_reply_task_info(
                self.case, notice_round=3, expected_revision=1
            )
        self.assertEqual(state_path.read_bytes(), before_conflict)
        self.claim_source.write_bytes(claim_source_before)

        anchor_path.write_bytes(anchor_path.read_bytes() + b"\n")
        with self.assertRaisesRegex(ValueError, "claim_anchors.json SHA-256 changed"):
            TASK_INFO.build_reply_task_info(
                self.case, notice_round=3, expected_revision=1
            )
        self.assertEqual(state_path.read_bytes(), before_conflict)

        # Restore the fixture only for the next source-binding assertion;
        # the immutable state remains unchanged throughout both failures.
        anchor_path.write_bytes(json.dumps(
            TASK_INFO.CLAIM_ANCHOR.build_anchor_payload(
                self.statement_source, self.claim_source, self.case
            ), ensure_ascii=False, indent=2
        ).encode("utf-8") + b"\n")
        amendment_result_path.write_text(
            amendment_result_path.read_text(encoding="utf-8") + "\n",
            encoding="utf-8",
        )
        with self.assertRaisesRegex(ValueError, "result SHA-256 changed"):
            TASK_INFO.build_reply_task_info(
                self.case, notice_round=3, expected_revision=1
            )
        self.assertEqual(state_path.read_bytes(), before_conflict)


class ReplyInputEarlySupplementTest(unittest.TestCase):
    def setUp(self):
        self.fixture = ROUND_FIXTURE.ReplyRoundValidationTest("runTest")
        self.fixture.setUp()
        self.previous_workspace = PREPARER.WORKSPACE
        PREPARER.WORKSPACE = self.fixture.root.parent.resolve()

    def tearDown(self):
        PREPARER.WORKSPACE = self.previous_workspace
        self.fixture.tearDown()

    def new_inputs(self):
        source = self.fixture.root.parent / "source"
        statement = source / "statement-new.pdf"
        statement.write_bytes(b"%PDF-1.7\nnew applicant statement")
        return {
            "previous_office_action": (source / "oa.pdf", "user_file"),
            "applicant_statement": (statement, "user_file"),
            "amended_claims": (source / "claims.txt", "user_file"),
            "original_claims": (source / "original_claims.txt", "user_file"),
            "original_description": (source / "description.txt", "user_file"),
            "original_publication": (source / "publication.txt", "user_file"),
        }

    def test_early_supplement_retains_valid_unchanged_case_documents(self):
        fixture = self.fixture
        state = fixture.state
        state["revision"] = 0
        round_state = state["reply_rounds"][fixture.round_id]
        round_state["status"] = "input_ready"
        for field in (
            "selected_amendment_review", "selected_reply_precheck",
            "selected_reply_review", "selected_reply", "selected_evidence_recheck",
        ):
            round_state.pop(field, None)
        for task_key in (
            "amendment-review:oa_03", "reply-review-precheck:oa_03",
            "reply-review:oa_03", "reply:oa_03",
        ):
            state["tasks"].pop(task_key, None)
        fixture.save_state()
        before_pointers = {
            role: dict(pointer)
            for role, pointer in round_state["selected_case_documents"].items()
        }
        errors = []
        manifest, _ = ROUND_FIXTURE.VALIDATOR.validate_manifest(
            fixture.root, fixture.round_id, round_state, errors
        )
        ROUND_FIXTURE.VALIDATOR.validate_selected_case_documents(
            fixture.root, state, fixture.round_id, round_state, manifest,
            require_all=False, errors=errors,
        )
        self.assertEqual(errors, [])

        imported = PREPARER.prepare_inputs(
            fixture.root, "CN2024000001A", 3, self.new_inputs()
        )
        registered = PREPARER.register_input_manifest(
            fixture.root, imported, expected_revision=0,
            application_number="CN2024000001A", notice_round=3,
        )
        self.assertEqual(registered["revision"], 1)
        state = json.loads((fixture.root / "workflow_state.json").read_text(encoding="utf-8"))
        round_state = state["reply_rounds"][fixture.round_id]
        self.assertNotIn("applicant_statement", round_state["selected_case_documents"])
        self.assertEqual(
            round_state["selected_case_documents"]["amended_claims"],
            before_pointers["amended_claims"],
        )
        errors = []
        manifest, _ = ROUND_FIXTURE.VALIDATOR.validate_manifest(
            fixture.root, fixture.round_id, round_state, errors
        )
        normalized = ROUND_FIXTURE.VALIDATOR.validate_selected_case_documents(
            fixture.root, state, fixture.round_id, round_state, manifest,
            require_all=False, errors=errors,
        )
        self.assertEqual(errors, [])
        self.assertIn("amended_claims", normalized)
        self.assertNotIn("applicant_statement", normalized)

    def test_consumed_reply_results_reject_supplement_even_if_status_is_input_ready(self):
        fixture = self.fixture
        fixture.state["revision"] = 0
        fixture.state["reply_rounds"][fixture.round_id]["status"] = "input_ready"
        fixture.save_state()
        imported = PREPARER.prepare_inputs(
            fixture.root, "CN2024000001A", 3, self.new_inputs()
        )
        state_path = fixture.root / "workflow_state.json"
        before = state_path.read_bytes()
        with self.assertRaisesRegex(ValueError, "substantive reply work"):
            PREPARER.register_input_manifest(
                fixture.root, imported, expected_revision=0,
                application_number="CN2024000001A", notice_round=3,
            )
        self.assertEqual(state_path.read_bytes(), before)




if __name__ == "__main__":
    unittest.main()
