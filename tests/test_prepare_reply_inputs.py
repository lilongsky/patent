import importlib.util
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.reply_test_helpers import ensure_selection_snapshots


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "prepare_reply_inputs.py"
SPEC = importlib.util.spec_from_file_location("prepare_reply_inputs", SCRIPT)
PREPARER = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(PREPARER)


class PrepareReplyInputsTest(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.workspace = self.root / "workspace" / "CN1A"
        self.workspace.mkdir(parents=True)
        self.original_workspace = PREPARER.WORKSPACE
        PREPARER.WORKSPACE = self.workspace.parent.resolve()
        self.source = self.root / "source"
        self.source.mkdir()

    def tearDown(self):
        PREPARER.WORKSPACE = self.original_workspace
        self.tempdir.cleanup()

    def write(self, name, content):
        path = self.source / name
        path.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))
        return path

    def complete_inputs(self):
        return {
            "previous_office_action": (self.write("oa.pdf", b"%PDF-1.7\nOA"), "user_file"),
            "applicant_statement": (self.write("statement.pdf", b"%PDF-1.7\nreply"), "user_file"),
            "amended_claims": (self.write("claims.txt", "1. A device"), "user_file"),
            "original_claims": (self.write("original_claims.txt", "1. A device"), "user_file"),
            "original_description": (self.write("description.txt", "description"), "user_file"),
        }

    def test_copies_inputs_immutably_without_touching_source(self):
        inputs = self.complete_inputs()
        result = PREPARER.prepare_inputs(self.workspace, "CN2024000001A", 3, inputs)
        manifest_path = self.workspace / result["manifest_file"]
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(result["status"], "imported")
        self.assertEqual(manifest["reply_round_id"], "oa_03_reply")
        entry = next(item for item in manifest["inputs"] if item["role"] == "previous_office_action")
        copied = self.workspace / entry["copy_path"]
        self.assertTrue(copied.is_file())
        self.assertEqual(PREPARER.sha256_file(copied), entry["copy_sha256"])
        inputs["previous_office_action"][0].write_bytes(b"%PDF-1.7\nchanged")
        self.assertNotEqual(PREPARER.sha256_file(copied), PREPARER.sha256_file(inputs["previous_office_action"][0]))
        self.assertTrue(inputs["previous_office_action"][0].is_file())

    def test_copy_collision_race_preserves_competitor(self):
        source = self.write("race.txt", b"source")
        workspace = self.workspace.resolve()
        destination = workspace / "reply_rounds/oa_03_reply/inputs/race/copy.txt"
        destination.parent.mkdir(parents=True)
        real_link = PREPARER.SECURITY.os.link

        def race(temporary, target, *args, **kwargs):
            destination.write_bytes(b"competitor")
            return real_link(temporary, target, *args, **kwargs)

        with mock.patch.object(PREPARER.SECURITY.os, "link", side_effect=race):
            with self.assertRaisesRegex(ValueError, "immutable copy collision"):
                PREPARER.copy_immutable(source, destination, PREPARER.sha256_file(source), workspace)
        self.assertEqual(destination.read_bytes(), b"competitor")

    def test_manifest_collision_race_preserves_competitor(self):
        workspace = self.workspace.resolve()
        destination = workspace / "reply_rounds/oa_03_reply/input_manifests/manifest.json"
        real_link = PREPARER.SECURITY.os.link

        def race(temporary, target, *args, **kwargs):
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(b"competitor")
            return real_link(temporary, target, *args, **kwargs)

        with mock.patch.object(PREPARER.SECURITY.os, "link", side_effect=race):
            with self.assertRaisesRegex(ValueError, "different immutable manifest"):
                PREPARER.write_immutable(destination, b"manifest", workspace)
        self.assertEqual(destination.read_bytes(), b"competitor")

    def test_copy_rejects_hardlinked_destination(self):
        source = self.write("hardlink-source.txt", b"source")
        destination = self.workspace / "reply_rounds/oa_03_reply/inputs/hardlink/copy.txt"
        alias = destination.with_name("copy-alias.txt")
        alias.parent.mkdir(parents=True, exist_ok=True)
        alias.write_bytes(source.read_bytes())
        os.link(alias, destination)
        try:
            with self.assertRaisesRegex(ValueError, "unique regular file"):
                PREPARER.copy_immutable(source, destination, PREPARER.sha256_file(source), self.workspace)
        finally:
            destination.unlink()
            alias.unlink()

    def test_copy_parent_rename_to_symlink_stays_on_open_directory(self):
        source = self.write("parent-race.txt", b"source")
        parent = self.workspace / "reply_rounds/oa_03_reply/inputs/parent-race"
        destination = parent / "copy.txt"
        parent.mkdir(parents=True)
        outside = self.root / "outside"
        outside.mkdir()
        moved = parent.with_name(parent.name + ".moved")
        real_new_temp = PREPARER.SECURITY._new_temp
        raced = False

        def replace_parent_then_open(parent_fd, prefix, suffix):
            nonlocal raced
            if not raced:
                raced = True
                parent.rename(moved)
                parent.symlink_to(outside, target_is_directory=True)
            return real_new_temp(parent_fd, prefix, suffix)

        try:
            with mock.patch.object(PREPARER.SECURITY, "_new_temp", side_effect=replace_parent_then_open):
                PREPARER.copy_immutable(source, destination, PREPARER.sha256_file(source), self.workspace)
            self.assertTrue(raced)
            self.assertEqual((moved / "copy.txt").read_bytes(), b"source")
            self.assertFalse((outside / "copy.txt").exists())
        finally:
            if parent.is_symlink():
                parent.unlink()
            if moved.exists():
                moved.rename(parent)

    def test_dry_run_leaves_workspace_unchanged(self):
        result = PREPARER.prepare_inputs(
            self.workspace, "CN2024000001A", 3, self.complete_inputs(), dry_run=True
        )
        self.assertEqual(result["status"], "ready_to_import")
        self.assertFalse((self.workspace / "reply_rounds").exists())

    def test_input_import_rejects_symlink_escape(self):
        outside = self.root / "outside"
        outside.mkdir()
        try:
            (self.workspace / "reply_rounds").symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"symlinks unavailable: {exc}")
        with self.assertRaisesRegex(ValueError, "symlink|escapes case workspace"):
            PREPARER.prepare_inputs(self.workspace, "CN2024000001A", 3, self.complete_inputs())
        self.assertFalse((outside / "oa_03_reply").exists())

    def test_supplement_creates_a_new_immutable_manifest_and_reuses_same_content(self):
        first = PREPARER.prepare_inputs(self.workspace, "CN2024000001A", 3, self.complete_inputs())
        same_content = self.complete_inputs()
        same_content["previous_office_action"] = (self.write("oa-copy.pdf", b"%PDF-1.7\nOA"), "user_file")
        same = PREPARER.prepare_inputs(self.workspace, "CN2024000001A", 3, same_content)
        self.assertEqual(same["status"], "reused")
        self.assertEqual(same["manifest_file"], first["manifest_file"])
        supplemented = self.complete_inputs()
        supplemented["applicant_statement"] = (
            self.write("statement-corrected.pdf", b"%PDF-1.7\ncorrected reply"), "user_file"
        )
        second = PREPARER.prepare_inputs(self.workspace, "CN2024000001A", 3, supplemented)
        third = PREPARER.prepare_inputs(self.workspace, "CN2024000001A", 3, supplemented)
        self.assertNotEqual(first["manifest_file"], second["manifest_file"])
        self.assertTrue((self.workspace / first["manifest_file"]).is_file())
        self.assertTrue((self.workspace / second["manifest_file"]).is_file())
        self.assertEqual(third["status"], "reused")
        self.assertEqual(third["manifest_file"], second["manifest_file"])

    def test_workspace_root_must_be_an_existing_case_root(self):
        with self.assertRaisesRegex(ValueError, "workspace/<case>"):
            PREPARER.prepare_inputs(self.root, "CN2024000001A", 3, self.complete_inputs())
        with self.assertRaisesRegex(ValueError, "workspace/<case>"):
            PREPARER.prepare_inputs(self.root / "workspace" / "missing", "CN2024000001A", 3, self.complete_inputs())

    def test_other_workspace_with_the_same_name_is_rejected(self):
        other = self.root / "other" / "workspace" / "CN1A"
        other.mkdir(parents=True)
        with self.assertRaisesRegex(ValueError, "this repository workspace"):
            PREPARER.prepare_inputs(other, "CN2024000001A", 3, self.complete_inputs())
        self.assertFalse((other / "reply_rounds").exists())

    def test_input_gate_requires_claims_and_original_application(self):
        inputs = {
            "previous_office_action": (self.write("oa.pdf", b"%PDF-1.7\nOA"), "user_file"),
            "applicant_statement": (self.write("statement.pdf", b"%PDF-1.7\nreply"), "user_file"),
        }
        with self.assertRaisesRegex(ValueError, "amended_claims or unchanged_declaration"):
            PREPARER.prepare_inputs(self.workspace, "CN2024000001A", 3, inputs)

    def test_unchanged_requires_registered_current_claims(self):
        inputs = self.complete_inputs()
        inputs.pop("amended_claims")
        inputs["unchanged_declaration"] = (self.write("unchanged.txt", "本次未修改"), "user_file")
        with self.assertRaisesRegex(ValueError, "registered_current_claims"):
            PREPARER.prepare_inputs(self.workspace, "CN2024000001A", 3, inputs)

    def write_selected_current_claims(
        self, *, round_number=2, selected=True, result_status="success",
        application_number="CN2024000001A",
    ):
        round_id = f"oa_{round_number:02d}_reply"
        entries = []
        source_values = {
            "previous_office_action": (b"%PDF-1.7\nold OA", "user_file", ".pdf"),
            "applicant_statement": (b"%PDF-1.7\nold statement", "user_file", ".pdf"),
            "unchanged_declaration": (b"unchanged", "user_file", ".txt"),
            "current_claims": (b"1. registered claim", "case_verified", ".md"),
            "original_claims": (b"1. original claim", "user_file", ".txt"),
            "original_description": (b"description", "user_file", ".txt"),
        }
        for role, (content, source_kind, suffix) in source_values.items():
            digest = PREPARER.sha256_file(self.write(f"old-{role}{suffix}", content))
            copy_path = Path("reply_rounds") / round_id / "inputs" / role / f"{digest}{suffix}"
            copied = self.workspace / copy_path
            copied.parent.mkdir(parents=True, exist_ok=True)
            copied.write_bytes(content)
            entries.append({
                "role": role, "source_kind": source_kind, "source_sha256": digest,
                "copy_path": str(copy_path), "copy_sha256": digest,
                "media_type": "application/pdf" if suffix == ".pdf" else "application/octet-stream",
            })
        manifest = {
            "schema_version": 1, "reply_round_id": round_id, "application_number": application_number,
            "notice_round": round_number, "inputs": entries,
        }
        payload = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        manifest_sha = hashlib.sha256(payload).hexdigest()
        manifest_file = f"reply_rounds/{round_id}/input_manifests/{manifest_sha}.json"
        manifest_path = self.workspace / manifest_file
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path.write_bytes(payload)
        current_entry = next(item for item in entries if item["role"] == "current_claims")
        artifact = self.workspace / f"attempts/case_document_oa_{round_number:02d}_current_claims/attempt_001/artifacts/normalized.md"
        artifact.parent.mkdir(parents=True, exist_ok=True)
        artifact.write_text("1. registered claim", encoding="utf-8")
        result_file = f"attempts/case_document_oa_{round_number:02d}_current_claims/attempt_001/result.json"
        result = {
            "task_key": f"case-document:oa_{round_number:02d}:current_claims", "attempt_id": "attempt_001",
            "task_id": application_number, "mode": "case_document", "status": result_status,
            "method": "local_text", "file_path": str(artifact.relative_to(self.workspace)) if result_status == "success" else None,
            "char_count": len("1. registered claim") if result_status == "success" else None,
            "attempts": [{"source": "local_text", "status": "success" if result_status == "success" else "failed"}],
            "error_code": None if result_status == "success" else "UNREADABLE",
            "error": None if result_status == "success" else "redacted",
            "case_document_role": "current_claims",
            "attempt_dir": f"attempts/case_document_oa_{round_number:02d}_current_claims/attempt_001",
            "source_copy_path": current_entry["copy_path"], "source_copy_sha256": current_entry["copy_sha256"],
            "application_number": application_number, "reply_round_id": round_id, "notice_round": round_number,
            "identity_check": {
                "status": "passed", "expected_application_number": application_number,
                "observed_application_number": application_number, "notice_round_applicability": "not_applicable",
                "expected_notice_round": None, "observed_notice_round": None, "evidence": "local filing header",
            } if result_status == "success" else None,
            "ocr_source": "native_text",
        }
        result_path = self.workspace / result_file
        result_path.parent.mkdir(parents=True, exist_ok=True)
        result_path.write_text(json.dumps(result), encoding="utf-8")
        result_sha = hashlib.sha256(result_path.read_bytes()).hexdigest()
        artifact_rel = str(artifact.relative_to(self.workspace))
        artifact_sha = hashlib.sha256(artifact.read_bytes()).hexdigest()
        pointer = {
            "task_key": result["task_key"], "attempt_id": "attempt_001", "result_file": result_file,
            "result_sha256": result_sha, "file_path": artifact_rel, "file_sha256": artifact_sha,
        }
        state = {
            "tasks": {result["task_key"]: {
                "agent": "fetch", "reply_round_id": round_id,
                "selected_attempt": "attempt_001" if selected else None,
                "attempts": [{
                    "attempt_id": "attempt_001", "status": "completed",
                    "attempt_dir": result["attempt_dir"], "output_file": result_file, "result_sha256": result_sha,
                }],
            }},
            "reply_rounds": {round_id: {
                "notice_round": round_number, "application_number": application_number, "status": "input_ready",
                "input_manifest_file": manifest_file, "input_manifest_sha256": manifest_sha,
                "selected_case_documents": {"current_claims": pointer} if selected else {},
            }},
        }
        ensure_selection_snapshots(self.workspace, state, PREPARER.SECURITY)
        (self.workspace / "workflow_state.json").write_text(json.dumps(state), encoding="utf-8")
        return artifact

    def unchanged_inputs(self, current):
        inputs = self.complete_inputs()
        inputs.pop("amended_claims")
        inputs["unchanged_declaration"] = (self.write("unchanged.txt", "本次未修改"), "user_file")
        inputs["current_claims"] = (current, "case_verified")
        return inputs

    def test_unchanged_rejects_arbitrary_internal_file_and_missing_selected_hash(self):
        current = self.workspace / "selected_claims.txt"
        current.write_text("1. registered claim", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "selected current_claims case-document"):
            PREPARER.prepare_inputs(self.workspace, "CN2024000001A", 3, self.unchanged_inputs(current), registered_current_claims_sha256=PREPARER.sha256_file(current))
        with self.assertRaisesRegex(ValueError, "registered_current_claims_sha256"):
            PREPARER.prepare_inputs(self.workspace, "CN2024000001A", 3, self.unchanged_inputs(current))

    def test_unchanged_rejects_unselected_or_failed_current_claims(self):
        for selected, status in ((False, "success"), (True, "failed")):
            with self.subTest(selected=selected, status=status):
                current = self.write_selected_current_claims(selected=selected, result_status=status)
                with self.assertRaisesRegex(ValueError, "selected current_claims case-document"):
                    PREPARER.prepare_inputs(self.workspace, "CN2024000001A", 3, self.unchanged_inputs(current), registered_current_claims_sha256=PREPARER.sha256_file(current))

    def test_unchanged_uses_only_registered_current_claims(self):
        current = self.write_selected_current_claims()
        result = PREPARER.prepare_inputs(
            self.workspace, "CN2024000001A", 3, self.unchanged_inputs(current),
            registered_current_claims_sha256=PREPARER.sha256_file(current),
        )
        manifest = json.loads((self.workspace / result["manifest_file"]).read_text(encoding="utf-8"))
        current_entry = next(item for item in manifest["inputs"] if item["role"] == "current_claims")
        self.assertEqual(current_entry["source_kind"], "case_verified")
        self.assertEqual(current_entry["verified_case_document"]["reply_round_id"], "oa_02_reply")
        unregistered = self.workspace / "unregistered_claims.md"
        unregistered.write_text("1. registered claim", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "selected current_claims case-document"):
            PREPARER.prepare_inputs(
                self.workspace, "CN2024000001A", 3, self.unchanged_inputs(unregistered),
                registered_current_claims_sha256=PREPARER.sha256_file(unregistered),
            )

    def test_unchanged_accepts_equivalent_application_spelling(self):
        """A prior selected current-claims result may use CN publication spelling."""
        current = self.write_selected_current_claims(
            application_number="CN202310110050.4A"
        )
        result = PREPARER.prepare_inputs(
            self.workspace,
            "202310110050.4",
            3,
            self.unchanged_inputs(current),
            registered_current_claims_sha256=PREPARER.sha256_file(current),
        )
        manifest = json.loads((self.workspace / result["manifest_file"]).read_text(encoding="utf-8"))
        current_entry = next(item for item in manifest["inputs"] if item["role"] == "current_claims")
        self.assertEqual(current_entry["source_kind"], "case_verified")
        self.assertEqual(manifest["application_number"], "202310110050.4")

    def test_unchanged_rejects_future_selected_current_claims(self):
        current = self.write_selected_current_claims(round_number=4)
        with self.assertRaisesRegex(ValueError, "selected current_claims case-document"):
            PREPARER.prepare_inputs(
                self.workspace, "CN2024000001A", 3, self.unchanged_inputs(current),
                registered_current_claims_sha256=PREPARER.sha256_file(current),
            )

    def test_unchanged_reuses_exact_selected_current_claims(self):
        current = self.write_selected_current_claims()
        result = PREPARER.prepare_inputs(
            self.workspace, "CN2024000001A", 3, self.unchanged_inputs(current),
            registered_current_claims_sha256=PREPARER.sha256_file(current),
        )
        manifest = json.loads((self.workspace / result["manifest_file"]).read_text(encoding="utf-8"))
        current_entry = next(item for item in manifest["inputs"] if item["role"] == "current_claims")
        self.assertEqual(current_entry["source_kind"], "case_verified")
        self.assertEqual(current_entry["verified_case_document"]["file_path"], str(current.relative_to(self.workspace)))
        errors = []
        state = json.loads((self.workspace / "workflow_state.json").read_text(encoding="utf-8"))
        state["reply_rounds"]["oa_03_reply"] = {"application_number": "CN2024000001A"}
        PREPARER.REPLY_VALIDATOR.validate_current_claims_origin(
            self.workspace, state, "oa_03_reply", manifest, errors
        )
        self.assertEqual(errors, [])

    def test_unchanged_copy_binds_validation_snapshot_after_source_race(self):
        current = self.write_selected_current_claims()
        original = current.read_bytes()
        expected_sha256 = PREPARER.sha256_file(current)
        real_copy = PREPARER.SECURITY.copy_bytes
        attacked = False

        def mutate_source_before_publish(source, destination, expected, *, source_data=None, label):
            nonlocal attacked
            if Path(destination).name == f"{expected_sha256}.md":
                attacked = True
                current.write_bytes(b"1. changed after validation")
            return real_copy(
                source, destination, expected, source_data=source_data, label=label
            )

        with mock.patch.object(PREPARER.SECURITY, "copy_bytes", side_effect=mutate_source_before_publish):
            result = PREPARER.prepare_inputs(
                self.workspace, "CN2024000001A", 3, self.unchanged_inputs(current),
                registered_current_claims_sha256=expected_sha256,
            )

        self.assertTrue(attacked)
        manifest = json.loads((self.workspace / result["manifest_file"]).read_text(encoding="utf-8"))
        entry = next(item for item in manifest["inputs"] if item["role"] == "current_claims")
        copied = self.workspace / entry["copy_path"]
        self.assertEqual(copied.read_bytes(), original)
        self.assertEqual(entry["copy_sha256"], expected_sha256)
        self.assertEqual(entry["verified_case_document"]["file_sha256"], expected_sha256)
        self.assertNotEqual(current.read_bytes(), original)

    def test_pdf_magic_and_first_office_action_fail_closed(self):
        inputs = self.complete_inputs()
        inputs["previous_office_action"] = (self.write("bad.pdf", b"not a PDF"), "user_file")
        with self.assertRaisesRegex(ValueError, "PDF magic"):
            PREPARER.prepare_inputs(self.workspace, "CN2024000001A", 1, inputs)

    def test_first_office_action_imports_for_next_round_assistance(self):
        result = PREPARER.prepare_inputs(
            self.workspace, "CN2024000001A", 1, self.complete_inputs()
        )

        self.assertEqual(result["status"], "imported")
        self.assertEqual(result["reply_round_id"], "oa_01_reply")
        self.assertEqual(result["inputs"][0]["copy_path"].split("/")[1], "oa_01_reply")
        manifest = json.loads(
            (self.workspace / result["manifest_file"]).read_text(encoding="utf-8")
        )
        self.assertEqual(manifest["notice_round"], 1)
        self.assertEqual(manifest["reply_round_id"], "oa_01_reply")
        self.assertTrue(
            all(
                (self.workspace / entry["copy_path"]).is_file()
                for entry in manifest["inputs"]
            )
        )

    def test_existing_later_notice_rounds_keep_their_material_namespace(self):
        for notice_round in (2, 3, 99):
            with self.subTest(notice_round=notice_round):
                result = PREPARER.prepare_inputs(
                    self.workspace,
                    "CN2024000001A",
                    notice_round,
                    self.complete_inputs(),
                )
                self.assertEqual(
                    result["reply_round_id"], f"oa_{notice_round:02d}_reply"
                )
                manifest = json.loads(
                    (self.workspace / result["manifest_file"]).read_text(encoding="utf-8")
                )
                self.assertEqual(manifest["notice_round"], notice_round)

    def test_notice_round_accepts_only_01_through_99(self):
        for notice_round in (None, 0, 100):
            with self.subTest(notice_round=notice_round):
                with self.assertRaisesRegex(ValueError, "notice_round"):
                    PREPARER.prepare_inputs(
                        self.workspace,
                        "CN2024000001A",
                        notice_round,
                        self.complete_inputs(),
                    )

    def test_development_style_reference_is_not_a_runtime_input_role(self):
        inputs = self.complete_inputs()
        inputs["reference_rejection_decision"] = (self.write("reference.pdf", b"%PDF-1.7\nstyle"), "user_file")
        with self.assertRaisesRegex(ValueError, "unsupported input role"):
            PREPARER.prepare_inputs(self.workspace, "CN2024000001A", 3, inputs)

    def test_registered_claims_cannot_escape_workspace(self):
        with self.assertRaisesRegex(ValueError, "escapes workspace_root"):
            PREPARER.registered_claims_path("../outside.txt", self.workspace)


if __name__ == "__main__":
    unittest.main()
