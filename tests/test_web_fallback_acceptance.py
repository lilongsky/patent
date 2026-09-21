from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


WEB = _load_module("web_fallback_acceptance_impl", ROOT / "scripts/web_search_fallback.py")
MINIMAX = _load_module(
    "minimax_service_for_web_acceptance", ROOT / "mcp_servers_mac/minimax_websearch/main.py"
)
FETCH_VALIDATOR = _load_module(
    "fetch_validator_for_web_acceptance",
    ROOT / ".agents/skills/fetch-document/scripts/validate_fetch_result.py",
)
VALIDATOR = _load_module(
    "workflow_validator_for_web_acceptance", ROOT / "scripts/validate_workflow_contract.py"
)
DISPATCH = _load_module(
    "dispatch_for_web_acceptance", ROOT / "scripts/prepare_agent_dispatch.py"
)


class WebFallbackAcceptanceTest(unittest.TestCase):
    """Exercise the final source through state and result contracts.

    These tests use small synthetic cases so no provider, patent number, or
    user document is sent anywhere.  The core-validator test below uses the
    repository's existing complete v3 fixture and then adds one state-bound
    contract-6 WebSearch attempt.
    """

    def _tmp_root(self) -> Path:
        directory = tempfile.TemporaryDirectory(prefix="web-fallback-acceptance-")
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        (root / "attempts/web_search/attempt_001/evidence").mkdir(parents=True)
        return root

    @staticmethod
    def _source_loop(status: str, *, covered: bool | None = None, reason: str | None = None) -> dict[str, Any]:
        loop: dict[str, Any] = {"status": status}
        if covered is not None:
            loop["coverage_complete"] = covered
        if reason is not None:
            loop["termination_reason"] = reason
        return loop

    def _state(
        self,
        *,
        patent: dict[str, Any] | None = None,
        paper: dict[str, Any] | None = None,
        web_status: str = "not_started",
        web_goal: str = "novelty_search",
        web_outcome: str | None = None,
        target_ids: list[str] | None = None,
        route_status: str = "running",
        route_completion_reason: str | None = None,
        web_progress: str = "not_started",
        final_task: bool = False,
    ) -> dict[str, Any]:
        target_ids = target_ids or ["F2"]
        task_key = f"web_search:{web_goal}"
        round_id = "web_round_001"
        result_file = "attempts/web_search/attempt_001/result.json"
        state: dict[str, Any] = {
            "contract_version": 6,
            "prior_art_cutoff_date": "20240201",
            "search_loops": {
                "novelty_search": patent or self._source_loop("completed", covered=False),
                "gap_search": {"status": "completed"},
            },
            "paper_search_loops": {
                "novelty_search": paper or self._source_loop("completed", covered=False),
                "gap_search": {"status": "completed"},
            },
            "web_search_loops": {"novelty_search": {"status": "not_started"}},
            "web_search_rounds": {},
            "tasks": {},
            "coverage_gap_exists": True,
            "search_work_pending": True,
            "gap_source_routes": {
                "gap_route_001": {
                    "status": route_status,
                    "target_feature_ids": target_ids,
                    "source_files": ["gap-source.json"],
                    "preferred": "patent",
                    "fallback": "paper",
                    "confidence": "high",
                    "reason_codes": ["device_structure_or_relationship"],
                    "source_progress": {
                        "patent": "completed",
                        "paper": "completed",
                        "web": web_progress,
                    },
                    "completion_reason": route_completion_reason,
                }
            },
        }
        web_loop = state["web_search_loops"]["novelty_search"]
        if web_status != "not_started":
            if web_goal == "novelty_search":
                web_loop.update(
                    {
                        "status": web_status,
                        "round_id": round_id,
                        "provider_status": "success" if web_status == "completed" else "error",
                    }
                )
                if web_outcome is not None:
                    web_loop["outcome"] = web_outcome
            state["web_search_rounds"][round_id] = {
                "source": "web",
                "search_goal": web_goal,
                "retrieval_contract_version": 1,
                "web_search_task_key": task_key,
                "gap_route_id": "gap_route_001" if web_goal == "gap_search" else None,
                "target_feature_ids": target_ids,
                "status": web_status,
            }
            if web_status in {"completed", "failed", "blocked"}:
                state["web_search_rounds"][round_id]["result_file"] = result_file
            if web_goal == "gap_search" and web_progress in {"running", "completed", "failed", "blocked"}:
                state["gap_source_routes"]["gap_route_001"]["web_round_id"] = round_id
            state["tasks"][task_key] = {
                "agent": "search",
                "search_source": "web",
                "selected_attempt": "attempt_001",
                "attempts": [{
                    "attempt_id": "attempt_001",
                    "attempt_dir": "attempts/web_search/attempt_001",
                    "output_file": result_file,
                    "artifact_files": [],
                    "status": web_status,
                }],
            }
        if final_task:
            state["tasks"]["judge"] = {
                "agent": "judge",
                "selected_attempt": "attempt_001",
                "attempts": [{"attempt_id": "attempt_001", "status": "completed"}],
            }
        return state

    def _receipt(
        self,
        query: str = "F2 public technical relation",
        *,
        provider_status: str = "success",
        outcome: str = "accepted",
        organic: list[dict[str, Any]] | None = None,
        provider_raw: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if provider_raw is None and provider_status == "success":
            normalized = organic if organic is not None else [{
                "title": "Public technical article",
                "url": "https://example.test/public-article",
                "snippet": "A public lead that still requires exact fetch and validation.",
                "published_at": None,
            }]
            raw_organic = [{
                "title": item["title"],
                "link": item["url"],
                "snippet": item.get("snippet", ""),
                "date": item.get("published_at") or "",
            } for item in normalized]

            class _Response:
                status = 200
                headers: dict[str, str] = {}

                def read(self) -> bytes:
                    return json.dumps(
                        {
                            "base_resp": {"status_code": 0, "status_msg": "success"},
                            "organic": raw_organic,
                        },
                        ensure_ascii=False,
                    ).encode("utf-8")

            with patch.dict(os.environ, {"MINIMAX_API_KEY": "acceptance-placeholder"}, clear=False):
                generated = MINIMAX.web_search(
                    query,
                    opener=lambda _request, timeout: _Response(),
                )
            return {key: generated[key] for key in (
                "schema_version", "evidence_schema_version", "provider", "tool",
                "recorded_at", "query", "query_sha256", "provider_status",
                "outcome", "organic", "provider_raw",
            )}
        return {
            "schema_version": 1,
            "evidence_schema_version": 1,
            "provider": "minimax",
            "tool": "mcp__minimax__web_search",
            "recorded_at": "2026-09-15T00:00:00Z",
            "query": query,
            "query_sha256": hashlib.sha256(query.encode("utf-8")).hexdigest(),
            "provider_status": provider_status,
            "outcome": outcome,
            "organic": organic if organic is not None else [{
                "title": "Public technical article",
                "url": "https://example.test/public-article",
                "snippet": "A public lead that still requires exact fetch and validation.",
                "published_at": None,
            }],
            "provider_raw": provider_raw or {
                "base_resp": {"status_code": 0, "status_msg": "success"},
                "organic": organic if organic is not None else [{
                    "title": "Public technical article",
                    "link": "https://example.test/public-article",
                    "snippet": "A public lead that still requires exact fetch and validation.",
                    "date": "",
                }],
            },
        }

    def _adapter_receipt(self, payload: dict[str, Any], *, query: str = "F2 public technical relation") -> dict[str, Any]:
        """Return the exact public receipt shape emitted by the local adapter."""

        class _Response:
            status = 200
            headers: dict[str, str] = {}

            def read(self) -> bytes:
                return json.dumps(payload, ensure_ascii=False).encode("utf-8")

        with patch.dict(os.environ, {"MINIMAX_API_KEY": "acceptance-placeholder"}, clear=False):
            generated = MINIMAX.web_search(
                query,
                opener=lambda _request, timeout: _Response(),
            )
        return {key: generated[key] for key in (
            "schema_version", "evidence_schema_version", "provider", "tool",
            "recorded_at", "query", "query_sha256", "provider_status",
            "outcome", "organic", "provider_raw",
        )}

    def _service_receipt_bytes(self, *, query: str = "F2 public technical relation") -> tuple[dict[str, Any], bytes, dict[str, Any]]:
        """Generate one immutable receipt through the adapter in a fake case."""

        caller = Path(tempfile.mkdtemp(prefix="minimax-receipt-caller-"))
        self.addCleanup(shutil.rmtree, caller, True)
        case = caller / "workspace" / "case"
        evidence = case / "attempts/web_search/attempt_001/evidence"
        evidence.mkdir(parents=True)
        (case / "workflow_state.json").write_text("{}\n", encoding="utf-8")
        output_file = evidence / "q1.json"

        class _Response:
            status = 200
            headers: dict[str, str] = {}

            def read(self) -> bytes:
                return json.dumps(
                    {
                        "base_resp": {"status_code": 0, "status_msg": "success"},
                        "organic": [{
                            "title": "Public technical article",
                            "link": "https://example.test/public-article",
                            "snippet": "A public lead that still requires exact fetch and validation.",
                            "date": "2019-01-01",
                        }],
                    },
                    ensure_ascii=False,
                ).encode("utf-8")

        with patch.dict(
            os.environ,
            {
                "MINIMAX_API_KEY": "acceptance-placeholder",
                "MCP_CALLER_WORKSPACE_ROOT": str(caller),
            },
            clear=False,
        ):
            generated = MINIMAX.web_search(
                query,
                workspace_root=str(case),
                output_file=str(output_file),
                opener=lambda _request, timeout: _Response(),
            )
        receipt_bytes = output_file.read_bytes()
        receipt = json.loads(receipt_bytes.decode("utf-8"))
        return receipt, receipt_bytes, generated

    def _transport_receipt_bytes(self, *, query: str = "F2 public technical relation") -> tuple[dict[str, Any], bytes, dict[str, Any]]:
        """Generate a typed transport failure receipt without network access."""

        caller = Path(tempfile.mkdtemp(prefix="minimax-transport-caller-"))
        self.addCleanup(shutil.rmtree, caller, True)
        case = caller / "workspace" / "case"
        evidence = case / "attempts/web_search/attempt_001/evidence"
        evidence.mkdir(parents=True)
        (case / "workflow_state.json").write_text("{}\n", encoding="utf-8")
        output_file = evidence / "q1.json"

        def _timeout(_request: object, timeout: float) -> object:
            raise TimeoutError("simulated MiniMax timeout")

        with patch.dict(
            os.environ,
            {
                "MINIMAX_API_KEY": "acceptance-placeholder",
                "MCP_CALLER_WORKSPACE_ROOT": str(caller),
            },
            clear=False,
        ):
            generated = MINIMAX.web_search(
                query,
                workspace_root=str(case),
                output_file=str(output_file),
                opener=_timeout,
            )
        receipt_bytes = output_file.read_bytes()
        receipt = json.loads(receipt_bytes.decode("utf-8"))
        return receipt, receipt_bytes, generated

    def _result_case(
        self,
        *,
        goal: str = "novelty_search",
        target_ids: list[str] | None = None,
        receipt: dict[str, Any] | None = None,
        receipt_file: str | None = None,
        write_receipt: bool = True,
        receipt_bytes: bytes | None = None,
        candidates: list[dict[str, Any]] | None = None,
        result_overrides: dict[str, Any] | None = None,
    ) -> tuple[Path, dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]:
        root = self._tmp_root()
        target_ids = target_ids or ["F2"]
        route_id = "gap_route_001" if goal == "gap_search" else None
        query = "F2 public technical relation"
        organic = [{
            "title": "Public technical article",
            "url": "https://example.test/public-article",
            "snippet": "A public lead that still requires exact fetch and validation.",
            "published_at": None,
        }]
        receipt = receipt or self._receipt(query, organic=organic)
        receipt_file = receipt_file or "attempts/web_search/attempt_001/evidence/q1.json"
        receipt_path = root / receipt_file
        if write_receipt:
            receipt_path.parent.mkdir(parents=True, exist_ok=True)
            if receipt_bytes is None:
                receipt_path.write_text(
                    json.dumps(receipt, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8",
                )
            else:
                receipt_path.write_bytes(receipt_bytes)
        receipt_sha = hashlib.sha256(receipt_path.read_bytes()).hexdigest() if receipt_path.is_file() else "0" * 64
        projection = candidates
        if projection is None:
            receipt_organic = receipt.get("organic")
            if not isinstance(receipt_organic, list):
                receipt_organic = organic
            projection = [{
                "candidate_id": "web:q1:0",
                **receipt_organic[0],
                "classification": "candidate_lead",
                "evidence_level": "abstract_only",
            }] if receipt_organic else []
        result: dict[str, Any] = {
            "retrieval_contract_version": 1,
            "task_key": f"web_search:{goal}",
            "attempt_id": "attempt_001",
            "round_id": "web_round_001",
            "source": "web",
            "search_goal": goal,
            "gap_route_id": route_id,
            "retrieval_target_feature_ids": target_ids,
            "prior_art_cutoff_date": "20240201",
            "provider": "minimax",
            "tool": "mcp__minimax__web_search",
            "provider_status": receipt.get("provider_status"),
            "status": "completed" if receipt.get("provider_status") == "success" else "failed",
            "outcome": receipt.get("outcome"),
            "queries": [{
                "query_id": "q1",
                "query": query,
                "status": "completed" if receipt.get("provider_status") == "success" else "failed",
                "outcome": receipt.get("outcome"),
                "receipt_file": receipt_file,
                "receipt_sha256": receipt_sha,
                "candidates": projection,
            }],
        }
        if result_overrides:
            result.update(result_overrides)
        result_path = root / "attempts/web_search/attempt_001/result.json"
        result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        task_key = result["task_key"]
        attempt = {
            "attempt_id": "attempt_001",
            "attempt_dir": "attempts/web_search/attempt_001",
            "output_file": str(result_path.relative_to(root)),
            "artifact_files": [receipt_file],
            "status": "completed" if receipt.get("provider_status") == "success" else "failed",
        }
        task = {
            "agent": "search",
            "search_source": "web",
            # A typed provider failure is terminal but has no selected result;
            # the coordinator may resume the registered attempt later.
            "selected_attempt": "attempt_001" if receipt.get("provider_status") == "success" else None,
            "attempts": [attempt],
        }
        state = self._state(
            patent=self._source_loop("completed", covered=False),
            paper=self._source_loop("completed", covered=False),
            web_status="completed" if receipt.get("provider_status") == "success" else "failed",
            web_goal=goal,
            web_outcome=receipt.get("outcome"),
            target_ids=target_ids,
            route_status="completed" if goal == "gap_search" else "running",
            route_completion_reason="all_sources_terminated" if goal == "gap_search" else None,
            web_progress="completed" if goal == "gap_search" else "not_started",
        )
        state["tasks"][task_key] = task
        round_state = state["web_search_rounds"]["web_round_001"]
        round_state["result_file"] = str(result_path.relative_to(root))
        # Result validation binds WebSearch to the selected claim-only Feature
        # output and to the case cutoff.  Keep this context in the synthetic
        # case so a valid receipt exercises the real state transition rather
        # than an empty-state shortcut.
        task_info = {"prior_art_cutoff_date": "20240201"}
        (root / "task_info.json").write_text(
            json.dumps(task_info, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        feature_rel = "attempts/feature/attempt_001/result.json"
        feature_path = root / feature_rel
        feature_path.parent.mkdir(parents=True, exist_ok=True)
        feature_path.write_text(
            json.dumps(
                {
                    "retrieval_contract_version": 3,
                    "feature_scope": "claim_only",
                    "atomic_features": [{"id": "F1"}, {"id": "F2"}],
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        state["tasks"]["feature:round_001"] = {
            "agent": "feature",
            "selected_attempt": "attempt_001",
            "attempts": [{
                "attempt_id": "attempt_001",
                "attempt_dir": "attempts/feature/attempt_001",
                "output_file": feature_rel,
                "artifact_files": [],
                "status": "completed",
            }],
        }
        return root, state, result, task, attempt

    def _core_web_workspace(
        self,
        *,
        include_final_tasks: bool = False,
    ) -> tuple[Path, dict[str, Any], dict[str, Any], Path, bytes]:
        """Build a complete root contract fixture with one selected WebSearch."""

        fixture_module = _load_module(
            "web_acceptance_cf_fixture",
            ROOT / "tests/test_cf_top_level_contract.py",
        )
        harness = fixture_module.CFTopLevelContractTest("runTest")
        harness.setUp()
        self.addCleanup(harness.tearDown)
        root = Path(harness.make_workspace())
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        task_info = json.loads((root / "task_info.json").read_text(encoding="utf-8"))
        cutoff = task_info["prior_art_cutoff_date"]

        # Keep the core chain focused on the Web-bound document.  The fixture's
        # patent Compare/Judge pair is complete, but is unrelated to this
        # source transition.
        if not include_final_tasks:
            state["tasks"].pop("compare_D1", None)
            state["tasks"].pop("judge", None)
        state.update(
            {
                "contract_version": 6,
                "prior_art_cutoff_date": cutoff,
                "coverage_gap_exists": False,
                "search_work_pending": False,
                "gap_source_routes": {},
            }
        )
        state["search_loops"]["novelty_search"] = {
            "status": "completed",
            "termination_reason": "full_coverage_doc_found",
            "coverage_complete": True,
        }
        state["paper_search_loops"]["novelty_search"] = {
            "status": "completed",
            "termination_reason": "full_coverage_doc_found",
            "coverage_complete": True,
        }

        query = "F2 public technical relation"
        receipt, receipt_bytes, _generated = self._service_receipt_bytes(query=query)
        web_dir = root / "attempts/web_search/attempt_001"
        receipt_rel = "attempts/web_search/attempt_001/evidence/q1.json"
        receipt_path = root / receipt_rel
        receipt_path.parent.mkdir(parents=True, exist_ok=True)
        receipt_path.write_bytes(receipt_bytes)
        result_rel = "attempts/web_search/attempt_001/result.json"
        result_path = root / result_rel
        result = {
            "retrieval_contract_version": 1,
            "task_key": "web_search:novelty_search",
            "attempt_id": "attempt_001",
            "round_id": "web_round_001",
            "source": "web",
            "search_goal": "novelty_search",
            "gap_route_id": None,
            "retrieval_target_feature_ids": ["F2"],
            "prior_art_cutoff_date": cutoff,
            "provider": "minimax",
            "tool": "mcp__minimax__web_search",
            "provider_status": receipt["provider_status"],
            "status": "completed",
            "outcome": receipt["outcome"],
            "queries": [{
                "query_id": "q1",
                "query": query,
                "status": "completed",
                "outcome": receipt["outcome"],
                "receipt_file": receipt_rel,
                "receipt_sha256": hashlib.sha256(receipt_bytes).hexdigest(),
                "candidates": [{
                    "candidate_id": "web:q1:0",
                    **receipt["organic"][0],
                    "classification": "candidate_lead",
                    "evidence_level": "abstract_only",
                }],
            }],
        }
        result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        state["web_search_loops"] = {
            "novelty_search": {
                "status": "completed",
                "round_id": "web_round_001",
                "provider_status": "success",
                "outcome": "accepted",
            }
        }
        state["web_search_rounds"] = {
            "web_round_001": {
                "source": "web",
                "search_goal": "novelty_search",
                "retrieval_contract_version": 1,
                "web_search_task_key": "web_search:novelty_search",
                "gap_route_id": None,
                "target_feature_ids": ["F2"],
                "result_file": result_rel,
                "status": "completed",
            }
        }
        state["tasks"]["web_search:novelty_search"] = {
            "agent": "search",
            "search_source": "web",
            "selected_attempt": "attempt_001",
            "attempts": [{
                "attempt_id": "attempt_001",
                "attempt_dir": str(web_dir.relative_to(root)),
                "output_file": result_rel,
                "artifact_files": [receipt_rel],
                "status": "completed",
            }],
        }
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return root, state, result, result_path, receipt_bytes

    @staticmethod
    def _write_json(path: Path, value: object) -> None:
        path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def _terminal_web_failure_workspace(
        self,
        *,
        status: str = "failed",
        provider_failure: bool = False,
    ) -> tuple[Path, dict[str, Any], dict[str, Any], Path, Path]:
        """Build a state-bound typed terminal WebSearch failure.

        The receipt is generated through the local adapter.  ``provider_failure``
        uses a provider HTTP response so raw-response tampering is distinguishable
        from the transport receipt, which intentionally has no provider payload.
        """

        root, state, result, result_path, _ = self._core_web_workspace()
        query = result["queries"][0]["query"]
        if provider_failure:
            receipt = self._adapter_receipt(
                {
                    "base_resp": {"status_code": 1001, "status_msg": "quota"},
                    "organic": [],
                },
                query=query,
            )
            receipt["error"] = "MiniMax provider error 1001: quota"
            receipt_bytes = json.dumps(
                receipt, ensure_ascii=False, indent=2, sort_keys=True
            ).encode("utf-8") + b"\n"
        else:
            receipt, receipt_bytes, _generated = self._transport_receipt_bytes(query=query)
        receipt_rel = result["queries"][0]["receipt_file"]
        receipt_path = root / receipt_rel
        receipt_path.write_bytes(receipt_bytes)
        receipt_sha = hashlib.sha256(receipt_bytes).hexdigest()

        result.update({
            "provider_status": "error",
            "status": status,
            "outcome": receipt["outcome"],
        })
        query_record = result["queries"][0]
        query_record.update({
            "status": "failed",
            "outcome": receipt["outcome"],
            "receipt_sha256": receipt_sha,
            "candidates": [],
        })
        self._write_json(result_path, result)

        state["web_search_loops"]["novelty_search"].update(
            status=status, provider_status="error", outcome=receipt["outcome"]
        )
        state["web_search_rounds"]["web_round_001"].update(
            status=status, result_file=str(result_path.relative_to(root))
        )
        task = state["tasks"][result["task_key"]]
        task.update(status=status, selected_attempt=None)
        task["attempts"][0]["status"] = status
        state["running_tasks"] = []
        self._write_json(root / "workflow_state.json", state)
        return root, state, result, result_path, receipt_path

    def _running_web_failure_draft(
        self,
        *,
        provider_failure: bool = False,
    ) -> tuple[Path, dict[str, Any], dict[str, Any], Path, Path]:
        """Build a running Web attempt whose draft records a typed failure."""

        root, state, draft_path, _formal_path, _ = self._prepare_running_web_draft()
        result = json.loads(draft_path.read_text(encoding="utf-8"))
        query = result["queries"][0]["query"]
        if provider_failure:
            receipt = self._adapter_receipt(
                {
                    "base_resp": {"status_code": 1001, "status_msg": "quota"},
                    "organic": [],
                },
                query=query,
            )
            receipt["error"] = "MiniMax provider error 1001: quota"
            receipt_bytes = json.dumps(
                receipt, ensure_ascii=False, indent=2, sort_keys=True
            ).encode("utf-8") + b"\n"
        else:
            receipt, receipt_bytes, _generated = self._transport_receipt_bytes(query=query)
        receipt_path = root / result["queries"][0]["receipt_file"]
        receipt_path.write_bytes(receipt_bytes)
        receipt_sha = hashlib.sha256(receipt_bytes).hexdigest()
        result.update({
            "provider_status": "error",
            "status": "failed",
            "outcome": receipt["outcome"],
        })
        result["queries"][0].update({
            "status": "failed",
            "outcome": receipt["outcome"],
            "receipt_sha256": receipt_sha,
            "candidates": [],
        })
        self._write_json(draft_path, result)
        web_loop = state["web_search_loops"]["novelty_search"]
        web_loop.pop("provider_status", None)
        web_loop.pop("outcome", None)
        self._write_json(root / "workflow_state.json", state)
        return root, state, result, draft_path, receipt_path

    def _add_web_bound_compare_chain(
        self,
        root: Path,
        state: dict[str, Any],
        web_result: dict[str, Any],
        web_result_path: Path,
    ) -> tuple[dict[str, Any], Path, dict[str, Any], Path]:
        """Attach an exact URL Fetch and selected NPL Compare to a Web result.

        The source text deliberately carries the candidate's title, URL, and
        publication date.  This makes the positive path exercise document
        identity and date-boundary checks in addition to the immutable receipt
        and candidate binding.
        """

        candidate = web_result["queries"][0]["candidates"][0]
        external_doc_id = "web_q1_0"
        doc_id = f"NPL:{external_doc_id}"
        url = candidate["url"]
        publication_date_raw = candidate.get("published_at")
        self.assertIsInstance(publication_date_raw, str)
        publication_date = publication_date_raw.replace("-", "")
        self.assertRegex(publication_date, r"^\d{8}$")
        feature_path = root / "attempts/feature/attempt_001/result.json"
        feature = json.loads(feature_path.read_text(encoding="utf-8"))
        claim_quotes = [
            item["claim_quote"]
            for item in feature["atomic_features"]
            if isinstance(item, dict) and isinstance(item.get("claim_quote"), str)
        ]
        fulltext = (
            f"Title: {candidate['title']}\n"
            f"Canonical URL: {url}\n"
            f"Publication date: {publication_date_raw}\n"
            f"External document: {external_doc_id}\n"
            + "\n".join(claim_quotes)
            + "\n"
        )
        fetch_key = f"fetch_NPL_{external_doc_id}"
        fetch_rel = f"attempts/{fetch_key}/attempt_001/result.json"
        fulltext_rel = f"attempts/{fetch_key}/attempt_001/fulltext.md"
        fulltext_path = root / fulltext_rel
        fulltext_path.parent.mkdir(parents=True, exist_ok=True)
        fulltext_path.write_text(fulltext, encoding="utf-8")
        receipt_rel = str(web_result_path.relative_to(root))
        receipt_sha = hashlib.sha256(web_result_path.read_bytes()).hexdigest()
        fetch = FETCH_VALIDATOR.template_for_mode(
            "external_document", FETCH_VALIDATOR.load_contract()
        )
        fetch.update({
            "task_key": fetch_key,
            "attempt_id": "attempt_001",
            "task_id": "CN123A",
            "status": "success",
            "method": "exact_url",
            "file_path": fulltext_rel,
            "char_count": len(fulltext),
            "attempts": [{
                "source": "exact_url",
                "status": "success",
                "source_url": url,
                "identity_match": True,
                "complete": True,
                "publication_date": publication_date,
            }],
            "error_code": None,
            "error": None,
            "external_doc_id": external_doc_id,
            "source_type": "web_search",
            "source_path": url,
            "doc_id": doc_id,
            "title": candidate["title"],
            "publication_date": publication_date,
            "identity_check": {
                "status": "passed",
                "expected_title": candidate["title"],
                "observed_title": candidate["title"],
                "title_match": True,
                "evidence_location": "article header",
                "evidence_quote": f"Title: {candidate['title']}",
            },
            "publication_date_evidence": {
                "source": "selected_fulltext",
                "location": "article header",
                "quote": f"Publication date: {publication_date_raw}",
            },
            "date_boundary_status": "before_cutoff",
            "web_search_binding": {
                "result_file": receipt_rel,
                "result_sha256": receipt_sha,
                "round_id": web_result["round_id"],
                "candidate_id": candidate["candidate_id"],
                "url": url,
            },
        })
        fetch_path = root / fetch_rel
        fetch_path.write_text(json.dumps(fetch, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        state["tasks"][fetch_key] = {
            "agent": "fetch",
            "source_web_search_task_key": web_result["task_key"],
            "selected_attempt": "attempt_001",
            "attempts": [{
                "attempt_id": "attempt_001",
                "attempt_dir": str(fetch_path.parent.relative_to(root)),
                "output_file": fetch_rel,
                "artifact_files": [fulltext_rel],
                "input_files": [receipt_rel],
                "status": "completed",
            }],
        }

        compare_source = json.loads(
            (root / "attempts/compare_D1/attempt_001/result.json").read_text(encoding="utf-8")
        )
        compare_key = f"compare_NPL_{external_doc_id}"
        compare_rel = f"attempts/{compare_key}/attempt_001/result.json"
        compare_source.update({
            "task_id": "CN123A",
            "task_key": compare_key,
            "attempt_id": "attempt_001",
            "doc_id": doc_id,
            "a_result_file": compare_rel,
            "source_round_id": web_result["round_id"],
            "search_goal": web_result["search_goal"],
            "d_result_file": receipt_rel,
            "h_result_file": None,
            "doc_type": "external_document",
            "external_doc_id": external_doc_id,
            "selected_fulltext_file": fulltext_rel,
            "selected_fulltext_sha256": hashlib.sha256(fulltext.encode("utf-8")).hexdigest(),
        })
        compare_path = root / compare_rel
        compare_path.parent.mkdir(parents=True, exist_ok=True)
        compare_path.write_text(json.dumps(compare_source, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        state["tasks"][compare_key] = {
            "agent": "compare",
            "source_fetch_task_key": fetch_key,
            "selected_attempt": "attempt_001",
            "attempts": [{
                "attempt_id": "attempt_001",
                "attempt_dir": str(compare_path.parent.relative_to(root)),
                "output_file": compare_rel,
                "artifact_files": [],
                "input_files": [
                    "task_info.json",
                    str(feature_path.relative_to(root)),
                    receipt_rel,
                    fetch_rel,
                    fulltext_rel,
                ],
                "status": "completed",
            }],
        }
        (root / "workflow_state.json").write_text(
            json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        return fetch, fetch_path, compare_source, compare_path

    def _prepare_running_web_draft(
        self,
        *,
        source_running: bool = False,
        complete_sources: tuple[str, ...] = (),
    ) -> tuple[Path, dict[str, Any], Path, Path, bytes]:
        """Register a running Web attempt with a preflight draft on disk."""

        root, state, result, result_path, receipt_bytes = self._core_web_workspace()
        complete_sources_set = set(complete_sources)
        for field, source in (("search_loops", "patent"), ("paper_search_loops", "paper")):
            if source not in complete_sources_set:
                state[field]["novelty_search"].update(
                    status="completed",
                    termination_reason="stagnation_with_incomplete_coverage",
                    coverage_complete=False,
                )
        task_key = result["task_key"]
        task = state["tasks"][task_key]
        attempt = task["attempts"][0]
        task["status"] = "running"
        task["selected_attempt"] = None
        attempt["status"] = "running"
        state["web_search_loops"]["novelty_search"]["status"] = "running"
        round_state = state["web_search_rounds"][result["round_id"]]
        round_state["status"] = "running"
        round_state.pop("result_file", None)
        attempt["input_files"] = [
            str((root / attempt["artifact_files"][0]).relative_to(root)),
        ]
        state["running_tasks"] = [{
            "task_key": task_key,
            "agent": "search",
            "attempt_id": attempt["attempt_id"],
            "attempt_dir": attempt["attempt_dir"],
            "output_file": attempt["output_file"],
            "input_files": attempt["input_files"],
            "status": "running",
        }]
        if source_running:
            state["search_loops"]["novelty_search"]["status"] = "running"
        (root / "workflow_state.json").write_text(
            json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        draft_path = result_path.with_name("result.preflight.json")
        result_path.rename(draft_path)
        return root, state, draft_path, result_path, receipt_bytes

    def _close_selected_web_gap_route(
        self,
        root: Path,
        state: dict[str, Any],
        result: dict[str, Any],
        result_path: Path,
    ) -> None:
        """Turn the selected Web result into a completed gap fallback.

        The route is closed only through the coordinator-owned
        ``remaining_feature_ids`` projection.  The selected result keeps the
        frozen target F2 so the core validator must preserve its historical
        round binding after the route reaches ``all_sources_terminated``.
        """

        task_key = "web_search:gap_search"
        route_id = "gap_route_001"
        result.update({
            "task_key": task_key,
            "search_goal": "gap_search",
            "gap_route_id": route_id,
            "retrieval_target_feature_ids": ["F2"],
        })
        web_task = state["tasks"].pop("web_search:novelty_search")
        web_task["selected_attempt"] = "attempt_001"
        state["tasks"][task_key] = web_task
        state["web_search_loops"]["novelty_search"] = {"status": "not_needed"}
        state["web_search_rounds"]["web_round_001"].update({
            "search_goal": "gap_search",
            "web_search_task_key": task_key,
            "gap_route_id": route_id,
            "target_feature_ids": ["F2"],
            "status": "completed",
            "result_file": str(result_path.relative_to(root)),
        })
        state["search_gap_source_files"] = ["gap-source.json"]
        state["search_gap_exists"] = False
        state["gap_source_routes"] = {
            route_id: {
                "status": "completed",
                "target_feature_ids": ["F2"],
                "remaining_feature_ids": [],
                "source_files": ["gap-source.json"],
                "preferred": "patent",
                "fallback": "paper",
                "confidence": "high",
                "reason_codes": ["device_structure_or_relationship"],
                "source_progress": {
                    "patent": "failed",
                    "paper": "failed",
                    "web": "completed",
                },
                "web_round_id": "web_round_001",
                "completion_reason": "all_sources_terminated",
            }
        }
        result_path.write_text(
            json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        (root / "workflow_state.json").write_text(
            json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

    def _validate_result(self, root: Path, state: dict[str, Any], result: dict[str, Any], task: dict[str, Any], attempt: dict[str, Any]) -> list[str]:
        errors: list[str] = []
        WEB.validate_web_search_result(
            root,
            root / attempt["attempt_dir"],
            root / attempt["output_file"],
            result["task_key"],
            attempt["attempt_id"],
            task,
            attempt,
            state,
            result,
            errors,
        )
        return errors

    def test_web_is_blocked_until_both_novelty_sources_are_terminal(self) -> None:
        for source in ("patent", "paper"):
            with self.subTest(source=source):
                patent = self._source_loop("running", covered=False) if source == "patent" else self._source_loop("completed", covered=False)
                paper = self._source_loop("running", covered=False) if source == "paper" else self._source_loop("completed", covered=False)
                state = self._state(patent=patent, paper=paper, web_status="running")
                errors: list[str] = []
                WEB.validate_web_search_state(Path("workflow_state.json"), state, errors)
                self.assertTrue(any("before patent and paper sources were terminal" in error for error in errors), errors)

    def test_successful_patent_or_paper_coverage_does_not_start_web(self) -> None:
        for successful_source in ("patent", "paper"):
            with self.subTest(successful_source=successful_source):
                patent = self._source_loop("completed", covered=successful_source == "patent")
                paper = self._source_loop("completed", covered=successful_source == "paper")
                state = self._state(patent=patent, paper=paper, web_status="not_started")
                state["coverage_gap_exists"] = False
                state["search_work_pending"] = False
                # This case covers the novelty gate only.  Leave no eligible
                # gap route behind to make the assertion independent of the
                # separate gap-search policy.
                state["gap_source_routes"] = {}
                errors: list[str] = []
                WEB.validate_web_search_state(Path("workflow_state.json"), state, errors, final_gate=True)
                self.assertEqual(errors, [], errors)

    def test_novelty_not_needed_is_legal_only_after_explicit_complete_coverage(self) -> None:
        # ``not_needed`` is a terminal coordinator decision, so it must be
        # accepted when the preferred source coverage is explicitly complete.
        state = self._state(
            patent=self._source_loop("completed", covered=True, reason="full_coverage_doc_found"),
            paper=self._source_loop("completed", covered=True, reason="full_coverage_doc_found"),
            web_status="not_started",
        )
        state["web_search_loops"] = {"novelty_search": {"status": "not_needed"}}
        state["web_search_rounds"] = {}
        state["gap_source_routes"] = {}
        state["coverage_gap_exists"] = False
        state["search_work_pending"] = False
        errors: list[str] = []
        WEB.validate_web_search_state(Path("workflow_state.json"), state, errors, final_gate=True)
        self.assertEqual(errors, [], errors)

    def test_novelty_not_needed_is_rejected_with_unresolved_source_coverage(self) -> None:
        state = self._state(
            patent=self._source_loop(
                "completed", covered=False, reason="stagnation_with_incomplete_coverage"
            ),
            paper=self._source_loop(
                "completed", covered=False, reason="max_rounds_with_incomplete_coverage"
            ),
            web_status="not_started",
        )
        state["web_search_loops"] = {"novelty_search": {"status": "not_needed"}}
        state["web_search_rounds"] = {}
        state["gap_source_routes"] = {}
        state["coverage_gap_exists"] = True
        state["search_work_pending"] = True
        errors: list[str] = []
        WEB.validate_web_search_state(Path("workflow_state.json"), state, errors, final_gate=True)
        self.assertTrue(
            any("novelty" in error.lower() and "not" in error.lower() for error in errors),
            errors,
        )

    def test_gap_not_needed_is_rejected_when_route_has_remaining_features(self) -> None:
        state = self._state(
            patent=self._source_loop(
                "completed", covered=False, reason="stagnation_with_incomplete_coverage"
            ),
            paper=self._source_loop(
                "completed", covered=False, reason="max_rounds_with_incomplete_coverage"
            ),
            web_status="not_started",
        )
        state["coverage_gap_exists"] = True
        state["search_work_pending"] = False
        state["search_gap_exists"] = True
        state["search_gap_source_files"] = ["gap-source.json"]
        state["gap_source_routes"]["gap_route_001"].update({
            "status": "completed",
            "remaining_feature_ids": ["F2"],
            "completion_reason": "both_sources_terminated",
            "source_progress": {
                "patent": "failed",
                "paper": "failed",
                "web": "not_needed",
            },
        })
        errors: list[str] = []
        WEB.validate_web_search_state(Path("workflow_state.json"), state, errors, final_gate=True)
        self.assertTrue(
            any("gap" in error.lower() and "not" in error.lower() for error in errors),
            errors,
        )

    def test_whole_workspace_rejects_not_needed_with_an_unresolved_gap_route(self) -> None:
        # Keep the fixture's real Compare/Judge chain so the workspace-level
        # validator reaches its final gate.  This reproduces the coordinator
        # state in which every preferred source is terminal but F2 is still a
        # route-owned remaining target.
        root, state, _result, _result_path, _receipt_bytes = self._core_web_workspace(
            include_final_tasks=True
        )
        state["tasks"].pop("web_search:novelty_search", None)
        state["web_search_rounds"] = {}
        state["web_search_loops"] = {"novelty_search": {"status": "not_needed"}}
        for field in ("search_loops", "paper_search_loops"):
            state[field]["novelty_search"] = {
                "status": "completed",
                "termination_reason": "stagnation_with_incomplete_coverage",
                "coverage_complete": False,
            }
        state.update({
            "coverage_gap_exists": True,
            "search_gap_exists": True,
            "search_work_pending": False,
            "search_gap_source_files": ["gap-source.json"],
            "gap_source_routes": {
                "gap_route_001": {
                    "status": "completed",
                    "target_feature_ids": ["F2"],
                    "remaining_feature_ids": ["F2"],
                    "source_files": ["gap-source.json"],
                    "preferred": "patent",
                    "fallback": "paper",
                    "confidence": "high",
                    "reason_codes": ["device_structure_or_relationship"],
                    "source_progress": {
                        "patent": "failed",
                        "paper": "failed",
                        "web": "not_needed",
                    },
                    "completion_reason": "both_sources_terminated",
                }
            },
        })
        self._write_json(root / "workflow_state.json", state)
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(
            any("gap" in error.lower() and "not" in error.lower() for error in errors),
            errors,
        )

    def test_failed_patent_with_covered_paper_does_not_start_web(self) -> None:
        state = self._state(
            patent=self._source_loop("failed", covered=False, reason="provider_failure"),
            paper=self._source_loop("completed", covered=True, reason="coverage_confirmed"),
            web_status="not_started",
            final_task=True,
        )
        state["coverage_gap_exists"] = False
        state["search_work_pending"] = False
        state["gap_source_routes"] = {}
        errors: list[str] = []
        WEB.validate_web_search_state(Path("workflow_state.json"), state, errors, final_gate=True)
        self.assertEqual(errors, [], errors)

    def test_covered_gap_route_does_not_block_web_for_another_remaining_route(self) -> None:
        state = self._state(
            patent=self._source_loop("completed", covered=True, reason="coverage_confirmed"),
            paper=self._source_loop("completed", covered=True, reason="coverage_confirmed"),
            web_status="not_started",
            final_task=True,
        )
        # The case still has a gap elsewhere.  One route was covered by its
        # second source and must be closed explicitly; the remaining route is
        # the only one that may make WebSearch eligible.
        state["gap_source_routes"] = {
            "gap_route_covered": {
                "status": "completed",
                "target_feature_ids": ["F1"],
                "remaining_feature_ids": [],
                "source_files": ["covered-gap.json"],
                "preferred": "patent",
                "fallback": "paper",
                "confidence": "high",
                "reason_codes": ["device_structure_or_relationship"],
                "source_progress": {
                    "patent": "failed",
                    "paper": "completed",
                    "web": "not_needed",
                },
                "completion_reason": "both_sources_terminated",
            },
            "gap_route_remaining": {
                "status": "completed",
                "target_feature_ids": ["F2"],
                "remaining_feature_ids": ["F2"],
                "source_files": ["remaining-gap.json"],
                "preferred": "patent",
                "fallback": "paper",
                "confidence": "high",
                "reason_codes": ["device_structure_or_relationship"],
                "source_progress": {
                    "patent": "completed",
                    "paper": "failed",
                    "web": "not_started",
                },
                "completion_reason": "both_sources_terminated",
            },
        }
        errors: list[str] = []
        WEB.validate_web_search_state(Path("workflow_state.json"), state, errors, final_gate=True)
        self.assertTrue(any("gap_route_remaining" in error for error in errors), errors)
        self.assertFalse(any("gap_route_covered" in error for error in errors), errors)

    def test_typed_gap_web_failure_is_terminal_for_the_final_gate(self) -> None:
        state = self._state(
            patent=self._source_loop("completed", covered=True, reason="coverage_confirmed"),
            paper=self._source_loop("completed", covered=True, reason="coverage_confirmed"),
            web_status="failed",
            web_goal="gap_search",
            web_outcome="transport_failure",
            web_progress="failed",
            route_status="completed",
            route_completion_reason="all_sources_terminated",
            final_task=True,
        )
        # This case exercises the gap route only; the novelty fallback was
        # explicitly closed by the coordinator before the route failed.
        state["web_search_loops"]["novelty_search"] = {"status": "not_needed"}
        errors: list[str] = []
        WEB.validate_web_search_state(Path("workflow_state.json"), state, errors, final_gate=True)
        self.assertEqual(errors, [], errors)

    def test_both_sources_exhausted_keep_web_as_the_final_required_step(self) -> None:
        state = self._state(
            patent=self._source_loop("completed", covered=False, reason="stagnation_with_incomplete_coverage"),
            paper=self._source_loop("completed", covered=False, reason="max_rounds_with_incomplete_coverage"),
            web_status="not_started",
            final_task=True,
        )
        errors: list[str] = []
        WEB.validate_web_search_state(Path("workflow_state.json"), state, errors, final_gate=True)
        self.assertTrue(any("eligible novelty WebSearch is not started" in error for error in errors), errors)

    def test_gap_web_round_cannot_run_until_both_gap_sources_are_terminal(self) -> None:
        state = self._state(web_status="running", web_goal="gap_search", web_progress="running")
        state["gap_source_routes"]["gap_route_001"]["source_progress"]["paper"] = "running"
        errors: list[str] = []
        WEB.validate_web_search_state(Path("workflow_state.json"), state, errors)
        self.assertTrue(any("gap" in error.lower() and "terminal" in error.lower() for error in errors), errors)

    def test_gap_web_round_uses_route_sources_when_case_gap_loops_are_unstarted(self) -> None:
        """A contract-6 gap route owns its source barrier.

        The aggregate gap loop slots can still be ``not_started`` when this
        route has exhausted both preferred sources.  WebSearch must be
        accepted because the route is the unit that establishes eligibility.
        """
        state = self._state(web_status="running", web_goal="gap_search", web_progress="running")
        state["search_loops"]["gap_search"] = {"status": "not_started"}
        state["paper_search_loops"]["gap_search"] = {"status": "not_started"}
        errors: list[str] = []
        WEB.validate_web_search_state(Path("workflow_state.json"), state, errors)
        self.assertEqual(errors, [], errors)

    def test_gap_web_round_rejects_a_nonterminal_route_source_even_when_aggregate_loops_are_terminal(self) -> None:
        state = self._state(web_status="running", web_goal="gap_search", web_progress="running")
        state["search_loops"]["gap_search"] = {"status": "failed", "provider_status": "error", "outcome": "transport_failure"}
        state["paper_search_loops"]["gap_search"] = {"status": "failed", "provider_status": "error", "outcome": "transport_failure"}
        state["gap_source_routes"]["gap_route_001"]["source_progress"]["paper"] = "running"
        errors: list[str] = []
        WEB.validate_web_search_state(Path("workflow_state.json"), state, errors)
        self.assertTrue(
            any("terminal paper and patent route progress" in error for error in errors),
            errors,
        )

    def test_novelty_web_round_still_uses_case_source_loops(self) -> None:
        state = self._state(web_status="running", web_goal="novelty_search")
        state["search_loops"]["novelty_search"] = {"status": "running"}
        errors: list[str] = []
        WEB.validate_web_search_state(Path("workflow_state.json"), state, errors)
        self.assertTrue(
            any("started before patent and paper sources were terminal" in error for error in errors),
            errors,
        )

    def test_gap_web_round_rejects_missing_or_unknown_route_identity(self) -> None:
        for route_id in (None, "gap_route_missing"):
            with self.subTest(route_id=route_id):
                state = self._state(web_status="running", web_goal="gap_search", web_progress="running")
                state["web_search_rounds"]["web_round_001"]["gap_route_id"] = route_id
                errors: list[str] = []
                WEB.validate_web_search_state(Path("workflow_state.json"), state, errors)
                self.assertTrue(
                    any("gap" in error.lower() and "route" in error.lower() for error in errors),
                    errors,
                )

    def test_gap_final_gate_rejects_unstarted_and_in_flight_web_rounds(self) -> None:
        for status, progress in (("not_started", "not_started"), ("running", "running")):
            with self.subTest(status=status):
                state = self._state(web_status=status, web_goal="gap_search", web_progress=progress, final_task=True)
                errors: list[str] = []
                WEB.validate_web_search_state(Path("workflow_state.json"), state, errors, final_gate=True)
                self.assertTrue(any("gap" in error.lower() and "WebSearch" in error for error in errors), errors)

    def test_gap_target_is_frozen_to_the_remaining_feature(self) -> None:
        root, state, result, task, attempt = self._result_case(goal="gap_search", target_ids=["F2"])
        self.assertEqual(self._validate_result(root, state, result, task, attempt), [])

        result["retrieval_target_feature_ids"] = ["F1"]
        errors = self._validate_result(root, state, result, task, attempt)
        self.assertTrue(
            any("frozen" in error.lower() and "target" in error.lower() for error in errors),
            errors,
        )

    def test_http_candidate_receipt_is_accepted_before_exact_fetch(self) -> None:
        organic = [{
            "title": "Public technical article over HTTP",
            "url": "http://example.test/public-article",
            "snippet": "An HTTP lead remains a candidate until exact retrieval validates it.",
            "published_at": None,
        }]
        receipt = self._receipt(organic=organic)
        root, state, result, task, attempt = self._result_case(receipt=receipt)
        errors = self._validate_result(root, state, result, task, attempt)
        self.assertEqual(errors, [], errors)

    def test_current_adapter_normalizations_are_consumable_by_the_receipt_validator(self) -> None:
        cases = {
            "missing snippet": {
                "base_resp": {"status_code": 0, "status_msg": "success"},
                "organic": [{
                    "title": "Public technical article",
                    "link": "https://example.test/public-article",
                    "date": "20190101",
                }],
            },
            "null snippet": {
                "base_resp": {"status_code": 0, "status_msg": "success"},
                "organic": [{
                    "title": "Public technical article",
                    "link": "https://example.test/public-article",
                    "snippet": None,
                    "date": "20190101",
                }],
            },
            "trimmed link": {
                "base_resp": {"status_code": 0, "status_msg": "success"},
                "organic": [{
                    "title": "Public technical article",
                    "link": " https://example.test/public-article ",
                    "snippet": "A public lead that still requires exact fetch and validation.",
                    "date": "20190101",
                }],
            },
            "status code without message": {
                "base_resp": {"status_code": 0},
                "organic": [{
                    "title": "Public technical article",
                    "link": "https://example.test/public-article",
                    "snippet": "A public lead that still requires exact fetch and validation.",
                    "date": "20190101",
                }],
            },
        }
        for label, payload in cases.items():
            with self.subTest(case=label):
                receipt = self._adapter_receipt(payload)
                root, state, result, task, attempt = self._result_case(receipt=receipt)
                errors = self._validate_result(root, state, result, task, attempt)
                self.assertEqual(errors, [], errors)

    def test_service_generated_transport_receipt_is_typed_and_consumable(self) -> None:
        receipt, receipt_bytes, generated = self._transport_receipt_bytes()
        self.assertEqual(generated["provider_status"], "error")
        self.assertEqual(generated["outcome"], "transport_failure")
        self.assertEqual(generated["status"], "failed")
        self.assertEqual(generated["receipt_sha256"], hashlib.sha256(receipt_bytes).hexdigest())
        self.assertNotIn("acceptance-placeholder", receipt_bytes.decode("utf-8"))
        root, state, result, task, attempt = self._result_case(
            receipt=receipt,
            receipt_bytes=receipt_bytes,
        )
        errors = self._validate_result(root, state, result, task, attempt)
        self.assertEqual(errors, [], errors)

    def test_completed_web_result_can_be_followed_by_exact_fetch_and_compare(self) -> None:
        root, state, result, task, attempt = self._result_case()
        state["gap_source_routes"] = {}
        state["tasks"]["fetch:web:q1:0"] = {
            "agent": "fetch",
            "status": "running",
            "selected_attempt": None,
            "attempts": [{"attempt_id": "attempt_001", "status": "running"}],
        }
        state["tasks"]["compare:web:q1:0"] = {
            "agent": "compare",
            "status": "running",
            "selected_attempt": None,
            "attempts": [{"attempt_id": "attempt_001", "status": "running"}],
        }
        # WebSearch has already terminalized.  Its candidate receipt must stay
        # valid while the downstream exact Fetch and Compare attempts run.
        errors = self._validate_result(root, state, result, task, attempt)
        self.assertEqual(errors, [], errors)

        # A final Judge/Report gate still waits for those downstream attempts.
        state["tasks"]["judge"] = {
            "agent": "judge",
            "selected_attempt": "attempt_001",
            "attempts": [{"attempt_id": "attempt_001", "status": "completed"}],
        }
        gate_errors: list[str] = []
        WEB.validate_web_search_state(root / "workflow_state.json", state, gate_errors, final_gate=True)
        self.assertTrue(
            any(
                marker in error.lower()
                for error in gate_errors
                for marker in ("fetch", "compare", "in flight", "running")
            ),
            gate_errors,
        )

    def test_web_candidate_exact_url_fetch_uses_complete_text_before_compare(self) -> None:
        root, state, result, task, attempt = self._result_case()
        candidate = result["queries"][0]["candidates"][0]
        fulltext_path = root / "attempts/fetch_web_q1_0/attempt_001/fulltext.md"
        fulltext_path.parent.mkdir(parents=True, exist_ok=True)
        fulltext_path.write_text("Exact fetched public text.", encoding="utf-8")
        fetch_task_key = "fetch_NPL_web_q1_0"
        fetch = FETCH_VALIDATOR.template_for_mode("external_document", FETCH_VALIDATOR.load_contract())
        fetch.update({
            "task_key": fetch_task_key,
            "attempt_id": "attempt_001",
            "task_id": "CN123A",
            "status": "success",
            "method": "exact_url_pdf_ocr",
            "file_path": str(fulltext_path.relative_to(root)),
            "char_count": len("Exact fetched public text."),
            "attempts": [{
                "source": "exact_url_pdf_ocr",
                "status": "success",
                "source_url": candidate["url"],
                "identity_match": True,
                "complete": True,
            }],
            "error_code": None,
            "error": None,
            "external_doc_id": candidate["candidate_id"],
            "source_type": "web_candidate",
            "source_path": candidate["url"],
        })
        fetch_errors = FETCH_VALIDATOR.validate_result(
            fetch,
            "external_document",
            fetch_task_key,
            "attempt_001",
            fetch["file_path"],
            root,
        )
        self.assertEqual(fetch_errors, [], fetch_errors)
        self.assertEqual(fetch["source_path"], candidate["url"])
        # The WebSearch payload remains candidate-only; exact Fetch is the
        # separate admission point for later evidence processing.
        self.assertNotIn("claim_results", result)
        self.assertNotIn("verified_evidence", result)

    def test_service_receipt_to_web_fetch_to_npl_compare_is_a_valid_core_chain(self) -> None:
        root, state, web_result, web_result_path, _receipt_bytes = self._core_web_workspace()
        fetch, fetch_path, compare, compare_path = self._add_web_bound_compare_chain(
            root, state, web_result, web_result_path
        )

        # The core validator must observe the complete provenance chain: the
        # adapter receipt is selected by WebSearch, Fetch is exact-URL and
        # identity/date-bound, and Compare consumes the fetched fulltext under
        # the NPL namespace.
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [], fetch)
        self.assertEqual(fetch["doc_id"], "NPL:web_q1_0")
        self.assertEqual(compare["doc_id"], "NPL:web_q1_0")
        self.assertTrue(fetch_path.is_file())
        self.assertTrue(compare_path.is_file())

    def test_closed_gap_route_preserves_selected_web_result_and_compare_chain(self) -> None:
        root, state, web_result, web_result_path, _receipt_bytes = self._core_web_workspace()
        self._close_selected_web_gap_route(root, state, web_result, web_result_path)
        fetch, fetch_path, compare, compare_path = self._add_web_bound_compare_chain(
            root, state, web_result, web_result_path
        )

        # Closing the route consumes its remaining target, but cannot rewrite
        # or invalidate the selected WebSearch result that supplied the exact
        # document.  The final core pass checks route closure, selected-result
        # binding, identity/date evidence, and NPL Compare together.
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [], fetch)
        self.assertEqual(web_result["retrieval_target_feature_ids"], ["F2"])
        self.assertEqual(state["gap_source_routes"]["gap_route_001"]["remaining_feature_ids"], [])
        self.assertEqual(compare["source_round_id"], "web_round_001")
        self.assertTrue(fetch_path.is_file())
        self.assertTrue(compare_path.is_file())

    def test_web_bound_fetch_requires_identity_evidence_in_the_core_chain(self) -> None:
        root, state, web_result, web_result_path, _receipt_bytes = self._core_web_workspace()
        fetch, fetch_path, _compare, _compare_path = self._add_web_bound_compare_chain(
            root, state, web_result, web_result_path
        )
        fetch.pop("identity_check", None)
        fetch_path.write_text(json.dumps(fetch, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("identity" in error.lower() for error in errors), errors)

    def test_web_bound_fetch_rejects_publication_date_at_or_after_cutoff(self) -> None:
        root, state, web_result, web_result_path, _receipt_bytes = self._core_web_workspace()
        fetch, fetch_path, _compare, _compare_path = self._add_web_bound_compare_chain(
            root, state, web_result, web_result_path
        )
        cutoff = json.loads((root / "task_info.json").read_text(encoding="utf-8"))["prior_art_cutoff_date"]
        fetch["publication_date"] = cutoff
        fetch["identity_check"]["observed_publication_date"] = cutoff
        fetch["attempts"][0]["publication_date"] = cutoff
        fetch_path.write_text(json.dumps(fetch, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(
            any("date" in error.lower() or "cutoff" in error.lower() for error in errors),
            errors,
        )

    def test_web_bound_fetch_rejects_binding_url_tampering(self) -> None:
        root, state, web_result, web_result_path, _receipt_bytes = self._core_web_workspace()
        fetch, fetch_path, _compare, _compare_path = self._add_web_bound_compare_chain(
            root, state, web_result, web_result_path
        )
        fetch["web_search_binding"]["url"] = "https://example.test/other"
        fetch_path.write_text(json.dumps(fetch, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(
            any(marker in error.lower() for error in errors for marker in ("url", "binding", "candidate")),
            errors,
        )

    def test_web_result_state_hashes_require_exact_result_bytes(self) -> None:
        root, state, result, result_path, _receipt_bytes = self._core_web_workspace()
        task = state["tasks"][result["task_key"]]
        attempt = task["attempts"][0]
        round_state = state["web_search_rounds"][result["round_id"]]
        actual_sha256 = hashlib.sha256(result_path.read_bytes()).hexdigest()
        wrong_sha256 = ("0" if actual_sha256[0] != "0" else "1") + actual_sha256[1:]

        for label, registered_sha256 in (
            ("truncated", actual_sha256[:-1]),
            ("wrong", wrong_sha256),
        ):
            with self.subTest(label=label):
                attempt["result_sha256"] = registered_sha256
                round_state["result_sha256"] = registered_sha256
                errors = self._validate_result(root, state, result, task, attempt)
                hash_errors = [error for error in errors if "result_sha256" in error]
                self.assertGreaterEqual(len(hash_errors), 2, errors)
                self.assertTrue(all("recompute" in error.lower() for error in hash_errors), errors)

        attempt["result_sha256"] = actual_sha256
        round_state["result_sha256"] = actual_sha256
        self.assertEqual(self._validate_result(root, state, result, task, attempt), [])

    def test_search_preflight_and_publish_use_registered_running_attempt(self) -> None:
        root, state, draft_path, formal_path, _receipt_bytes = self._prepare_running_web_draft()
        preflight = subprocess.run(
            [
                sys.executable,
                str(ROOT / "scripts/validate_workflow_contract.py"),
                "--task",
                str(root),
                "--search-attempt-draft",
                str(draft_path),
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(preflight.returncode, 0, preflight.stdout + preflight.stderr)
        self.assertFalse(formal_path.exists())

        # A preflight draft may be checked before coordinator registration of
        # this optional hash (the path remains result.preflight.json).  When a
        # hash is already present, the same draft bytes must satisfy it.
        draft_sha256 = hashlib.sha256(draft_path.read_bytes()).hexdigest()
        task = state["tasks"]["web_search:novelty_search"]
        task["attempts"][0]["result_sha256"] = draft_sha256
        state["web_search_rounds"]["web_round_001"]["result_sha256"] = draft_sha256
        (root / "workflow_state.json").write_text(
            json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        registered_hash_preflight = subprocess.run(
            [
                sys.executable,
                str(ROOT / "scripts/validate_workflow_contract.py"),
                "--task",
                str(root),
                "--search-attempt-draft",
                str(draft_path),
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(
            registered_hash_preflight.returncode,
            0,
            registered_hash_preflight.stdout + registered_hash_preflight.stderr,
        )

        publish = subprocess.run(
            [
                sys.executable,
                str(ROOT / "scripts/validate_workflow_contract.py"),
                "--task",
                str(root),
                "--publish-search-attempt-draft",
                str(draft_path),
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(publish.returncode, 0, publish.stdout + publish.stderr)
        self.assertTrue(formal_path.is_file())
        self.assertEqual(formal_path.read_bytes(), draft_path.read_bytes())

        # Publishing only installs the immutable result.  The coordinator must
        # then terminalize the state transition before the selected result can
        # satisfy the whole-case validator.
        state["web_search_loops"]["novelty_search"].update(
            status="completed", outcome="accepted", provider_status="success"
        )
        state["web_search_rounds"]["web_round_001"].update(
            status="completed", result_file=str(formal_path.relative_to(root))
        )
        task = state["tasks"]["web_search:novelty_search"]
        task.update(status="completed", selected_attempt="attempt_001")
        task["attempts"][0]["status"] = "completed"
        state["running_tasks"] = []
        (root / "workflow_state.json").write_text(
            json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])

    def test_search_preflight_and_publish_reject_complete_source_coverage(self) -> None:
        # A complete patent or paper search closes the novelty gate.  Exercise
        # both public Search entry points and each possible complete source so
        # a running Web attempt cannot be smuggled in through publish.
        for complete_sources in (("patent",), ("paper",), ("patent", "paper")):
            for action in ("--search-attempt-draft", "--publish-search-attempt-draft"):
                with self.subTest(complete_sources=complete_sources, action=action):
                    root, _state, draft_path, formal_path, _receipt_bytes = self._prepare_running_web_draft(
                        complete_sources=complete_sources
                    )
                    completed = subprocess.run(
                        [
                            sys.executable,
                            str(ROOT / "scripts/validate_workflow_contract.py"),
                            "--task",
                            str(root),
                            action,
                            str(draft_path),
                        ],
                        cwd=ROOT,
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertNotEqual(
                        completed.returncode,
                        0,
                        completed.stdout + completed.stderr,
                    )
                    self.assertTrue(draft_path.is_file())
                    self.assertFalse(formal_path.exists())
                    self.assertRegex(
                        completed.stdout + completed.stderr,
                        r"(?i)coverage|complete|eligible|not_needed",
                    )

    def test_running_typed_web_failure_draft_passes_public_preflight_and_publish(self) -> None:
        for provider_failure in (False, True):
            for action in ("--search-attempt-draft", "--publish-search-attempt-draft"):
                with self.subTest(provider_failure=provider_failure, action=action):
                    root, state, result, draft_path, _receipt_path = self._running_web_failure_draft(
                        provider_failure=provider_failure
                    )
                    completed = subprocess.run(
                        [
                            sys.executable,
                            str(ROOT / "scripts/validate_workflow_contract.py"),
                            "--task",
                            str(root),
                            action,
                            str(draft_path),
                        ],
                        cwd=ROOT,
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertEqual(
                        completed.returncode,
                        0,
                        completed.stdout + completed.stderr,
                    )
                    self.assertEqual(
                        state["web_search_loops"]["novelty_search"]["status"],
                        "running",
                    )
                    self.assertNotIn(
                        "outcome", state["web_search_loops"]["novelty_search"]
                    )
                    self.assertEqual(result["provider_status"], "error")
                    self.assertIn(result["outcome"], {"provider_failure", "transport_failure"})
                    if action == "--search-attempt-draft":
                        self.assertFalse((root / "attempts/web_search/attempt_001/result.json").exists())
                    else:
                        self.assertTrue((root / "attempts/web_search/attempt_001/result.json").is_file())

    def test_search_preflight_rejects_when_patent_or_paper_is_still_running(self) -> None:
        root, _state, draft_path, _formal_path, _receipt_bytes = self._prepare_running_web_draft(
            source_running=True
        )
        preflight = subprocess.run(
            [
                sys.executable,
                str(ROOT / "scripts/validate_workflow_contract.py"),
                "--task",
                str(root),
                "--search-attempt-draft",
                str(draft_path),
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(preflight.returncode, 0, preflight.stdout + preflight.stderr)
        self.assertIn("terminal", (preflight.stdout + preflight.stderr).lower())

    def test_capability_unavailable_checkpoint_keeps_web_attempt_running_without_receipt(self) -> None:
        root, state, draft_path, _formal_path, _receipt_bytes = self._prepare_running_web_draft()
        task_key = "web_search:novelty_search"
        task = state["tasks"][task_key]
        attempt = task["attempts"][0]
        receipt_rel = attempt["artifact_files"].pop()
        attempt["input_files"] = []
        for marker in state["running_tasks"]:
            if marker.get("task_key") == task_key and marker.get("attempt_id") == "attempt_001":
                marker["input_files"] = []
        (root / receipt_rel).unlink()
        draft_path.unlink()
        self._write_json(root / "workflow_state.json", state)

        dispatched = DISPATCH.prepare_dispatch(
            root / "workflow_state.json",
            workspace_root=root,
            task_key=task_key,
            attempt_id="attempt_001",
            required_tools=["mcp__minimax__web_search"],
            available_tools=[],
            branch="novelty_search",
        )
        self.assertEqual(dispatched["status"], "capability_unavailable")
        self.assertEqual(dispatched["missing_tools"], ["mcp__minimax__web_search"])
        self.assertEqual(dispatched["checkpoint"]["reason"], "capability_unavailable")
        updated = json.loads((root / "workflow_state.json").read_text(encoding="utf-8"))
        updated_task = updated["tasks"][task_key]
        self.assertEqual(updated_task["status"], "running")
        self.assertIsNone(updated_task["selected_attempt"])
        self.assertEqual(updated_task["attempts"][0]["status"], "running")
        self.assertEqual(len(updated["running_tasks"]), 1)
        self.assertFalse((root / receipt_rel).exists())
        self.assertFalse((root / "attempts/web_search/attempt_001/result.json").exists())
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])

    def test_failed_or_blocked_web_result_is_formally_validated_and_typed(self) -> None:
        for status in ("failed", "blocked"):
            with self.subTest(status=status):
                root, _state, _result, _result_path, _receipt_path = self._terminal_web_failure_workspace(
                    status=status
                )
                self.assertEqual(VALIDATOR.validate_task_workspace(root), [])

    def test_failed_web_result_cannot_hide_missing_or_tampered_provenance(self) -> None:
        def remove_result(root: Path, result: dict[str, Any], result_path: Path, receipt_path: Path) -> None:
            del result, receipt_path
            result_path.unlink()

        def remove_receipt(root: Path, result: dict[str, Any], result_path: Path, receipt_path: Path) -> None:
            del root, result, result_path
            receipt_path.unlink()

        def tamper_hash(root: Path, result: dict[str, Any], result_path: Path, receipt_path: Path) -> None:
            del root, receipt_path
            result["queries"][0]["receipt_sha256"] = "0" * 64
            self._write_json(result_path, result)

        def tamper_raw(root: Path, result: dict[str, Any], result_path: Path, receipt_path: Path) -> None:
            del root
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            receipt["provider_raw"]["base_resp"]["status_code"] = 0
            receipt["provider_raw"]["base_resp"]["status_msg"] = "success"
            receipt_bytes = json.dumps(
                receipt, ensure_ascii=False, indent=2, sort_keys=True
            ).encode("utf-8") + b"\n"
            receipt_path.write_bytes(receipt_bytes)
            result["queries"][0]["receipt_sha256"] = hashlib.sha256(receipt_bytes).hexdigest()
            self._write_json(result_path, result)

        def tamper_status(root: Path, result: dict[str, Any], result_path: Path, receipt_path: Path) -> None:
            del root, receipt_path
            result["status"] = "completed"
            self._write_json(result_path, result)

        def tamper_outcome(root: Path, result: dict[str, Any], result_path: Path, receipt_path: Path) -> None:
            del root, receipt_path
            result["outcome"] = "zero_results"
            result["queries"][0]["outcome"] = "zero_results"
            self._write_json(result_path, result)

        def tamper_round(root: Path, result: dict[str, Any], result_path: Path, receipt_path: Path) -> None:
            del root, receipt_path
            result["round_id"] = "web_round_999"
            self._write_json(result_path, result)

        cases = {
            "missing result": (False, remove_result),
            "missing receipt": (False, remove_receipt),
            "receipt hash mismatch": (False, tamper_hash),
            "provider raw mismatch": (True, tamper_raw),
            "result status mismatch": (False, tamper_status),
            "typed outcome mismatch": (False, tamper_outcome),
            "round mismatch": (False, tamper_round),
        }
        for label, (provider_failure, mutate) in cases.items():
            with self.subTest(case=label):
                root, _state, result, result_path, receipt_path = self._terminal_web_failure_workspace(
                    provider_failure=provider_failure
                )
                mutate(root, result, result_path, receipt_path)
                errors = VALIDATOR.validate_task_workspace(root)
                self.assertTrue(errors, f"{label} unexpectedly passed")

    def test_failed_registration_cannot_pair_with_successful_web_result(self) -> None:
        # Start from a genuinely valid successful receipt/result, then corrupt
        # only the coordinator registration.  A validator must inspect a
        # failed attempt's result instead of silently skipping it.
        root, state, _result, _result_path, _receipt_bytes = self._core_web_workspace()
        task = state["tasks"]["web_search:novelty_search"]
        task.update(status="failed", selected_attempt=None)
        task["attempts"][0]["status"] = "failed"
        state["running_tasks"] = []
        self._write_json(root / "workflow_state.json", state)
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(errors)

    def test_terminal_web_round_result_pointer_must_name_a_registered_attempt(self) -> None:
        root, state, _result, result_path, _receipt_path = self._terminal_web_failure_workspace()
        state["web_search_rounds"]["web_round_001"]["result_file"] = (
            "attempts/web_search/attempt_999/result.json"
        )
        result_path.unlink()
        self._write_json(root / "workflow_state.json", state)
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(errors)
        self.assertTrue(
            any("round" in error.lower() and "attempt" in error.lower() for error in errors),
            errors,
        )

    def test_terminal_web_round_rejects_missing_result_for_interrupted_closing_attempt(self) -> None:
        root, state, _result, result_path, _receipt_path = self._terminal_web_failure_workspace()
        state["tasks"]["web_search:novelty_search"]["attempts"][0]["status"] = "interrupted"
        result_path.unlink()
        self._write_json(root / "workflow_state.json", state)
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(errors)
        self.assertTrue(
            any("round" in error.lower() or "attempt" in error.lower() for error in errors),
            errors,
        )

    def test_terminal_web_round_rejects_missing_result_for_running_closing_attempt(self) -> None:
        root, state, _result, result_path, _receipt_path = self._terminal_web_failure_workspace()
        state["tasks"]["web_search:novelty_search"]["status"] = "running"
        state["tasks"]["web_search:novelty_search"]["attempts"][0]["status"] = "running"
        state["running_tasks"] = [{
            "task_key": "web_search:novelty_search",
            "agent": "search",
            "attempt_id": "attempt_001",
            "attempt_dir": "attempts/web_search/attempt_001",
            "output_file": "attempts/web_search/attempt_001/result.json",
            "input_files": ["attempts/web_search/attempt_001/evidence/q1.json"],
            "status": "running",
        }]
        result_path.unlink()
        self._write_json(root / "workflow_state.json", state)
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(errors)
        self.assertTrue(
            any("round" in error.lower() or "attempt" in error.lower() for error in errors),
            errors,
        )

    def test_unselected_historical_web_failure_without_result_remains_readable(self) -> None:
        root, state, _result, _result_path, _receipt_path = self._terminal_web_failure_workspace()
        task = state["tasks"]["web_search:novelty_search"]
        historical_dir = root / "attempts/web_search/attempt_000"
        historical_dir.mkdir(parents=True)
        task["attempts"].insert(0, {
            "attempt_id": "attempt_000",
            "attempt_dir": "attempts/web_search/attempt_000",
            "output_file": "attempts/web_search/attempt_000/result.json",
            "artifact_files": [],
            "status": "failed",
        })
        self._write_json(root / "workflow_state.json", state)
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])

    def test_successful_empty_response_is_zero_results(self) -> None:
        receipt = self._receipt(
            outcome="zero_results",
            organic=[],
            provider_raw={"base_resp": {"status_code": 0, "status_msg": "success"}, "organic": []},
        )
        root, state, result, task, attempt = self._result_case(receipt=receipt)
        self.assertEqual(self._validate_result(root, state, result, task, attempt), [])

    def test_provider_error_cannot_be_relabelled_as_zero_results(self) -> None:
        receipt = self._receipt(
            provider_status="error",
            outcome="zero_results",
            organic=[],
            provider_raw={"base_resp": {"status_code": 1001, "status_msg": "quota"}, "organic": []},
        )
        root, state, result, task, attempt = self._result_case(receipt=receipt)
        errors = self._validate_result(root, state, result, task, attempt)
        self.assertTrue(any("typed failure" in error or "zero_results" in error for error in errors), errors)

    def test_missing_receipt_fails_even_when_path_is_registered(self) -> None:
        receipt = self._receipt(outcome="zero_results", organic=[])
        root, state, result, task, attempt = self._result_case(receipt=receipt, write_receipt=False)
        errors = self._validate_result(root, state, result, task, attempt)
        self.assertTrue(any("receipt" in error.lower() and ("unreadable" in error.lower() or "exist" in error.lower() or "missing" in error.lower()) for error in errors), errors)

    def test_receipt_must_stay_inside_the_web_attempt_directory(self) -> None:
        receipt = self._receipt(outcome="zero_results", organic=[])
        root, state, result, task, attempt = self._result_case(
            receipt=receipt,
            receipt_file="receipts/q1.json",
        )
        errors = self._validate_result(root, state, result, task, attempt)
        self.assertTrue(any("attempt_dir" in error or "inside" in error.lower() for error in errors), errors)

    def test_candidate_projection_must_match_receipt_and_remain_unverified(self) -> None:
        root, state, result, task, attempt = self._result_case(
            candidates=[{
                "candidate_id": "web:q1:0",
                "title": "Public technical article",
                "url": "https://example.test/changed",
                "snippet": "A public lead that still requires exact fetch and validation.",
                "published_at": None,
                "classification": "candidate_lead",
                "evidence_level": "abstract_only",
                "verified": True,
            }]
        )
        errors = self._validate_result(root, state, result, task, attempt)
        self.assertTrue(any("candidate" in error.lower() and ("match" in error.lower() or "verified" in error.lower()) for error in errors), errors)

    def test_web_candidate_cannot_enter_compare_chain_without_exact_fetch(self) -> None:
        root, state, result, task, attempt = self._result_case()
        result["claim_results"] = [{"doc_id": "web:q1:0", "feature_ids": ["F2"]}]
        result["verified_evidence"] = [{"doc_id": "web:q1:0"}]
        self.assertTrue(WEB.web_task_is_candidate_source(task, result))
        errors = self._validate_result(root, state, result, task, attempt)
        self.assertTrue(any("legal/evidence" in error or "candidate" in error.lower() for error in errors), errors)

    def test_core_validator_requires_state_bound_selected_web_attempt(self) -> None:
        fixture_module = _load_module(
            "web_acceptance_existing_fixture",
            ROOT / "tests/test_validate_workflow_contract.py",
        )
        root, _, _ = fixture_module.m4_fixture(Path(tempfile.mkdtemp(prefix="web-core-case-")), count=3, identity_case=True)
        self.addCleanup(shutil.rmtree, root, True)
        root = Path(root)
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["contract_version"] = 6
        state["gap_source_routes"]["gap_route_001"]["source_progress"].update({"paper": "failed", "web": "completed"})
        state["gap_source_routes"]["gap_route_001"].update({"status": "completed", "completion_reason": "all_sources_terminated", "web_round_id": "web_round_001"})
        state["web_search_loops"] = {"novelty_search": {"status": "not_started"}}
        state["web_search_rounds"] = {
            "web_round_001": {
                "source": "web",
                "search_goal": "gap_search",
                "retrieval_contract_version": 1,
                "web_search_task_key": "web_search:gap_search",
                "gap_route_id": "gap_route_001",
                "target_feature_ids": ["F1"],
                "result_file": "attempts/web_search/attempt_001/result.json",
                "status": "completed",
            }
        }
        web_attempt_dir = root / "attempts/web_search/attempt_001"
        receipt_path = web_attempt_dir / "evidence/q1.json"
        receipt = self._receipt()
        receipt_path.parent.mkdir(parents=True, exist_ok=True)
        receipt_path.write_text(json.dumps(receipt, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        receipt_rel = str(receipt_path.relative_to(root))
        result_rel = "attempts/web_search/attempt_001/result.json"
        result = {
            "retrieval_contract_version": 1,
            "task_key": "web_search:gap_search",
            "attempt_id": "attempt_001",
            "round_id": "web_round_001",
            "source": "web",
            "search_goal": "gap_search",
            "gap_route_id": "gap_route_001",
            "retrieval_target_feature_ids": ["F1"],
            "prior_art_cutoff_date": "20240201",
            "provider": "minimax",
            "tool": "mcp__minimax__web_search",
            "provider_status": "success",
            "status": "completed",
            "outcome": "accepted",
            "queries": [{
                "query_id": "q1",
                "query": receipt["query"],
                "status": "completed",
                "outcome": "accepted",
                "receipt_file": receipt_rel,
                "receipt_sha256": hashlib.sha256(receipt_path.read_bytes()).hexdigest(),
                "candidates": [{
                    "candidate_id": "web:q1:0",
                    **receipt["organic"][0],
                    "classification": "candidate_lead",
                    "evidence_level": "abstract_only",
                }],
            }],
        }
        web_result_path = root / result_rel
        web_result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        state["tasks"]["web_search:gap_search"] = {
            "agent": "search",
            "search_source": "web",
            "selected_attempt": "attempt_001",
            "attempts": [{
                "attempt_id": "attempt_001",
                "attempt_dir": "attempts/web_search/attempt_001",
                "output_file": result_rel,
                "artifact_files": [receipt_rel],
                "status": "completed",
            }],
        }
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])

        state["tasks"]["web_search:gap_search"]["selected_attempt"] = "attempt_999"
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(
            any("select" in error.lower() and "web_search:gap_search" in error for error in errors),
            errors,
        )

    def test_contract5_state_without_web_fields_remains_readable(self) -> None:
        fixture_module = _load_module(
            "web_acceptance_legacy_fixture",
            ROOT / "tests/test_validate_workflow_contract.py",
        )
        root, _, _ = fixture_module.m4_fixture(Path(tempfile.mkdtemp(prefix="web-legacy-case-")), count=3, identity_case=True)
        self.addCleanup(shutil.rmtree, root, True)
        self.assertEqual(VALIDATOR.validate_task_workspace(Path(root)), [])
        state = json.loads((Path(root) / "workflow_state.json").read_text(encoding="utf-8"))
        errors: list[str] = []
        WEB.validate_web_search_state(Path(root) / "workflow_state.json", state, errors)
        self.assertEqual(errors, [])

    def test_pat_snap_registration_is_disabled_and_web_roles_are_tool_closed(self) -> None:
        config = tomllib.loads((ROOT / ".codex/config.toml").read_text(encoding="utf-8"))
        servers = config.get("mcp_servers", {})
        self.assertIs(servers.get("patsnap-search-mcp", {}).get("enabled"), False)
        # Codex applies the project MCP registry to every role.  Keep the
        # provider registrations closed there and express per-role usage in
        # the role contract instead of relying on ignored role-level stanzas.
        minimax = servers.get("minimax", {})
        self.assertIsInstance(minimax, dict)
        self.assertIs(minimax.get("enabled", True), True)
        self.assertEqual(minimax.get("enabled_tools"), ["web_search"])
        history = servers.get("web_history", {})
        self.assertIsInstance(history, dict)
        self.assertIs(history.get("enabled", True), True)
        self.assertEqual(history.get("enabled_tools"), ["check_web_history"])
        worker_roles = {
            "amendment-review", "compare", "feature", "fetch", "judge", "paper",
            "pscreen", "reply", "reply-review", "report", "screen", "search",
        }
        for role in sorted(worker_roles):
            path = ROOT / ".codex/agents" / f"{role}.toml"
            parsed = tomllib.loads(path.read_text(encoding="utf-8"))
            servers = parsed.get("mcp_servers", {})
            self.assertIsInstance(servers, dict, str(path))
            self.assertFalse(
                any(str(name).casefold() in {"minimax", "minimax-websearch", "web_history"} for name in servers),
                f"{path}: provider MCP overrides are not applied per role",
            )

        search_contract = (ROOT / ".codex/agents/search.toml").read_text(encoding="utf-8")
        fetch_contract = (ROOT / ".codex/agents/fetch.toml").read_text(encoding="utf-8")
        self.assertIn("mcp__minimax__web_search", search_contract)
        self.assertIn("mcp__web_history__check_web_history", fetch_contract)


if __name__ == "__main__":
    unittest.main()
