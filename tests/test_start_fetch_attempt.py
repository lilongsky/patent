import hashlib
import importlib.util
import json
import shutil
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def _load_module(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


START_SPEC = importlib.util.spec_from_file_location(
    "start_fetch_attempt_test_module", ROOT / "scripts" / "start_fetch_attempt.py"
)
assert START_SPEC and START_SPEC.loader
START = importlib.util.module_from_spec(START_SPEC)
START_SPEC.loader.exec_module(START)
DISPATCH_SPEC = importlib.util.spec_from_file_location(
    "prepare_agent_dispatch_test_module", ROOT / "scripts" / "prepare_agent_dispatch.py"
)
assert DISPATCH_SPEC and DISPATCH_SPEC.loader
DISPATCH = importlib.util.module_from_spec(DISPATCH_SPEC)
DISPATCH_SPEC.loader.exec_module(DISPATCH)


class StartFetchAttemptTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="start-fetch-attempt-")
        temp_root = Path(self.temp.name)
        self.checkout = temp_root / "checkout"
        self.workspace = self.checkout / "workspace"
        self.workspace.mkdir(parents=True)
        (self.checkout / ".git").write_text("gitdir: /tmp/fake-worktree\n", encoding="utf-8")
        scripts = self.checkout / "scripts"
        scripts.mkdir()
        for source in (ROOT / "scripts").glob("*.py"):
            shutil.copy2(source, scripts / source.name)
        # The production helper rejects state outside its checkout-local
        # workspace/<case>.  Load the copied modules so this unit fixture can
        # remain isolated from the source checkout's real workspace.
        global START, DISPATCH
        START = _load_module(scripts / "start_fetch_attempt.py", "start_fetch_attempt_fixture")
        DISPATCH = _load_module(scripts / "prepare_agent_dispatch.py", "prepare_agent_dispatch_fixture")
        self.root = self.workspace / "CN116541649A"
        self.root.mkdir()
        self.state_path = self.root / "workflow_state.json"
        self.state_path.write_text(
            json.dumps(
                {
                    "revision": 0,
                    "task_id": "CN116541649A",
                    "target_patent": {
                        "task_key": "target_patent",
                        "publication_number": "CN116541649A",
                        "status": "not_started",
                        "selected_f_attempt": None,
                        "selected_result_file": None,
                        "selected_fulltext_file": None,
                    },
                    "tasks": {},
                    "running_tasks": [],
                }
            ),
            encoding="utf-8",
        )

    def tearDown(self):
        self.temp.cleanup()

    def read_state(self):
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def stage(self, kind, suffix, data):
        digest = hashlib.sha256(data).hexdigest()
        path = self.root / "manual_inputs" / kind / f"{digest}{suffix}"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return str(path.relative_to(self.root)), digest

    def test_target_registration_returns_dispatch_ready_identity(self):
        result = START.start_attempt(
            self.state_path,
            0,
            "attempt_001",
            "target_patent",
            publication_number="CN116541649A",
        )
        self.assertEqual(result["status"], "registered")
        self.assertEqual(result["task_key"], "target_patent")
        self.assertEqual(result["doc_id"], "CN116541649A")
        self.assertEqual(result["candidate_file"], "attempts/target_patent/attempt_001/candidate.md")
        self.assertEqual(result["fulltext_output_file"], "attempts/target_patent/attempt_001/fulltext.md")
        state = self.read_state()
        self.assertEqual(state["revision"], 1)
        self.assertEqual(state["running_tasks"][0]["input_files"], [])
        envelope = DISPATCH.prepare_dispatch(
            self.state_path,
            workspace_root=self.root,
            task_key="target_patent",
            attempt_id="attempt_001",
            record_capability=False,
        )
        self.assertEqual(envelope["publication_number"], "CN116541649A")
        self.assertEqual(envelope["doc_id"], "CN116541649A")

    def test_comparative_missing_task_info_does_not_mutate_state(self):
        before = self.state_path.read_bytes()
        with self.assertRaisesRegex(START.FetchStartError, "task_info.json"):
            START.start_attempt(
                self.state_path,
                0,
                "attempt_001",
                "comparative_docs",
                doc_id="CN115034454A",
                input_origin="user_publication_id",
            )
        self.assertEqual(self.state_path.read_bytes(), before)
        self.assertFalse((self.root / "attempts").exists())

    def test_review_support_registration_is_separate_and_dispatchable(self):
        source, digest = self.stage("review_support_document", ".txt", b"review notes")
        result = START.start_attempt(
            self.state_path,
            0,
            "attempt_001",
            "review_support_document",
            support_doc_id="reference-opinion",
            title="Reference opinion",
            source_path=source,
            source_sha256=digest,
        )
        self.assertEqual(result["review_support_task"]["classification"], "review_support")
        envelope = DISPATCH.prepare_dispatch(
            self.state_path,
            workspace_root=self.root,
            task_key="fetch_support_reference-opinion",
            attempt_id="attempt_001",
            record_capability=False,
        )
        self.assertEqual(envelope["mode"], "review_support_document")
        self.assertEqual(envelope["review_support_task"]["source_sha256"], digest)
        self.assertEqual(envelope["input_files"], [source])

    def test_failed_local_comparative_can_register_explicit_online_retry(self):
        self.stage("patent_pdf", ".pdf", b"%PDF-1.7\nlocal")
        local_path, _digest = self.stage("patent_pdf", ".pdf", b"%PDF-1.7\nlocal")
        (self.root / "task_info.json").write_text(
            json.dumps({"publication_number": "CN116541649A"}), encoding="utf-8"
        )
        first = START.start_attempt(
            self.state_path,
            0,
            "attempt_001",
            "comparative_docs",
            doc_id="CN115034454A",
            input_origin="user_local_pdf",
            local_pdf_path=local_path,
        )
        state = self.read_state()
        state["tasks"]["fetch_CN115034454A"]["status"] = "failed"
        state["tasks"]["fetch_CN115034454A"]["attempts"][0]["status"] = "failed"
        state["running_tasks"] = []
        self.state_path.write_text(json.dumps(state), encoding="utf-8")
        retry = START.start_attempt(
            self.state_path,
            1,
            "attempt_002",
            "comparative_docs",
            doc_id="CN115034454A",
            input_origin="user_publication_id",
        )
        self.assertEqual(first["input_files"], ["task_info.json", local_path])
        self.assertEqual(retry["input_files"], ["task_info.json"])
        self.assertEqual(self.read_state()["revision"], 2)


if __name__ == "__main__":
    unittest.main()
