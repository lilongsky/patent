import hashlib
import importlib.util
import json
import shutil
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class StartFetchV7Test(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="start-fetch-v7-")
        base = Path(self.temp.name)
        self.checkout = base / "checkout"
        scripts = self.checkout / "scripts"
        scripts.mkdir(parents=True)
        (self.checkout / ".git").write_text("gitdir: /tmp/fake-worktree\n", encoding="utf-8")
        for source in (ROOT / "scripts").glob("*.py"):
            shutil.copy2(source, scripts / source.name)
        self.v7 = load(scripts / "workflow_v7.py", "start_fetch_v7_contract")
        self.material = load(scripts / "material_intake.py", "start_fetch_v7_material")
        self.start = load(scripts / "start_fetch_attempt.py", "start_fetch_v7_module")
        self.dispatch = load(scripts / "prepare_agent_dispatch.py", "start_fetch_v7_dispatch")
        self.workspace = self.checkout / "workspace"
        self.workspace.mkdir()
        self.case = self.workspace / "CN116541649A"
        self.case.mkdir()
        self.state_path = self.case / "workflow_state.json"
        self.target = "CN116541649A"
        self.state = {
            "revision": 0,
            "contract_version": 7,
            "schema_version": 3,
            "task_id": self.target,
            "target_patent": {
                "task_key": "target_patent",
                "publication_number": self.target,
                "status": "not_started",
                "selected_f_attempt": None,
                "selected_result_file": None,
                "selected_fulltext_file": None,
            },
            "documents": {},
            "tasks": {},
            "running_tasks": [],
            "coordination": self.v7.initial_coordination(),
        }
        self.write_state()

    def tearDown(self):
        self.temp.cleanup()

    def write_state(self):
        self.state_path.write_text(json.dumps(self.state), encoding="utf-8")

    def read_state(self):
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def add_material(self, source: Path, *, doc_type_hint=None):
        prepared = self.material.prepare_material(
            self.case,
            source,
            purposes=["novelty_search", "document_review"],
            doc_type_hint=doc_type_hint,
        )
        self.state = self.material.register_material(self.state, prepared["material"])
        for candidate in prepared["candidate_records"]:
            stored = self.case / self.state["coordination"]["materials"][candidate["material_id"]]["path"]
            self.material.validate_candidate_source_bytes(stored.read_bytes(), candidate)
            self.state = self.material.register_candidate(self.state, candidate)
        for obligation in prepared["obligation_records"]:
            if obligation.get("candidate_id") is None:
                self.state = self.material.register_obligation(self.state, obligation)
        self.write_state()
        return prepared

    def test_candidate_document_dispatch_preserves_patent_and_paper_url_fields(self):
        source = self.checkout / "supplied-report.md"
        source.write_text(
            "D2 CN115034454A\nPaper https://journals.example.org/article/7\n",
            encoding="utf-8",
        )
        prepared = self.add_material(source)
        patent = next(item for item in prepared["candidate_records"] if item["candidate_kind"] == "patent")
        paper_url = next(item for item in prepared["candidate_records"] if item["candidate_kind"] == "url")

        patent_result = self.start.start_attempt(
            self.state_path,
            0,
            "attempt_001",
            "candidate_document",
            fetch_contract_version=7,
            executor={"mode": "coordinator", "execution_id": "exec-patent-1"},
            provenance="material_citation",
            source_material_id=patent["material_id"],
            source_candidate_id=patent["candidate_id"],
            source_round_id=None,
            purpose="novelty_search",
            doc_type="patent",
            doc_id="CN115034454A",
            identity_kind="publication_number",
        )
        state = self.read_state()
        self.state = state
        paper_result = self.start.start_attempt(
            self.state_path,
            1,
            "attempt_001",
            "candidate_document",
            fetch_contract_version=7,
            executor={"mode": "coordinator", "execution_id": "exec-paper-1"},
            provenance="material_citation",
            source_material_id=paper_url["material_id"],
            source_candidate_id=paper_url["candidate_id"],
            source_round_id=None,
            purpose="document_review",
            doc_type="paper",
            doc_id="https://journals.example.org/article/7",
            identity_kind="url",
        )

        for result, candidate, expected_type, expected_identity in (
            (patent_result, patent, "patent", "publication_number"),
            (paper_result, paper_url, "paper", "url"),
        ):
            self.assertEqual(result["mode"], "candidate_document")
            self.assertEqual(result["fetch_contract_version"], 7)
            self.assertEqual(result["task_key"], f"fetch_candidate_{candidate['candidate_id']}")
            self.assertEqual(result["doc_type"], expected_type)
            self.assertEqual(result["identity_kind"], expected_identity)
            self.assertEqual(result["source"]["provenance"], "material_citation")
            self.assertIsNone(result["source"]["source_round_id"])

        dispatch = self.dispatch.prepare_dispatch(
            self.state_path,
            workspace_root=self.case,
            task_key=patent_result["task_key"],
            attempt_id="attempt_001",
            record_capability=False,
        )
        self.assertEqual(dispatch["fetch_contract_version"], 7)
        self.assertEqual(dispatch["mode"], "candidate_document")
        self.assertEqual(dispatch["doc_type"], "patent")
        self.assertEqual(dispatch["doc_id"], "CN115034454A")
        self.assertEqual(dispatch["identity_kind"], "publication_number")
        self.assertEqual(dispatch["source"]["source_candidate_id"], patent["candidate_id"])

        state = self.read_state()
        self.assertEqual(state["documents"][patent["candidate_id"]]["status"], "fetch_running")
        self.assertEqual(state["documents"][paper_url["candidate_id"]]["doc_type"], "paper")
        self.assertEqual(state["tasks"][patent_result["task_key"]]["attempts"][0]["contract_version"], 7)
        self.assertEqual(state["running_tasks"][0]["executor"]["mode"], "coordinator")

    def test_material_normalization_freezes_bytes_without_creating_prior_art_document(self):
        original = b"%PDF-1.7\nopaque PDF bytes"
        source = self.checkout / "paper-without-doi.pdf"
        source.write_bytes(original)
        prepared = self.add_material(source, doc_type_hint="paper")
        material_id = prepared["material"]["material_id"]
        result = self.start.start_attempt(
            self.state_path,
            0,
            "attempt_001",
            "material_normalization",
            fetch_contract_version=7,
            executor={"mode": "coordinator", "execution_id": "exec-normalize-1"},
            source_material_id=material_id,
            purpose="document_review",
        )
        state = self.read_state()
        attempt = state["tasks"][result["task_key"]]["attempts"][0]
        self.assertEqual(result["task_key"], f"normalize_material_{material_id[:16]}")
        self.assertEqual(result["mode"], "material_normalization")
        self.assertEqual(result["role_io"]["source"]["source_material_id"], material_id)
        self.assertIsNone(result["role_io"]["source"]["source_candidate_id"])
        self.assertEqual(result["role_io"]["purpose"], "document_review")
        self.assertEqual(attempt["selected_inputs"][0]["sha256"], hashlib.sha256(original).hexdigest())
        self.assertEqual((self.case / attempt["selected_inputs"][0]["path"]).read_bytes(), original)
        self.assertEqual(state["documents"], {})

        dispatch = self.dispatch.prepare_dispatch(
            self.state_path,
            workspace_root=self.case,
            task_key=result["task_key"],
            attempt_id="attempt_001",
            record_capability=False,
        )
        self.assertEqual(dispatch["mode"], "material_normalization")
        self.assertEqual(dispatch["role_io"]["doc_type_hint"], "paper")
        self.assertEqual(dispatch["role_io"]["source"]["source_candidate_id"], None)

    def test_ambiguous_publication_bundle_cannot_start_fetch(self):
        source = self.checkout / "ambiguous.md"
        source.write_text("D1: CN115659845A/B\n", encoding="utf-8")
        prepared = self.add_material(source)
        candidate = prepared["candidate_records"][0]
        before = self.state_path.read_bytes()
        with self.assertRaisesRegex(ValueError, "must be resolved before Fetch"):
            self.start.start_attempt(
                self.state_path,
                0,
                "attempt_001",
                "candidate_document",
                fetch_contract_version=7,
                executor={"mode": "coordinator", "execution_id": "exec-ambiguous"},
                provenance="material_citation",
                source_material_id=candidate["material_id"],
                source_candidate_id=candidate["candidate_id"],
                purpose="novelty_search",
                doc_type="patent",
                doc_id="CN115659845A/B",
                identity_kind="publication_number",
            )
        self.assertEqual(self.state_path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
