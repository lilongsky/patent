import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from langchain.agents.structured_output import StructuredOutputValidationError
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import PrivateAttr

from patent_review import runner
from patent_review.artifacts import sha256_file
from patent_review.config import RuntimeCandidate
from patent_review.db import current_selection
from patent_review.model_client import ModelTechnicalError
from patent_review.runner import M2Error, create_case_from_identifier, run_case
from tests.test_m3 import APPLICATION_ID, CASE_ID, CLAIM, TARGET_TEXT, identity, task_info
from tests.test_m4_1 import two_features


def paper_candidates():
    return [
        {
            "paper_id": "aminer-paper-1",
            "doi": "10.1000/example-1",
            "title": "Object classification",
            "year": 2020,
            "venue": "Example Journal",
            "authors": ["A. Author"],
            "abstract_slice": "Object data and classification.",
        },
        {
            "paper_id": "aminer-paper-1",
            "doi": "https://doi.org/10.1000/example-1",
            "title": "Object classification duplicate",
            "year": 2020,
            "venue": "Example Journal",
            "authors": ["A. Author"],
            "abstract_slice": "Duplicate metadata.",
        },
        {
            "paper_id": "aminer-paper-2",
            "doi": None,
            "title": "Object data without DOI",
            "year": 2019,
            "venue": "Example Workshop",
            "authors": ["B. Author"],
            "abstract_slice": "Object data.",
        },
    ]


class PromptSensitivePaperModel(BaseChatModel):
    _calls: int = PrivateAttr(default=0)

    @property
    def _llm_type(self):
        return "prompt-sensitive-paper"

    def bind_tools(self, _tools, **_kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **_kwargs):
        del stop, run_manager
        self._calls += 1
        system_prompt = next(
            message.content for message in messages if message.type == "system"
        )
        if (
            "PaperAgentResultSchema" not in system_prompt
            or "structured tool result" not in system_prompt
        ):
            message = AIMessage(content="plain model output")
        else:
            calls = {
                1: ("read_file", {"relative_path": "task_info.json"}),
                2: ("read_file", {"relative_path": "feature.json"}),
                3: ("search_papers", {"query": "fixture"}),
                4: (
                    "PaperAgentResultSchema",
                    {"schema_version": 1, "status": "completed", "candidates": []},
                ),
            }
            name, args = calls[min(self._calls, 4)]
            message = AIMessage(content="", tool_calls=[{
                "name": name, "args": args, "id": f"call-{self._calls}",
            }])
        return ChatResult(generations=[ChatGeneration(message=message)])


