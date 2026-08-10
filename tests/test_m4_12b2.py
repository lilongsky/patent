import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from patent_review import runner
from patent_review.db import case_status, current_selection
from tests import test_m4_12b1


class M412b2Test(unittest.TestCase):
    def setUp(self):
        self.base = test_m4_12b1.M412b1Test()
        self.base.setUp()
        self.workspace_root = self.base.base.workspace_root
        self.workspace = self.base.base.workspace
        self.database = self.base.base.database
        self.case_id = self.base.base.case_id

    def tearDown(self):
        self.base.tearDown()

    def _open_barrier(self, manual_docs=None):
        self.base.base.manual_docs = {"paper-b"} if manual_docs is None else set(manual_docs)
        self.base.base.compare_mode = "round2_gap"
        self.base.base._baseline()
        self.base.base._run(m4_11=True)
        self.base._run_b1()
        selection = current_selection(
            self.database, self.case_id, runner.M412B1_MANUAL_TASK_KEY
        )
        self.assertIsNotNone(selection)
        value = json.loads((self.workspace / selection["artifact_path"]).read_text())
        self.assertEqual(value["candidate_count"], len(value["selected"]))
        return selection, value["selected"][0]["external_doc_id"]

    def _success_chain(self, conclusions=("disclosed", "disclosed")):
        def manual_fetch(context):
            context["read_file"](context["pscreen_path"])
            context["read_file"](context["input_packet_path"])
            value = context["fetch_source"]("mcp_pdf", context["doc_id"])
            return context["submit_fetch"](value["receipt_id"])

        def compare(context):
            for path, _sha256 in context["packet"]["inputs"].values():
                context["read_file"](path)
            return {
                "feature_comparisons": [
                    {"feature_id": feature, "conclusion": conclusion, "evidence": feature}
                    for feature, conclusion in zip(("F1", "F2"), conclusions)
                ]
            }

        def pdf(_request):
            return {"status": "success", "text": "Object classification paper-b"}

        return manual_fetch, compare, pdf

    def test_submit_rejects_wrong_sha_without_barrier_path(self):
        _barrier, external_doc_id = self._open_barrier()
        manual_fetch, compare, pdf = self._success_chain()
        with tempfile.TemporaryDirectory() as directory:
            pdf_path = Path(directory) / "manual.pdf"
            pdf_path.write_bytes(b"%PDF-1.7 token")
            with self.assertRaises(runner.M2Error):
                runner.submit_manual_fulltext(
                    self.workspace_root, self.case_id, external_doc_id, pdf_path,
                    barrier_sha256="0" * 64,
                    m46_fetch_agent=manual_fetch,
                    m46_compare_agent=compare,
                    pdf_tools={"mcp_pdf": pdf},
                )
        self.assertIsNone(
            current_selection(self.database, self.case_id, runner.M412B2_TASK_KEY)
        )

    def test_decline_rejects_wrong_sha_without_barrier_path(self):
        _barrier, external_doc_id = self._open_barrier()
        with self.assertRaises(runner.M2Error):
            runner.decline_manual_fulltext(
                self.workspace_root, self.case_id, external_doc_id, "user_declined",
                barrier_sha256="0" * 64,
            )
        self.assertIsNone(
            current_selection(self.database, self.case_id, runner.M412B2_TASK_KEY)
        )
        self.assertIsNone(
            current_selection(
                self.database, self.case_id, f"manual-fulltext-receipt:{external_doc_id}"
            )
        )

    def test_all_not_disclosed_candidates_are_manual_exhausted(self):
        barrier, external_doc_id = self._open_barrier()
        manual_fetch, compare, pdf = self._success_chain(("not_disclosed", "not_disclosed"))
        with tempfile.TemporaryDirectory() as directory:
            pdf_path = Path(directory) / "manual.pdf"
            pdf_path.write_bytes(b"%PDF-1.7 incomplete")
            runner.submit_manual_fulltext(
                self.workspace_root, self.case_id, external_doc_id, pdf_path,
                barrier_sha256=barrier["artifact_sha256"],
                m46_fetch_agent=manual_fetch,
                m46_compare_agent=compare,
                pdf_tools={"mcp_pdf": pdf},
            )
        selection = current_selection(self.database, self.case_id, runner.M412B2_TASK_KEY)
        value = json.loads((self.workspace / selection["artifact_path"]).read_text())
        state = case_status(self.workspace_root, self.case_id)
        self.assertEqual(value["status"], "closed")
        self.assertEqual(value["coverage_status"], "incomplete")
        self.assertEqual(value["termination_reason"], "manual_exhausted")
        self.assertEqual(state["status"], "active")
        self.assertEqual(state["phase"], "m4_12b2_manual_exhausted")

    def test_pdf_magic_with_unsupported_suffix_is_rejected(self):
        barrier, external_doc_id = self._open_barrier()
        manual_fetch, compare, pdf = self._success_chain()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "manual.txt"
            path.write_bytes(b"%PDF-1.7 disguised")
            with self.assertRaises(runner.M2Error):
                runner.submit_manual_fulltext(
                    self.workspace_root, self.case_id, external_doc_id, path,
                    barrier_sha256=barrier["artifact_sha256"],
                    m46_fetch_agent=manual_fetch,
                    m46_compare_agent=compare,
                    pdf_tools={"mcp_pdf": pdf},
                )
        self.assertIsNone(
            current_selection(self.database, self.case_id, runner.M412B2_TASK_KEY)
        )

    def test_pdf_snapshot_rejects_parent_replacement_with_same_inode_hardlink(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            parent = root / "parent"
            parent.mkdir()
            path = parent / "manual.pdf"
            path.write_bytes(b"%PDF-1.7 parent")
            original_visible = runner._pdf_visible_identity
            swapped = False

            def swap_parent(visible_path, *args):
                nonlocal swapped
                if not swapped:
                    old_parent = root / "old-parent"
                    parent.rename(old_parent)
                    parent.mkdir()
                    os.link(old_parent / "manual.pdf", parent / "manual.pdf")
                    swapped = True
                return original_visible(visible_path, *args)

            with mock.patch.object(runner, "_pdf_visible_identity", side_effect=swap_parent):
                with self.assertRaises(runner.M2Error):
                    with runner._pdf_snapshot(path):
                        pass

    def test_pdf_snapshot_rejects_parent_transient_rename_same_inode(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            parent = root / "parent"
            parent.mkdir()
            path = parent / "manual.pdf"
            path.write_bytes(b"%PDF-1.7 transient parent rename")
            original_visible = runner._pdf_visible_identity
            moved = root / "moved-parent"

            def rename_away_and_back(visible_path, *args):
                parent.rename(moved)
                moved.rename(parent)
                return original_visible(visible_path, *args)

            with mock.patch.object(
                runner, "_pdf_visible_identity", side_effect=rename_away_and_back
            ):
                with self.assertRaises(runner.M2Error):
                    with runner._pdf_snapshot(path):
                        pass

    def test_pdf_snapshot_rejects_same_size_in_place_mutation_after_hash(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "manual.pdf"
            original = b"%PDF-1.7 stable"
            path.write_bytes(original)
            original_snapshot = runner._m46_fd_snapshot
            mutated = False

            def mutate_after_snapshot(fd, *args, **kwargs):
                nonlocal mutated
                result = original_snapshot(fd, *args, **kwargs)
                if not mutated:
                    stat_result = path.stat()
                    replacement = b"%PDF-" + (b"X" * (len(original) - 5))
                    with path.open("r+b") as stream:
                        stream.write(replacement)
                    os.utime(
                        path,
                        ns=(stat_result.st_atime_ns, stat_result.st_mtime_ns),
                    )
                    mutated = True
                return result

            with mock.patch.object(
                runner, "_m46_fd_snapshot", side_effect=mutate_after_snapshot
            ):
                with self.assertRaises(runner.M2Error):
                    with runner._pdf_snapshot(path):
                        pass

    def test_pdf_snapshot_rejects_sparse_input_over_hard_limit_before_read(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "manual.pdf"
            with path.open("wb") as stream:
                stream.write(b"%PDF-1.7")
                stream.truncate(runner.PUBLIC_DOI_MAX_BYTES + 1)

            def unexpected_read(_fd, _size):
                raise AssertionError("oversized PDF was read")

            with mock.patch.object(runner.os, "read", side_effect=unexpected_read):
                with self.assertRaises(runner.M2Error):
                    with runner._pdf_snapshot(path):
                        pass

    def test_pdf_success_then_same_sha_resumes_without_replay(self):
        barrier, external_doc_id = self._open_barrier()
        calls = []

        def manual_fetch(context):
            context["read_file"](context["pscreen_path"])
            context["read_file"](context["input_packet_path"])
            value = context["fetch_source"]("mcp_pdf", context["doc_id"])
            return context["submit_fetch"](value["receipt_id"])

        def compare(context):
            calls.append("compare")
            for path, _sha256 in context["packet"]["inputs"].values():
                context["read_file"](path)
            return {
                "feature_comparisons": [
                    {"feature_id": "F1", "conclusion": "disclosed", "evidence": "F1"},
                    {"feature_id": "F2", "conclusion": "disclosed", "evidence": "F2"},
                ]
            }

        def pdf(_request):
            calls.append("mcp_pdf")
            return {"status": "success", "text": "Object classification paper-b"}

        with tempfile.TemporaryDirectory() as directory:
            pdf_path = Path(directory) / "manual.pdf"
            pdf_path.write_bytes(b"%PDF-1.7 m4.12b2 manual")
            first = runner.submit_manual_fulltext(
                self.workspace_root,
                self.case_id,
                external_doc_id,
                pdf_path,
                barrier_sha256=barrier["artifact_sha256"],
                m46_fetch_agent=manual_fetch,
                m46_compare_agent=compare,
                pdf_tools={"mcp_pdf": pdf},
            )
            before = list(calls)
            second = runner.submit_manual_fulltext(
                self.workspace_root,
                self.case_id,
                external_doc_id,
                pdf_path,
                barrier_sha256=barrier["artifact_sha256"],
                m46_fetch_agent=lambda _context: self.fail("Fetch replayed"),
                m46_compare_agent=lambda _context: self.fail("Compare replayed"),
                pdf_tools={"mcp_pdf": lambda _request: self.fail("MCP replayed")},
            )

        self.assertEqual(first["status"], "m4_12b2_manual_fulltext_resolved")
        self.assertEqual(second["status"], first["status"])
        self.assertEqual(calls, before)
        barrier2 = current_selection(
            self.database, self.case_id, runner.M412B2_TASK_KEY
        )
        self.assertIsNotNone(barrier2)
        barrier2_value = json.loads(
            (self.workspace / barrier2["artifact_path"]).read_text()
        )
        self.assertEqual(barrier2_value["status"], "closed")
        self.assertEqual(barrier2_value["resolved_count"], 1)
        self.assertEqual(
            case_status(self.workspace_root, self.case_id)["status"], "active"
        )

    def test_forged_selected_compare_is_rejected_before_resume_side_effect(self):
        barrier, external_doc_id = self._open_barrier()
        manual_fetch, _compare, pdf = self._success_chain()
        with tempfile.TemporaryDirectory() as directory:
            pdf_path = Path(directory) / "manual.pdf"
            pdf_path.write_bytes(b"%PDF-1.7 forged compare")
            (
                barrier_selection, barrier_value, _candidate, chain, input_selection,
            ) = runner._m412b2_binding(
                self.database, self.workspace, self.case_id, external_doc_id,
                None, barrier["artifact_sha256"], (), (),
            )
            with runner.case_lock(self.workspace):
                fetch_value = runner._m46_fetch_stage(
                    self.database, self.workspace, self.case_id, "fixture",
                    runner._execution_routes("fixture", None),
                    runner._m3_capacities(), manual_fetch, {}, {"mcp_pdf": pdf}, None,
                    chain, input_selection, manual_pdf_path=pdf_path,
                )
            self.assertIsInstance(fetch_value, tuple)
            fetch_selection, _fetch_result = fetch_value
            self.assertEqual(
                fetch_selection["task_key"], chain["fetch_task_key"]
            )
            route = runner._execution_routes("fixture", None)["compare"]
            task_key = chain["compare_task_key"]
            attempt_id, attempt_dir = runner._start_attempt(
                self.database, self.workspace, self.case_id,
                task_key, "compare", route,
            )
            shallow = {
                "case_id": self.case_id,
                "task_key": task_key,
                "role": "compare",
                "status": "completed",
                "external_doc_id": external_doc_id,
                "fetch_path": fetch_selection["artifact_path"],
                "fetch_sha256": fetch_selection["artifact_sha256"],
                "feature_comparisons": [
                    {"feature_id": feature, "conclusion": "disclosed", "evidence": feature}
                    for feature in ("F1", "F2")
                ],
            }
            artifact = runner._register_json(
                self.database, self.workspace, self.case_id,
                task_key, attempt_id, attempt_dir,
                "result.json", "compare_result", shallow,
            )
            runner.terminate_attempt(
                self.database, self.case_id, task_key, attempt_id, "completed",
            )
            runner.select_attempt(
                self.database, self.workspace, self.case_id,
                task_key, attempt_id, artifact["relative_path"], artifact["sha256"],
                actor="coordinator", expected_role="compare",
                required_task_keys=[
                    "task-info", "feature", f"paper:{chain['paper_round_id']}",
                    f"pscreen:{chain['paper_round_id']}", input_selection["task_key"],
                    fetch_selection["task_key"],
                ],
            )
            manual_sha256, manual_size = runner.sha256_file(pdf_path)
            feature_ids, base_covered = runner._m412b2_base_coverage(
                self.database, self.workspace, self.case_id, (), (),
            )
            resolution = {
                "external_doc_id": external_doc_id,
                "action": "submitted",
                "manual_sha256": manual_sha256,
                "manual_size": manual_size,
                "fetch": {
                    key: fetch_selection[key]
                    for key in ("task_key", "attempt_id", "artifact_path", "artifact_sha256")
                },
                "compare": {},
                "covered_feature_ids": {
                    "count": 2,
                    "sha256": runner._m412a_order_hash(["F1", "F2"]),
                },
                "_compare_value": shallow,
            }
            resolution["compare"] = {
                "task_key": task_key,
                "attempt_id": attempt_id,
                "artifact_path": artifact["relative_path"],
                "artifact_sha256": artifact["sha256"],
            }
            forged_barrier = runner._m412b2_barrier_snapshot(
                self.case_id, barrier_selection,
                {
                    "candidate_count": barrier_value["candidate_count"],
                    "candidate_order_sha256": barrier_value["candidate_order_sha256"],
                    "resolutions": [],
                },
                resolution, feature_ids, base_covered,
            )
            runner._persist_m4_1_snapshot(
                self.database, self.workspace, self.case_id,
                runner._execution_routes("fixture", None)["coordinator"],
                forged_barrier,
                [
                    runner.M412B1_MANUAL_TASK_KEY, input_selection["task_key"],
                    fetch_selection["task_key"], task_key,
                ],
            )
            with self.assertRaises(runner.M2Error):
                runner._m412b2_history(
                    self.database, self.workspace, self.case_id,
                    barrier_selection, barrier_value, (), (),
                )
            before = current_selection(
                self.database, self.case_id, runner.M412B2_TASK_KEY,
            )
            calls = []
            with self.assertRaises(runner.M2Error):
                runner.submit_manual_fulltext(
                    self.workspace_root, self.case_id, external_doc_id, pdf_path,
                    barrier_sha256=barrier["artifact_sha256"],
                    m46_fetch_agent=lambda _context: calls.append("fetch"),
                    m46_compare_agent=lambda _context: calls.append("compare"),
                    pdf_tools={"mcp_pdf": lambda _request: calls.append("pdf")},
                )
            self.assertEqual(calls, [])
            self.assertEqual(
                current_selection(
                    self.database, self.case_id, runner.M412B2_TASK_KEY,
                ),
                before,
            )

    def test_markdown_success_uses_controlled_manual_source(self):
        barrier, external_doc_id = self._open_barrier()
        calls = []

        def manual_fetch(context):
            context["read_file"](context["pscreen_path"])
            context["read_file"](context["input_packet_path"])
            self.assertEqual(context["allowed_sources"], ["manual_markdown"])
            value = context["fetch_source"]("manual_markdown", context["doc_id"])
            return context["submit_fetch"](value["receipt_id"])

        def compare(context):
            calls.append("compare")
            for path, _sha256 in context["packet"]["inputs"].values():
                context["read_file"](path)
            return {
                "feature_comparisons": [
                    {"feature_id": "F1", "conclusion": "disclosed", "evidence": "F1"},
                    {"feature_id": "F2", "conclusion": "disclosed", "evidence": "F2"},
                ]
            }

        with tempfile.TemporaryDirectory() as directory:
            markdown_path = Path(directory) / "manual.md"
            markdown_path.write_text(
                "# Object classification paper-b\n"
                "10.1000/paper-b\nNPL:paper-b\n",
                encoding="utf-8",
            )
            result = runner.submit_manual_fulltext(
                self.workspace_root,
                self.case_id,
                external_doc_id,
                markdown_path,
                barrier_sha256=barrier["artifact_sha256"],
                m46_fetch_agent=manual_fetch,
                m46_compare_agent=compare,
            )

        self.assertEqual(result["status"], "m4_12b2_manual_fulltext_resolved")
        self.assertEqual(calls, ["compare"])

    def test_two_candidates_append_resolution_and_close_only_after_both(self):
        barrier, first_doc = self._open_barrier({"paper-b", "paper-c"})
        barrier_value = json.loads((self.workspace / barrier["artifact_path"]).read_text())
        self.assertEqual(barrier_value["candidate_count"], 2)
        calls = []
        pdf_calls = []

        def manual_fetch(context):
            context["read_file"](context["pscreen_path"])
            context["read_file"](context["input_packet_path"])
            value = context["fetch_source"]("mcp_pdf", context["doc_id"])
            return context["submit_fetch"](value["receipt_id"])

        def compare(context):
            calls.append(context["packet"]["external_doc_id"])
            for path, _sha256 in context["packet"]["inputs"].values():
                context["read_file"](path)
            return {
                "feature_comparisons": [
                    {"feature_id": "F1", "conclusion": "disclosed", "evidence": "F1"},
                    {"feature_id": "F2", "conclusion": "disclosed", "evidence": "F2"},
                ]
            }

        def pdf(_request):
            pdf_calls.append(True)
            return {
                "status": "success",
                "text": "Object classification " + ("paper-b" if len(pdf_calls) == 1 else "paper-c"),
            }

        with tempfile.TemporaryDirectory() as directory:
            pdf_path = Path(directory) / "manual.pdf"
            pdf_path.write_bytes(b"%PDF-1.7 shared manual")
            first = runner.submit_manual_fulltext(
                self.workspace_root, self.case_id, first_doc, pdf_path,
                barrier_sha256=barrier["artifact_sha256"],
                m46_fetch_agent=manual_fetch, m46_compare_agent=compare,
                pdf_tools={"mcp_pdf": pdf},
            )
            first_case_status = case_status(
                self.workspace_root, self.case_id
            )["status"]
            first_barrier = current_selection(
                self.database, self.case_id, runner.M412B2_TASK_KEY
            )
            first_value = json.loads((self.workspace / first_barrier["artifact_path"]).read_text())
            second_doc = next(
                item["external_doc_id"] for item in barrier_value["selected"]
                if item["external_doc_id"] != first_doc
            )
            second = runner.submit_manual_fulltext(
                self.workspace_root, self.case_id, second_doc, pdf_path,
                barrier_sha256=barrier["artifact_sha256"],
                m46_fetch_agent=manual_fetch, m46_compare_agent=compare,
                pdf_tools={"mcp_pdf": pdf},
            )

        self.assertEqual(first["barrier_status"], "open")
        self.assertEqual(first_value["status"], "open")
        self.assertEqual(first_value["resolved_count"], 1)
        self.assertEqual(first_case_status, "waiting_user")
        self.assertEqual(second["barrier_status"], "closed")
        second_barrier = current_selection(
            self.database, self.case_id, runner.M412B2_TASK_KEY
        )
        second_value = json.loads((self.workspace / second_barrier["artifact_path"]).read_text())
        self.assertEqual(second_value["resolved_count"], 2)
        self.assertEqual(second_value["status"], "closed")
        self.assertEqual(case_status(self.workspace_root, self.case_id)["status"], "active")
        self.assertEqual(len(pdf_calls), 2)
        self.assertEqual(len(calls), 2)

    def _assert_two_candidate_manual_binding_tamper(self, tamper):
        barrier, first_doc = self._open_barrier({"paper-b", "paper-c"})
        barrier_value = json.loads((self.workspace / barrier["artifact_path"]).read_text())
        second_doc = next(
            item["external_doc_id"] for item in barrier_value["selected"]
            if item["external_doc_id"] != first_doc
        )
        events = {"fetch": [], "mcp": [], "compare": []}

        def manual_fetch(context):
            events["fetch"].append(context["external_doc_id"])
            context["read_file"](context["pscreen_path"])
            context["read_file"](context["input_packet_path"])
            value = context["fetch_source"]("mcp_pdf", context["doc_id"])
            return context["submit_fetch"](value["receipt_id"])

        def compare(context):
            events["compare"].append(context["packet"]["external_doc_id"])
            for path, _sha256 in context["packet"]["inputs"].values():
                context["read_file"](path)
            return {
                "feature_comparisons": [
                    {"feature_id": "F1", "conclusion": "disclosed", "evidence": "F1"},
                    {"feature_id": "F2", "conclusion": "disclosed", "evidence": "F2"},
                ]
            }

        def pdf(_request):
            events["mcp"].append(True)
            return {"status": "success", "text": "Object classification paper-b"}

        def counts():
            with sqlite3.connect(self.database) as connection:
                return tuple(
                    connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                    for table in ("attempts", "artifacts", "task_selections", "tool_calls", "model_calls")
                )

        with tempfile.TemporaryDirectory() as directory:
            first_path = Path(directory) / "first.pdf"
            second_path = Path(directory) / "second.pdf"
            first_path.write_bytes(b"%PDF-1.7 first manual")
            second_path.write_bytes(b"%PDF-1.7 second manual")
            (
                barrier_selection, _barrier_value, _candidate, chain, input_selection,
            ) = runner._m412b2_binding(
                self.database, self.workspace, self.case_id, first_doc,
                None, barrier["artifact_sha256"], (), (),
            )
            with runner.case_lock(self.workspace):
                fetch_selection, fetch_result = runner._m46_fetch_stage(
                    self.database, self.workspace, self.case_id, "fixture",
                    runner._execution_routes("fixture", None), runner._m3_capacities(),
                    manual_fetch, {}, {"mcp_pdf": pdf}, None, chain, input_selection,
                    manual_pdf_path=first_path,
                )
                compare_selection, compare_result = runner._m45_compare_stage(
                    self.database, self.workspace, self.case_id, "fixture",
                    runner._execution_routes("fixture", None), runner._m3_capacities(),
                    compare, None, chain, input_selection,
                    fetch_selection, fetch_result,
                )
            manual_sha256, manual_size = runner.sha256_file(first_path)
            feature_ids, base_covered = runner._m412b2_base_coverage(
                self.database, self.workspace, self.case_id, (), (),
            )
            resolution = {
                "external_doc_id": first_doc,
                "action": "submitted",
                "manual_sha256": manual_sha256,
                "manual_size": manual_size,
                "fetch": {
                    key: fetch_selection[key]
                    for key in ("task_key", "attempt_id", "artifact_path", "artifact_sha256")
                },
                "compare": {
                    key: compare_selection[key]
                    for key in ("task_key", "attempt_id", "artifact_path", "artifact_sha256")
                },
                "covered_feature_ids": {
                    "count": 2,
                    "sha256": runner._m412a_order_hash(["F1", "F2"]),
                },
                "_compare_value": compare_result,
            }
            manual_input = runner._m412b2_manual_input_binding(
                self.database, self.workspace, self.case_id, chain, input_selection,
                fetch_selection, manual_sha256, manual_size,
            )
            resolution["manual_input"] = manual_input
            tamper(resolution)
            forged = runner._m412b2_barrier_snapshot(
                self.case_id, barrier_selection,
                {
                    "candidate_count": barrier_value["candidate_count"],
                    "candidate_order_sha256": barrier_value["candidate_order_sha256"],
                    "resolutions": [],
                },
                resolution, feature_ids, base_covered,
            )
            runner._persist_m4_1_snapshot(
                self.database, self.workspace, self.case_id,
                runner._execution_routes("fixture", None)["coordinator"],
                forged,
                [
                    runner.M412B1_MANUAL_TASK_KEY,
                    input_selection["task_key"],
                    resolution["fetch"]["task_key"], resolution["compare"]["task_key"],
                ],
            )
            before = counts()
            events_before = {key: list(value) for key, value in events.items()}
            with self.assertRaises(runner.M2Error):
                runner._m412b2_history(
                    self.database, self.workspace, self.case_id,
                    barrier, barrier_value, (), (),
                )
            with self.assertRaises(runner.M2Error):
                runner.submit_manual_fulltext(
                    self.workspace_root, self.case_id, second_doc, second_path,
                    barrier_sha256=barrier["artifact_sha256"],
                    m46_fetch_agent=manual_fetch, m46_compare_agent=compare,
                    pdf_tools={"mcp_pdf": pdf},
                )
            self.assertEqual(counts(), before)
            self.assertEqual(events, events_before)

    def test_two_candidate_history_rejects_tampered_manual_sha_before_side_effect(self):
        self._assert_two_candidate_manual_binding_tamper(
            lambda resolution: resolution.__setitem__("manual_sha256", "0" * 64)
        )

    def test_two_candidate_history_rejects_tampered_manual_size_before_side_effect(self):
        self._assert_two_candidate_manual_binding_tamper(
            lambda resolution: resolution.__setitem__(
                "manual_size", resolution["manual_size"] + 1
            )
        )

    def test_two_candidate_history_rejects_tampered_manual_source_before_side_effect(self):
        self._assert_two_candidate_manual_binding_tamper(
            lambda resolution: resolution["manual_input"].__setitem__(
                "source", "manual_markdown"
            )
        )

    def test_two_candidate_history_rejects_tampered_manual_candidate_before_side_effect(self):
        self._assert_two_candidate_manual_binding_tamper(
            lambda resolution: resolution["manual_input"].__setitem__(
                "external_doc_id", "paper-c"
            )
        )

    def test_two_candidate_history_rejects_tampered_manual_input_before_side_effect(self):
        def tamper(resolution):
            resolution["manual_input"]["input_snapshot"]["artifact_sha256"] = "0" * 64

        self._assert_two_candidate_manual_binding_tamper(tamper)

    def test_decline_is_safe_append_only_and_keeps_uncovered_gap(self):
        barrier, first_doc = self._open_barrier({"paper-b", "paper-c"})
        barrier_value = json.loads((self.workspace / barrier["artifact_path"]).read_text())
        second_doc = next(
            item["external_doc_id"] for item in barrier_value["selected"]
            if item["external_doc_id"] != first_doc
        )

        def manual_fetch(context):
            context["read_file"](context["pscreen_path"])
            context["read_file"](context["input_packet_path"])
            value = context["fetch_source"]("mcp_pdf", context["doc_id"])
            return context["submit_fetch"](value["receipt_id"])

        def compare(context):
            for path, _sha256 in context["packet"]["inputs"].values():
                context["read_file"](path)
            return {
                "feature_comparisons": [
                    {"feature_id": "F1", "conclusion": "disclosed", "evidence": "F1"},
                    {"feature_id": "F2", "conclusion": "not_disclosed", "evidence": "F2"},
                ]
            }

        with tempfile.TemporaryDirectory() as directory:
            pdf_path = Path(directory) / "manual.pdf"
            pdf_path.write_bytes(b"%PDF-1.7 decline test")
            runner.submit_manual_fulltext(
                self.workspace_root, self.case_id, first_doc, pdf_path,
                barrier_sha256=barrier["artifact_sha256"],
                m46_fetch_agent=manual_fetch, m46_compare_agent=compare,
                pdf_tools={"mcp_pdf": lambda _request: {
                    "status": "success", "text": "Object classification paper-b",
                }},
            )
            declined = runner.decline_manual_fulltext(
                self.workspace_root, self.case_id, second_doc, "user_declined",
                barrier_sha256=barrier["artifact_sha256"],
            )
            before = current_selection(
                self.database, self.case_id, runner.M412B2_TASK_KEY
            )
            repeated = runner.decline_manual_fulltext(
                self.workspace_root, self.case_id, second_doc, "user_declined",
                barrier_sha256=barrier["artifact_sha256"],
            )

        value = json.loads((self.workspace / before["artifact_path"]).read_text())
        declined_resolution = next(
            item for item in value["resolutions"]
            if item["external_doc_id"] == second_doc
        )
        receipt_pointer = declined_resolution["receipt"]
        receipt = json.loads((self.workspace / receipt_pointer["artifact_path"]).read_text())
        self.assertEqual(declined["barrier_status"], "closed")
        self.assertEqual(repeated["barrier_sha256"], declined["barrier_sha256"])
        self.assertEqual(value["resolved_count"], 1)
        self.assertEqual(value["declined_count"]["count"], 1)
        self.assertEqual(value["coverage_status"], "incomplete")
        self.assertEqual(value["termination_reason"], "manual_exhausted")
        self.assertEqual(case_status(self.workspace_root, self.case_id)["status"], "active")
        self.assertEqual(receipt["reason_code"], "user_declined")
        self.assertNotIn("artifact_path", receipt)
        self.assertNotIn("fulltext", receipt)
        self.assertNotIn("path", receipt)

    def test_markdown_stable_input_boundaries_fail_closed_before_agent(self):
        barrier, external_doc_id = self._open_barrier()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            real_parent = root / "real"
            real_parent.mkdir()
            valid = real_parent / "manual.md"
            valid.write_text("Object classification paper-b\n10.1000/paper-b\n", encoding="utf-8")
            file_link = root / "file-link.md"
            os.symlink(valid, file_link)
            parent_link = root / "parent-link"
            os.symlink(real_parent, parent_link)
            oversized = root / "oversized.md"
            oversized.write_bytes(b"x" * (runner.M412B2_MANUAL_MARKDOWN_MAX_BYTES + 1))
            invalid = root / "invalid.md"
            invalid.write_bytes(b"\xff\xfe\x00")
            cases = (
                root / ".." / "bad.md",
                file_link,
                parent_link / "manual.md",
                oversized,
                invalid,
            )
            for path in cases:
                with self.assertRaises(runner.M2Error):
                    runner.submit_manual_fulltext(
                        self.workspace_root, self.case_id, external_doc_id, path,
                        barrier_sha256=barrier["artifact_sha256"],
                    )
            original_read = runner.os.read
            mutated = False

            def read_and_mutate(fd, size):
                nonlocal mutated
                data = original_read(fd, size)
                if data and not mutated:
                    mutated = True
                    valid.write_text(
                        "Object classification paper-b\n10.1000/paper-b\nchanged\n",
                        encoding="utf-8",
                    )
                return data

            with mock.patch.object(runner.os, "read", side_effect=read_and_mutate):
                with self.assertRaises(runner.M2Error):
                    runner.submit_manual_fulltext(
                        self.workspace_root, self.case_id, external_doc_id, valid,
                        barrier_sha256=barrier["artifact_sha256"],
                    )
        self.assertIsNone(
            current_selection(self.database, self.case_id, runner.M412B2_TASK_KEY)
        )

    def test_different_pdf_sha_starts_new_manual_attempt_after_partial(self):
        barrier, external_doc_id = self._open_barrier()
        pdf_results = [
            {"status": "no_text"},
            {"status": "success", "text": "Object classification paper-b"},
        ]
        pdf_calls = []

        def manual_fetch(context):
            context["read_file"](context["pscreen_path"])
            context["read_file"](context["input_packet_path"])
            value = context["fetch_source"]("mcp_pdf", context["doc_id"])
            if value["status"] == "no_text":
                return context["finish_fetch"]("needs_input", "no_text")
            return context["submit_fetch"](value["receipt_id"])

        def compare(context):
            for path, _sha256 in context["packet"]["inputs"].values():
                context["read_file"](path)
            return {
                "feature_comparisons": [
                    {"feature_id": "F1", "conclusion": "disclosed", "evidence": "F1"},
                    {"feature_id": "F2", "conclusion": "disclosed", "evidence": "F2"},
                ]
            }

        def pdf(_request):
            pdf_calls.append(True)
            return pdf_results.pop(0)

        with tempfile.TemporaryDirectory() as directory:
            first = Path(directory) / "first.pdf"
            second = Path(directory) / "second.pdf"
            first.write_bytes(b"%PDF-1.7 first")
            second.write_bytes(b"%PDF-1.7 second")
            pending = runner.submit_manual_fulltext(
                self.workspace_root, self.case_id, external_doc_id, first,
                barrier_sha256=barrier["artifact_sha256"],
                m46_fetch_agent=manual_fetch,
                m46_compare_agent=lambda _context: self.fail("Compare ran early"),
                pdf_tools={"mcp_pdf": pdf},
            )
            with sqlite3.connect(self.database) as connection:
                before = connection.execute(
                    "SELECT COUNT(*) FROM attempts WHERE task_key LIKE ?",
                    ("fetch_NPL:m4-12b2:%",),
                ).fetchone()[0]
            resolved = runner.submit_manual_fulltext(
                self.workspace_root, self.case_id, external_doc_id, second,
                barrier_sha256=barrier["artifact_sha256"],
                m46_fetch_agent=manual_fetch,
                m46_compare_agent=compare,
                pdf_tools={"mcp_pdf": pdf},
            )

        self.assertEqual(pending["status"], "m4_12b2_manual_fulltext_pending")
        self.assertEqual(resolved["status"], "m4_12b2_manual_fulltext_resolved")
        self.assertEqual(pdf_calls, [True, True])
        with sqlite3.connect(self.database) as connection:
            after = connection.execute(
                "SELECT COUNT(*) FROM attempts WHERE task_key LIKE ?",
                ("fetch_NPL:m4-12b2:%",),
            ).fetchone()[0]
        self.assertEqual(after, before + 1)


if __name__ == "__main__":
    unittest.main()