class M44Test(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.workspace_root = Path(self.temporary.name) / "workspace"
        create_case_from_identifier(
            self.workspace_root, APPLICATION_ID,
            {"google_patents": lambda _value: identity()},
        )
        run_case(
            self.workspace_root,
            CASE_ID,
            fetch_sources={"google_patents_html": lambda _context: {
                "status": "success",
                "publication_number": CASE_ID,
                "application_number": APPLICATION_ID,
                "source_format": "html",
                "complete": True,
                "sections": {
                    "abstract": "用于测试的摘要。",
                    "description": "这里是完整说明书。",
                    "claims": CLAIM,
                },
                "fulltext": TARGET_TEXT,
                "evidence_ref": "fixture://target",
            }},
            task_info_builder=lambda _context: task_info(),
            feature_agent=two_features,
        )
        self.workspace = self.workspace_root / CASE_ID
        self.database = self.workspace / "workflow.sqlite"

    def tearDown(self):
        self.temporary.cleanup()

    def run_slice(self, *, paper_agent=None, pscreen_agent=None, paper_tools=None, **kwargs):
        return run_case(
            self.workspace_root,
            CASE_ID,
            fetch_sources={},
            paper_agent=paper_agent if paper_agent is not None else self.paper_agent,
            pscreen_agent=pscreen_agent if pscreen_agent is not None else self.pscreen_agent,
            paper_tools=paper_tools if paper_tools is not None else self.paper_tools,
            m4_4=True,
            **kwargs,
        )

    def _complete_valid_slice(self):
        candidates = paper_candidates()

        def paper(context):
            context["read_file"](context["task_info_path"])
            context["read_file"](context["feature_path"])
            context["search_papers"]("valid paper search")
            return {"schema_version": 1, "status": "completed", "candidates": candidates}

        def pscreen(context):
            for key in (
                "task_info_path", "feature_path", "paper_result_path",
                "enriched_candidates_path",
            ):
                context["read_file"](context[key])
            high = {
                "external_doc_id": "aminer-paper-1",
                "npl_id": "NPL:aminer-paper-1",
                "doi": "10.1000/example-1",
                "matched_feature_ids": ["F1"],
                "reason_code": "feature_match",
            }
            blocked = {
                "external_doc_id": "aminer-paper-2",
                "npl_id": "NPL:aminer-paper-2",
                "doi": None,
                "matched_feature_ids": [],
                "reason_code": "doi_missing",
            }
            return {
                "schema_version": 1, "status": "completed",
                "high_relevance": [high], "not_relevant": [],
                "blocked_fulltext": [blocked], "need_fulltext": [high],
            }

        self.paper_agent = paper
        self.pscreen_agent = pscreen
        self.paper_tools = {
            "search_papers": lambda _request: {
                "status": "success", "results": candidates,
            },
        }
        return self.run_slice()

    def test_offline_vertical_slice_creates_selected_chain_and_barrier(self):
        observed = {"paper_tools": [], "pscreen_reads": []}

        def paper_agent(context):
            context["read_file"](context["task_info_path"])
            context["read_file"](context["feature_path"])
            observed["paper_tools"].append(
                context["search_papers"]("object classification")
            )
            return {"schema_version": 1, "status": "completed", "candidates": paper_candidates()}

        def pscreen_agent(context):
            for key in (
                "task_info_path", "feature_path", "paper_result_path",
                "enriched_candidates_path",
            ):
                observed["pscreen_reads"].append(context[key])
                context["read_file"](context[key])
            return {
                "schema_version": 1,
                "status": "completed",
                "high_relevance": [{
                    "external_doc_id": "aminer-paper-1",
                    "npl_id": "NPL:aminer-paper-1",
                    "doi": "10.1000/example-1",
                    "matched_feature_ids": ["F1"],
                    "reason_code": "feature_match",
                }],
                "not_relevant": [],
                "blocked_fulltext": [{
                    "external_doc_id": "aminer-paper-2",
                    "npl_id": "NPL:aminer-paper-2",
                    "doi": None,
                    "matched_feature_ids": [],
                    "reason_code": "doi_missing",
                }],
                "need_fulltext": [{
                    "external_doc_id": "aminer-paper-1",
                    "npl_id": "NPL:aminer-paper-1",
                    "doi": "10.1000/example-1",
                    "matched_feature_ids": ["F1"],
                    "reason_code": "high_relevance",
                }],
            }

        self.paper_agent = paper_agent
        self.pscreen_agent = pscreen_agent
        self.paper_tools = {
            "search_papers": lambda _request: {
                "status": "success", "results": paper_candidates(),
            },
        }
        result = self.run_slice()
        self.assertEqual(result["status"], "m4_4_paper_pscreen_barrier_closed")
        self.assertEqual([item["doi"] for item in result["need_fulltext"]], ["10.1000/example-1"])
        self.assertEqual([item["reason_code"] for item in result["blocked_fulltext"]], ["doi_missing"])
        self.assertEqual(observed["paper_tools"][0]["status"], "success")
        self.assertEqual(set(observed["pscreen_reads"]), {
            "task_info.json",
            current_selection(self.database, CASE_ID, "feature")["artifact_path"],
            current_selection(self.database, CASE_ID, "paper:paper_round_001")["artifact_path"],
            json.loads(
                (self.workspace / current_selection(self.database, CASE_ID, "paper:paper_round_001")["artifact_path"]).read_text()
            )["enriched_candidates_path"],
        })

        with sqlite3.connect(self.database) as connection:
            selected = connection.execute(
                "SELECT task_key, attempt_id, artifact_path, artifact_sha256 "
                "FROM task_selections WHERE action = 'select' ORDER BY selection_seq"
            ).fetchall()
            self.assertEqual(
                connection.execute(
                    "SELECT count(*) FROM attempts WHERE task_key = 'paper:paper_round_001'"
                ).fetchone()[0],
                1,
            )
        for _task_key, _attempt_id, path, sha256 in selected:
            self.assertEqual(sha256_file(self.workspace / path)[0], sha256)
            self.assertNotIn(":", Path(path).name)
        barrier = current_selection(self.database, CASE_ID, "barrier:paper-pscreen")
        barrier_value = json.loads((self.workspace / barrier["artifact_path"]).read_text())
        self.assertEqual(barrier_value["deferred"]["doi_fetch_compare"], "not_started_m4_4")
        self.assertEqual(barrier_value["advancement_authority"], "validated_selected_paper_and_pscreen_only")
        with sqlite3.connect(self.database) as connection:
            kinds = dict(connection.execute(
                "SELECT task_key, kind FROM artifacts "
                "WHERE task_key IN (?, ?, ?)",
                ("paper-candidates:paper_round_001", "paper-round:paper_round_001", "barrier:paper-pscreen"),
            ).fetchall())
        self.assertEqual(kinds, {
            "paper-candidates:paper_round_001": "candidate_queue_snapshot",
            "paper-round:paper_round_001": "round_snapshot",
            "barrier:paper-pscreen": "barrier_snapshot",
        })

    def test_forged_doi_or_title_is_rejected_against_tool_record(self):
        raw = paper_candidates()[1]
        for field, value in (("doi", "10.9999/invented"), ("title", "Invented title")):
            with self.subTest(field=field):
                forged = {**raw, field: value}

                def paper(context, forged=forged):
                    context["read_file"](context["task_info_path"])
                    context["read_file"](context["feature_path"])
                    context["search_papers"]("forged candidate")
                    return {"schema_version": 1, "status": "completed", "candidates": [forged]}

                self.paper_agent = paper
                self.pscreen_agent = lambda _context: self.fail("PScreen must not run")
                self.paper_tools = {
                    "search_papers": lambda _request: {"status": "success", "results": [raw]},
                }
                with self.assertRaisesRegex(M2Error, "bound to the same AMiner record"):
                    self.run_slice()

    def test_changed_known_inputs_reject_existing_selection(self):
        self._complete_valid_slice()
        self.paper_agent = lambda _context: self.fail("old Paper selection must not be reused")
        self.pscreen_agent = lambda _context: self.fail("old PScreen selection must not be reused")
        with self.assertRaisesRegex(M2Error, "input contract"):
            self.run_slice(known_paper_ids=["aminer-paper-3"])

    def test_task_feature_and_gap_contract_changes_reject_selected_chain(self):
        self._complete_valid_slice()
        inputs = runner._paper_inputs(
            self.database, self.workspace, CASE_ID, "paper_round_001",
            "novelty_search", (), (), None,
        )
        for field, value in (
            ("selected_task_info", {"artifact_path": "task_info.json", "artifact_sha256": "f" * 64}),
            ("selected_feature", {"artifact_path": "feature-other.json", "artifact_sha256": "1" * 64}),
            ("gap", {"target_feature_ids": ["F1"], "base_selected_evidence_pointers": [],
                      "previous_compare_pointers": []}),
        ):
            with self.subTest(field=field):
                changed = json.loads(json.dumps(inputs))
                changed["input_contract"][field] = value
                changed["input_contract_sha256"] = runner._paper_contract_sha256(
                    changed["input_contract"]
                )
                with self.assertRaisesRegex(M2Error, "input contract"):
                    runner._paper_selected(
                        self.database, self.workspace, CASE_ID,
                        "paper_round_001", changed,
                    )

    def test_shared_paper_and_pscreen_capacity_groups(self):
        capacities = runner._m3_capacities()
        self.assertIs(capacities["search"], capacities["paper"])
        self.assertIs(capacities["screen"], capacities["pscreen"])

    def test_selected_artifact_tamper_is_rejected_before_barrier(self):
        self._complete_valid_slice()
        selected = current_selection(self.database, CASE_ID, "paper:paper_round_001")
        path = self.workspace / selected["artifact_path"]
        path.chmod(0o644)
        path.write_bytes(path.read_bytes() + b"tampered")
        path.chmod(0o444)
        self.paper_agent = lambda _context: self.fail("tampered Paper selection must fail closed")
        self.pscreen_agent = lambda _context: self.fail("PScreen must not run")
        with self.assertRaisesRegex(M2Error, "hash"):
            self.run_slice()

    def test_structured_output_error_is_schema_failure_without_fallback(self):
        route = runner._execution_routes("fixture", None)["paper"]

        def invalid(_context):
            raise runner._PaperStructuredOutputValidationError("invalid schema")

        with self.assertRaisesRegex(M2Error, "structured output validation"):
            runner._invoke_candidate_model(
                self.database, self.workspace, CASE_ID, "paper:schema",
                "paper", route, "0" * 64,
                {"case_id": CASE_ID}, fixed_invoke=invalid,
                runtime_candidates=None, factory=lambda _model, _workspace: invalid,
            )
        with sqlite3.connect(self.database) as connection:
            attempts = connection.execute(
                "SELECT status, error_class FROM attempts "
                "WHERE task_key = 'paper:schema'"
            ).fetchall()
        self.assertEqual(attempts, [("failed", "paper_schema_validation_failed")])

    def test_paper_prompt_ab_requires_structured_tool_result(self):
        self.assertIn("at most six discovery", runner._paper_prompt())
        self.assertIn("paper_tool_budget_exhausted", runner._paper_prompt())
        context = {
            "case_id": CASE_ID, "paper_round_id": "paper_round_001",
            "paper_search_goal": "novelty_search", "task_info_path": "task_info.json",
            "task_info_sha256": "0" * 64, "feature_path": "feature.json",
            "feature_sha256": "1" * 64, "known_paper_ids": [], "known_dois": [],
            "input_contract": {}, "input_contract_sha256": "2" * 64,
            "_paper_reads": set(), "_paper_required_paths": ["task_info.json", "feature.json"],
        }

        def read_file(path):
            context["_paper_reads"].add(path)
            return "redacted"

        context["read_file"] = read_file
        context["paper_tool_functions"] = {
            "search_papers": lambda *_args: {"status": "success", "results": []},
        }
        with tempfile.TemporaryDirectory() as directory:
            plain = runner.create_langchain_paper_agent(
                PromptSensitivePaperModel(), Path(directory), prompt="Return one object."
            )
            with self.assertRaises(runner._PaperStructuredOutputValidationError):
                plain(context)
            context["_paper_reads"].clear()
            structured = runner.create_langchain_paper_agent(
                PromptSensitivePaperModel(), Path(directory), prompt=runner._paper_prompt()
            )
            self.assertEqual(
                structured(context),
                {"schema_version": 1, "status": "completed", "candidates": []},
            )

    def test_pscreen_prompt_separates_primary_classification_from_fetch_projection(self):
        prompt = runner._pscreen_prompt()
        self.assertIn("exactly one primary array", prompt)
        self.assertIn("not a fourth classification", prompt)
        self.assertIn("exact copy of `high_relevance`", prompt)

    def test_paper_tool_budget_stops_adapters_and_returns_terminal_hint(self):
        route = runner._execution_routes("fixture", None)["paper"]
        attempt_id, _attempt_dir = runner._start_attempt(
            self.database, self.workspace, CASE_ID, "paper:budget", "paper", route
        )
        seq = 0
        adapter_calls = {"discovery": 0, "metadata": 0}

        def next_seq():
            nonlocal seq
            seq += 1
            return seq

        def discovery(_request):
            adapter_calls["discovery"] += 1
            return {"status": "success", "results": []}

        def metadata(_request):
            adapter_calls["metadata"] += 1
            return {"status": "success", "results": []}

        tools, _calls = runner._paper_tools(
            self.database, CASE_ID, "paper:budget", "fixture", {
                "_attempt_id": attempt_id,
                "_paper_tool_seq": next_seq,
                "paper_tools": {
                    "search_papers": discovery,
                    "search_papers_pro": discovery,
                    "search_papers_by_title": metadata,
                    "get_paper_info": metadata,
                },
            },
        )
        discovery_results = [tools["search_papers"]("query") for _ in range(7)]
        metadata_results = [tools["get_paper_info"](["paper-1"]) for _ in range(3)]
        runner.terminate_attempt(
            self.database, CASE_ID, "paper:budget", attempt_id, "completed"
        )
        self.assertEqual(adapter_calls, {"discovery": 6, "metadata": 2})
        for result in (discovery_results[-1], metadata_results[-1]):
            self.assertEqual(result["error_class"], "paper_tool_budget_exhausted")
            self.assertIn("PaperAgentResultSchema", result["instruction"])

    def test_model_callback_binds_namespaced_paper_attempt(self):
        route = runner._execution_routes("fixture", None)["paper"]
        attempt_id, _attempt_dir = runner._start_attempt(
            self.database, self.workspace, CASE_ID, "paper:callback", "paper", route
        )
        context = {
            "case_id": CASE_ID, "task_key": "paper:callback", "_database": self.database,
            "_attempt_id": attempt_id, "_route_snapshot": route,
            "_candidate_position": 1, "_route_step": "primary",
        }
        callback = runner._model_callbacks(context, "paper", "0" * 64)[0]
        callback.on_chat_model_start({}, [], run_id="run-1")
        callback.on_llm_end(None, run_id="run-1")
        runner.terminate_attempt(
            self.database, CASE_ID, "paper:callback", attempt_id, "completed"
        )
        with sqlite3.connect(self.database) as connection:
            rows = connection.execute(
                "SELECT task_key, status, error_class FROM model_calls "
                "WHERE task_key = 'paper:callback' AND attempt_id = ?",
                (attempt_id,),
            ).fetchall()
        self.assertEqual(rows, [("paper:callback", "completed", None)])

    def test_wrong_paper_model_output_fails_closed_before_pscreen(self):
        self.paper_agent = lambda _context: {"schema_version": 1, "status": "completed"}
        self.pscreen_agent = lambda _context: self.fail("PScreen must not run")
        self.paper_tools = {
            "search_papers": lambda _request: {"status": "success", "results": []},
        }
        with self.assertRaisesRegex(M2Error, "Paper Agent result schema is invalid"):
            self.run_slice()
        with sqlite3.connect(self.database) as connection:
            attempt = connection.execute(
                "SELECT status, error_class FROM attempts "
                "WHERE task_key = 'paper:paper_round_001'"
            ).fetchone()
        self.assertEqual(attempt, ("failed", "paper_validation_failed"))
        self.assertIsNone(
            current_selection(self.database, CASE_ID, "paper:paper_round_001")
        )

    def test_formal_paper_agent_maps_langchain_schema_error_explicitly(self):
        class Source:
            def errors(self, **_kwargs):
                return [{"loc": ("candidates",)}]

        error = StructuredOutputValidationError(
            "paper-schema", Source(), AIMessage(content="private body", tool_calls=[])
        )
        graph = mock.Mock()
        graph.invoke.side_effect = error
        context = {
            "case_id": CASE_ID, "paper_round_id": "paper_round_001",
            "paper_search_goal": "novelty_search", "task_info_path": "task_info.json",
            "task_info_sha256": "0" * 64, "feature_path": "feature.json",
            "feature_sha256": "1" * 64, "known_paper_ids": [], "known_dois": [],
            "input_contract": {}, "input_contract_sha256": "2" * 64,
            "_paper_reads": set(), "_paper_required_paths": [],
        }
        with tempfile.TemporaryDirectory() as directory, mock.patch(
            "langchain.agents.create_agent", return_value=graph
        ):
            agent = runner.create_langchain_paper_agent(
                object(), Path(directory), prompt="test"
            )
            with self.assertRaises(runner._PaperStructuredOutputValidationError):
                agent(context)

    def test_formal_pscreen_repairs_invalid_business_output_once(self):
        candidate = runner._paper_candidate_from_value(paper_candidates()[0])

        def response(*, include_need_fulltext):
            item = {
                "external_doc_id": candidate["external_doc_id"],
                "npl_id": candidate["npl_id"],
                "doi": candidate["doi"],
                "matched_feature_ids": ["F1"],
                "reason_code": "feature_match",
            }
            return {"structured_response": {
                "schema_version": 1, "status": "completed",
                "high_relevance": [item], "not_relevant": [],
                "blocked_fulltext": [],
                "need_fulltext": [item] if include_need_fulltext else [],
            }}

        graph = mock.Mock()
        graph.invoke.side_effect = [
            response(include_need_fulltext=False),
            response(include_need_fulltext=True),
        ]
        context = {
            "case_id": CASE_ID, "paper_round_id": "paper_round_001",
            "task_info_path": "task_info.json", "task_info_sha256": "0" * 64,
            "feature_path": "feature.json", "feature_sha256": "1" * 64,
            "paper_result_path": "paper.json", "paper_result_sha256": "2" * 64,
            "enriched_candidates_path": "candidates.json",
            "enriched_candidates_sha256": "3" * 64,
            "input_contract": {}, "input_contract_sha256": "4" * 64,
            "_paper_reads": set(), "_paper_required_paths": [],
            "_pscreen_candidates": [candidate], "_pscreen_feature_ids": ["F1"],
        }
        with tempfile.TemporaryDirectory() as directory, mock.patch(
            "langchain.agents.create_agent", return_value=graph
        ):
            result = runner.create_langchain_pscreen_agent(
                object(), Path(directory), prompt="test"
            )(context)
        self.assertEqual(result["high_relevance"][0]["reason_code"], "feature_match")
        self.assertEqual(graph.invoke.call_count, 2)

    def test_technical_paper_candidate_uses_same_model_fallback(self):
        base = runner._execution_routes("fixture", None)["paper"]
        first = dict(base["candidates"][0])
        second = dict(first)
        second.update(provider="local-fallback", model="deepseek-pro-fallback")
        route = {
            **base,
            "candidates": [first, second],
            "primary_provider": first["provider"],
            "primary_model": first["model"],
            "fallback_provider": second["provider"],
            "fallback_protocol": second["protocol"],
            "fallback_model": second["model"],
        }

        def runtime(candidate):
            return RuntimeCandidate(
                provider=candidate["provider"], protocol=candidate["protocol"],
                model_alias=candidate["model_alias"], model=candidate["model"],
                kind=candidate["kind"], tier=candidate["tier"],
                reasoning_effort_requested=candidate["reasoning_effort_requested"],
                reasoning_effort_applied=candidate["reasoning_effort_applied"],
                effort_mode=candidate["effort_mode"],
                capabilities=tuple(candidate["capabilities"]),
                transport=candidate["transport"], base_url="https://private.invalid/v1",
                api_key="test", store=None, supports_reasoning_effort=False,
                compatibility_error=None, config_sha256=route["config_sha256"],
            )

        def factory(model, _workspace):
            if model.provider == first["provider"]:
                def fail(_context):
                    raise ModelTechnicalError("model_timeout")
                return fail
            return lambda _context: {"status": "ok"}

        with mock.patch("patent_review.runner.build_model", side_effect=lambda value: value):
            value, attempt_id, _attempt_dir = runner._invoke_candidate_model(
                self.database, self.workspace, CASE_ID, "paper:technical",
                "paper", route, "0" * 64, {"case_id": CASE_ID},
                fixed_invoke=None,
                runtime_candidates=[runtime(first), runtime(second)],
                factory=factory,
            )
        runner.terminate_attempt(
            self.database, CASE_ID, "paper:technical", attempt_id, "completed"
        )
        self.assertEqual(value, {"status": "ok"})
        with sqlite3.connect(self.database) as connection:
            attempts = connection.execute(
                "SELECT candidate_position, status, error_class FROM attempts "
                "WHERE task_key = 'paper:technical' ORDER BY attempt_id"
            ).fetchall()
        self.assertEqual(attempts, [
            (1, "failed", "model_timeout"),
            (1, "failed", "model_timeout"),
            (2, "completed", None),
        ])

    def test_missing_aminer_adapter_fails_without_coordinator_fallback(self):
        def paper_agent(context):
            context["read_file"](context["task_info_path"])
            context["search_papers"]("no adapter")
            return {"schema_version": 1, "status": "completed", "candidates": []}

        self.paper_agent = paper_agent
        self.pscreen_agent = lambda _context: self.fail("PScreen must not run")
        self.paper_tools = {}
        with self.assertRaisesRegex(M2Error, "paper_mcp_unavailable"):
            self.run_slice()
        with sqlite3.connect(self.database) as connection:
            self.assertEqual(connection.execute(
                "SELECT count(*) FROM attempts WHERE task_key LIKE 'paper:%'"
            ).fetchone()[0], 1)
            self.assertEqual(connection.execute(
                "SELECT count(*) FROM attempts WHERE task_key LIKE 'pscreen:%'"
            ).fetchone()[0], 0)

    def test_patent_identifier_cannot_be_labeled_as_npl(self):
        patent = {
            **paper_candidates()[0],
            "paper_id": "US20220342884A1",
        }

        def paper_agent(context):
            context["read_file"](context["task_info_path"])
            context["search_papers"]("patent masquerading as paper")
            return {"schema_version": 1, "status": "completed", "candidates": [patent]}

        self.paper_agent = paper_agent
        self.pscreen_agent = lambda _context: self.fail("patent must fail before PScreen")
        self.paper_tools = {
            "search_papers": lambda _request: {"status": "success", "results": [patent]},
        }
        with self.assertRaisesRegex(M2Error, "patent"):
            self.run_slice()

    def test_next_paper_round_reuses_selected_ids_dois_and_titles(self):
        first = paper_candidates()
        second = first + [{
            "paper_id": "aminer-paper-3",
            "doi": "10.1000/example-3",
            "title": "New object feature",
            "year": 2021,
            "venue": "Example Journal",
            "authors": ["C. Author"],
            "abstract_slice": "A new feature.",
        }]

        def paper_agent(context):
            context["read_file"](context["task_info_path"])
            context["read_file"](context["feature_path"])
            context["search_papers"]("next round")
            return {
                "schema_version": 1, "status": "completed",
                "candidates": first if context["paper_round_id"] == "paper_round_001" else second,
            }

        def pscreen_agent(context):
            for key in (
                "task_info_path", "feature_path", "paper_result_path",
                "enriched_candidates_path",
            ):
                context["read_file"](context[key])
            item = {
                "external_doc_id": "aminer-paper-3",
                "npl_id": "NPL:aminer-paper-3",
                "doi": "10.1000/example-3",
                "matched_feature_ids": ["F2"],
                "reason_code": "feature_match",
            }
            if context["paper_round_id"] == "paper_round_001":
                old = {
                    "external_doc_id": "aminer-paper-1", "npl_id": "NPL:aminer-paper-1",
                    "doi": "10.1000/example-1", "matched_feature_ids": ["F1"],
                    "reason_code": "feature_match",
                }
                blocked = {
                    "external_doc_id": "aminer-paper-2", "npl_id": "NPL:aminer-paper-2",
                    "doi": None, "matched_feature_ids": [], "reason_code": "doi_missing",
                }
                return {
                    "schema_version": 1, "status": "completed",
                    "high_relevance": [old], "not_relevant": [],
                    "blocked_fulltext": [blocked], "need_fulltext": [old],
                }
            return {
                "schema_version": 1, "status": "completed",
                "high_relevance": [item], "not_relevant": [],
                "blocked_fulltext": [], "need_fulltext": [item],
            }

        self.paper_agent = paper_agent
        self.pscreen_agent = pscreen_agent
        self.paper_tools = {
            "search_papers": lambda _request: {"status": "success", "results": second},
        }
        self.run_slice()
        result = self.run_slice(paper_round_id="paper_round_002")
        self.assertEqual(result["need_fulltext"][0]["external_doc_id"], "aminer-paper-3")
        selected = current_selection(self.database, CASE_ID, "paper:paper_round_002")
        value = json.loads((self.workspace / selected["artifact_path"]).read_text())
        log = json.loads((self.workspace / value["enriched_candidates_path"]).read_text())
        self.assertEqual((log["candidate_count"], log["excluded_duplicate_count"]), (1, 3))

    def test_resume_reuses_validated_paper_log_without_copying_tool_calls(self):
        task_key = "paper:paper_round_001"
        route = runner._execution_routes("fixture", None)["paper"]
        candidate = runner._paper_candidate_from_value(paper_candidates()[0])
        inputs = runner._paper_inputs(
            self.database, self.workspace, CASE_ID, "paper_round_001",
            "novelty_search", (), (), None,
        )
        log_value = runner._paper_log_value(
            CASE_ID, task_key, "paper_round_001", [candidate],
            excluded_duplicate_count=0,
            tool_calls={"count": 1, "successful": 1, "tool_counts": {"search_papers": 1}},
            input_contract=inputs["input_contract"],
            input_contract_sha256=inputs["input_contract_sha256"],
        )
        attempt_id, attempt_dir = runner._start_attempt(
            self.database, self.workspace, CASE_ID, task_key, "paper", route,
        )
        runner._register_json(
            self.database, self.workspace, CASE_ID, task_key, attempt_id, attempt_dir,
            "enriched_candidates.json", "enriched_candidate_log", log_value,
        )
        runner.terminate_attempt(
            self.database, CASE_ID, task_key, attempt_id, "failed",
            error_class="runner_interrupted",
        )

        def should_not_call(_context):
            self.fail("validated Paper artifact should be reused")

        def pscreen(context):
            for key in (
                "task_info_path", "feature_path", "paper_result_path",
                "enriched_candidates_path",
            ):
                context["read_file"](context[key])
            item = {
                "external_doc_id": "aminer-paper-1", "npl_id": "NPL:aminer-paper-1",
                "doi": "10.1000/example-1", "matched_feature_ids": ["F1"],
                "reason_code": "feature_match",
            }
            return {
                "schema_version": 1, "status": "completed", "high_relevance": [item],
                "not_relevant": [], "blocked_fulltext": [], "need_fulltext": [item],
            }

        result = self.run_slice(
            paper_agent=should_not_call, pscreen_agent=pscreen, paper_tools={}
        )
        self.assertEqual(result["status"], "m4_4_paper_pscreen_barrier_closed")
        with sqlite3.connect(self.database) as connection:
            attempts = connection.execute(
                "SELECT attempt_id, execution_mode, source_attempt_id, status "
                "FROM attempts WHERE task_key = ? ORDER BY attempt_id",
                (task_key,),
            ).fetchall()
            reused_calls = connection.execute(
                "SELECT count(*) FROM tool_calls WHERE task_key = ? AND attempt_id = ?",
                (task_key, attempts[1][0]),
            ).fetchone()[0]
        self.assertEqual(attempts, [
            (attempt_id, "run", None, "failed"),
            ("attempt_002", "reuse", attempt_id, "completed"),
        ])
        self.assertEqual(reused_calls, 0)


if __name__ == "__main__":
    unittest.main()
