import importlib.util
import json
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from xml.sax.saxutils import escape

from tests import test_cf_top_level_contract as cf_top_level_contract


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "validate_workflow_contract.py"
SPEC = importlib.util.spec_from_file_location("validate_workflow_contract", SCRIPT)
VALIDATOR = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(VALIDATOR)


def search_query(purpose, source, terms, term_source):
    return {
        "purpose": purpose,
        "expression_source": source,
        "basis_feature_ids": ["F1", "F2"],
        "term_groups": [{"terms": terms, "source": term_source}],
        "mandatory_terms_not_in_feature": [],
        "cql": " AND ".join(f'ta="{term}"' for term in terms),
        "total_results": 10,
        "accepted": True,
    }


def valid_search_result():
    return {
        "retrieval_contract_version": 2,
        "search_goal": "novelty_search",
        "search_queries": {"epo": [
            search_query("machine_translation_proximity", "translation_variants_en", ["blood relationship", "grammar"], "F1.translation_variants_en"),
            search_query("native_expression_proximity", "feature_native_en+synonyms_en", ["data lineage", "syntax analysis"], "F1.synonyms_en"),
            search_query("functional_chain", "atomic_features", ["keyword type", "table relationship"], "F1.feature_native_en"),
        ]},
        "query_diversity": {
            "machine_translation_track_attempted": True,
            "native_expression_track_attempted": True,
            "functional_chain_track_attempted": True,
            "claim_scope_recall_query_present": True,
            "narrowing_terms_required_by_all_accepted_queries": [],
        },
    }


def valid_screen_result():
    return {
        "retrieval_contract_version": 2,
        "search_goal": "novelty_search",
        "is_valid_round": True,
        "re_search_needed": False,
        "novelty_stop_blocker": False,
        "coverage_observations": {
            "covered_feature_ids": ["F1"],
            "unsearched_essential_feature_ids": [],
            "gap_features_for_search": [],
            "machine_translation_track_attempted": True,
            "machine_translation_track_accepted": True,
            "native_expression_track_attempted": True,
            "native_expression_track_accepted": True,
            "functional_chain_track_attempted": True,
            "functional_chain_track_accepted": True,
            "claim_scope_recall_query_present": True,
            "narrowing_terms_required_by_all_accepted_queries": [],
            "ungrounded_covered_feature_ids": [],
        },
        "high_relevance": [],
        "low_relevance": [],
        "not_relevant": [],
        "duplicate_doc_ids": [],
        "excluded_results": [],
        "new_candidate_doc_ids": [],
        "summary": "Coverage complete for this selected gap round.",
        "need_fulltext": [],
        "optional_fulltext": [],
    }


def valid_task_info(cutoff="20240201"):
    claims = [{
        "claim_number": 1,
        "type": "independent",
        "category": "method",
        "text": "数据聚合",
    }]
    return {
        "task_id": "CN123A",
        "publication_number": "CN123A",
        "patent_title": "Synthetic patent",
        "claims": claims,
        "abstract": "",
        "ipc_classifications": [],
        "applicant_type": "unknown",
        "priority_dates": [cutoff],
        "filing_date": cutoff,
        "publication_date": cutoff,
        "prior_art_cutoff_date": cutoff,
        "date_boundary_status": "confirmed",
        "target_fetch": {
            "task_key": "target_patent",
            "attempt_id": "attempt_001",
            "result_file": "attempts/target/attempt_001/result.json",
            "fulltext_file": "attempts/target/attempt_001/fulltext.md",
            "doc_id": "CN123A",
        },
        "claims_source": {
            "fulltext_file": "attempts/target/attempt_001/fulltext.md",
            "fulltext_sha256": "0" * 64,
            "fulltext_char_count": 4,
            "section_start_line": 1,
            "section_end_line": 1,
            "section_boundary": "eof",
            "claim_count": 1,
            "claim_numbers": [1],
            "extraction": "numbered_claim_markers_v1",
        },
    }


def valid_feature_result(version=3, task_info=None):
    if version == 2:
        return {
            "retrieval_contract_version": 2,
            "atomic_features": [{
                "id": "F1",
                "translation_variants_en": ["data gathering", "data summation"],
            }],
        }
    task_info = task_info or valid_task_info()
    return {
        "retrieval_contract_version": 3,
        "feature_scope": "claim_only",
        "task_id": task_info["task_id"],
        "task_key": "feature:round_001",
        "attempt_id": "attempt_001",
        "publication_number": task_info["publication_number"],
        "task_info_file": "task_info.json",
        "task_info_sha256": "0" * 64,
        "claims_sha256": VALIDATOR.sha256_json(task_info["claims"]),
        "atomic_features": [{
            "id": "F1",
            "source_claim": 1,
            "source_claim_type": "independent",
            "source_claim_category": "method",
            "claim_quote": "数据聚合",
            "claim_anchor": {"start": 0, "end": 4},
            "feature_cn": "数据聚合",
            "feature_en": "data aggregation",
            "feature_native_en": "data aggregation",
            "synonyms_cn": ["数据汇总", "数据聚合"],
            "key_terms_cn": ["数据统计", "日志聚合"],
            "synonyms_en": ["data summarization", "data aggregation"],
            "translation_variants_en": ["data aggregation", "data collection"],
            "key_terms_en": ["data", "aggregat*"],
            "is_essential": True,
        }],
        "claim_feature_sets": [{
            "claim_number": 1,
            "own_feature_ids": ["F1"],
            "inherited_feature_ids": [],
            "necessary_feature_ids": ["F1"],
        }],
    }


def write_v3_evidence(path, query_text, cutoff, total, *, probe=True, role="probe", body_override=None, results=None, limit=None, evidence_schema_version=2, recorded_at="2026-08-10T00:00:00Z"):
    normalized = f"{query_text} AND PBDT:[* TO {VALIDATOR._v3_pbdt_upper_bound(cutoff)}]"
    limit = 1 if probe else (20 if limit is None else limit)
    request_body = body_override or json.dumps({"query_text": normalized, "limit": limit, "offset": 0}, ensure_ascii=False, separators=(",", ":"))
    response_body = json.dumps({
        "status": True,
        "error_code": 0,
        "data": {"results": results or [], "result_count": len(results or []), "total_search_result_count": total},
    }, ensure_ascii=False, separators=(",", ":"))
    request = {
        "method": "POST",
        "path": "/search/patent/query-search-patent/v2",
        "body": request_body,
        "output_file": str(path.resolve()),
        "call_role": role,
    }
    if probe:
        request["probe"] = True
    response = {"http_status": 200, "body": response_body}
    evidence = {
        "schema_version": "patsnap-mcp-evidence-v1",
        "evidence_schema_version": evidence_schema_version,
        "provider": "patsnap",
        "tool": "search_patents",
        "recorded_at": recorded_at,
        "query_sha256": hashlib.sha256(normalized.encode()).hexdigest(),
        "pub_date_before": cutoff,
        "call_role": role,
        "query_validation": {"normalized_query": normalized, "has_tacd": True},
        "request": request,
        "response": response,
    }
    evidence["call_receipt"] = VALIDATOR._v3_receipt(request, response, recorded_at if evidence_schema_version == 3 else None)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")



def _docdb_number(publication_number):
    normalized = VALIDATOR._m4_v2_publication(publication_number)
    assert normalized is not None
    match = VALIDATOR.M4_V2_PUBLICATION_RE.fullmatch(normalized)
    return f"{match.group(1)}.{match.group(2)}.{match.group(3)}"


def _abstract_xml(items, *, abstracts=None, empty=None):
    abstracts = abstracts or {}
    empty = empty or set()
    documents = []
    for item in items:
        number = VALIDATOR._m4_v2_publication(item)
        match = VALIDATOR.M4_V2_PUBLICATION_RE.fullmatch(number)
        abstract_text = abstracts.get(number, f"Abstract {number}")
        abstract = "<abstract lang=\"en\"></abstract>" if number in empty or not abstract_text else f'<abstract lang="en"><p>{escape(abstract_text)}</p></abstract>'
        documents.append(
            f'<exchange-document xmlns="http://www.epo.org/exchange">'
            f"<bibliographic-data><publication-reference><document-id document-id-type=\"docdb\">"
            f"<country>{match.group(1)}</country><doc-number>{match.group(2)}</doc-number><kind>{match.group(3)}</kind><date>20240101</date>"
            f"</document-id></publication-reference><invention-title>Title {number}</invention-title></bibliographic-data>"
            f"{abstract}</exchange-document>"
        )
    return '<world-patent-data xmlns="http://www.epo.org/exchange"><exchange-documents>' + "".join(documents) + "</exchange-documents></world-patent-data>"


def _abstract_xml_variants(publication, variants):
    number = VALIDATOR._m4_v2_publication(publication)
    match = VALIDATOR.M4_V2_PUBLICATION_RE.fullmatch(number)
    documents = []
    for language, abstract_text, title, date in variants:
        abstract = (
            f'<abstract lang="{language}"><p>{escape(abstract_text)}</p></abstract>'
            if abstract_text
            else f'<abstract lang="{language}"></abstract>'
        )
        documents.append(
            f'<exchange-document xmlns="http://www.epo.org/exchange">'
            f"<bibliographic-data><publication-reference><document-id document-id-type=\"docdb\">"
            f"<country>{match.group(1)}</country><doc-number>{match.group(2)}</doc-number><kind>{match.group(3)}</kind><date>{date}</date>"
            f"</document-id></publication-reference><invention-title>{escape(title)}</invention-title></bibliographic-data>"
            f"{abstract}</exchange-document>"
        )
    return '<world-patent-data xmlns="http://www.epo.org/exchange"><exchange-documents>' + "".join(documents) + "</exchange-documents></world-patent-data>"


def _nested_whitespace_abstract_xml(publication="CN1A1"):
    number = VALIDATOR._m4_v2_publication(publication)
    canonical = "alpha beta gamma delta epsilon leftmiddleright"
    body = _abstract_xml([number], abstracts={number: canonical})
    needle = f'<abstract lang="en"><p>{canonical}</p></abstract>'
    replacement = '<abstract lang="en"><p>\n alpha   <b>beta</b>\n gamma </p><p> delta\n epsilon </p><p>left<b>middle</b>right</p></abstract>'
    assert needle in body
    return body.replace(needle, replacement, 1)


def write_epo_abstract_evidence(path, publication_numbers, *, abstracts=None, statuses=None, recorded_at="2026-08-10T00:00:10Z"):
    normalized = [VALIDATOR._m4_v2_publication(value) for value in publication_numbers]
    assert all(normalized)
    abstracts = abstracts or {}
    statuses = statuses or {}
    empty_abstracts = {
        value for value in normalized
        if statuses.get(value) == "abstract_unavailable" or (value in abstracts and not abstracts[value])
    }
    batches = []
    for start in range(0, len(normalized), 100):
        batch_numbers = normalized[start:start + 100]
        docdb = [_docdb_number(value) for value in batch_numbers]
        response_numbers = [
            value for value in batch_numbers
            if statuses.get(value, "found") != "publication_not_found"
        ]
        batches.append({
            "publication_numbers": batch_numbers,
            "docdb_numbers": docdb,
            "request_body": "\n".join(docdb),
            "response": {"http_status": 200, "body": _abstract_xml(response_numbers, abstracts=abstracts, empty=empty_abstracts)},
        })
    results = []
    for value in normalized:
        status = statuses.get(value)
        if status is None:
            status = "abstract_unavailable" if value in abstracts and not abstracts[value] else "found"
        result = {"requested_publication_number": value, "status": status}
        if status in {"found", "abstract_unavailable"}:
            result.update({
                "publication_number": value,
                "abstract": abstracts.get(value, f"Abstract {value}") if status == "found" else abstracts.get(value, ""),
                "abstract_language": "en",
                "title": f"Title {value}",
                "publication_date": "20240101",
            })
            if status == "abstract_unavailable":
                result.pop("abstract", None)
        results.append(result)
    evidence = {
        "schema_version": "epo-patent-abstracts-evidence-v1",
        "evidence_schema_version": 1,
        "provider": "epo",
        "tool": "get_patent_abstracts",
        "recorded_at": recorded_at,
        "call_receipt": "",
        "request": {
            "method": "POST",
            "path": "/published-data/publication/docdb/biblio",
            "content_type": "text/plain",
            "accept": "application/exchange+xml",
            "output_file": str(path.resolve()),
            "publication_numbers": normalized,
        },
        "batches": batches,
        "results": results,
    }
    evidence["call_receipt"] = VALIDATOR._m4_v2_receipt(evidence)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return evidence


def epo_framed_sha256(*parts):
    digest = hashlib.sha256()
    for part in parts:
        encoded = part.encode("utf-8")
        digest.update(str(len(encoded)).encode("ascii"))
        digest.update(b":")
        digest.update(encoded)
    return digest.hexdigest()


def write_epo_search_output(
    path,
    result_ids,
    *,
    total_results=None,
    keywords="ta=fixture",
    normalized_query=None,
    cutoff="20240201",
    max_results=80,
    unavailable_positions=None,
):
    results = [
        {"id": result_id, "title": f"Title {result_id}", "abstract": f"Abstract {result_id}", "rank": index}
        for index, result_id in enumerate(result_ids, start=1)
    ]
    normalized_query = keywords if normalized_query is None else normalized_query
    output_file = str(path.resolve())
    query_sha256 = epo_framed_sha256("epo-search-query-v1", normalized_query)
    request_sha256 = epo_framed_sha256(
        "epo-search-request-v1", keywords, normalized_query, cutoff, str(max_results), output_file
    )
    output = {
        "evidence_schema_version": 3,
        "query_id": query_sha256,
        "request": {
            "original_keywords": keywords,
            "normalized_cql": normalized_query,
            "cutoff": cutoff,
            "max_results": max_results,
            "output_path": output_file,
        },
        "query_sha256": query_sha256,
        "request_sha256": request_sha256,
        "results": results,
        "total_results": len(results) if total_results is None else total_results,
        "range": f"1-{len(results)}",
    }
    if unavailable_positions is not None:
        output["unavailable_positions"] = unavailable_positions
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(output, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return output


def screen_business(candidate_keys):
    return {
        "high_relevance": [
            {
                "doc_id": key,
                "doc_type": "patent",
                "title": f"Title {key}",
                "relevance_score": 0.85,
                "matched_features": ["F1"],
                "unmatched_features": [],
                "technical_field_match": True,
                "reason": "Candidate is retained for the selected gap round.",
            }
            for key in candidate_keys
        ],
        "low_relevance": [],
        "not_relevant": [],
        "duplicate_doc_ids": [],
        "excluded_results": [],
        "new_candidate_doc_ids": list(candidate_keys),
    }


GO_SCANNER_CASES = (
    ("TACD:(battery)", True),
    ("((TACD:(battery)))", True),
    ("  ( ( tacd : (battery) ) ) AND PBDT:[* TO 20240101]", True),
    ("CPC:(H01M*) AND TACD:(battery)", True),
    ("IPC:(H01M*) AND (TACD:(battery))", True),
    ("TACD:(battery) AND PBDT:[* TO 20240101]", True),
    ("TACD:(data W/2 acquisition)", True),
    ("TACD:(acquisi*)", True),
    ("TACD:(CPC:(battery))", True),
    ('TTL:("ordinary text says TACD:(battery)")', False),
    ("ABST:(ordinary text TACD: battery)", False),
    ("CPC:(TACD:(battery))", False),
    ("CPC:H01M TACD:(battery)", False),
    ('TTL:"TACD:(battery)"', False),
    ('"TACD:(battery)"', False),
    ('TTL:("ordinary text says \\" TACD:(battery)")', False),
)


def canonical_v3_fixture(root, *, zh_total=10, en_total=10, search_selected="attempt_001", feature_selected="attempt_001"):
    root = Path(root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    cutoff = "20240201"
    feature_task_key = "feature:round_001"
    search_task_key = "search:round_001"
    feature_rel = "attempts/feature_round_001/attempt_001/result.json"
    search_rel = "attempts/search_round_001/attempt_001/result.json"
    task_info = valid_task_info(cutoff)
    task_info_path = root / "task_info.json"
    task_info_path.write_text(json.dumps(task_info, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    feature = valid_feature_result(task_info=task_info)
    feature["task_key"] = feature_task_key
    feature["task_info_sha256"] = hashlib.sha256(task_info_path.read_bytes()).hexdigest()
    feature_path = root / feature_rel
    feature_path.parent.mkdir(parents=True, exist_ok=True)
    feature_path.write_text(json.dumps(feature, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    feature_sha = hashlib.sha256(feature_path.read_bytes()).hexdigest()
    evidence_dir = root / "attempts/search_round_001/attempt_001/evidence"
    zh_text, en_text = "TACD:(数据聚合)", "TACD:(data W/2 aggregation)"
    evidence_paths = [evidence_dir / "zh_probe.json", evidence_dir / "en_probe.json"]
    write_v3_evidence(evidence_paths[0], zh_text, cutoff, zh_total)
    write_v3_evidence(evidence_paths[1], en_text, cutoff, en_total)
    evidence_rels = [str(path.relative_to(root)) for path in evidence_paths]
    result = {
        "retrieval_contract_version": 3,
        "task_key": search_task_key,
        "attempt_id": "attempt_001",
        "round_id": "round_001",
        "search_goal": "gap_search",
        "input_feature": {"task_key": feature_task_key, "attempt_id": "attempt_001", "result_file": feature_rel, "sha256": feature_sha},
        "gap_route_id": "gap_route_001",
        "retrieval_target_feature_ids": ["F1"],
        "prior_art_cutoff_date": cutoff,
        "patsnap_queries": [
            {"query_id": "q_zh", "scope": {"gap_route_id": "gap_route_001", "language": "zh", "purpose": "gap_feature_proximity", "target_feature_ids": ["F1"]}, "query_text": zh_text, "expression_source": "feature_cn", "term_groups": [{"target_feature_id": "F1", "terms": ["数据聚合"], "source": "F1.feature_cn"}]},
            {"query_id": "q_en", "scope": {"gap_route_id": "gap_route_001", "language": "en", "purpose": "gap_feature_proximity", "target_feature_ids": ["F1"]}, "query_text": en_text, "expression_source": "translation_variants_en", "term_groups": [{"target_feature_id": "F1", "terms": ["data aggregation"], "source": "F1.translation_variants_en"}]},
        ],
        "patsnap_calls": [
            {"query_id": "q_zh", "role": "probe", "evidence_file": evidence_rels[0]},
            {"query_id": "q_en", "role": "probe", "evidence_file": evidence_rels[1]},
        ],
        "query_diagnostics": {
            "attempted_tracks": ["machine_translation_track"],
            "accepted_tracks": ["machine_translation_track"],
            "claim_scope_recall_query_present": False,
            "narrowing_terms_required_by_all_accepted_queries": [],
        },
    }
    search_path = root / search_rel
    search_path.parent.mkdir(parents=True, exist_ok=True)
    search_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    state = {
        "contract_version": 5,
        "prior_art_cutoff_date": cutoff,
        "search_source_priority": {"status": "resolved", "preferred": "patent", "fallback": "paper", "basis": "feature_recommendation"},
        "search_gap_exists": True,
        "search_gap_source_files": ["gap-source.json"],
        "gap_source_routes": {"gap_route_001": {"status": "running", "target_feature_ids": ["F1"], "source_files": ["gap-source.json"], "preferred": "patent", "fallback": "paper", "confidence": "high", "reason_codes": ["device_structure_or_relationship"], "source_progress": {"patent": "completed", "paper": "not_started"}, "completion_reason": None}},
        "rounds": {"round_001": {"retrieval_contract_version": 3, "search_goal": "gap_search", "gap_route_id": "gap_route_001", "search_task_key": search_task_key, "source": "patent"}},
        "search_loops": {"novelty_search": {"status": "not_started"}, "gap_search": {"status": "completed"}},
        "paper_search_loops": {"novelty_search": {"status": "not_started"}, "gap_search": {"status": "not_started"}},
        "tasks": {
            feature_task_key: {"agent": "feature", "selected_attempt": feature_selected, "attempts": [{"attempt_id": "attempt_001", "attempt_dir": "attempts/feature_round_001/attempt_001", "output_file": feature_rel, "artifact_files": [], "status": "completed"}]},
            search_task_key: {"agent": "search", "selected_attempt": search_selected, "attempts": [{"attempt_id": "attempt_001", "attempt_dir": "attempts/search_round_001/attempt_001", "output_file": search_rel, "artifact_files": evidence_rels, "status": "completed"}]},
        },
        "running_tasks": [],
    }
    if search_selected is None:
        state["search_gap_exists"] = False
        state["gap_source_routes"]["gap_route_001"]["source_progress"]["patent"] = "running"
        state["search_loops"]["gap_search"]["status"] = "running"
    (root / "workflow_state.json").write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return root, search_path


def m4_fixture(root, *, count=3, identity_case=False, split_batches=False):
    root, search_path = canonical_v3_fixture(
        root,
        zh_total=count if count <= 100 else 101,
        en_total=count if count <= 100 else 101,
        search_selected="attempt_001",
    )
    root = Path(root).resolve()
    result = json.loads(search_path.read_text(encoding="utf-8"))
    cutoff = "20240201"
    evidence_dir = root / "attempts/search_round_001/attempt_001/evidence"
    zh_query = next(item for item in result["patsnap_queries"] if item["query_id"] == "q_zh")
    en_query = next(item for item in result["patsnap_queries"] if item["query_id"] == "q_en")
    if identity_case:
        publication_numbers = ["CN100000001A1", "CN100000002A1", "CN100000003A1"]
        zh_results = [{"patent_id": "ID-1", "pn": publication_numbers[0]}, {"pn": publication_numbers[1]}]
        en_results = [{"pn": publication_numbers[0]}, {"pn": publication_numbers[2]}]
    else:
        publication_numbers = [f"CN{100000000 + index}A1" for index in range(count)]
        zh_results = [{"pn": value} for value in publication_numbers]
        en_results = [{"pn": publication_numbers[0]}]
    total = count if count <= 100 else 101
    unlocked_total = 150 if 140 < count <= 150 else 140
    calls = []
    evidence_files = []
    timeline = iter(f"2026-08-10T00:00:{index:02d}Z" for index in range(40))

    def add_probe(query, name, total_value, recorded_at):
        path = evidence_dir / name
        write_v3_evidence(path, query["query_text"], cutoff, total_value, evidence_schema_version=3, recorded_at=recorded_at)
        relative = str(path.relative_to(root))
        calls.append({"query_id": query["query_id"], "role": "probe", "evidence_file": relative})
        evidence_files.append(relative)

    def add_materialize(query, name, results, total_value, recorded_at):
        path = evidence_dir / name
        write_v3_evidence(path, query["query_text"], cutoff, total_value, probe=False, role="materialize", results=results, limit=total_value, evidence_schema_version=3, recorded_at=recorded_at)
        relative = str(path.relative_to(root))
        calls.append({"query_id": query["query_id"], "role": "materialize", "evidence_file": relative})
        evidence_files.append(relative)
        return relative

    add_probe(zh_query, "zh_probe.json", total, next(timeline))
    if total > 100:
        add_probe(zh_query, "zh_probe_2.json", 101, next(timeline))
        add_probe(zh_query, "zh_probe_3.json", unlocked_total, next(timeline))
        zh_total = unlocked_total
    else:
        zh_total = total
    zh_materialize = add_materialize(zh_query, "zh_materialize.json", zh_results, zh_total, next(timeline))
    add_probe(en_query, "en_probe.json", total, next(timeline))
    if total > 100:
        add_probe(en_query, "en_probe_2.json", 101, next(timeline))
        add_probe(en_query, "en_probe_3.json", unlocked_total, next(timeline))
        en_total = unlocked_total
    else:
        en_total = total
    en_materialize = add_materialize(en_query, "en_materialize.json", en_results, en_total, next(timeline))

    if identity_case:
        candidates = [
            {
                "candidate_key": "pn:cn100000001a1",
                "identity": {"pn": publication_numbers[0]},
                "publication_number": publication_numbers[0],
                "primary_provenance": {"language": "zh", "query_id": "q_zh", "evidence_file": zh_materialize, "result_index": 0},
                "supplemental_provenance": [{"language": "en", "query_id": "q_en", "evidence_file": en_materialize, "result_index": 0}],
            },
            {
                "candidate_key": "pn:cn100000002a1",
                "identity": {"pn": publication_numbers[1]},
                "publication_number": publication_numbers[1],
                "primary_provenance": {"language": "zh", "query_id": "q_zh", "evidence_file": zh_materialize, "result_index": 1},
                "supplemental_provenance": [],
            },
            {
                "candidate_key": "pn:cn100000003a1",
                "identity": {"pn": publication_numbers[2]},
                "publication_number": publication_numbers[2],
                "primary_provenance": {"language": "en", "query_id": "q_en", "evidence_file": en_materialize, "result_index": 1},
                "supplemental_provenance": [],
            },
        ]
    else:
        candidates = [
            {
                "candidate_key": f"pn:{value.casefold()}",
                "identity": {"pn": value},
                "publication_number": value,
                "primary_provenance": {"language": "zh", "query_id": "q_zh", "evidence_file": zh_materialize, "result_index": index},
                "supplemental_provenance": [{"language": "en", "query_id": "q_en", "evidence_file": en_materialize, "result_index": 0}] if index == 0 else [],
            }
            for index, value in enumerate(publication_numbers)
        ]
    handoff_relative = "attempts/search_round_001/attempt_001/publication_number_handoff.json"
    handoff_path = root / handoff_relative
    handoff_path.write_text(json.dumps({
        "schema_version": "patsnap-publication-number-handoff-v1",
        "candidates": [
            {
                "candidate_key": candidate["candidate_key"],
                "publication_number": candidate["publication_number"],
                "primary_provenance": candidate["primary_provenance"],
                "supplemental_provenance": candidate["supplemental_provenance"],
            }
            for candidate in candidates
        ],
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    epo_relative = "attempts/search_round_001/attempt_001/evidence/epo_abstracts.json"
    abstract_values = {value: f"summary-{index}" for index, value in enumerate(publication_numbers)}
    epo_path = root / epo_relative
    write_epo_abstract_evidence(epo_path, publication_numbers, abstracts=abstract_values, recorded_at=next(timeline))
    epo = json.loads(epo_path.read_text(encoding="utf-8"))
    for candidate in candidates:
        candidate["epo_abstract"] = {
            "evidence_file": epo_relative,
            "response_index": next(index for index, item in enumerate(epo["results"]) if item["requested_publication_number"] == candidate["publication_number"]),
            "status": next(item["status"] for item in epo["results"] if item["requested_publication_number"] == candidate["publication_number"]),
        }
    log_relative = "attempts/search_round_001/attempt_001/enriched_candidates.json"
    log_path = root / log_relative
    log_path.write_text(json.dumps({"schema_version": "patsnap-enriched-candidate-log-v2", "candidates": candidates}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    result["patsnap_calls"] = calls
    result["enrichment_manifest"] = {
        "enriched_candidate_log": log_relative,
        "publication_number_handoff": handoff_relative,
        "epo_abstract_evidence_file": epo_relative,
    }
    search_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    state_path = root / "workflow_state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["tasks"]["search:round_001"]["attempts"][0]["artifact_files"] = evidence_files + [epo_relative, handoff_relative, log_relative]
    state["rounds"]["round_001"]["screen_task_key"] = "screen:round_001"
    state["current_patent_gap_round_id"] = "round_001"
    screen_rel = "attempts/screen_round_001/attempt_001/result.json"
    screen_path = root / screen_rel
    screen = valid_screen_result()
    screen.update({
        "retrieval_contract_version": 3,
        "task_key": "screen:round_001",
        "attempt_id": "attempt_001",
        "round_id": "round_001",
        "search_goal": "gap_search",
        "input_search": {"task_key": "search:round_001", "attempt_id": "attempt_001", "result_file": str(search_path.relative_to(root)), "sha256": hashlib.sha256(search_path.read_bytes()).hexdigest()},
        "enriched_candidate_log": {"result_file": log_relative, "sha256": hashlib.sha256(log_path.read_bytes()).hexdigest()},
        "candidate_rankings": [
            {
                "provider": "patsnap",
                "query_id": ref["query_id"],
                "candidate_key": candidate["candidate_key"],
                "rank": ref["result_index"] + 1,
                "evidence_file": ref["evidence_file"],
            }
            for candidate in candidates
            for ref in [candidate["primary_provenance"]] + candidate["supplemental_provenance"]
        ],
    })
    screen.update(screen_business([candidate["candidate_key"] for candidate in candidates]))
    screen["coverage_observations"].update({
        "machine_translation_track_attempted": True,
        "machine_translation_track_accepted": True,
        "native_expression_track_attempted": False,
        "native_expression_track_accepted": False,
        "functional_chain_track_attempted": False,
        "functional_chain_track_accepted": False,
        "claim_scope_recall_query_present": False,
        "narrowing_terms_required_by_all_accepted_queries": [],
        "covered_feature_ids": ["F1"],
        "unsearched_essential_feature_ids": [],
        "gap_features_for_search": [],
        "ungrounded_covered_feature_ids": [],
    })
    screen_path.parent.mkdir(parents=True, exist_ok=True)
    screen_path.write_text(json.dumps(screen, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    state["tasks"]["screen:round_001"] = {"agent": "screen", "selected_attempt": "attempt_001", "attempts": [{"attempt_id": "attempt_001", "attempt_dir": "attempts/screen_round_001/attempt_001", "output_file": screen_rel, "artifact_files": [], "status": "completed"}]}
    state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return root, search_path, screen_path


def epo_fallback_fixture(root, result_ids):
    root, search_path, screen_path = m4_fixture(root, identity_case=True)
    root = Path(root)
    state_path = root / "workflow_state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    search = json.loads(search_path.read_text(encoding="utf-8"))
    probes = []
    for call in search["patsnap_calls"]:
        if call["role"] != "probe":
            continue
        probes.append(call)
        evidence_path = root / call["evidence_file"]
        evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
        body = json.loads(evidence["response"]["body"])
        body["data"]["total_search_result_count"] = 0
        evidence["response"]["body"] = json.dumps(body, separators=(",", ":"))
        evidence["call_receipt"] = VALIDATOR._v3_receipt(evidence["request"], evidence["response"], evidence["recorded_at"])
        evidence_path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    old = valid_search_result()
    epo_queries = old["search_queries"]["epo"]
    raw_relative = "attempts/search_round_001/attempt_001/evidence/epo_q_1.json"
    accepted_query = epo_queries[0]
    original_cql = accepted_query["cql"]
    normalized_cql = f'{original_cql} AND pd within "19000101 20240131"'
    raw_total = len(result_ids) if len(result_ids) >= 80 else len(result_ids) + 1
    raw_output = write_epo_search_output(
        root / raw_relative,
        result_ids,
        total_results=raw_total,
        keywords=original_cql,
        normalized_query=normalized_cql,
        cutoff="20240201",
        max_results=80,
    )
    for index, query in enumerate(epo_queries, start=1):
        query["query_id"] = raw_output["query_id"] if index == 1 else f"epo_q_{index}"
        query["accepted"] = index == 1
        query["total_results"] = raw_total if index == 1 else 0
        if index == 1:
            query["original_keywords"] = original_cql
            query["cql"] = normalized_cql
            query["cutoff"] = "20240201"
            query["max_results"] = 80
            query["log_file"] = raw_relative
            query["raw_sha256"] = hashlib.sha256((root / raw_relative).read_bytes()).hexdigest()
        else:
            query.pop("log_file", None)

    search["patsnap_calls"] = probes
    search.pop("enrichment_manifest", None)
    search["fallback_reason"] = "patsnap_bilingual_no_accepted"
    search["fallback_source_files"] = [call["evidence_file"] for call in probes]
    search["search_queries"], search["query_diversity"] = old["search_queries"], old["query_diversity"]
    search["query_diagnostics"] = {
        "attempted_tracks": ["functional_chain_track", "machine_translation_track", "native_expression_track"],
        "accepted_tracks": ["machine_translation_track"],
        "claim_scope_recall_query_present": False,
        "narrowing_terms_required_by_all_accepted_queries": [],
    }
    search_path.write_text(json.dumps(search, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    state["tasks"]["search:round_001"]["attempts"][0]["artifact_files"].append(raw_relative)
    state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    screen = json.loads(screen_path.read_text(encoding="utf-8"))
    screen.pop("enriched_candidate_log", None)
    screen["input_search"]["sha256"] = hashlib.sha256(search_path.read_bytes()).hexdigest()
    screen["candidate_rankings"] = [
        {
            "provider": "epo",
            "query_id": raw_output["query_id"],
            "candidate_key": result_id,
            "rank": index,
            "evidence_file": raw_relative,
        }
        for index, result_id in enumerate(result_ids, start=1)
    ]
    screen.update(screen_business(result_ids))
    screen["coverage_observations"].update({
        "machine_translation_track_attempted": True,
        "machine_translation_track_accepted": True,
        "native_expression_track_attempted": True,
        "native_expression_track_accepted": False,
        "functional_chain_track_attempted": True,
        "functional_chain_track_accepted": False,
        "claim_scope_recall_query_present": False,
        "narrowing_terms_required_by_all_accepted_queries": [],
        "covered_feature_ids": ["F1"],
        "unsearched_essential_feature_ids": [],
        "gap_features_for_search": [],
        "ungrounded_covered_feature_ids": [],
    })
    screen_path.write_text(json.dumps(screen, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return root, search_path, screen_path, raw_relative

def claim_only_feature(feature_cn=None, claim_quote=None):
    text = claim_task_info()["claims"][0]["text"]
    first = text.split("；", 1)[0]
    second = text.split("；", 1)[1]
    features = [
        {
            "id": "F3",
            "source_claim": 1,
            "source_claim_type": "independent",
            "source_claim_category": "method",
            "claim_quote": first,
            "feature_cn": first,
            "claim_anchor": {"start": 0, "end": len(first)},
            "feature_en": "steganographic encoding analysis",
            "feature_native_en": "steganographic encoding analysis",
            "synonyms_cn": ["隐写分析", "编码隐写分析"],
            "key_terms_cn": ["隐写编码", "编码分析"],
            "synonyms_en": ["steganography analysis"],
            "translation_variants_en": ["secret embedding analysis", "encoding hiding analysis"],
            "key_terms_en": ["steganograph*", "encod*"],
            "is_essential": True,
        },
        {
            "id": "F4",
            "source_claim": 1,
            "source_claim_type": "independent",
            "source_claim_category": "method",
            "claim_quote": second,
            "feature_cn": second,
            "claim_anchor": {"start": len(first) + 1, "end": len(text)},
            "feature_en": "encoding optimization",
            "feature_native_en": "encoding optimization",
            "synonyms_cn": ["编码优化", "优化编码"],
            "key_terms_cn": ["编码优化", "优化编码"],
            "synonyms_en": ["coding optimization"],
            "translation_variants_en": ["code optimization", "encoding improvement"],
            "key_terms_en": ["encod*", "optim*"],
            "is_essential": True,
        },
    ]
    if feature_cn is not None:
        features[0]["feature_cn"] = feature_cn
    if claim_quote is not None:
        features[0]["claim_quote"] = claim_quote
    return {
        "retrieval_contract_version": 3,
        "feature_scope": "claim_only",
        "task_id": "CN123A",
        "task_key": "feature",
        "attempt_id": "attempt_001",
        "publication_number": "CN123A",
        "task_info_file": "task_info.json",
        "task_info_sha256": "0" * 64,
        "claims_sha256": VALIDATOR.sha256_json(claim_task_info()["claims"]),
        "atomic_features": features,
        "claim_feature_sets": [{
            "claim_number": 1,
            "own_feature_ids": ["F3", "F4"],
            "inherited_feature_ids": [],
            "necessary_feature_ids": ["F3", "F4"],
        }],
    }


def claim_task_info():
    return {"task_id": "CN123A", "publication_number": "CN123A", "claims": [{
        "claim_number": 1,
        "type": "independent",
        "category": "method",
        "text": "步骤3、隐写编码分析包括：确定任意的待嵌入秘密信息是否均能成功嵌入；步骤4、编码优化",
    }]}


class RetrievalContractValidationTest(unittest.TestCase):
    def test_codex_static_contract(self):
        self.assertEqual(VALIDATOR.validate_contract(), [])

    def test_reply_contract_distinguishes_material_round_from_next_target_round(self):
        root = SCRIPT.parents[1]
        reply_reference = (
            root / ".agents/skills/patent-workflow/references/reply-office-action.md"
        ).read_text(encoding="utf-8")
        case_reference = (
            root / ".agents/skills/fetch-document/references/case-document.md"
        ).read_text(encoding="utf-8")
        coordinator = (root / ".codex/agents/coordinator.toml").read_text(encoding="utf-8")
        readme = (root / "README.md").read_text(encoding="utf-8")
        combined = "\n".join((reply_reference, case_reference, coordinator, readme))

        self.assertIn("notice_round` 表示已有前次 OA 的材料轮次", reply_reference)
        self.assertIn("目标辅助轮次是下一轮", reply_reference)
        self.assertIn("oa_01_reply", case_reference)
        self.assertIn("目标辅助轮次是下一轮", reply_reference)
        self.assertIn("只请求缺失或不合格角色的精确补件", reply_reference)
        self.assertNotIn("N > 1", combined)
        self.assertNotIn("第一通通知书没有前次申请人答复", combined)
        self.assertNotIn("三份参考 PDF 只能", combined)

    def test_codex_agents_use_task_local_native_io_language(self):
        root = SCRIPT.parents[1]
        active_files = [
            *sorted((root / ".codex/agents").glob("*.toml")),
            *(root / ".agents/skills").rglob("*.md"),
        ]
        active_text = "\n".join(path.read_text(encoding="utf-8") for path in active_files)
        for forbidden in (
            "Codex Read",
            "Codex Write",
            "read(file_path=",
            "write(file_path=",
            "task-notification",
            "{project_path}",
            "workspace/{publication_number}",
            "Bash",
        ):
            self.assertNotIn(forbidden, active_text, forbidden)

    def test_coordinator_reconciles_cancelled_search_before_retry(self):
        """The v7 coordinator routes recovery by executor mode and the exact live runtime."""
        root = SCRIPT.parents[1]
        recovery = (root / ".agents/skills/patent-workflow/references/attempt-recovery.md").read_text(encoding="utf-8")
        actions = (root / ".agents/skills/patent-workflow/references/coordinator-actions-v7.md").read_text(encoding="utf-8")
        coordinator = (root / ".codex/agents/coordinator.toml").read_text(encoding="utf-8")
        self.assertIn("Contract 7 executor-aware recovery", recovery)
        self.assertIn("An interrupted local-coordinator attempt has no native session to resume", recovery)
        self.assertIn("original session is confirmed able to continue", recovery)
        self.assertIn("contract-6 execution paths", recovery)
        self.assertIn("coordinator_action.py", actions)
        self.assertIn("references/attempt-recovery.md", (root / ".agents/skills/patent-workflow/SKILL.md").read_text(encoding="utf-8"))

    def test_search_uses_codex_mcp_tool_names(self):
        text = (SCRIPT.parents[1] / ".codex/agents/search.toml").read_text(encoding="utf-8")
        self.assertFalse(text.startswith("---\n"))
        for tool in VALIDATOR.REQUIRED_MCP_TOOLS["search"]:
            self.assertIn(tool, text)
        self.assertIn("mcp__", text)

    def test_search_prompt_has_v4_route_and_readonly_history(self):
        search = (SCRIPT.parents[1] / ".codex/agents/search.toml").read_text(encoding="utf-8")
        screen = (SCRIPT.parents[1] / ".codex/agents/screen.toml").read_text(encoding="utf-8")
        self.assertIn("EPO v4 gap", search)
        self.assertIn("retrieval_contract_version: 4", search)
        self.assertIn("Contract-7 routing boundary", (SCRIPT.parents[1] / ".agents/skills/patent-workflow/references/patent-rounds.md").read_text(encoding="utf-8"))
        self.assertIn("历史 PatSnap 结果（只读兼容）", search)
        self.assertIn("不得调用、编译、配置、重放", search)
        self.assertIn("issue `mcp__epo__search_patents` calls serially", search)
        self.assertIn("multi_tool_use.parallel", search)
        self.assertIn("placeholder `exec_command`", search)
        self.assertIn("invalid arguments: EOF", search)
        self.assertNotIn("mcp__patsnap-search-mcp__search_patents", search)
        self.assertNotIn("compile-patsnap-suite", search)
        self.assertNotIn("--patsnap-query", search)
        self.assertNotIn("P002_CALL_CAP_REACHED", search)
        self.assertNotIn("P002 中文+英文完成", search)
        self.assertIn("current_patent_gap_round_id", screen)

    def test_search_prompt_uses_current_gap_purposes_and_raw_cql_binding(self):
        search = (SCRIPT.parents[1] / ".codex/agents/search.toml").read_text(encoding="utf-8")
        self.assertNotIn("target_feature_proximity", search)
        for purpose in ("gap_feature_proximity", "gap_feature_proxy", "gap_technical_relation"):
            self.assertIn(purpose, search)
        self.assertIn("逐字符复制工具实际写入 raw 的 `normalized_cql`", search)

    def test_search_v2_example_is_semantic_handoff_not_formal_result(self):
        """The v2 example must stay within the assembler-owned plan contract."""
        search = (SCRIPT.parents[1] / ".codex/agents/search.toml").read_text(encoding="utf-8")
        start = search.index("### 步骤 4：写 semantic handoff")
        block_start = search.index("```json", start) + len("```json")
        block_end = search.index("```", block_start)
        plan = json.loads(search[block_start:block_end])

        self.assertNotIn("task_key", plan)
        self.assertNotIn("attempt_id", plan)
        self.assertEqual(
            {
                "task_id", "round_id", "search_goal", "feedback_basis",
                "target_features", "base_docs", "excluded_doc_ids", "search_queries",
            },
            set(plan),
        )
        self.assertEqual(plan["feedback_basis"]["previous_d_result_files"], [])
        self.assertEqual(plan["feedback_basis"]["previous_a_result_files"], [])
        self.assertNotIn("query_id", plan["search_queries"]["epo"][0])
        self.assertNotIn("provider_calls_used", plan["search_queries"]["epo"][0])

    def test_live_gap_agents_fail_closed_on_workspace_and_epo_boundaries(self):
        root = SCRIPT.parents[1]
        search = (root / ".codex/agents/search.toml").read_text(encoding="utf-8")
        shared = (root / ".agents/skills/patent-workflow/references/agent-contract-v7.md").read_text(encoding="utf-8")
        actions = (root / ".agents/skills/patent-workflow/references/coordinator-actions-v7.md").read_text(encoding="utf-8")
        rounds = (root / ".agents/skills/patent-workflow/references/patent-rounds.md").read_text(encoding="utf-8")
        self.assertIn("绝对 `workspace_root`", search)
        self.assertIn("禁止根据 `publication_number`", search)
        self.assertIn("get_patent_abstracts", search)
        self.assertNotIn("mcp__patsnap-search-mcp__search_patents", search)
        self.assertNotIn("patsnap_p002_call_cap", search)
        self.assertIn("current_patent_gap_round_id", rounds)
        self.assertIn("accept", actions)
        self.assertIn("state transactions", actions)
        self.assertIn("immutable evidence path, hash", shared)

    def test_selected_gap_version_contract_is_v4_with_historical_compatibility(self):
        root = SCRIPT.parents[1]
        search = (root / ".codex/agents/search.toml").read_text(encoding="utf-8")
        screen = (root / ".codex/agents/screen.toml").read_text(encoding="utf-8")
        rounds = (root / ".agents/skills/patent-workflow/references/patent-rounds.md").read_text(encoding="utf-8")
        self.assertIn("EPO v4 gap", search)
        self.assertIn("当前 selected patent-gap 使用上面的 Search v4", search)
        self.assertIn("历史 PatSnap v3/P002 attempt", search)
        self.assertIn("历史 PatSnap v3/P002 attempt 仅供既有结果的 validator 做只读验证", search)
        self.assertNotIn("当前 contract-5 selected gap（PatSnap accepted 或 EPO fallback）输出 v3", search)
        self.assertNotIn("真实 PatSnap fallback 或历史未 selected gap 的新 attempt 输出 `retrieval_contract_version: 2`", search)
        self.assertIn("current_patent_gap_round_id", screen)
        self.assertIn("current_patent_gap_round_id", rounds)
        self.assertIn("当前 direct EPO entry 必须是", rounds)
        self.assertIn("marker4 为 v4", rounds)
        self.assertNotIn("当前 contract-5 selected gap patent `search` 必须为 `retrieval_contract_version: 3`；历史未 selected 的 Search v2 保持 immutable 兼容，Screen 仍为 v2", rounds)
        self.assertIn("unique `candidate_key`", screen)

    def test_screen_is_valid_round_has_one_business_definition(self):
        root = SCRIPT.parents[1]
        screen = (root / ".codex/agents/screen.toml").read_text(encoding="utf-8")
        rounds = (root / ".agents/skills/patent-workflow/references/patent-rounds.md").read_text(encoding="utf-8")
        self.assertIn("has_actionable_candidates` 才由 `high_relevance`", screen)
        self.assertNotIn("is_valid_round: true` 要求至少一条 accepted 查询", screen)
        self.assertNotIn("candidate_rankings` 完整时，`is_valid_round` 必须为 `true`", screen)
        self.assertIn("历史 artifact 可读不等于当前覆盖完成", rounds)

    def test_epo_v3_prompt_names_tool_owned_search_output_contract(self):
        search = (SCRIPT.parents[1] / ".codex/agents/search.toml").read_text(encoding="utf-8")
        for field in (
            "evidence_schema_version",
            '"original_keywords"',
            '"normalized_cql"',
            '"cutoff"',
            '"max_results"',
            '"output_path"',
            '"raw_sha256"',
            '"query_id"',
            '"total_results"',
            '"range"',
            '"rank"',
        ):
            self.assertIn(field, search)
        self.assertIn("EPO v3 SearchOutput", search)

    def test_no_stale_m4_prompt_contract_across_codex_files(self):
        root = SCRIPT.parents[1]
        files = [
            root / "AGENTS.md",
            *(root / ".agents/skills").rglob("*.md"),
            *(root / ".codex/agents").glob("*.toml"),
        ]
        text = "\n".join(path.read_text(encoding="utf-8") for path in files if path.is_file())
        for stale in (
            "gap 的 PatSnap 主路径优先且不调用 EPO",
            "gap 的 PatSnap 主路径优先，不调用 AMiner",
            "真实 PatSnap fallback 或历史未 selected gap 的新 attempt 输出 `retrieval_contract_version: 2`",
            "Screen 保持 v2",
        ):
            self.assertNotIn(stale, text)

    def test_fetch_prompt_remains_free_of_patsnap(self):
        self.assertNotIn("patsnap", (SCRIPT.parents[1] / ".codex/agents/fetch.toml").read_text(encoding="utf-8").casefold())

    def test_python_tacd_scanner_matches_go_cases(self):
        for query, valid in GO_SCANNER_CASES:
            with self.subTest(query=query):
                self.assertEqual(bool(VALIDATOR._v3_tacd_text(query)), valid)

    def test_feature_requires_machine_translation_variants(self):
        errors = []
        result = valid_feature_result(version=2)
        result["atomic_features"][0]["translation_variants_en"] = ["one"]
        VALIDATOR.validate_feature_result(Path("feature.json"), result, errors)
        self.assertTrue(any("requires 2-5 translation_variants_en" in error for error in errors))

    def test_v3_feature_requires_synonyms_cn(self):
        for synonyms in (None, []):
            with self.subTest(synonyms=synonyms):
                result = valid_feature_result()
                if synonyms is None:
                    result["atomic_features"][0].pop("synonyms_cn")
                else:
                    result["atomic_features"][0]["synonyms_cn"] = synonyms
                errors = []
                VALIDATOR.validate_feature_result(Path("feature.json"), result, errors, valid_task_info())
                self.assertTrue(any("synonyms_cn" in error for error in errors))

    def test_v3_feature_requires_two_to_four_chinese_key_terms(self):
        for key_terms in (["数据"], ["数据", "日志", "聚合", "参数", "关系"]):
            with self.subTest(key_terms=key_terms):
                result = valid_feature_result()
                result["atomic_features"][0]["key_terms_cn"] = key_terms
                errors = []
                VALIDATOR.validate_feature_result(Path("feature.json"), result, errors, valid_task_info())
                self.assertTrue(any("2-4 non-empty Chinese key_terms_cn" in error for error in errors))

    def test_v3_feature_accepts_valid_chinese_material(self):
        errors = []
        VALIDATOR.validate_feature_result(Path("feature.json"), valid_feature_result(), errors, valid_task_info())
        self.assertEqual(errors, [])

    def test_v3_feature_accepts_clean_technical_forms(self):
        result = valid_feature_result()
        result["atomic_features"][0].update({
            "synonyms_cn": ["5G通信", "第五代通信"],
            "key_terms_cn": ["温度/压力传感器", "锂离子电池-热管理"],
        })
        errors = []
        VALIDATOR.validate_feature_result(Path("feature.json"), result, errors, valid_task_info())
        self.assertEqual(errors, [])

    def test_v3_feature_retrieval_priority_is_optional_for_legacy_but_pairwise_when_present(self):
        result = valid_feature_result()
        errors = []
        VALIDATOR.validate_feature_result(Path("feature.json"), result, errors, valid_task_info())
        self.assertEqual(errors, [])

        result["atomic_features"][0].update({
            "retrieval_priority": 1,
            "retrieval_reason": "claims-internal route-distinguishing action",
        })
        errors = []
        VALIDATOR.validate_feature_result(Path("feature.json"), result, errors, valid_task_info())
        self.assertEqual(errors, [])

        result["atomic_features"][0].pop("retrieval_reason")
        errors = []
        VALIDATOR.validate_feature_result(Path("feature.json"), result, errors, valid_task_info())
        self.assertTrue(any("retrieval_priority and retrieval_reason" in error for error in errors))

        result["atomic_features"][0]["retrieval_reason"] = "claims-internal route-distinguishing action"
        result["atomic_features"][0]["retrieval_priority"] = 4
        errors = []
        VALIDATOR.validate_feature_result(Path("feature.json"), result, errors, valid_task_info())
        self.assertTrue(any("retrieval_priority must be integer 1, 2, or 3" in error for error in errors))

    def test_v3_feature_retrieval_priority_rejects_partial_annotation(self):
        result = claim_only_feature()
        result["atomic_features"][0].update({
            "retrieval_priority": 1,
            "retrieval_reason": "claims-internal route-distinguishing action",
        })
        errors = []
        VALIDATOR.validate_feature_result(Path("feature.json"), result, errors, claim_task_info())
        self.assertTrue(any("all v3 atomic features" in error for error in errors))

    def test_v3_feature_accepts_valid_retrieval_role_hint(self):
        for role_hint in ("semantic", "carrier_candidate"):
            with self.subTest(role_hint=role_hint):
                result = valid_feature_result()
                result["atomic_features"][0]["retrieval_role_hint"] = role_hint
                errors = []
                VALIDATOR.validate_feature_result(Path("feature.json"), result, errors, valid_task_info())
                self.assertEqual(errors, [])

    def test_v3_feature_rejects_invalid_retrieval_role_hint(self):
        for role_hint in ("", "other", None, 1, [], {"role": "semantic"}):
            with self.subTest(role_hint=role_hint):
                result = valid_feature_result()
                result["atomic_features"][0]["retrieval_role_hint"] = role_hint
                errors = []
                VALIDATOR.validate_feature_result(Path("feature.json"), result, errors, valid_task_info())
                self.assertTrue(any("retrieval_role_hint must be one of semantic or carrier_candidate" in error for error in errors))

    def test_v2_feature_keeps_old_rules(self):
        errors = []
        VALIDATOR.validate_feature_result(Path("feature.json"), valid_feature_result(version=2), errors)
        self.assertEqual(errors, [])

    def test_claim_only_feature_accepts_exact_claim_quote(self):
        errors = []
        VALIDATOR.validate_feature_result(
            Path("feature.json"), claim_only_feature(), errors, claim_task_info()
        )
        self.assertEqual(errors, [])

    def test_claim_coverage_ignores_english_dependency_prefix(self):
        for claim, own_text in (
            ("The method according to claim 1, wherein an added step", "an added step"),
            ("The method of claim 4, wherein an added step", "an added step"),
            ("The method according to claim 4 or 5, characterized in that an added step", "an added step"),
        ):
            with self.subTest(claim=claim):
                self.assertEqual(
                    VALIDATOR.claim_coverage_signature(claim),
                    VALIDATOR.claim_coverage_signature(own_text),
                )

    def test_claim_coverage_ignores_chinese_dependent_preamble_only(self):
        claim = "根据权利要求1所述的方法，其特征在于，新增技术正文"
        self.assertEqual(
            VALIDATOR.claim_coverage_signature(claim),
            VALIDATOR.claim_coverage_signature("新增技术正文"),
        )
        self.assertEqual(
            VALIDATOR.claim_coverage_signature("根据权利要求1所述的一种方法，其特征在于，新增技术正文"),
            VALIDATOR.claim_coverage_signature("新增技术正文"),
        )
        for word in ("包括", "包含", "至少", "用于", "响应于"):
            with self.subTest(word=word):
                self.assertNotEqual(
                    VALIDATOR.claim_coverage_signature(f"根据权利要求1所述的方法，其特征在于，{word}新增技术正文"),
                    VALIDATOR.claim_coverage_signature("新增技术正文"),
                )

    def test_claim_only_feature_accepts_dependent_anchor_without_preamble(self):
        prefix = "根据权利要求1所述的方法，其特征在于，"
        task_info = {
            "task_id": "CN123A",
            "publication_number": "CN123A",
            "claims": [
                {
                    "claim_number": 1,
                    "type": "independent",
                    "category": "method",
                    "text": "基础步骤",
                },
                {
                    "claim_number": 2,
                    "type": "dependent",
                    "category": "method",
                    "depends_on": [1],
                    "text": prefix + "新增技术正文",
                },
            ],
        }
        result = valid_feature_result(task_info=task_info)
        result["atomic_features"][0].update({
            "claim_quote": "基础步骤",
            "feature_cn": "基础步骤",
            "claim_anchor": {"start": 0, "end": len("基础步骤")},
        })
        dependent = dict(result["atomic_features"][0])
        dependent.update({
            "id": "F2",
            "source_claim": 2,
            "source_claim_type": "dependent",
            "claim_quote": "新增技术正文",
            "feature_cn": "新增技术正文",
            "claim_anchor": {"start": len(prefix), "end": len(prefix) + len("新增技术正文")},
        })
        result["atomic_features"].append(dependent)
        result["claims_sha256"] = VALIDATOR.sha256_json(task_info["claims"])
        result["claim_feature_sets"] = [
            {
                "claim_number": 1,
                "own_feature_ids": ["F1"],
                "inherited_feature_ids": [],
                "necessary_feature_ids": ["F1"],
            },
            {
                "claim_number": 2,
                "own_feature_ids": ["F2"],
                "inherited_feature_ids": ["F1"],
                "necessary_feature_ids": ["F2", "F1"],
            },
        ]
        errors = []
        VALIDATOR.validate_feature_result(Path("feature.json"), result, errors, task_info)
        self.assertEqual(errors, [])

    def test_claim_only_feature_rejects_specification_expansion(self):
        errors = []
        VALIDATOR.validate_feature_result(
            Path("feature.json"),
            claim_only_feature("通过同义词替换填补缺失的编码状态"),
            errors,
            claim_task_info(),
        )
        self.assertTrue(any("feature_cn must equal claim_quote" in error for error in errors))

    def test_claim_only_feature_requires_task_info_claims(self):
        errors = []
        VALIDATOR.validate_feature_result(Path("feature.json"), claim_only_feature(), errors)
        self.assertTrue(any("task_info.claims must be a non-empty array" in error for error in errors))

    def test_claim_only_feature_rejects_retrieval_field_as_legal_injection(self):
        result = claim_only_feature()
        result["atomic_features"][0]["technical_problem"] = "同义词替换填补缺失状态"
        errors = []
        VALIDATOR.validate_feature_result(Path("feature.json"), result, errors, claim_task_info())
        self.assertTrue(any("unsupported fields" in error for error in errors))

    def test_claim_only_feature_requires_complete_multi_feature_coverage(self):
        result = claim_only_feature()
        result["atomic_features"].pop()
        result["claim_feature_sets"][0]["own_feature_ids"] = ["F3"]
        result["claim_feature_sets"][0]["necessary_feature_ids"] = ["F3"]
        errors = []
        VALIDATOR.validate_feature_result(Path("feature.json"), result, errors, claim_task_info())
        self.assertTrue(any("complete claim text" in error for error in errors))

    def test_claim_only_feature_allows_single_atomic_feature(self):
        task_info = {"task_id": "CN123A", "publication_number": "CN123A", "claims": [{
            "claim_number": 1, "type": "independent", "category": "method", "text": "执行编码优化"
        }]}
        result = claim_only_feature()
        result["claims_sha256"] = VALIDATOR.sha256_json(task_info["claims"])
        result["atomic_features"] = [dict(result["atomic_features"][1], claim_quote="执行编码优化", feature_cn="执行编码优化", claim_anchor={"start": 0, "end": 6})]
        result["claim_feature_sets"] = [{
            "claim_number": 1, "own_feature_ids": ["F4"], "inherited_feature_ids": [], "necessary_feature_ids": ["F4"]
        }]
        errors = []
        VALIDATOR.validate_feature_result(Path("feature.json"), result, errors, task_info)
        self.assertEqual(errors, [])

    def test_dependent_own_feature_cannot_be_marked_nonessential(self):
        task_info = claim_task_info()
        task_info["claims"].append({
            "claim_number": 2,
            "type": "dependent",
            "category": "method",
            "depends_on": [1],
            "text": "根据权利要求1所述的方法，其特征在于：附加步骤",
        })
        result = claim_only_feature()
        dependent = {
            "id": "F5",
            "source_claim": 2,
            "source_claim_type": "dependent",
            "source_claim_category": "method",
            "claim_quote": task_info["claims"][1]["text"],
            "feature_cn": task_info["claims"][1]["text"],
            "claim_anchor": {"start": 0, "end": len(task_info["claims"][1]["text"])},
            "feature_en": "additional step",
            "feature_native_en": "additional step",
            "synonyms_en": ["extra operation"],
            "translation_variants_en": ["additional procedure", "added step"],
            "key_terms_en": ["addit*", "step*"],
            "is_essential": False,
        }
        result["atomic_features"].append(dependent)
        result["claims_sha256"] = VALIDATOR.sha256_json(task_info["claims"])
        result["claim_feature_sets"] = [
            result["claim_feature_sets"][0],
            {
                "claim_number": 2,
                "own_feature_ids": ["F5"],
                "inherited_feature_ids": ["F3", "F4"],
                "necessary_feature_ids": ["F5", "F3", "F4"],
            },
        ]
        errors = []
        VALIDATOR.validate_feature_result(Path("feature.json"), result, errors, task_info)
        self.assertTrue(any("must be essential" in error for error in errors))

    def test_search_accepts_distinct_machine_native_and_functional_tracks(self):
        errors = []
        VALIDATOR.validate_search_result(Path("search.json"), valid_search_result(), errors)
        self.assertEqual(errors, [])

    def test_search_accepts_declared_terms_covered_by_cql_wildcards(self):
        result = valid_search_result()
        query = result["search_queries"]["epo"][2]
        query["term_groups"][0]["terms"] = ["generating", "interface"]
        query["cql"] = "ta=generat* AND ta=interfac*"
        errors = []
        VALIDATOR.validate_search_result(Path("search.json"), result, errors)
        self.assertEqual(errors, [])

    def test_v2_search_draft_uses_v2_validator(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            attempt_dir = root / "attempts/search_round_001/attempt_001"
            attempt_dir.mkdir(parents=True)
            draft_path = attempt_dir / "result.preflight.json"
            result = valid_search_result()
            result.update(task_key="search:round_001", attempt_id="attempt_001", round_id="round_001")
            draft_path.write_text(json.dumps(result), encoding="utf-8")
            state = {"tasks": {"search:round_001": {"agent": "search", "attempts": [{
                "attempt_id": "attempt_001",
                "attempt_dir": "attempts/search_round_001/attempt_001",
                "status": "running",
            }]}}}
            (root / "workflow_state.json").write_text(json.dumps(state), encoding="utf-8")
            self.assertEqual(VALIDATOR.validate_search_attempt_draft(root, draft_path), [])

            result["search_queries"]["epo"][1]["term_groups"][0]["source"] = "F1/F2.feature_native_en+synonyms_en"
            draft_path.write_text(json.dumps(result), encoding="utf-8")
            errors = VALIDATOR.validate_search_attempt_draft(root, draft_path)
            self.assertTrue(any("native track term_groups" in error for error in errors))

    def test_bounded_v2_novelty_draft_binds_each_query_to_raw_window(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        canonical_v3_fixture(root, search_selected=None)
        draft_path = root / "attempts/search_round_001/attempt_001/result.preflight.json"
        result = valid_search_result()
        result.update(
            task_key="search:round_001",
            attempt_id="attempt_001",
            round_id="round_001",
            retrieval_contract_version=2,
            search_goal="novelty_search",
            prior_art_cutoff_date="20240201",
            api_calls={"epo_search": 3},
            epo_candidate_policy="bounded_window_v1",
            query_diagnostics={
                "truncated_query_ids": [],
                "truncated": False,
            },
        )
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["rounds"]["round_001"].update(
            search_goal="novelty_search",
            epo_candidate_policy="bounded_window_v1",
        )
        attempt = state["tasks"]["search:round_001"]["attempts"][0]
        attempt.update(status="running", epo_candidate_policy="bounded_window_v1", artifact_files=[])
        evidence_dir = root / "attempts/search_round_001/attempt_001/evidence"
        truncated_ids = []
        for index, query in enumerate(result["search_queries"]["epo"], start=1):
            ids = [f"EP{index}A1"] if index != 2 else []
            total = 109 if ids else 0
            path = evidence_dir / f"bounded-v2-{index}.json"
            raw = write_epo_search_output(
                path,
                ids,
                total_results=total,
                keywords=query["cql"],
                normalized_query=query["cql"],
                cutoff="20240201",
                max_results=20,
            )
            relative = str(path.relative_to(root))
            attempt["artifact_files"].append(relative)
            query.update({
                "query_id": raw["query_id"],
                "original_keywords": query["cql"],
                "cutoff": "20240201",
                "max_results": 20,
                "total_results": total,
                "log_file": relative,
                "raw_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                "returned_results": len(ids),
                "truncated": bool(ids),
                "accepted": bool(ids),
                "outcome": "accepted" if ids else "zero_results",
            })
            if ids:
                truncated_ids.append(raw["query_id"])
        result["query_diagnostics"] = {
            "truncated_query_ids": sorted(truncated_ids),
            "truncated": True,
        }
        state["tasks"]["search:round_001"]["attempts"][0] = attempt
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        draft_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertEqual(VALIDATOR.validate_search_attempt_draft(root, draft_path), [])

        selected_result_path = root / "attempts/search_round_001/attempt_001/result.json"
        selected_result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["rounds"]["round_001"]["retrieval_contract_version"] = 2
        state["tasks"]["search:round_001"].update(selected_attempt="attempt_001", status="completed")
        state["tasks"]["search:round_001"]["attempts"][0].update(status="completed")
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])

    def test_bounded_v2_rejects_window_tampering_cutoff_mismatch_and_seven_epo_calls(self):
        def bounded_v2_draft(evidence_cutoff="20240201"):
            root = Path(tempfile.mkdtemp())
            self.addCleanup(shutil.rmtree, root, ignore_errors=True)
            canonical_v3_fixture(root, search_selected=None)
            draft_path = root / "attempts/search_round_001/attempt_001/result.preflight.json"
            result = valid_search_result()
            result.update(
                task_key="search:round_001",
                attempt_id="attempt_001",
                round_id="round_001",
                retrieval_contract_version=2,
                search_goal="novelty_search",
                prior_art_cutoff_date="20240201",
                api_calls={"epo_search": 3},
                epo_candidate_policy="bounded_window_v1",
                query_diagnostics={"truncated_query_ids": [], "truncated": False},
            )
            state_path = root / "workflow_state.json"
            state = json.loads(state_path.read_text(encoding="utf-8"))
            state["rounds"]["round_001"].update(
                search_goal="novelty_search",
                epo_candidate_policy="bounded_window_v1",
            )
            attempt = state["tasks"]["search:round_001"]["attempts"][0]
            attempt.update(status="running", epo_candidate_policy="bounded_window_v1", artifact_files=[])
            evidence_dir = root / "attempts/search_round_001/attempt_001/evidence"
            truncated_ids = []
            for index, query in enumerate(result["search_queries"]["epo"], start=1):
                ids = [f"EP{index}A1"] if index != 2 else []
                total = 109 if ids else 0
                path = evidence_dir / f"negative-v2-{index}.json"
                raw = write_epo_search_output(
                    path,
                    ids,
                    total_results=total,
                    keywords=query["cql"],
                    normalized_query=query["cql"],
                    cutoff=evidence_cutoff,
                    max_results=20,
                )
                relative = str(path.relative_to(root))
                attempt["artifact_files"].append(relative)
                query.update({
                    "query_id": raw["query_id"],
                    "original_keywords": query["cql"],
                    "cutoff": evidence_cutoff,
                    "max_results": 20,
                    "total_results": total,
                    "log_file": relative,
                    "raw_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                    "returned_results": len(ids),
                    "truncated": bool(ids),
                    "accepted": bool(ids),
                    "outcome": "accepted" if ids else "zero_results",
                })
                if ids:
                    truncated_ids.append(raw["query_id"])
            result["query_diagnostics"] = {
                "truncated_query_ids": sorted(truncated_ids),
                "truncated": True,
            }
            state["tasks"]["search:round_001"]["attempts"][0] = attempt
            state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            draft_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            return root, draft_path, result

        with self.subTest(reason="query and raw cutoff differ from state"):
            root, draft_path, _result = bounded_v2_draft(evidence_cutoff="20240131")
            errors = VALIDATOR.validate_search_attempt_draft(root, draft_path)
            self.assertTrue(any("cutoff" in error.casefold() for error in errors), errors)

        for field in ("returned_results", "truncated"):
            with self.subTest(reason=f"tampered {field}"):
                root, draft_path, result = bounded_v2_draft()
                query = result["search_queries"]["epo"][0]
                query[field] = query[field] + 1 if field == "returned_results" else not query[field]
                draft_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                errors = VALIDATOR.validate_search_attempt_draft(root, draft_path)
                self.assertTrue(any(field in error for error in errors), errors)

        with self.subTest(reason="seven EPO calls"):
            root, draft_path, result = bounded_v2_draft()
            result["search_queries"]["epo"].extend(
                dict(result["search_queries"]["epo"][0]) for _ in range(4)
            )
            result["api_calls"]["epo_search"] = 7
            draft_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            errors = VALIDATOR.validate_search_attempt_draft(root, draft_path)
            self.assertTrue(any("call budget cannot exceed 6 calls" in error for error in errors), errors)

    def test_patsnap_relation_can_contribute_machine_or_native_and_functional(self):
        features = {
            "F1": {"translation_variants_en": ["data aggregation"], "feature_native_en": "data aggregation", "synonyms_en": ["data summarization"]},
            "F2": {"translation_variants_en": ["signal filtering"], "feature_native_en": "signal filtering", "synonyms_en": ["signal filtering"]},
        }

        def relation(expression, sources, text):
            return {
                "query_id": "relation",
                "scope": {"gap_route_id": "route", "language": "en", "purpose": "gap_technical_relation", "target_feature_ids": ["F1", "F2"]},
                "query_text": text,
                "expression_source": expression,
                "term_groups": [
                    {"target_feature_id": "F1", "terms": ["data aggregation"], "source": f"F1.{sources[0]}"},
                    {"target_feature_id": "F2", "terms": ["signal filtering"], "source": f"F2.{sources[1]}"},
                ],
            }

        for expression, sources, expected in (
            ("translation_variants_en", ("translation_variants_en", "translation_variants_en"), {"machine_translation_track", "functional_chain_track"}),
            ("feature_native_en+synonyms_en", ("feature_native_en", "synonyms_en"), {"native_expression_track", "functional_chain_track"}),
        ):
            with self.subTest(expression=expression):
                query = relation(expression, sources, "TACD:(data W/2 aggregation SENTENCE signal W/2 filtering)")
                errors = []
                parsed = VALIDATOR._v3_validate_query(Path("search.json"), query, features, "route", {"F1", "F2"}, errors)
                self.assertEqual(errors, [])
                self.assertEqual(VALIDATOR._m4_patsnap_tracks(parsed), expected)

        single_native = relation("feature_native_en", ("feature_native_en", "feature_native_en"), "TACD:(data W/2 aggregation SENTENCE signal W/2 filtering)")
        errors = []
        parsed = VALIDATOR._v3_validate_query(Path("search.json"), single_native, features, "route", {"F1", "F2"}, errors)
        self.assertEqual(errors, [])
        self.assertEqual(VALIDATOR._m4_patsnap_tracks(parsed), {"native_expression_track", "functional_chain_track"})

        for text in (
            "TACD:(SENTENCE data W/2 aggregation signal W/2 filtering)",
            "TACD:(data W/2 aggregation SENTENCE signal filtering)",
        ):
            with self.subTest(text=text):
                query = relation("translation_variants_en", ("translation_variants_en", "translation_variants_en"), text)
                errors = []
                VALIDATOR._v3_validate_query(Path("search.json"), query, features, "route", {"F1", "F2"}, errors)
                self.assertTrue(errors)

    def test_sen_count_and_placement_are_exact(self):
        features = {
            "F1": {"translation_variants_en": ["data aggregation"]},
            "F2": {"translation_variants_en": ["signal filtering"]},
            "F3": {"translation_variants_en": ["packet routing"]},
        }

        def relation(targets, text):
            terms = {"F1": "data aggregation", "F2": "signal filtering", "F3": "packet routing"}
            return {
                "query_id": "exact-sen",
                "scope": {"gap_route_id": "route", "language": "en", "purpose": "gap_technical_relation", "target_feature_ids": targets},
                "query_text": text,
                "expression_source": "translation_variants_en",
                "term_groups": [
                    {"target_feature_id": target, "terms": [terms[target]], "source": f"{target}.translation_variants_en"}
                    for target in targets
                ],
            }

        valid_two = relation(["F1", "F2"], "TACD:(data W/2 aggregation SENTENCE signal W/2 filtering)")
        valid_three = relation(["F1", "F2", "F3"], "TACD:(data W/2 aggregation SENTENCE signal W/2 filtering SENTENCE packet W/2 routing)")
        for query, targets in ((valid_two, {"F1", "F2"}), (valid_three, {"F1", "F2", "F3"})):
            errors = []
            VALIDATOR._v3_validate_query(Path("search.json"), query, features, "route", targets, errors)
            self.assertEqual(errors, [])

        invalid = (
            "TACD:(SENTENCE data W/2 aggregation SENTENCE signal W/2 filtering)",
            "TACD:(data W/2 aggregation SENTENCE signal W/2 filtering SENTENCE)",
            "TACD:(data SENTENCE aggregation SENTENCE signal W/2 filtering)",
            "TACD:(data W/2 aggregation SENTENCE signal W/2 filtering SENTENCE packet W/2 routing SENTENCE)",
        )
        for text in invalid:
            with self.subTest(text=text):
                query = relation(["F1", "F2"], text) if "packet routing" not in text else relation(["F1", "F2", "F3"], text)
                errors = []
                VALIDATOR._v3_validate_query(Path("search.json"), query, features, "route", set(query["scope"]["target_feature_ids"]), errors)
                self.assertTrue(errors)

    def test_relation_query_allows_five_targets_but_rejects_six(self):
        features = {
            f"F{index}": {"translation_variants_en": [f"term{index}"]}
            for index in range(1, 7)
        }

        def relation(targets, purpose="gap_technical_relation"):
            groups = [
                {"target_feature_id": target, "terms": [features[target]["translation_variants_en"][0]], "source": f"{target}.translation_variants_en"}
                for target in targets
            ]
            text = "TACD:(" + " $SEN ".join(f"({group['terms'][0]})" for group in groups) + ")"
            return {
                "query_id": "bounded-relation",
                "scope": {"gap_route_id": "route", "language": "en", "purpose": purpose, "target_feature_ids": targets},
                "query_text": text,
                "expression_source": "translation_variants_en",
                "term_groups": groups,
            }

        for count in (4, 5):
            errors = []
            query = relation([f"F{index}" for index in range(1, count + 1)])
            VALIDATOR._v3_validate_query(Path("search.json"), query, features, "route", set(query["scope"]["target_feature_ids"]), errors)
            self.assertEqual(VALIDATOR._hard_validation_errors(errors), [])
            self.assertTrue(any("more than three semantic targets" in error for error in errors))

        errors = []
        query = relation([f"F{index}" for index in range(1, 7)])
        VALIDATOR._v3_validate_query(Path("search.json"), query, features, "route", set(query["scope"]["target_feature_ids"]), errors)
        self.assertTrue(any("at most 5 target features" in error for error in errors))

        errors = []
        query = relation([f"F{index}" for index in range(1, 7)], purpose="gap_feature_proxy")
        VALIDATOR._v3_validate_query(Path("search.json"), query, features, "route", set(query["scope"]["target_feature_ids"]), errors)
        self.assertTrue(any("at most 5 target features" in error for error in errors))

    def test_explicit_proximity_metadata_cannot_bypass_sen_or_w2(self):
        features = {
            "F1": {
                "feature_cn": "数据聚合",
                "translation_variants_en": ["acquisition", "data aggregation proximity", "sentence embedding"],
            },
            "F2": {
                "feature_cn": "信号过滤",
                "translation_variants_en": ["signal filtering"],
            },
        }

        def query(language, targets, terms, text, exception=None):
            expression = "feature_cn" if language == "zh" else "translation_variants_en"
            result = {
                "query_id": "proximity-metadata",
                "scope": {"gap_route_id": "route", "language": language, "purpose": "gap_technical_relation", "target_feature_ids": targets},
                "query_text": text,
                "expression_source": expression,
                "term_groups": [
                    {"target_feature_id": target, "terms": [term], "source": f"{target}.{expression}"}
                    for target, term in zip(targets, terms)
                ],
            }
            if exception is not None:
                result["narrow_syntax_exception_reason"] = exception
            return result

        bypass = query(
            "en", ["F1", "F2"], ["data aggregation proximity", "signal filtering"],
            "TACD:(data aggregation proximity signal filtering)", "explicit_proximity_relation",
        )
        errors = []
        VALIDATOR._v3_validate_query(Path("search.json"), bypass, features, "route", {"F1", "F2"}, errors)
        self.assertTrue(errors)

        missing_w2 = query(
            "en", ["F1", "F2"], ["data aggregation proximity", "signal filtering"],
            "TACD:(data W/2 aggregation proximity SENTENCE signal W/2 filtering)",
        )
        errors = []
        VALIDATOR._v3_validate_query(Path("search.json"), missing_w2, features, "route", {"F1", "F2"}, errors)
        self.assertTrue(errors)

        single_sen = query("en", ["F1"], ["acquisition"], "TACD:(SENTENCE acquisition)", "explicit_proximity_relation")
        errors = []
        VALIDATOR._v3_validate_query(Path("search.json"), single_sen, features, "route", {"F1"}, errors)
        self.assertTrue(errors)

        flat_ui_dialect = query(
            "en", ["F1", "F2"], ["data aggregation proximity", "signal filtering"],
            "TACD:(data $W2 aggregation $W2 proximity $SEN signal $W2 filtering)",
        )
        errors = []
        VALIDATOR._v3_validate_query(Path("search.json"), flat_ui_dialect, features, "route", {"F1", "F2"}, errors)
        self.assertTrue(any("must be parenthesized" in error for error in errors))

        grouped_ui_dialect = query(
            "en", ["F1", "F2"], ["data aggregation proximity", "signal filtering"],
            "TACD:((data $W2 aggregation $W2 proximity) $SEN (signal $W2 filtering))",
        )
        errors = []
        VALIDATOR._v3_validate_query(Path("search.json"), grouped_ui_dialect, features, "route", {"F1", "F2"}, errors)
        self.assertEqual(errors, [])

        valid_cases = (
            query("zh", ["F1"], ["数据聚合"], "TACD:(数据聚合)"),
            query("en", ["F1"], ["acquisition"], "TACD:(acquisition)"),
            query("en", ["F1"], ["acquisition"], "TACD:(acquisition)", "explicit_proximity_relation"),
            query("en", ["F1"], ["sentence embedding"], "TACD:(sentence W/2 embedding)"),
            query("zh", ["F1", "F2"], ["数据聚合", "信号过滤"], "TACD:(数据聚合 SENTENCE 信号过滤)"),
            query("en", ["F1", "F2"], ["data aggregation proximity", "signal filtering"], "TACD:(data W/2 aggregation W/2 proximity SENTENCE signal W/2 filtering)"),
        )
        for valid in valid_cases:
            with self.subTest(text=valid["query_text"]):
                errors = []
                VALIDATOR._v3_validate_query(Path("search.json"), valid, features, "route", set(valid["scope"]["target_feature_ids"]), errors)
                self.assertEqual(errors, [])

    def test_wildcard_is_an_exact_declared_token(self):
        features = {"F1": {"translation_variants_en": ["acquisi*"]}}

        def query(term, text):
            return {
                "query_id": "wildcard",
                "scope": {"gap_route_id": "route", "language": "en", "purpose": "gap_feature_proximity", "target_feature_ids": ["F1"]},
                "query_text": text,
                "expression_source": "translation_variants_en",
                "term_groups": [{"target_feature_id": "F1", "terms": [term], "source": "F1.translation_variants_en"}],
            }

        for term, text in (("acquisi*", "TACD:(acquisi*)"),):
            errors = []
            VALIDATOR._v3_validate_query(Path("search.json"), query(term, text), features, "route", {"F1"}, errors)
            self.assertEqual(errors, [])
        for text in ("TACD:(acquisi)", "TACD:(acquisition)"):
            errors = []
            VALIDATOR._v3_validate_query(Path("search.json"), query("acquisi*", text), features, "route", {"F1"}, errors)
            self.assertTrue(errors)

        errors = []
        VALIDATOR._v3_validate_query(Path("search.json"), query("acquisition", "TACD:(acquisi*)"), {"F1": {"translation_variants_en": ["acquisition"]}}, "route", {"F1"}, errors)
        self.assertTrue(errors)

    def test_tacd_group_and_language_provenance_is_closed(self):
        features = {
            "F1": {
                "feature_cn": "数据聚合",
                "feature_native_en": "data aggregation",
                "synonyms_en": ["data summarization"],
                "translation_variants_en": ["data aggregation"],
            },
            "F2": {
                "feature_cn": "信号过滤",
                "feature_native_en": "signal filtering",
                "synonyms_en": ["signal selection"],
                "translation_variants_en": ["signal filtering"],
            },
        }

        def relation(language, text):
            if language == "zh":
                expression, sources = "feature_cn", ("feature_cn", "feature_cn")
                terms = ("数据聚合", "信号过滤")
            else:
                expression, sources = "translation_variants_en", ("translation_variants_en", "translation_variants_en")
                terms = ("data aggregation", "signal filtering")
            return {
                "query_id": f"{language}_relation",
                "scope": {"gap_route_id": "route", "language": language, "purpose": "gap_technical_relation", "target_feature_ids": ["F1", "F2"]},
                "query_text": text,
                "expression_source": expression,
                "term_groups": [
                    {"target_feature_id": "F1", "terms": [terms[0]], "source": f"F1.{sources[0]}"},
                    {"target_feature_id": "F2", "terms": [terms[1]], "source": f"F2.{sources[1]}"},
                ],
            }

        errors = []
        VALIDATOR._v3_validate_query(Path("search.json"), relation("zh", "TACD:(数据聚合 SENTENCE 信号过滤)"), features, "route", {"F1", "F2"}, errors)
        self.assertEqual(errors, [])

        for text in (
            "TACD:(SENTENCE 数据聚合 信号过滤)",
            "TACD:(data W/2 aggregation SENTENCE signal W/2 filtering 数据聚合)",
        ):
            with self.subTest(text=text):
                errors = []
                VALIDATOR._v3_validate_query(Path("search.json"), relation("zh" if "数据" in text else "en", text), features, "route", {"F1", "F2"}, errors)
                self.assertTrue(errors)

    def test_search_rejects_missing_machine_translation_track(self):
        result = valid_search_result()
        result["search_queries"]["epo"] = [
            query for query in result["search_queries"]["epo"]
            if query["purpose"] != "machine_translation_proximity"
        ]
        result["query_diversity"]["machine_translation_track_attempted"] = False
        errors = []
        VALIDATOR.validate_search_result(Path("search.json"), result, errors)
        self.assertTrue(any("missing machine_translation_proximity" in error for error in errors))

    def test_search_rejects_identical_machine_and_native_terms(self):
        result = valid_search_result()
        native_query = result["search_queries"]["epo"][1]
        native_query["term_groups"][0]["terms"] = ["blood relationship", "grammar"]
        native_query["cql"] = 'ta="blood relationship" AND ta="grammar"'
        errors = []
        VALIDATOR.validate_search_result(Path("search.json"), result, errors)
        self.assertTrue(any("identical core terms" in error for error in errors))

    def test_search_allows_overlapping_tracks_for_modern_bounded_window(self):
        result = valid_search_result()
        result["epo_candidate_policy"] = VALIDATOR.EPO_CANDIDATE_POLICY_BOUNDED_WINDOW
        native_query = result["search_queries"]["epo"][1]
        native_query["term_groups"][0]["terms"] = ["blood relationship", "grammar"]
        native_query["cql"] = 'ta="blood relationship" AND ta="grammar"'
        errors = []
        VALIDATOR.validate_search_result(Path("search.json"), result, errors)
        self.assertEqual(VALIDATOR._hard_validation_errors(errors), [], errors)
        self.assertTrue(any("identical core terms" in error for error in errors))

    def test_search_rejects_machine_track_with_native_source(self):
        result = valid_search_result()
        result["search_queries"]["epo"][0]["term_groups"][0]["source"] = "F1.synonyms_en"
        errors = []
        VALIDATOR.validate_search_result(Path("search.json"), result, errors)
        self.assertTrue(any("machine track term_groups" in error for error in errors))

    def test_search_rejects_declared_term_missing_from_cql(self):
        result = valid_search_result()
        result["search_queries"]["epo"][0]["cql"] = "ta=unrelated"
        errors = []
        VALIDATOR.validate_search_result(Path("search.json"), result, errors)
        self.assertTrue(any("does not use it in cql" in error for error in errors))

    def test_screen_requires_blocker_when_expression_track_not_accepted(self):
        result = valid_screen_result()
        result["coverage_observations"]["machine_translation_track_accepted"] = False
        errors = []
        VALIDATOR.validate_screen_result(Path("screen.json"), result, errors)
        self.assertTrue(any("requires novelty_stop_blocker=true" in error for error in errors))

    def test_screen_allows_incomplete_track_with_explicit_blocker(self):
        result = valid_screen_result()
        result["coverage_observations"]["machine_translation_track_accepted"] = False
        result["novelty_stop_blocker"] = True
        errors = []
        VALIDATOR.validate_screen_result(Path("screen.json"), result, errors)
        self.assertEqual(errors, [])

    def test_screen_requires_blocker_when_narrowing_term_monopolizes_queries(self):
        result = valid_screen_result()
        result["coverage_observations"]["claim_scope_recall_query_present"] = False
        result["coverage_observations"]["narrowing_terms_required_by_all_accepted_queries"] = ["implementation proxy"]
        errors = []
        VALIDATOR.validate_screen_result(Path("screen.json"), result, errors)
        self.assertTrue(any("requires novelty_stop_blocker=true" in error for error in errors))


class RunningRootAttemptDraftValidationTest(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tempdir.cleanup()

    @staticmethod
    def _file_bytes(root):
        return {
            str(path.relative_to(root)): path.read_bytes()
            for path in root.rglob("*")
            if path.is_file()
        }

    @staticmethod
    def _running_draft(root, task_key, input_files):
        root = Path(root)
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        task = state["tasks"][task_key]
        attempt = task["attempts"][0]
        output = root / attempt["output_file"]
        draft = output.with_name("result.preflight.json")
        draft.write_bytes(output.read_bytes())
        output.unlink()
        task.update(status="running", selected_attempt=None)
        attempt.update(status="running", input_files=list(input_files))
        state["running_tasks"] = [{
            "task_key": task_key,
            "agent": task["agent"],
            "attempt_id": attempt["attempt_id"],
            "attempt_dir": attempt["attempt_dir"],
            "output_file": attempt["output_file"],
            "input_files": list(input_files),
            "status": "running",
        }]
        state_path.write_text(json.dumps(state), encoding="utf-8")
        return draft

    def test_feature_and_screen_drafts_are_read_only_and_use_business_validators(self):
        root, _search = canonical_v3_fixture(
            tempfile.mkdtemp(dir=self.tempdir.name), feature_selected="attempt_001"
        )
        draft = self._running_draft(root, "feature:round_001", ["task_info.json"])
        before = self._file_bytes(root)
        self.assertEqual(VALIDATOR.validate_feature_attempt_draft(root, draft), [])
        self.assertEqual(self._file_bytes(root), before)

        root, search_path, _screen = m4_fixture(
            tempfile.mkdtemp(dir=self.tempdir.name), identity_case=True
        )
        draft = self._running_draft(
            root, "screen:round_001", [str(search_path.relative_to(root))]
        )
        before = self._file_bytes(root)
        self.assertEqual(VALIDATOR.validate_screen_attempt_draft(root, draft), [])
        self.assertEqual(self._file_bytes(root), before)

    def test_root_draft_rejects_identity_nested_hash_path_and_marker_drift(self):
        cases = (
            (
                "identity",
                lambda result, state: result.update(attempt_id="attempt_999"),
                "task/attempt",
            ),
            (
                "nested",
                lambda result, state: result["atomic_features"][0].update(claim_quote="not the claim"),
                "claim_quote",
            ),
            (
                "input hash",
                lambda result, state: result.update(task_info_sha256="0" * 64),
                "task_info_sha256",
            ),
            (
                "path",
                lambda result, state: state["tasks"]["feature:round_001"]["attempts"][0].update(
                    attempt_dir="attempts/other/attempt_001"
                ),
                "attempt_dir",
            ),
            (
                "marker",
                lambda result, state: state["running_tasks"][0].update(status="completed"),
                "running marker",
            ),
        )
        for label, mutate, expected in cases:
            with self.subTest(case=label):
                root, _search = canonical_v3_fixture(
                    tempfile.mkdtemp(dir=self.tempdir.name), feature_selected="attempt_001"
                )
                draft = self._running_draft(root, "feature:round_001", ["task_info.json"])
                result = json.loads(draft.read_text(encoding="utf-8"))
                state_path = root / "workflow_state.json"
                state = json.loads(state_path.read_text(encoding="utf-8"))
                mutate(result, state)
                draft.write_text(json.dumps(result), encoding="utf-8")
                state_path.write_text(json.dumps(state), encoding="utf-8")
                errors = VALIDATOR.validate_feature_attempt_draft(root, draft)
                self.assertTrue(any(expected in error for error in errors), errors)

    def test_compare_draft_keeps_legacy_marker_without_input_files_compatibility(self):
        harness = cf_top_level_contract.CFTopLevelContractTest("runTest")
        harness.setUp()
        try:
            root, draft = harness.running_compare_draft()
            state_path = root / "workflow_state.json"
            state = json.loads(state_path.read_text(encoding="utf-8"))
            state["tasks"]["compare_D1"]["attempts"][0].pop("input_files")
            state["running_tasks"][0].pop("input_files")
            state_path.write_text(json.dumps(state), encoding="utf-8")
            errors = VALIDATOR.validate_compare_attempt_draft(root, draft)
            self.assertTrue(any("input_files" in error for error in errors), errors)
            self.assertEqual(VALIDATOR.publish_compare_attempt_draft(root, draft), [])
        finally:
            harness.tearDown()

    def test_compare_draft_readonly_entry_requires_exact_authoritative_inputs(self):
        harness = cf_top_level_contract.CFTopLevelContractTest("runTest")
        harness.setUp()
        try:
            root, draft = harness.running_compare_draft()
            state_path = root / "workflow_state.json"
            state = json.loads(state_path.read_text(encoding="utf-8"))
            input_files = [
                "task_info.json",
                "attempts/feature/attempt_001/result.json",
                "attempts/fetch_D1/attempt_001/result.json",
                "attempts/fetch_D1/attempt_001/fulltext.md",
            ]
            attempt = state["tasks"]["compare_D1"]["attempts"][0]
            attempt["input_files"] = input_files
            state["running_tasks"][0]["input_files"] = input_files
            state_path.write_text(json.dumps(state), encoding="utf-8")
            self.assertEqual(VALIDATOR.validate_compare_attempt_draft(root, draft), [])
            accepted = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT),
                    "--task",
                    str(root),
                    "--compare-attempt-draft",
                    str(draft),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(accepted.returncode, 0, accepted.stdout + accepted.stderr)

            extra = [*input_files, "workflow_state.json"]
            attempt["input_files"] = extra
            state["running_tasks"][0]["input_files"] = extra
            state_path.write_text(json.dumps(state), encoding="utf-8")
            errors = VALIDATOR.validate_compare_attempt_draft(root, draft)
            self.assertTrue(any("exactly cover selected authoritative inputs" in error for error in errors), errors)
        finally:
            harness.tearDown()

    def test_judge_draft_binds_selected_compare_chain_without_writing(self):
        harness = cf_top_level_contract.CFTopLevelContractTest("runTest")
        harness.setUp()
        try:
            root = harness.make_workspace()
            state_path = root / "workflow_state.json"
            state = json.loads(state_path.read_text(encoding="utf-8"))
            task = state["tasks"]["judge"]
            attempt = task["attempts"][0]
            output = root / attempt["output_file"]
            draft = output.with_name("result.preflight.json")
            draft.write_bytes(output.read_bytes())
            output.unlink()
            inputs = [
                "task_info.json",
                "attempts/feature/attempt_001/result.json",
                "attempts/compare_D1/attempt_001/result.json",
            ]
            task.update(status="running", selected_attempt=None)
            attempt.update(status="running", input_files=inputs)
            state["running_tasks"] = [{
                "task_key": "judge",
                "agent": "judge",
                "attempt_id": "attempt_001",
                "attempt_dir": attempt["attempt_dir"],
                "output_file": attempt["output_file"],
                "input_files": inputs,
                "status": "running",
            }]
            state_path.write_text(json.dumps(state), encoding="utf-8")
            before = self._file_bytes(root)
            self.assertEqual(VALIDATOR.validate_judge_attempt_draft(root, draft), [])
            self.assertEqual(self._file_bytes(root), before)
        finally:
            harness.tearDown()


class SearchV3FixtureTest(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tempdir.cleanup()

    def fixture(self):
        return canonical_v3_fixture(tempfile.mkdtemp(dir=self.tempdir.name), search_selected=None)

    def rewrite(self, path, mutate):
        payload = json.loads(path.read_text(encoding="utf-8"))
        mutate(payload)
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def update_evidence(self, root, result, index, mutate, *, refresh=True):
        call = result["patsnap_calls"][index]
        path = Path(root) / call["evidence_file"]
        evidence = json.loads(path.read_text(encoding="utf-8"))
        mutate(evidence)
        if refresh:
            evidence["call_receipt"] = VALIDATOR._v3_receipt(evidence["request"], evidence["response"], evidence.get("recorded_at") if evidence.get("evidence_schema_version") == 3 else None)
        path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def rewrite_query(self, root, result, query_id, query_text):
        query = next(item for item in result["patsnap_queries"] if item["query_id"] == query_id)
        query["query_text"] = query_text
        for call in result["patsnap_calls"]:
            if call["query_id"] != query_id:
                continue
            path = Path(root) / call["evidence_file"]
            evidence = json.loads(path.read_text(encoding="utf-8"))
            normalized = f"{query_text} AND PBDT:[* TO {VALIDATOR._v3_pbdt_upper_bound('20240201')}]"
            body = json.loads(evidence["request"]["body"])
            body["query_text"] = normalized
            evidence["request"]["body"] = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
            evidence["query_validation"]["normalized_query"] = normalized
            evidence["query_sha256"] = hashlib.sha256(normalized.encode()).hexdigest()
            evidence["call_receipt"] = VALIDATOR._v3_receipt(evidence["request"], evidence["response"], evidence.get("recorded_at") if evidence.get("evidence_schema_version") == 3 else None)
            path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def make_v2_result(self, result, goal):
        old = valid_search_result()
        old.update({"task_key": "search:round_001", "attempt_id": "attempt_001", "round_id": "round_001", "retrieval_contract_version": 2, "search_goal": goal})
        result.clear()
        result.update(old)

    def add_probe(self, root, result, query_id, total, name):
        query = next(item for item in result["patsnap_queries"] if item["query_id"] == query_id)
        evidence_path = Path(root) / "attempts/search_round_001/attempt_001/evidence" / f"{name}.json"
        write_v3_evidence(evidence_path, query["query_text"], "20240201", total)
        relative = str(evidence_path.relative_to(root))
        call = {"query_id": query_id, "role": "probe", "evidence_file": relative}
        insert_at = next((index for index, item in enumerate(result["patsnap_calls"]) if item["query_id"] == "q_en"), len(result["patsnap_calls"])) if query_id == "q_zh" else len(result["patsnap_calls"])
        result["patsnap_calls"].insert(insert_at, call)
        state_path = Path(root) / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["tasks"]["search:round_001"]["attempts"][0]["artifact_files"].append(relative)
        state_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")

    def add_materialize(self, root, result, query_id, total, name, limit=20):
        query = next(item for item in result["patsnap_queries"] if item["query_id"] == query_id)
        evidence_path = Path(root) / "attempts/search_round_001/attempt_001/evidence" / f"{name}.json"
        write_v3_evidence(evidence_path, query["query_text"], "20240201", total, probe=False, role="materialize")
        if limit != 20:
            evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
            body = json.loads(evidence["request"]["body"])
            body["limit"] = limit
            evidence["request"]["body"] = json.dumps(body, separators=(",", ":"))
            evidence["call_receipt"] = VALIDATOR._v3_receipt(evidence["request"], evidence["response"], evidence.get("recorded_at") if evidence.get("evidence_schema_version") == 3 else None)
            evidence_path.write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")
        relative = str(evidence_path.relative_to(root))
        index = 1 if query_id == "q_zh" else len(result["patsnap_calls"])
        result["patsnap_calls"].insert(index, {"query_id": query_id, "role": "materialize", "evidence_file": relative})
        state_path = Path(root) / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["tasks"]["search:round_001"]["attempts"][0]["artifact_files"].append(relative)
        state_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")

    def add_fallback(self, result, reason="patsnap_bilingual_no_accepted"):
        result["fallback_reason"] = reason
        result["fallback_source_files"] = [call["evidence_file"] for call in result["patsnap_calls"]]
        old = valid_search_result()
        result["search_queries"], result["query_diversity"] = old["search_queries"], old["query_diversity"]
        result["query_diagnostics"] = {
            "attempted_tracks": ["functional_chain_track", "machine_translation_track", "native_expression_track"],
            "accepted_tracks": ["functional_chain_track", "machine_translation_track", "native_expression_track"],
            "claim_scope_recall_query_present": False,
            "narrowing_terms_required_by_all_accepted_queries": [],
        }

    def update_state(self, root, mutate):
        path = Path(root) / "workflow_state.json"
        state = json.loads(path.read_text(encoding="utf-8"))
        mutate(state)
        path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def update_feature(self, root, mutate):
        path = Path(root) / "attempts/feature_round_001/attempt_001/result.json"
        feature = json.loads(path.read_text(encoding="utf-8"))
        mutate(feature)
        path.write_text(json.dumps(feature, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def update_feature_and_hash(self, root, result, mutate):
        self.update_feature(root, mutate)
        path = Path(root) / result["input_feature"]["result_file"]
        result["input_feature"]["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()

    def set_machine_query(self, root, result, term, query_text):
        self.update_feature_and_hash(
            root,
            result,
            lambda feature: feature["atomic_features"][0]["translation_variants_en"].append(term),
        )
        query = next(item for item in result["patsnap_queries"] if item["query_id"] == "q_en")
        query["term_groups"][0]["terms"] = [term]
        self.rewrite_query(root, result, "q_en", query_text)

    def test_canonical_fixture_passes(self):
        root, _ = self.fixture()
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])

    def test_current_v3_search_requires_explicit_retrieval_target_subset(self):
        root, result_path = self.fixture()
        result = json.loads(result_path.read_text(encoding="utf-8"))
        result.pop("retrieval_target_feature_ids")
        result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("retrieval_target_feature_ids" in error for error in errors))

        root, result_path = self.fixture()
        result = json.loads(result_path.read_text(encoding="utf-8"))
        result["retrieval_target_feature_ids"] = ["F2"]
        result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("retrieval_target_feature_ids" in error for error in errors))

    def test_empty_patsnap_data_is_zero_but_incomplete_data_is_not(self):
        root, result_path = self.fixture()
        result = json.loads(result_path.read_text(encoding="utf-8"))
        empty_body = '{"status":true,"error_code":0,"data":{}}'
        for index in (0, 1):
            self.update_evidence(root, result, index, lambda evidence: evidence["response"].update(body=empty_body))
            evidence = json.loads((Path(root) / result["patsnap_calls"][index]["evidence_file"]).read_text(encoding="utf-8"))
            self.assertEqual(evidence["response"]["body"], empty_body)
        self.assertEqual(VALIDATOR._v3_normalize_patsnap_search_data({}), {"results": [], "result_count": 0, "total_search_result_count": 0})
        self.assertIsNone(VALIDATOR._v3_normalize_patsnap_search_data({"results": [], "result_count": 0}))
        self.add_fallback(result)
        result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])

    def test_p002_operator_tokens_are_exact(self):
        tokens = [token for token, _ in VALIDATOR._v3_marked_tokens("sentencepiece sentences W/20 W/2foo sentence W/2 $W2 $SEN SENTENCE SENTENCE* W/2* $W2foo")]
        self.assertEqual(tokens.count(VALIDATOR.V3_W2_TOKEN), 2)
        self.assertEqual(tokens.count(VALIDATOR.V3_SENTENCE_TOKEN), 2)
        self.assertIn("sentencepiece", tokens)
        self.assertIn("sentences", tokens)
        self.assertIn("sentence", tokens)

    def test_declared_multiword_term_requires_w2_between_each_adjacent_word(self):
        features = {"F1": {"translation_variants_en": ["data aggregation proximity"]}}
        query = {
            "query_id": "q",
            "scope": {"gap_route_id": "route", "language": "en", "purpose": "gap_feature_proximity", "target_feature_ids": ["F1"]},
            "query_text": "TACD:(data $W2 aggregation proximity)",
            "expression_source": "translation_variants_en",
            "term_groups": [{"target_feature_id": "F1", "terms": ["data aggregation proximity"], "source": "F1.translation_variants_en"}],
        }
        self.assertFalse(VALIDATOR._v3_groups_have_w2(query))
        query["query_text"] = "TACD:(data $W2 aggregation $W2 proximity)"
        self.assertTrue(VALIDATOR._v3_groups_have_w2(query))

    def test_canonical_dollar_operator_tokens_are_exact(self):
        for value, expected in (
            ("$W2", True),
            ("$W20", True),
            ("$SEN", True),
            ("$W2foo", False),
            ("$Wavelength", False),
            ("$SENSOR", False),
        ):
            with self.subTest(value=value):
                self.assertEqual(bool(VALIDATOR.V3_CANONICAL_PROXIMITY_RE.fullmatch(value)), expected)

    def test_canonical_dollar_dialect_passes_top_level_validation(self):
        root, search_path = self.fixture()
        result = json.loads(search_path.read_text(encoding="utf-8"))
        self.rewrite_query(root, result, "q_en", "TACD:(data $W2 aggregation)")
        search_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertEqual(errors, [])

    def test_screen_remains_v2(self):
        root, _ = self.fixture()
        state_path = Path(root) / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["tasks"]["search:round_001"]["agent"] = "screen"
        state_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
        self.assertTrue(VALIDATOR.validate_task_workspace(root))

    def test_sol_xhigh_canonical_repairs(self):
        def term_missing(root, result, query_id, text):
            self.rewrite_query(root, result, query_id, text)

        def route_union(root, result):
            feature_path = Path(root) / "attempts/feature_round_001/attempt_001/result.json"
            feature = json.loads(feature_path.read_text(encoding="utf-8"))
            feature["atomic_features"].append({
                "id": "F2", "feature_cn": "数据筛选", "feature_native_en": "data filtering",
                "synonyms_cn": ["数据过滤"], "key_terms_cn": ["数据选择", "日志筛选"],
                "synonyms_en": ["data selection"], "translation_variants_en": ["data filtering", "data selection"],
            })
            feature_path.write_text(json.dumps(feature, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            result["input_feature"]["sha256"] = hashlib.sha256(feature_path.read_bytes()).hexdigest()
            self.update_state(root, lambda state: state["gap_source_routes"]["gap_route_001"].update(target_feature_ids=["F1", "F2"]))

        def malformed_provider_fallback(root, result):
            body = {"status": True, "error_code": 0, "data": {"results": {}, "result_count": "0", "total_search_result_count": "0"}}
            for index in (0, 1):
                self.update_evidence(root, result, index, lambda evidence: evidence["response"].update(body=json.dumps(body, separators=(",", ":"))))
            result["fallback_reason"] = "patsnap_provider_error"
            result["fallback_source_files"] = [call["evidence_file"] for call in result["patsnap_calls"]]
            old = valid_search_result()
            result["search_queries"], result["query_diversity"] = old["search_queries"], old["query_diversity"]
            result["query_diagnostics"] = {
                "attempted_tracks": ["functional_chain_track", "machine_translation_track", "native_expression_track"],
                "accepted_tracks": ["functional_chain_track", "machine_translation_track", "native_expression_track"],
                "claim_scope_recall_query_present": False,
                "narrowing_terms_required_by_all_accepted_queries": [],
            }

        cases = [
            ("Chinese declared term absent from TACD", lambda root, result: term_missing(root, result, "q_zh", "TACD:(其他)"), False),
            ("English declared term absent from TACD", lambda root, result: term_missing(root, result, "q_en", "TACD:(other)"), False),
            ("nested CPC TACD text", lambda root, result: term_missing(root, result, "q_zh", 'CPC:("TACD:(数据聚合)")'), False),
            ("route target union omits F2", route_union, False),
            ("short unsafe wildcard", lambda root, result: term_missing(root, result, "q_en", "TACD:(data aggregation d*)"), False),
            ("materialize limit exceeds cap", lambda root, result: self.add_materialize(root, result, "q_zh", 10, "limit_materialize", limit=150), False),
            ("materialize total differs from accepted probe", lambda root, result: self.add_materialize(root, result, "q_zh", 0, "total_materialize"), False),
            ("historical selected gap v2", lambda root, result: (self.update_state(root, lambda state: (state["rounds"]["round_001"].update(retrieval_contract_version=2), state["tasks"]["search:round_001"].update(selected_attempt="attempt_001"))), self.make_v2_result(result, "gap_search")), True),
            ("historic unselected gap v2", lambda root, result: (self.update_state(root, lambda state: state["tasks"]["search:round_001"].update(selected_attempt=None)), self.make_v2_result(result, "gap_search")), True),
            ("int64 overflow", lambda root, result: self.update_evidence(root, result, 0, lambda evidence: (lambda body: body["data"].update(total_search_result_count=2 ** 63) or evidence["response"].update(body=json.dumps(body, separators=(",", ":"))))(json.loads(evidence["response"]["body"]))), False),
            ("recorded_at object", lambda root, result: self.update_evidence(root, result, 0, lambda evidence: evidence.update(recorded_at={})), False),
            ("malformed success envelope derives provider fallback", malformed_provider_fallback, True),
        ]
        for name, mutate, expected_valid in cases:
            with self.subTest(name=name):
                root, result_path = self.fixture()
                result = json.loads(result_path.read_text(encoding="utf-8"))
                mutate(root, result)
                result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                errors = VALIDATOR.validate_task_workspace(root)
                self.assertEqual(errors == [], expected_valid, (name, errors))

    def test_sol_round_two_scanner_and_wildcard_cases(self):
        def nested_chinese(root, result):
            self.rewrite_query(root, result, "q_zh", "TACD:(CPC:(数据聚合))")

        def metadata_boundary(root, result):
            self.set_machine_query(root, result, "data", "TACD:(metadata)")

        def pseudo_tacd_after_cpc(root, result):
            self.set_machine_query(root, result, "battery", "CPC:H01M TACD:(battery)")

        def f2_only_nested(root, result):
            self.update_feature_and_hash(root, result, lambda feature: feature["atomic_features"].append({
                "id": "F2", "feature_cn": "数据筛选", "feature_native_en": "data filtering",
                "synonyms_cn": ["数据过滤"], "key_terms_cn": ["数据选择", "日志筛选"],
                "synonyms_en": ["data selection"], "translation_variants_en": ["data filtering", "data selection"],
            }))
            self.update_state(root, lambda state: state["gap_source_routes"]["gap_route_001"].update(target_feature_ids=["F1", "F2"]))
            query = result["patsnap_queries"][0]
            query["scope"]["target_feature_ids"] = ["F2"]
            query["term_groups"] = [{"target_feature_id": "F2", "terms": ["数据筛选"], "source": "F2.feature_cn"}]
            self.rewrite_query(root, result, "q_zh", "TACD:(CPC:(数据筛选))")

        cases = [
            ("nested CPC term", nested_chinese, False),
            ("metadata does not match data", metadata_boundary, False),
            ("CPC prefix TACD", pseudo_tacd_after_cpc, False),
            ("F2 term only nested CPC", f2_only_nested, False),
            ("safe acquisition wildcard", lambda root, result: self.set_machine_query(root, result, "acquisi*", "TACD:(acquisi*)"), True),
            ("safe W2 phrase", lambda root, result: self.set_machine_query(root, result, "data acquisition", "TACD:(data W/2 acquisition)"), True),
        ]
        for name, mutate, expected_valid in cases:
            with self.subTest(name=name):
                root, result_path = self.fixture()
                result = json.loads(result_path.read_text(encoding="utf-8"))
                mutate(root, result)
                result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                self.assertEqual(VALIDATOR.validate_task_workspace(root) == [], expected_valid, name)

    def test_sol_round_two_symlink_provider_and_epo_cases(self):
        def evidence_symlink(root, result):
            path = Path(root) / result["patsnap_calls"][0]["evidence_file"]
            real = path.with_name("zh_real.json")
            path.rename(real)
            os.symlink(real.name, path)

        def feature_symlink(root, result):
            path = Path(root) / result["input_feature"]["result_file"]
            real = path.with_name("feature_real.json")
            path.rename(real)
            os.symlink(real.name, path)

        def negative_count(root, result, field):
            def mutate(evidence):
                body = json.loads(evidence["response"]["body"])
                body["data"][field] = -1
                evidence["response"]["body"] = json.dumps(body, separators=(",", ":"))
            self.update_evidence(root, result, 0, mutate)

        def malformed_epo(root, result, terms):
            for index in (0, 1):
                self.update_evidence(root, result, index, lambda evidence: (lambda body: body["data"].update(total_search_result_count=0) or evidence["response"].update(body=json.dumps(body, separators=(",", ":"))))(json.loads(evidence["response"]["body"])))
            self.add_fallback(result)
            result["search_queries"]["epo"][0]["term_groups"][0]["terms"] = terms

        cases = [
            ("evidence symlink", evidence_symlink, False),
            ("Feature symlink", feature_symlink, False),
            ("negative result_count", lambda root, result: negative_count(root, result, "result_count"), False),
            ("negative total", lambda root, result: negative_count(root, result, "total_search_result_count"), False),
        ]
        for name, mutate, expected_valid in cases:
            with self.subTest(name=name):
                root, result_path = self.fixture()
                result = json.loads(result_path.read_text(encoding="utf-8"))
                mutate(root, result)
                result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                self.assertEqual(VALIDATOR.validate_task_workspace(root) == [], expected_valid, name)

        for terms in (None, {"term": "bad"}, [["nested"]], ["ok", 1], ["ok", "ok"]):
            with self.subTest(epo_terms=terms):
                root, result_path = self.fixture()
                result = json.loads(result_path.read_text(encoding="utf-8"))
                malformed_epo(root, result, terms)
                result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                try:
                    errors = VALIDATOR.validate_task_workspace(root)
                except Exception as exc:
                    self.fail(f"malformed EPO terms raised: {exc}")
                self.assertTrue(errors)

    def test_v3_rejects_non_patent_search_field(self):
        root, result_path = self.fixture()
        self.rewrite(result_path, lambda result: result.update(non_patent_search={"status": "disabled"}))
        receipt = VALIDATOR.validate_task_workspace_diagnostics(root)
        self.assertTrue(any("unknown fields non_patent_search" in item["message"] for item in receipt["warnings"]))

    def test_v2_novelty_and_common_are_epo_only(self):
        for goal in ("novelty_search", "common_knowledge_evidence"):
            with self.subTest(goal=goal):
                root, result_path = self.fixture()
                result = json.loads(result_path.read_text(encoding="utf-8"))
                self.make_v2_result(result, goal)
                result.update({"provider": "patsnap", "patsnap_artifact_file": "evidence.json", "patsnap_calls": []})
                result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                self.assertTrue(VALIDATOR.validate_task_workspace(root))

    def test_artifact_files_are_unique_string_arrays(self):
        for value in (("attempts/search_round_001/attempt_001/evidence/zh_probe.json",) * 2, [None]):
            with self.subTest(value=value):
                root, _ = self.fixture()
                self.update_state(root, lambda state: state["tasks"]["search:round_001"]["attempts"][0].update(artifact_files=value))
                self.assertTrue(VALIDATOR.validate_task_workspace(root))

    def test_epo_fallback_terms_null_fails_without_traceback(self):
        root, result_path = self.fixture()
        result = json.loads(result_path.read_text(encoding="utf-8"))
        self.update_evidence(root, result, 0, lambda evidence: (lambda body: body["data"].update(total_search_result_count=0) or evidence["response"].update(body=json.dumps(body, separators=(",", ":"))))(json.loads(evidence["response"]["body"])))
        self.update_evidence(root, result, 1, lambda evidence: (lambda body: body["data"].update(total_search_result_count=0) or evidence["response"].update(body=json.dumps(body, separators=(",", ":"))))(json.loads(evidence["response"]["body"])))
        self.add_fallback(result)
        result["search_queries"]["epo"][0]["term_groups"][0]["terms"] = None
        result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        try:
            errors = VALIDATOR.validate_task_workspace(root)
        except Exception as exc:  # a malformed artifact must be a normal validation failure
            self.fail(f"validator raised on terms=null: {exc}")
        self.assertTrue(errors)

    def test_top_level_canonical_matrix_batch_one(self):
        mutations = [
            ("status alias", lambda result: result.update(status="completed")),
            ("outcome alias", lambda result: result.update(outcome="accepted")),
            ("accepted alias", lambda result: result.update(accepted=True)),
            ("total alias", lambda result: result.update(total_results=10)),
            ("query hash alias", lambda result: result.update(query_sha256="deadbeef")),
            ("initial cap alias", lambda result: result.update(initial_result_cap=100)),
            ("effective cap alias", lambda result: result.update(effective_result_cap=100)),
            ("top sequence alias", lambda result: result.update(sequence=1)),
            ("top scope alias", lambda result: result.update(scope={})),
            ("unknown input alias", lambda result: result["input_feature"].update(selected_attempt_id="attempt_001")),
            ("query extra", lambda result: result["patsnap_queries"][0].update(accepted=True)),
            ("query scope extra", lambda result: result["patsnap_queries"][0]["scope"].update(status="running")),
            ("query duplicate id", lambda result: result["patsnap_queries"][1].update(query_id="q_zh")),
            ("query bad purpose", lambda result: result["patsnap_queries"][0]["scope"].update(purpose="banana")),
            ("query nested terms", lambda result: result["patsnap_queries"][0]["term_groups"][0].update(terms=[["数据聚合"]])),
            ("call extra", lambda result: result["patsnap_calls"][0].update(sequence=1)),
            ("call index alias", lambda result: result["patsnap_calls"][0].update(call_index=1)),
            ("call bad role", lambda result: result["patsnap_calls"][0].update(role="materialize")),
            ("call unknown query", lambda result: result["patsnap_calls"][0].update(query_id="q_missing")),
            ("call duplicate evidence", lambda result: result["patsnap_calls"][1].update(evidence_file=result["patsnap_calls"][0]["evidence_file"])),
        ]
        advisory_only = {
            "status alias", "outcome alias", "accepted alias", "total alias", "query hash alias",
            "initial cap alias", "effective cap alias", "top sequence alias", "top scope alias",
            "unknown input alias", "query extra", "query scope extra", "call extra", "call index alias",
        }
        for name, mutate in mutations:
            with self.subTest(name=name):
                root, result_path = self.fixture()
                self.rewrite(result_path, mutate)
                if name in advisory_only:
                    self.assertEqual(VALIDATOR.validate_task_workspace(root), [], name)
                else:
                    self.assertTrue(VALIDATOR.validate_task_workspace(root), name)

    def test_evidence_and_identity_matrix_batch_two(self):
        def unknown_evidence(root, result):
            self.update_evidence(root, result, 0, lambda evidence: evidence.update(extra=True))

        def duplicate_copy(root, result):
            source = Path(root) / result["patsnap_calls"][0]["evidence_file"]
            target = source.with_name("zh_copy.json")
            target.write_bytes(source.read_bytes())
            rel = str(target.relative_to(root))
            result["patsnap_calls"][0]["evidence_file"] = rel
            state_path = Path(root) / "workflow_state.json"
            state = json.loads(state_path.read_text(encoding="utf-8"))
            state["tasks"]["search:round_001"]["attempts"][0]["artifact_files"].append(rel)
            state_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")

        def path_alias(root, result, name):
            source = Path(root) / result["patsnap_calls"][0]["evidence_file"]
            target = source.with_name(name)
            target.write_bytes(source.read_bytes())
            rel = str(target.relative_to(root))
            result["patsnap_calls"][0]["evidence_file"] = rel
            state_path = Path(root) / "workflow_state.json"
            state = json.loads(state_path.read_text(encoding="utf-8"))
            state["tasks"]["search:round_001"]["attempts"][0]["artifact_files"].append(rel)
            state_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")

        def hardlink_copy(root, result):
            source = Path(root) / result["patsnap_calls"][0]["evidence_file"]
            target = source.with_name("zh_hardlink.json")
            os.link(source, target)
            rel = str(target.relative_to(root))
            result["patsnap_calls"][0]["evidence_file"] = rel
            state_path = Path(root) / "workflow_state.json"
            state = json.loads(state_path.read_text(encoding="utf-8"))
            state["tasks"]["search:round_001"]["attempts"][0]["artifact_files"].append(rel)
            state_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")

        def symlink_copy(root, result):
            source = Path(root) / result["patsnap_calls"][0]["evidence_file"]
            target = source.with_name("zh_symlink.json")
            os.symlink(source, target)
            rel = str(target.relative_to(root))
            result["patsnap_calls"][0]["evidence_file"] = rel
            state_path = Path(root) / "workflow_state.json"
            state = json.loads(state_path.read_text(encoding="utf-8"))
            state["tasks"]["search:round_001"]["attempts"][0]["artifact_files"].append(rel)
            state_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")

        def outside_copy(root, result):
            source = Path(root) / result["patsnap_calls"][0]["evidence_file"]
            target = Path(root) / "outside.json"
            target.write_bytes(source.read_bytes())
            result["patsnap_calls"][0]["evidence_file"] = str(target.relative_to(root))
            state_path = Path(root) / "workflow_state.json"
            state = json.loads(state_path.read_text(encoding="utf-8"))
            state["tasks"]["search:round_001"]["attempts"][0]["artifact_files"].append(str(target.relative_to(root)))
            state_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")

        mutations = [
            ("unknown evidence key", lambda root, result: unknown_evidence(root, result)),
            ("copied evidence bytes", duplicate_copy),
            ("case path alias", lambda root, result: path_alias(root, result, "ZH.json")),
            ("NFC path alias", lambda root, result: path_alias(root, result, "zh_\u00e9.json")),
            ("NFD path alias", lambda root, result: path_alias(root, result, "zh_e\u0301.json")),
            ("schema version", lambda root, result: self.update_evidence(root, result, 0, lambda evidence: evidence.update(schema_version="v2"))),
            ("evidence schema type", lambda root, result: self.update_evidence(root, result, 0, lambda evidence: evidence.update(evidence_schema_version="2"))),
            ("top role mismatch", lambda root, result: self.update_evidence(root, result, 0, lambda evidence: evidence.update(call_role="materialize"))),
            ("request output mismatch", lambda root, result: self.update_evidence(root, result, 0, lambda evidence: evidence["request"].update(output_file="/tmp/other.json"))),
            ("probe false", lambda root, result: self.update_evidence(root, result, 0, lambda evidence: evidence["request"].update(probe=False))),
            ("receipt replay", lambda root, result: self.update_evidence(root, result, 1, lambda evidence: evidence.update(call_receipt=json.loads((Path(root) / result["patsnap_calls"][0]["evidence_file"]).read_text())["call_receipt"]), refresh=False)),
            ("HTTP status string", lambda root, result: self.update_evidence(root, result, 0, lambda evidence: evidence["response"].update(http_status="200"))),
            ("response body type", lambda root, result: self.update_evidence(root, result, 0, lambda evidence: evidence["response"].update(body={"not": "text"}), refresh=False)),
            ("results object", lambda root, result: self.update_evidence(root, result, 0, lambda evidence: (lambda body: body["data"].update(results={}) or evidence["response"].update(body=json.dumps(body, separators=(",", ":"))))(json.loads(evidence["response"]["body"])))),
            ("result count string", lambda root, result: self.update_evidence(root, result, 0, lambda evidence: (lambda body: body["data"].update(result_count="0") or evidence["response"].update(body=json.dumps(body, separators=(",", ":"))))(json.loads(evidence["response"]["body"])))),
            ("total string", lambda root, result: self.update_evidence(root, result, 0, lambda evidence: (lambda body: body["data"].update(total_search_result_count="10") or evidence["response"].update(body=json.dumps(body, separators=(",", ":"))))(json.loads(evidence["response"]["body"])))),
            ("invalid provider body on both tracks", lambda root, result: (self.update_evidence(root, result, 0, lambda evidence: evidence["response"].update(body="not-json")), self.update_evidence(root, result, 1, lambda evidence: evidence["response"].update(body="not-json")))),
            ("missing query validation", lambda root, result: self.update_evidence(root, result, 0, lambda evidence: evidence.pop("query_validation"))),
            ("query validation bool", lambda root, result: self.update_evidence(root, result, 0, lambda evidence: evidence["query_validation"].update(has_tacd=1))),
            ("body limit string", lambda root, result: self.update_evidence(root, result, 0, lambda evidence: (lambda body: body.update(limit="1") or evidence["request"].update(body=json.dumps(body, separators=(",", ":"))))(json.loads(evidence["request"]["body"])))),
            ("body query drift", lambda root, result: self.update_evidence(root, result, 0, lambda evidence: (lambda body: body.update(query_text="TACD:(other)") or evidence["request"].update(body=json.dumps(body, separators=(",", ":"))))(json.loads(evidence["request"]["body"])))),
            ("unregistered evidence", lambda root, result: result["patsnap_calls"][1].update(evidence_file="attempts/search_round_001/attempt_001/evidence/missing.json")),
            ("hardlink evidence", hardlink_copy),
            ("symlink evidence", symlink_copy),
            ("outside evidence", outside_copy),
        ]
        for name, mutate in mutations:
            with self.subTest(name=name):
                root, result_path = self.fixture()
                result = json.loads(result_path.read_text(encoding="utf-8"))
                mutate(root, result)
                result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                if name == "unknown evidence key":
                    self.assertEqual(VALIDATOR.validate_task_workspace(root), [], name)
                else:
                    self.assertTrue(VALIDATOR.validate_task_workspace(root), name)

    def test_attempt_artifact_aliases_fail_even_with_synced_call_binding(self):
        def add_aliases(root, result, names):
            source = Path(root) / result["patsnap_calls"][0]["evidence_file"]
            targets = [source.with_name(name) for name in names]
            for target in targets:
                if not target.exists():
                    os.link(source, target)
            chosen = targets[0]
            evidence = json.loads(chosen.read_text(encoding="utf-8"))
            evidence["request"]["output_file"] = str(chosen.resolve())
            evidence["call_receipt"] = VALIDATOR._v3_receipt(evidence["request"], evidence["response"], evidence.get("recorded_at") if evidence.get("evidence_schema_version") == 3 else None)
            chosen.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            call = result["patsnap_calls"][0]
            call["evidence_file"] = str(chosen.relative_to(root))
            self.update_state(root, lambda state: state["tasks"]["search:round_001"]["attempts"][0]["artifact_files"].extend(
                str(target.relative_to(root)) for target in targets
            ))

        for name, aliases in (
            ("case", ("ZH_PROBE.json",)),
            ("NFC/NFD", ("zh_\u00e9.json", "zh_e\u0301.json")),
        ):
            with self.subTest(name=name):
                root, result_path = self.fixture()
                result = json.loads(result_path.read_text(encoding="utf-8"))
                add_aliases(root, result, aliases)
                result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                errors = VALIDATOR.validate_task_workspace(root)
                self.assertTrue(any("artifact inode" in error or "path alias" in error for error in errors), name)

        root, result_path = self.fixture()
        ordinary = Path(root) / "attempts/search_round_001/attempt_001/notes.txt"
        ordinary.write_text("not JSON", encoding="utf-8")
        self.update_state(root, lambda state: state["tasks"]["search:round_001"]["attempts"][0]["artifact_files"].append(
            str(ordinary.relative_to(root))
        ))
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])

    def _replace_parent_alias(self, root, result, *, kind):
        if kind == "evidence":
            old_prefix = "attempts/search_round_001/attempt_001/evidence"
            new_prefix = "attempts/search_round_001/attempt_001/evidence_parent_alias"
            alias = Path(root) / new_prefix
            os.symlink("evidence", alias)
            for call in result["patsnap_calls"]:
                old_relative = call["evidence_file"]
                new_relative = new_prefix + old_relative[len(old_prefix):]
                evidence_path = Path(root) / old_relative
                evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
                evidence["request"]["output_file"] = str(Path(root) / new_relative)
                evidence["call_receipt"] = VALIDATOR._v3_receipt(evidence["request"], evidence["response"], evidence.get("recorded_at") if evidence.get("evidence_schema_version") == 3 else None)
                evidence_path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                call["evidence_file"] = new_relative
            self.update_state(root, lambda state: state["tasks"]["search:round_001"]["attempts"][0].update(
                artifact_files=[new_prefix + path[len(old_prefix):] for path in state["tasks"]["search:round_001"]["attempts"][0]["artifact_files"]]
            ))
            return

        old_prefix = "attempts/feature_round_001"
        new_prefix = "attempts/feature_parent_alias"
        alias = Path(root) / new_prefix
        os.symlink("feature_round_001", alias)
        result["input_feature"]["result_file"] = new_prefix + result["input_feature"]["result_file"][len(old_prefix):]
        self.update_state(root, lambda state: state["tasks"]["feature:round_001"]["attempts"][0].update(
            attempt_dir=new_prefix + "/attempt_001",
            output_file=result["input_feature"]["result_file"],
        ))

    def test_evidence_parent_alias_fails_top_level(self):
        root, result_path = self.fixture()
        result = json.loads(result_path.read_text(encoding="utf-8"))
        self._replace_parent_alias(root, result, kind="evidence")
        result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("parent component must not be a symlink" in error for error in errors))

    def test_feature_parent_alias_fails_top_level(self):
        root, result_path = self.fixture()
        result = json.loads(result_path.read_text(encoding="utf-8"))
        self._replace_parent_alias(root, result, kind="feature")
        result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("parent component must not be a symlink" in error for error in errors))

    def test_state_machine_and_fallback_matrix_batch_three(self):
        def totals(root, result, zh, en):
            self.update_evidence(root, result, 0, lambda evidence: (lambda body: body["data"].update(total_search_result_count=zh) or evidence["response"].update(body=json.dumps(body, separators=(",", ":"))))(json.loads(evidence["response"]["body"])))
            self.update_evidence(root, result, 1, lambda evidence: (lambda body: body["data"].update(total_search_result_count=en) or evidence["response"].update(body=json.dumps(body, separators=(",", ":"))))(json.loads(evidence["response"]["body"])))

        def two_over_cap(root, result):
            totals(root, result, 101, 101)
            self.add_probe(root, result, "q_zh", 101, "zh_probe_2")
            self.add_probe(root, result, "q_en", 101, "en_probe_2")

        def over_cap_then_151_140(root, result):
            two_over_cap(root, result)
            self.add_probe(root, result, "q_zh", 151, "zh_probe_3")
            self.add_probe(root, result, "q_zh", 140, "zh_probe_4")
            self.add_probe(root, result, "q_en", 151, "en_probe_3")
            self.add_probe(root, result, "q_en", 140, "en_probe_4")

        def error_does_not_reset(root, result):
            totals(root, result, 101, 10)
            self.add_probe(root, result, "q_zh", 101, "zh_probe_2")
            self.add_probe(root, result, "q_en", 10, "en_probe_2")
            error_path = Path(root) / result["patsnap_calls"][-1]["evidence_file"]
            evidence = json.loads(error_path.read_text(encoding="utf-8"))
            body = {"status": False, "error_code": 50001, "data": None}
            evidence["response"].update(body=json.dumps(body, separators=(",", ":")))
            evidence["call_receipt"] = VALIDATOR._v3_receipt(evidence["request"], evidence["response"], evidence.get("recorded_at") if evidence.get("evidence_schema_version") == 3 else None)
            error_path.write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")

        def zero_resets(root, result):
            totals(root, result, 101, 10)
            self.add_probe(root, result, "q_zh", 0, "zh_probe_2")
            self.add_probe(root, result, "q_zh", 101, "zh_probe_3")
            self.add_fallback(result)

        def zero_fallback(root, result):
            totals(root, result, 0, 0)
            self.add_fallback(result)

        def provider_fallback(root, result):
            totals(root, result, 0, 0)
            self.update_evidence(root, result, 0, lambda evidence: (lambda body: body.update(status=False, error_code=50001) or evidence["response"].update(body=json.dumps(body, separators=(",", ":"))))(json.loads(evidence["response"]["body"])))
            result["fallback_reason"] = "patsnap_provider_error"
            result["fallback_source_files"] = [result["patsnap_calls"][0]["evidence_file"]]
            old = valid_search_result()
            result["search_queries"], result["query_diversity"] = old["search_queries"], old["query_diversity"]
            result["query_diagnostics"] = {
                "attempted_tracks": ["functional_chain_track", "machine_translation_track", "native_expression_track"],
                "accepted_tracks": ["functional_chain_track", "machine_translation_track", "native_expression_track"],
                "claim_scope_recall_query_present": False,
                "narrowing_terms_required_by_all_accepted_queries": [],
            }

        def wrong_no_accepted_reason(root, result):
            zero_fallback(root, result)
            result["fallback_reason"] = "selected_screen_compare_no_progress"

        def wrong_fallback_source(root, result):
            zero_fallback(root, result)
            result["fallback_source_files"] = ["other.json"]

        def accepted_with_epo(root, result):
            old = valid_search_result()
            result["search_queries"], result["query_diversity"] = old["search_queries"], old["query_diversity"]

        def materialize_after_accept(root, result):
            self.add_materialize(root, result, "q_zh", 10, "zh_materialize")

        def materialize_before_accept(root, result):
            totals(root, result, 101, 10)
            self.add_materialize(root, result, "q_zh", 10, "zh_materialize")

        def materialize_over_cap(root, result):
            self.add_materialize(root, result, "q_zh", 151, "zh_materialize", limit=151)

        def language_reversed(root, result):
            result["patsnap_calls"] = list(reversed(result["patsnap_calls"]))

        def missing_probe(root, result):
            result["patsnap_calls"].pop(0)

        def mixed_errors(root, result):
            totals(root, result, 0, 0)
            self.update_evidence(root, result, 0, lambda evidence: (lambda body: body.update(status=False, error_code=1) or evidence["response"].update(body=json.dumps(body, separators=(",", ":"))))(json.loads(evidence["response"]["body"])))
            self.update_evidence(root, result, 1, lambda evidence: evidence["response"].update(http_status=500))
            result["fallback_reason"] = "patsnap_provider_error"
            result["fallback_source_files"] = [result["patsnap_calls"][0]["evidence_file"], result["patsnap_calls"][1]["evidence_file"]]
            old = valid_search_result()
            result["search_queries"], result["query_diversity"] = old["search_queries"], old["query_diversity"]

        cases = [
            ("100 passes", lambda root, result: totals(root, result, 100, 100), True),
            ("zero bilingual fallback", zero_fallback, True),
            ("first over cap fallback", lambda root, result: (totals(root, result, 101, 101), self.add_fallback(result)), True),
            ("two over cap only unlocks", two_over_cap, False),
            ("cap 150 then 151 and 140", over_cap_then_151_140, True),
            ("error does not reset", error_does_not_reset, True),
            ("zero resets streak", zero_resets, False),
            ("provider error fallback", provider_fallback, True),
            ("selected screen fallback alias", wrong_no_accepted_reason, False),
            ("fallback source drift", wrong_fallback_source, False),
            ("accepted plus EPO", accepted_with_epo, False),
            ("materialize after accepted", materialize_after_accept, True),
            ("materialize before accepted", materialize_before_accept, False),
            ("materialize over cap", materialize_over_cap, False),
            ("Chinese calls after English", language_reversed, True),
            ("missing probe", missing_probe, False),
            ("mixed error categories", mixed_errors, False),
            ("materialize role cannot probe", lambda root, result: self.update_evidence(root, result, 0, lambda evidence: evidence["request"].update(probe=False)), False),
            ("query state is independent", lambda root, result: (totals(root, result, 101, 101), self.add_probe(root, result, "q_en", 101, "en_probe_2"), self.add_materialize(root, result, "q_zh", 10, "zh_materialize")), False),
            ("probe evidence cannot be materialize", lambda root, result: result["patsnap_calls"].insert(1, dict(result["patsnap_calls"][0], role="materialize")), False),
        ]
        for name, mutate, expected_valid in cases:
            with self.subTest(name=name):
                root, result_path = self.fixture()
                result = json.loads(result_path.read_text(encoding="utf-8"))
                mutate(root, result)
                result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                errors = VALIDATOR.validate_task_workspace(root)
                self.assertEqual(errors == [], expected_valid, (name, errors))

    def test_route_pointer_and_query_semantics_matrix_batch_four(self):
        def state_cutoff(root, result):
            self.update_state(root, lambda state: state.update(prior_art_cutoff_date="20240202"))

        def task_info_cutoff(root, result):
            path = Path(root) / "task_info.json"
            path.write_text(json.dumps({"prior_art_cutoff_date": "20240202"}) + "\n", encoding="utf-8")

        def invalid_leap_day(root, result):
            result["prior_art_cutoff_date"] = "20230229"

        def ghost_route(root, result):
            result["gap_route_id"] = "ghost_route"

        def ghost_round(root, result):
            result["round_id"] = "round_ghost"

        def route_mismatch(root, result):
            self.update_state(root, lambda state: state["rounds"]["round_001"].update(gap_route_id="other_route"))

        def paper_round(root, result):
            self.update_state(root, lambda state: state["rounds"]["round_001"].update(source="paper"))

        def feature_hash(root, result):
            result["input_feature"]["sha256"] = "0" * 64

        def feature_bytes(root, result):
            self.update_feature(root, lambda feature: feature["atomic_features"][0].update(feature_cn="不同数据"))

        def feature_pointer(root, result):
            result["input_feature"]["result_file"] = "attempts/feature_round_001/attempt_001/other.json"

        def historic_feature_pointer(root, result):
            self.update_state(root, lambda state: state["tasks"]["search:round_001"].update(selected_attempt=None))

        def english_without_w2(root, result):
            result["patsnap_queries"][1]["query_text"] = "TACD:(data aggregation)"

        def chinese_wildcard(root, result):
            result["patsnap_queries"][0]["query_text"] = "TACD:(数据*)"

        def english_internal_wildcard(root, result):
            result["patsnap_queries"][1]["query_text"] = "TACD:(data* W/2 acquisition)"

        def forbidden_ta(root, result):
            result["patsnap_queries"][0]["query_text"] = "TA:(数据聚合)"

        def unsorted_targets(root, result):
            result["patsnap_queries"][0]["scope"]["target_feature_ids"] = ["F1", "F0"]

        def wrong_term_source(root, result):
            result["patsnap_queries"][1]["term_groups"][0]["source"] = "F1.synonyms_en"

        def no_epo_fallback(root, result):
            self.update_evidence(root, result, 0, lambda evidence: (lambda body: body["data"].update(total_search_result_count=0) or evidence["response"].update(body=json.dumps(body, separators=(",", ":"))))(json.loads(evidence["response"]["body"])))
            self.update_evidence(root, result, 1, lambda evidence: (lambda body: body["data"].update(total_search_result_count=0) or evidence["response"].update(body=json.dumps(body, separators=(",", ":"))))(json.loads(evidence["response"]["body"])))
            self.add_fallback(result)
            result.pop("search_queries")
            result.pop("query_diversity")

        def unknown_fallback_key(root, result):
            self.update_evidence(root, result, 0, lambda evidence: (lambda body: body["data"].update(total_search_result_count=0) or evidence["response"].update(body=json.dumps(body, separators=(",", ":"))))(json.loads(evidence["response"]["body"])))
            self.update_evidence(root, result, 1, lambda evidence: (lambda body: body["data"].update(total_search_result_count=0) or evidence["response"].update(body=json.dumps(body, separators=(",", ":"))))(json.loads(evidence["response"]["body"])))
            self.add_fallback(result)
            result["selected_screen_compare_no_progress"] = True

        cases = [
            ("state cutoff", state_cutoff, False),
            ("task info cutoff", task_info_cutoff, False),
            ("invalid leap day", invalid_leap_day, False),
            ("ghost route", ghost_route, False),
            ("ghost round", ghost_round, False),
            ("round route mismatch", route_mismatch, False),
            ("paper source", paper_round, False),
            ("feature hash", feature_hash, False),
            ("feature bytes", feature_bytes, False),
            ("feature pointer", feature_pointer, False),
            ("historic feature pointer", historic_feature_pointer, True),
            ("English missing W2", english_without_w2, False),
            ("Chinese wildcard", chinese_wildcard, False),
            ("English internal wildcard", english_internal_wildcard, False),
            ("forbidden TA field", forbidden_ta, False),
            ("unsorted targets", unsorted_targets, False),
            ("wrong English term source", wrong_term_source, False),
            ("missing EPO fallback", no_epo_fallback, False),
            ("unknown fallback key", unknown_fallback_key, True),
            ("invalid route target", lambda root, result: self.update_state(root, lambda state: state["gap_source_routes"]["gap_route_001"].update(target_feature_ids=[["F1"]])), False),
        ]
        for name, mutate, expected_valid in cases:
            with self.subTest(name=name):
                root, result_path = self.fixture()
                result = json.loads(result_path.read_text(encoding="utf-8"))
                mutate(root, result)
                result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                errors = VALIDATOR.validate_task_workspace(root)
                self.assertEqual(errors == [], expected_valid, (name, errors))

    def test_malformed_container_matrix_batch_five(self):
        def malformed_epo_fallback(root, result):
            for index in (0, 1):
                self.update_evidence(root, result, index, lambda evidence: (lambda body: body["data"].update(total_search_result_count=0) or evidence["response"].update(body=json.dumps(body, separators=(",", ":"))))(json.loads(evidence["response"]["body"])))
            self.add_fallback(result)
            result["search_queries"] = []

        cases = [
            ("selected attempt list", lambda root, result: self.update_state(root, lambda state: state["tasks"]["search:round_001"].update(selected_attempt=["attempt_001"]))),
            ("tasks list", lambda root, result: self.update_state(root, lambda state: state.update(tasks=[]))),
            ("null patsnap queries", lambda root, result: result.update(patsnap_queries=None)),
            ("null input feature", lambda root, result: result.update(input_feature=None)),
            ("nested input hash", lambda root, result: result["input_feature"].update(sha256=[])),
            ("nested Feature atomic list", lambda root, result: self.update_feature(root, lambda feature: feature.update(atomic_features=[["F1"]]))),
            ("malformed EPO fallback", malformed_epo_fallback),
        ]
        for name, mutate in cases:
            with self.subTest(name=name):
                root, result_path = self.fixture()
                result = json.loads(result_path.read_text(encoding="utf-8"))
                mutate(root, result)
                result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                self.assertTrue(VALIDATOR.validate_task_workspace(root), name)


class M4EnrichmentValidationTest(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tempdir.cleanup()

    def fixture(self, **kwargs):
        return m4_fixture(tempfile.mkdtemp(dir=self.tempdir.name), **kwargs)

    def search_result(self, root):
        return json.loads((Path(root) / "attempts/search_round_001/attempt_001/result.json").read_text(encoding="utf-8"))

    def rewrite_epo(self, root, mutate):
        result = self.search_result(root)
        relative = result["enrichment_manifest"]["epo_abstract_evidence_file"]
        path = Path(root) / relative
        evidence = json.loads(path.read_text(encoding="utf-8"))
        mutate(evidence)
        evidence["call_receipt"] = VALIDATOR._m4_v2_receipt(evidence)
        path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def set_epo_recorded_at(self, root, recorded_at):
        result = self.search_result(root)
        path = Path(root) / result["enrichment_manifest"]["epo_abstract_evidence_file"]
        evidence = json.loads(path.read_text(encoding="utf-8"))
        evidence["recorded_at"] = recorded_at
        evidence["call_receipt"] = VALIDATOR._m4_v2_receipt(evidence)
        path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def test_epo_xml_projection_normalizes_nested_whitespace(self):
        parsed = VALIDATOR._m4_v2_parse_epo_abstract_xml(_nested_whitespace_abstract_xml())
        self.assertEqual(parsed[0]["abstract"], "alpha beta gamma delta epsilon leftmiddleright")

    def test_state_owned_current_pointer_rejects_forgery_and_ignores_unselected_rounds(self):
        root, _, _ = self.fixture(identity_case=True)
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])

        for pointer in (None, "round_01", "round_999", "round_000"):
            with self.subTest(pointer=pointer):
                case_root, _, _ = self.fixture(identity_case=True)
                state_path = Path(case_root) / "workflow_state.json"
                state = json.loads(state_path.read_text(encoding="utf-8"))
                if pointer is None:
                    state.pop("current_patent_gap_round_id")
                else:
                    state["current_patent_gap_round_id"] = pointer
                state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                self.assertTrue(VALIDATOR.validate_task_workspace(case_root))

        case_root, _, _ = self.fixture(identity_case=True)
        state_path = Path(case_root) / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["rounds"]["round_999"] = {"source": "patent", "search_goal": "gap_search", "gap_route_id": "gap_route_001"}
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertEqual(VALIDATOR.validate_task_workspace(case_root), [])

        state["rounds"] = dict(reversed(list(state["rounds"].items())))
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertEqual(VALIDATOR.validate_task_workspace(case_root), [])

    def test_current_gap_allows_search_stage_but_requires_screen_when_closed(self):
        root, _, _ = self.fixture(identity_case=True)
        state_path = Path(root) / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["search_loops"]["gap_search"]["status"] = "running"
        state["gap_source_routes"]["gap_route_001"].update({"status": "running", "completion_reason": None})
        state["gap_source_routes"]["gap_route_001"]["source_progress"]["patent"] = "running"
        state["rounds"]["round_001"]["status"] = "c_completed"
        state["rounds"]["round_001"].pop("screen_task_key")
        state["tasks"].pop("screen:round_001")
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])

        state["rounds"]["round_001"]["status"] = "completed"
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("screen_task_key" in error or "current screen task" in error for error in errors), errors)

    def test_epo_empty_abstract_is_provider_complete_but_screen_excludes_candidate(self):
        root, _, screen_path = self.fixture(identity_case=True)
        def empty_abstract(evidence):
            numbers = evidence["batches"][0]["publication_numbers"]
            number = numbers[0]
            abstracts = {item["requested_publication_number"]: item["abstract"] for item in evidence["results"] if item.get("abstract")}
            evidence["batches"][0]["response"]["body"] = _abstract_xml(numbers, abstracts=abstracts, empty={number})
            evidence["results"][0]["status"] = "abstract_unavailable"
            evidence["results"][0].pop("abstract", None)
        self.rewrite_epo(root, empty_abstract)

        result = self.search_result(root)
        log_path = Path(root) / result["enrichment_manifest"]["enriched_candidate_log"]
        log = json.loads(log_path.read_text(encoding="utf-8"))
        log["candidates"][0]["epo_abstract"]["status"] = "abstract_unavailable"
        log_path.write_text(json.dumps(log, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        screen = json.loads(screen_path.read_text(encoding="utf-8"))
        missing = "pn:cn100000001a1"
        screen["high_relevance"] = [item for item in screen["high_relevance"] if item["doc_id"] != missing]
        screen["new_candidate_doc_ids"].remove(missing)
        screen["excluded_results"].append({"doc_id": missing, "reason": "abstract_unavailable"})
        screen["enriched_candidate_log"]["sha256"] = hashlib.sha256(log_path.read_bytes()).hexdigest()
        screen_path.write_text(json.dumps(screen, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])

    def test_epo_date_unavailable_is_unassessed_and_not_relevant_is_rejected(self):
        root, _, screen_path = self.fixture(identity_case=True)

        def unavailable_date(evidence):
            numbers = evidence["batches"][0]["publication_numbers"]
            evidence["batches"][0]["response"]["body"] = evidence["batches"][0]["response"]["body"].replace(
                "<date>20240101</date>", "<date>not-a-date</date>", 1
            )
            evidence["results"][0] = {
                "requested_publication_number": numbers[0],
                "status": "publication_date_unavailable",
                "publication_number": numbers[0],
            }
        self.rewrite_epo(root, unavailable_date)

        result = self.search_result(root)
        log_path = Path(root) / result["enrichment_manifest"]["enriched_candidate_log"]
        log = json.loads(log_path.read_text(encoding="utf-8"))
        log["candidates"][0]["epo_abstract"]["status"] = "publication_date_unavailable"
        log_path.write_text(json.dumps(log, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        screen = json.loads(screen_path.read_text(encoding="utf-8"))
        missing = "pn:cn100000001a1"
        screen["high_relevance"] = [item for item in screen["high_relevance"] if item["doc_id"] != missing]
        screen["new_candidate_doc_ids"].remove(missing)
        screen.setdefault("unassessed", []).append({"doc_id": missing, "reason": "publication_date_unavailable"})
        screen["enriched_candidate_log"]["sha256"] = hashlib.sha256(log_path.read_bytes()).hexdigest()
        screen_path.write_text(json.dumps(screen, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])

        screen["unassessed"] = []
        screen["not_relevant"].append({"doc_id": missing})
        screen_path.write_text(json.dumps(screen, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("EPO abstract" in error or "unavailable" in error for error in errors), errors)

    def test_paid_query_and_result_draft_preflights_reuse_canonical_validator(self):
        root, search_path, _ = self.fixture(identity_case=True)
        search = json.loads(search_path.read_text(encoding="utf-8"))
        feature_path = Path(root) / search["input_feature"]["result_file"]
        query_path = search_path.parent / "query_draft.json"
        query_path.write_text(json.dumps(search["patsnap_queries"][0], ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertEqual(VALIDATOR.validate_patsnap_query_file(feature_path, query_path, "gap_route_001", ["F1"]), [])

        query = json.loads(query_path.read_text(encoding="utf-8"))
        query["term_groups"][0]["terms"] = ["数据", "聚合"]
        query_path.write_text(json.dumps(query, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertTrue(VALIDATOR.validate_patsnap_query_file(feature_path, query_path, "gap_route_001", ["F1"]))

        feature = json.loads(feature_path.read_text(encoding="utf-8"))
        second = json.loads(json.dumps(feature["atomic_features"][0], ensure_ascii=False))
        second["id"] = "F2"
        feature["atomic_features"][0].update({"retrieval_priority": 1, "retrieval_reason": "route-distinguishing claim action"})
        second.update({"retrieval_priority": 2, "retrieval_reason": "lower-priority claim step"})
        feature["atomic_features"].append(second)
        priority_feature_path = search_path.parent / "priority-feature.json"
        priority_feature_path.write_text(json.dumps(feature, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        priority_query_path = search_path.parent / "priority-query.json"
        priority_query_path.write_text(json.dumps(search["patsnap_queries"][0], ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertTrue(
            VALIDATOR.validate_patsnap_query_file(
                priority_feature_path,
                priority_query_path,
                "gap_route_001",
                ["F1", "F2"],
                retrieval_targets=["F2"],
            )
        )

        self.assertEqual(VALIDATOR.validate_search_attempt_draft(Path(root), search_path), [])
        draft_path = search_path.parent / "result.preflight.json"
        for key in ("enriched_candidate_log", "publication_number_handoff", "epo_abstract_evidence_file"):
            search["enrichment_manifest"][key] = Path(search["enrichment_manifest"][key]).name
        draft_path.write_text(json.dumps(search, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertTrue(VALIDATOR.validate_search_attempt_draft(Path(root), draft_path))

    def test_selected_patsnap_requires_a_complete_v2_handoff(self):
        root, search_path, screen_path = self.fixture(identity_case=True)
        search = json.loads(search_path.read_text(encoding="utf-8"))
        handoff_path = Path(root) / search["enrichment_manifest"]["publication_number_handoff"]
        handoff = json.loads(handoff_path.read_text(encoding="utf-8"))
        handoff["candidates"][0]["publication_number"] = "CN999999999A1"
        handoff_path.write_text(json.dumps(handoff, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        screen = json.loads(screen_path.read_text(encoding="utf-8"))
        screen["input_search"]["sha256"] = hashlib.sha256(search_path.read_bytes()).hexdigest()
        screen_path.write_text(json.dumps(screen, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertTrue(VALIDATOR.validate_task_workspace(root))

    def test_gap_completion_cannot_be_reclassified_as_historical_v2(self):
        for name in ("round_000", "strip_task_keys", "contract4"):
            with self.subTest(name=name):
                root, search_path, screen_path = self.fixture(identity_case=True)
                state_path = Path(root) / "workflow_state.json"
                state = json.loads(state_path.read_text(encoding="utf-8"))
                state.pop("current_patent_gap_round_id", None)
                if name == "round_000":
                    state["rounds"]["round_000"] = state["rounds"].pop("round_001")
                    state["rounds"]["round_000"]["retrieval_contract_version"] = 2
                    for path in (search_path, screen_path):
                        result = json.loads(path.read_text(encoding="utf-8"))
                        result["round_id"] = "round_000"
                        path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                elif name == "strip_task_keys":
                    state["rounds"]["round_001"].pop("search_task_key")
                    state["rounds"]["round_001"].pop("screen_task_key")
                else:
                    state["contract_version"] = 4
                state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                errors = VALIDATOR.validate_task_workspace(root)
                self.assertTrue(any("current_patent_gap_round_id" in error or "contract_version" in error for error in errors))

        root, search_path = canonical_v3_fixture(tempfile.mkdtemp(dir=self.tempdir.name), search_selected=None)
        state = json.loads((Path(root) / "workflow_state.json").read_text(encoding="utf-8"))
        historical = valid_search_result()
        historical.update({"task_key": "search:round_001", "attempt_id": "attempt_001", "round_id": "round_000", "search_goal": "gap_search"})
        state["rounds"]["round_000"] = state["rounds"].pop("round_001")
        state["rounds"]["round_000"]["retrieval_contract_version"] = 2
        state["tasks"]["search:round_001"]["selected_attempt"] = "attempt_001"
        search_path.write_text(json.dumps(historical, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        state["search_gap_exists"] = True
        (Path(root) / "workflow_state.json").write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])

    def test_no_round_completion_exception_requires_all_sources_failed(self):
        route = {"status": "completed", "completion_reason": "both_sources_terminated",
                 "source_progress": {"paper": "failed", "patent": "blocked"}}
        state = {"rounds": {}, "search_loops": {"gap_search": {"status": "completed"}},
                 "gap_source_routes": {"route_1": route}}
        self.assertFalse(VALIDATOR._m4_gap_completion_claimed(state))
        for progress in ("completed", "running", "not_started", "not_needed"):
            with self.subTest(progress=progress):
                route["source_progress"]["patent"] = progress
                self.assertTrue(VALIDATOR._m4_gap_completion_claimed(state))
        state["gap_source_routes"] = {}
        self.assertTrue(VALIDATOR._m4_gap_completion_claimed(state))

    def test_screen_draft_queue_binds_published_path_and_final_rejects_draft(self):
        root, _, result_path = self.fixture(identity_case=True)
        root = Path(root)
        state = json.loads((root / "workflow_state.json").read_text())
        result = json.loads(result_path.read_text())
        task_key = result["task_key"]
        task = state["tasks"][task_key]
        attempt = task["attempts"][0]
        result["need_fulltext"] = [{
            "doc_id": result["high_relevance"][0]["doc_id"], "doc_type": "patent",
            "source_round_id": result["round_id"], "search_goal": "gap_search",
            "d_result_file": str(result_path.relative_to(root)),
        }]
        draft_path = result_path.with_name("result.preflight.json")
        errors = []
        VALIDATOR.validate_screen_v3_attempt(
            root, result_path.parent, draft_path, task_key, attempt["attempt_id"],
            task, attempt, state, result, errors, preflight=True)
        self.assertEqual(errors, [])
        result["need_fulltext"][0]["d_result_file"] = str(draft_path.relative_to(root))
        for path, preflight in ((draft_path, True), (result_path, False)):
            errors = []
            VALIDATOR.validate_screen_v3_attempt(
                root, result_path.parent, path, task_key, attempt["attempt_id"],
                task, attempt, state, result, errors, preflight=preflight)
            self.assertTrue(any("fulltext pointer" in error for error in errors), errors)

    def test_gap_completion_detector_uses_only_completion_signals(self):
        for name in ("loop", "route_progress", "route_status"):
            with self.subTest(name=name):
                root, _ = canonical_v3_fixture(tempfile.mkdtemp(dir=self.tempdir.name), search_selected=None)
                state_path = Path(root) / "workflow_state.json"
                state = json.loads(state_path.read_text(encoding="utf-8"))
                if name == "loop":
                    state["search_loops"]["gap_search"]["status"] = "completed"
                elif name == "route_progress":
                    state["gap_source_routes"]["gap_route_001"]["source_progress"]["patent"] = "completed"
                else:
                    state["gap_source_routes"]["gap_route_001"].update({"status": "completed", "completion_reason": "covered_by_preferred_source"})
                state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                errors = VALIDATOR.validate_task_workspace(root)
                self.assertTrue(any("current_patent_gap_round_id" in error for error in errors))

    def test_duplicate_json_keys_fail_closed_in_state_result_and_raw(self):
        root, search_path, _ = self.fixture(identity_case=True)
        state_path = Path(root) / "workflow_state.json"
        state_text = state_path.read_text(encoding="utf-8")
        state_path.write_text(state_text.replace('  "rounds": {\n', '  "rounds": {\n    "round_001": {},\n', 1), encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("duplicate JSON key" in error for error in errors))

        root, search_path, _ = self.fixture(identity_case=True)
        result_text = search_path.read_text(encoding="utf-8")
        search_path.write_text(result_text.replace('  "task_key": "search:round_001",\n', '  "task_key": "search:round_001",\n  "task_key": "search:round_001",\n', 1), encoding="utf-8")
        self.assertTrue(any("duplicate JSON key" in error for error in VALIDATOR.validate_task_workspace(root)))

        root, search_path, _ = self.fixture(identity_case=True)
        search = json.loads(search_path.read_text(encoding="utf-8"))
        evidence_path = Path(root) / search["patsnap_calls"][0]["evidence_file"]
        evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
        evidence["response"]["body"] = '{"status":true,"status":true,"error_code":0,"data":{"results":[],"result_count":0,"total_search_result_count":3}}'
        evidence_path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertTrue(any("duplicate JSON key" in error for error in VALIDATOR.validate_task_workspace(root)))

    def test_search_diagnostics_and_screen_completion_are_single_truth(self):
        root, search_path, screen_path = self.fixture(identity_case=True)
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])
        search = json.loads(search_path.read_text(encoding="utf-8"))
        search["query_diagnostics"]["claim_scope_recall_query_present"] = True
        search_path.write_text(json.dumps(search, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        screen = json.loads(screen_path.read_text(encoding="utf-8"))
        screen["input_search"]["sha256"] = hashlib.sha256(search_path.read_bytes()).hexdigest()
        screen_path.write_text(json.dumps(screen, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertTrue(VALIDATOR.validate_task_workspace(root))

        root, _, screen_path = self.fixture(identity_case=True)
        screen = json.loads(screen_path.read_text(encoding="utf-8"))
        screen["coverage_observations"]["claim_scope_recall_query_present"] = True
        screen_path.write_text(json.dumps(screen, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertTrue(VALIDATOR.validate_task_workspace(root))

        for field, value in (("is_valid_round", False), ("summary", "Coverage is complete.")):
            with self.subTest(field=field):
                case_root, _, case_screen = self.fixture(identity_case=True)
                payload = json.loads(case_screen.read_text(encoding="utf-8"))
                payload[field] = value
                case_screen.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                receipt = VALIDATOR.validate_task_workspace_diagnostics(case_root)
                expected = field
                self.assertTrue(any(expected in item["message"] for item in receipt["warnings"]))

        root, _, screen_path = self.fixture(identity_case=True)
        screen = json.loads(screen_path.read_text(encoding="utf-8"))
        for item in screen["high_relevance"]:
            item["matched_features"] = []
        screen["coverage_observations"].update({"covered_feature_ids": [], "unsearched_essential_feature_ids": [], "gap_features_for_search": ["F1"]})
        screen["re_search_needed"] = True
        screen["re_search_suggestion"] = {"reason": "uncovered feature", "keyword_adjustment": "search F1"}
        screen["summary"] = "Coverage incomplete; re-search is required."
        screen_path.write_text(json.dumps(screen, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])

    def test_claim_scope_and_narrowing_use_accepted_query_provenance_only(self):
        claim = {"purpose": "claim_scope_recall", "accepted": False, "mandatory_terms_not_in_feature": ["narrowing"]}
        machine = {"purpose": "machine_translation_proximity", "accepted": True, "mandatory_terms_not_in_feature": ["narrowing"]}
        result = {"search_queries": {"epo": [claim]}}
        self.assertEqual(
            VALIDATOR._m4_query_diagnostics({}, {}, result),
            {"attempted_tracks": [], "accepted_tracks": [], "claim_scope_recall_query_present": False, "narrowing_terms_required_by_all_accepted_queries": []},
        )

        result["search_queries"]["epo"].append(machine)
        self.assertEqual(VALIDATOR._m4_query_diagnostics({}, {}, result)["claim_scope_recall_query_present"], False)
        result["search_queries"]["epo"][0]["accepted"] = True
        diagnostics = VALIDATOR._m4_query_diagnostics({}, {}, result)
        self.assertTrue(diagnostics["claim_scope_recall_query_present"])
        self.assertEqual(diagnostics["narrowing_terms_required_by_all_accepted_queries"], ["narrowing"])

        patsnap_claim = {"purpose": "claim_scope_recall", "mandatory_terms_not_in_feature": ["narrowing"]}
        self.assertFalse(VALIDATOR._m4_query_diagnostics({"claim": patsnap_claim}, {"claim": {"last_accepted": None}}, {})["claim_scope_recall_query_present"])
        patsnap = VALIDATOR._m4_query_diagnostics({"claim": patsnap_claim}, {"claim": {"last_accepted": {}}}, {})
        self.assertTrue(patsnap["claim_scope_recall_query_present"])
        self.assertEqual(patsnap["narrowing_terms_required_by_all_accepted_queries"], ["narrowing"])

    def test_screen_rankings_partition_every_candidate_exactly_once(self):
        cases = {
            "rankings_nonempty_business_empty": lambda screen, keys: screen.update({
                "high_relevance": [], "low_relevance": [], "not_relevant": [],
                "duplicate_doc_ids": [], "excluded_results": [], "new_candidate_doc_ids": [],
            }),
            "one_ranked_candidate_missing": lambda screen, keys: screen.update(screen_business(keys[:-1])),
            "candidate_repeated_across_classes": lambda screen, keys: (
                screen.update(screen_business(keys)),
                screen["low_relevance"].append(dict(screen["high_relevance"][0])),
            ),
            "new_candidate_extra": lambda screen, keys: (
                screen.update(screen_business(keys)),
                screen["new_candidate_doc_ids"].append("fabricated"),
            ),
            "new_candidate_missing": lambda screen, keys: (
                screen.update(screen_business(keys)),
                screen["new_candidate_doc_ids"].pop(),
            ),
        }
        for name, mutate in cases.items():
            with self.subTest(name=name):
                root, _, screen_path = self.fixture(identity_case=True)
                screen = json.loads(screen_path.read_text(encoding="utf-8"))
                keys = sorted({item["candidate_key"] for item in screen["candidate_rankings"]})
                mutate(screen, keys)
                screen_path.write_text(json.dumps(screen, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                self.assertTrue(VALIDATOR.validate_task_workspace(root))

    def test_selected_epo_fallback_rankings_bind_to_raw_search_output(self):
        def write(root, screen_path, screen):
            screen_path.write_text(json.dumps(screen, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            return VALIDATOR.validate_task_workspace(root)

        def missing(screen):
            screen["candidate_rankings"].pop()

        def extra(screen):
            ranking = dict(screen["candidate_rankings"][0])
            ranking.update(candidate_key="fabricated", rank=4)
            screen["candidate_rankings"].append(ranking)
            screen.update(screen_business(["EP-1", "EP-2", "EP-3", "fabricated"]))

        def duplicate(screen):
            screen["candidate_rankings"].append(dict(screen["candidate_rankings"][0]))

        def mismatched_query(screen):
            screen["candidate_rankings"][0]["query_id"] = "epo_q_2"

        def fabricated_rank(screen):
            screen["candidate_rankings"][0]["rank"] = 4

        cases = {
            "missing ranking": missing,
            "extra ranking": extra,
            "duplicate ranking": duplicate,
            "unaccepted query": mismatched_query,
            "fabricated rank": fabricated_rank,
        }
        for name, mutate in cases.items():
            with self.subTest(name=name):
                root, _, screen_path, _ = epo_fallback_fixture(
                    tempfile.mkdtemp(dir=self.tempdir.name), ["EP-1", "EP-2", "EP-3"]
                )
                screen = json.loads(screen_path.read_text(encoding="utf-8"))
                mutate(screen)
                errors = write(root, screen_path, screen)
                self.assertTrue(any("EPO rankings" in error or "raw" in error or "exactly cover" in error for error in errors))

        root, search_path, screen_path, raw_relative = epo_fallback_fixture(
            tempfile.mkdtemp(dir=self.tempdir.name), ["EP-1", "EP-2", "EP-3"]
        )
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])
        raw_path = Path(root) / raw_relative
        raw = json.loads(raw_path.read_text(encoding="utf-8"))
        raw["results"][0]["id"] = "raw-mismatch"
        raw_path.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertTrue(VALIDATOR.validate_task_workspace(root))

        root, search_path, screen_path, raw_relative = epo_fallback_fixture(
            tempfile.mkdtemp(dir=self.tempdir.name), ["EP-1", "EP-2", "EP-3"]
        )
        raw_path = Path(root) / raw_relative
        raw = json.loads(raw_path.read_text(encoding="utf-8"))
        raw["results"][1]["id"] = raw["results"][0]["id"]
        raw_path.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertTrue(VALIDATOR.validate_task_workspace(root))

        root, search_path, screen_path, raw_relative = epo_fallback_fixture(
            tempfile.mkdtemp(dir=self.tempdir.name), ["EP-1", "EP-2", "EP-3"]
        )
        search = json.loads(search_path.read_text(encoding="utf-8"))
        search["search_queries"]["epo"][1].update(accepted=True, query_id="epo_q_1", log_file=raw_relative)
        search_path.write_text(json.dumps(search, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        screen = json.loads(screen_path.read_text(encoding="utf-8"))
        screen["input_search"]["sha256"] = hashlib.sha256(search_path.read_bytes()).hexdigest()
        screen_path.write_text(json.dumps(screen, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertTrue(VALIDATOR.validate_task_workspace(root))

    def test_p002_and_epo_identity_conflicts_fail_closed(self):
        root, search_path, _ = self.fixture(identity_case=True)
        search = json.loads(search_path.read_text(encoding="utf-8"))
        p002_path = Path(root) / next(call["evidence_file"] for call in search["patsnap_calls"] if call["query_id"] == "q_zh" and call["role"] == "materialize")
        evidence = json.loads(p002_path.read_text(encoding="utf-8"))
        body = json.loads(evidence["response"]["body"])
        body["data"]["results"][0]["patent_number"] = "DIFFERENT-ALIAS"
        evidence["response"]["body"] = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
        evidence["call_receipt"] = VALIDATOR._v3_receipt(evidence["request"], evidence["response"], evidence["recorded_at"])
        p002_path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertTrue(VALIDATOR.validate_task_workspace(root))

        root, search_path, _ = self.fixture(identity_case=True)
        search = json.loads(search_path.read_text(encoding="utf-8"))
        epo_path = Path(root) / search["enrichment_manifest"]["epo_abstract_evidence_file"]
        evidence = json.loads(epo_path.read_text(encoding="utf-8"))
        evidence["results"][0]["publication_number"] = "CN999999999A1"
        evidence["call_receipt"] = VALIDATOR._m4_v2_receipt(evidence)
        epo_path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertTrue(VALIDATOR.validate_task_workspace(root))

    def test_epo_identity_graph_rejects_wrong_publications(self):
        root, _, _ = self.fixture(identity_case=True)

        def wrong_pn(evidence):
            evidence["results"][0]["publication_number"] = "CN999999999A1"

        self.rewrite_epo(root, wrong_pn)
        self.assertTrue(VALIDATOR.validate_task_workspace(root))

        root, _, _ = self.fixture(identity_case=True)

        def wrong_requested(evidence):
            evidence["results"][0]["requested_publication_number"] = "CN999999999A1"

        self.rewrite_epo(root, wrong_requested)
        self.assertTrue(VALIDATOR.validate_task_workspace(root))

    def test_epo_result_requires_actual_publication_identity(self):
        root, _, _ = self.fixture(identity_case=True)

        def omit_publication(evidence):
            evidence["results"][0].pop("publication_number", None)

        self.rewrite_epo(root, omit_publication)
        self.assertTrue(VALIDATOR.validate_task_workspace(root))

    def test_sol_round_three_epo_accepted_query_binds_raw_total_and_cql(self):
        root, search_path, screen_path, _ = epo_fallback_fixture(
            tempfile.mkdtemp(dir=self.tempdir.name), ["EP-1", "EP-2", "EP-3"]
        )
        search = json.loads(search_path.read_text(encoding="utf-8"))
        accepted = next(query for query in search["search_queries"]["epo"] if query["accepted"])
        accepted["total_results"] = 0
        search_path.write_text(json.dumps(search, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        screen = json.loads(screen_path.read_text(encoding="utf-8"))
        screen["input_search"]["sha256"] = hashlib.sha256(search_path.read_bytes()).hexdigest()
        screen_path.write_text(json.dumps(screen, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertTrue(VALIDATOR.validate_task_workspace(root))

        root, search_path, screen_path, _ = epo_fallback_fixture(
            tempfile.mkdtemp(dir=self.tempdir.name), ["EP-1", "EP-2", "EP-3"]
        )
        search = json.loads(search_path.read_text(encoding="utf-8"))
        accepted = next(query for query in search["search_queries"]["epo"] if query["accepted"])
        accepted["cql"] = "ta=fabricated"
        accepted["term_groups"] = [{"terms": ["fabricated"], "source": accepted["term_groups"][0]["source"]}]
        search_path.write_text(json.dumps(search, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        screen = json.loads(screen_path.read_text(encoding="utf-8"))
        screen["input_search"]["sha256"] = hashlib.sha256(search_path.read_bytes()).hexdigest()
        screen_path.write_text(json.dumps(screen, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertTrue(VALIDATOR.validate_task_workspace(root))

    def test_epo_raw_request_metadata_hash_path_and_cutoff_are_bound(self):
        mutations = {
            "cutoff": lambda raw: raw["request"].update(cutoff="20230101"),
            "max_results": lambda raw: raw["request"].update(max_results=79),
            "output_path": lambda raw: raw["request"].update(output_path="/tmp/other-epo-output.json"),
            "query_hash": lambda raw: raw.update(query_sha256="0" * 64),
        }
        for name, mutate in mutations.items():
            with self.subTest(name=name):
                root, _, _, raw_relative = epo_fallback_fixture(
                    tempfile.mkdtemp(dir=self.tempdir.name), ["EP-1", "EP-2", "EP-3"]
                )
                raw_path = Path(root) / raw_relative
                raw = json.loads(raw_path.read_text(encoding="utf-8"))
                mutate(raw)
                raw_path.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                self.assertTrue(VALIDATOR.validate_task_workspace(root), name)

    def test_sol_round_three_historical_selected_v2_round_is_immutable(self):
        root, _, _ = self.fixture(identity_case=True)
        root = Path(root)
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["rounds"]["round_000"] = {
            "retrieval_contract_version": 2,
            "search_goal": "gap_search",
            "gap_route_id": "gap_route_001",
            "search_task_key": "search:round_000",
            "screen_task_key": "screen:round_000",
            "source": "patent",
        }
        for agent, factory in (("search", valid_search_result), ("screen", valid_screen_result)):
            task_key = f"{agent}:round_000"
            relative = f"attempts/{agent}_round_000/attempt_001/result.json"
            path = root / relative
            result = factory()
            result.update(retrieval_contract_version=2, task_key=task_key, attempt_id="attempt_001", round_id="round_000", search_goal="gap_search")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            state["tasks"][task_key] = {
                "agent": agent,
                "selected_attempt": "attempt_001",
                "attempts": [{
                    "attempt_id": "attempt_001",
                    "attempt_dir": str(path.parent.relative_to(root)),
                    "output_file": relative,
                    "artifact_files": [],
                    "status": "completed",
                }],
            }
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])

    def test_selected_historical_v3_stays_bound_after_pointer_moves_and_v2_downgrade_fails(self):
        root, search_path, screen_path = self.fixture(identity_case=True)
        root = Path(root)
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        old_prefix = "attempts/search_round_001/attempt_001"
        new_prefix = "attempts/search_round_002/attempt_001"
        old_screen_prefix = "attempts/screen_round_001/attempt_001"
        new_screen_prefix = "attempts/screen_round_002/attempt_001"
        shutil.copytree(root / old_prefix, root / new_prefix)
        shutil.copytree(root / old_screen_prefix, root / new_screen_prefix)

        def replace_paths(value):
            if isinstance(value, str):
                return value.replace(str(root / old_prefix), str(root / new_prefix)).replace(old_prefix, new_prefix).replace(old_screen_prefix, new_screen_prefix)
            if isinstance(value, list):
                return [replace_paths(item) for item in value]
            if isinstance(value, dict):
                return {key: replace_paths(item) for key, item in value.items()}
            return value

        new_search_path = root / new_prefix / "result.json"
        new_search = replace_paths(json.loads(new_search_path.read_text(encoding="utf-8")))
        new_search.update(task_key="search:round_002", round_id="round_002")
        for path in (root / new_prefix).rglob("*.json"):
            if path == new_search_path:
                continue
            value = replace_paths(json.loads(path.read_text(encoding="utf-8")))
            if value.get("provider") == "patsnap":
                value["call_receipt"] = VALIDATOR._v3_receipt(value["request"], value["response"], value.get("recorded_at"))
            elif value.get("provider") == "epo":
                value["call_receipt"] = VALIDATOR._m4_v2_receipt(value)
            path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        new_search_path.write_text(json.dumps(new_search, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        new_screen_path = root / new_screen_prefix / "result.json"
        new_screen = replace_paths(json.loads(new_screen_path.read_text(encoding="utf-8")))
        new_screen.update(task_key="screen:round_002", round_id="round_002")
        new_screen["input_search"].update(task_key="search:round_002", result_file=str(new_search_path.relative_to(root)), sha256=hashlib.sha256(new_search_path.read_bytes()).hexdigest())
        log_path = root / new_search["enrichment_manifest"]["enriched_candidate_log"]
        new_screen["enriched_candidate_log"]["sha256"] = hashlib.sha256(log_path.read_bytes()).hexdigest()
        new_screen_path.write_text(json.dumps(new_screen, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        state["rounds"]["round_002"] = replace_paths(state["rounds"]["round_001"])
        state["rounds"]["round_002"].update(retrieval_contract_version=3, search_task_key="search:round_002", screen_task_key="screen:round_002")
        state["tasks"]["search:round_002"] = replace_paths(state["tasks"]["search:round_001"])
        state["tasks"]["screen:round_002"] = replace_paths(state["tasks"]["screen:round_001"])
        state["current_patent_gap_round_id"] = "round_002"
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])

        historical_search = json.loads(search_path.read_text(encoding="utf-8"))
        historical_search["retrieval_contract_version"] = 2
        search_path.write_text(json.dumps(historical_search, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertTrue(any("authoritative round marker" in error or "retrieval_contract_version" in error for error in VALIDATOR.validate_task_workspace(root)))

    def test_current_selected_v3_requires_round_migration_marker(self):
        root, _, _ = self.fixture(identity_case=True)
        state_path = Path(root) / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        for marker in ("absent", None, 2):
            if marker == "absent":
                state["rounds"]["round_001"].pop("retrieval_contract_version", None)
            else:
                state["rounds"]["round_001"]["retrieval_contract_version"] = marker
            state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            errors = VALIDATOR.validate_task_workspace(root)
            self.assertTrue(any("migration marker" in error or "round marker" in error for error in errors), marker)

    def test_pseudoleggacy_attempt_id_cannot_bypass_current_marker(self):
        root, search_path, screen_path = self.fixture(identity_case=True)
        root = Path(root)
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["rounds"]["round_001"].pop("retrieval_contract_version")
        for agent, path in (("search", search_path), ("screen", screen_path)):
            task_key = f"{agent}:round_001"
            result = json.loads(path.read_text(encoding="utf-8"))
            result["retrieval_contract_version"] = 2
            result["attempt_id"] = "attempt_legacy_001"
            path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            task = state["tasks"][task_key]
            task["selected_attempt"] = "attempt_legacy_001"
            task["attempts"][0]["attempt_id"] = "attempt_legacy_001"
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("contract-5" in error or "migration marker" in error for error in errors))

    def test_round_task_reverse_mapping_must_be_unique_and_result_round_id_cannot_select(self):
        for mode in ("missing", "duplicate", "result_alias"):
            with self.subTest(mode=mode):
                root, search_path, _ = self.fixture(identity_case=True)
                root = Path(root)
                state_path = root / "workflow_state.json"
                state = json.loads(state_path.read_text(encoding="utf-8"))
                if mode == "missing":
                    state["rounds"]["round_001"].pop("search_task_key")
                elif mode == "duplicate":
                    state["rounds"]["round_002"] = dict(state["rounds"]["round_001"])
                else:
                    state["rounds"]["round_000"] = {
                        "retrieval_contract_version": 3,
                        "search_goal": "novelty_search",
                        "gap_route_id": "gap_route_001",
                        "search_task_key": "search:old",
                        "source": "patent",
                    }
                    search = json.loads(search_path.read_text(encoding="utf-8"))
                    search["round_id"] = "round_000"
                    search_path.write_text(json.dumps(search, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                errors = VALIDATOR.validate_task_workspace(root)
                self.assertTrue(any("round" in error and ("task" in error or "authoritative" in error or "pointer" in error) for error in errors))

    def test_historical_round_uses_state_sequence_not_attempt_name(self):
        root, _, _ = self.fixture(identity_case=True)
        root = Path(root)
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["rounds"]["round_000"] = {
            "search_goal": "gap_search",
            "gap_route_id": "gap_route_001",
            "search_task_key": "search:round_000",
            "screen_task_key": "screen:round_000",
            "source": "patent",
        }
        for agent, factory in (("search", valid_search_result), ("screen", valid_screen_result)):
            task_key = f"{agent}:round_000"
            relative = f"attempts/{agent}_round_000/attempt_001/result.json"
            path = root / relative
            result = factory()
            result.update({"retrieval_contract_version": 2, "task_key": task_key, "attempt_id": "attempt_001", "round_id": "round_000", "search_goal": "gap_search"})
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            state["tasks"][task_key] = {
                "agent": agent,
                "selected_attempt": "attempt_001",
                "attempts": [{
                    "attempt_id": "attempt_001",
                    "attempt_dir": str(path.parent.relative_to(root)),
                    "output_file": relative,
                    "artifact_files": [],
                    "status": "completed",
                }],
            }
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])

    def test_new_contract5_gap_round_cannot_downgrade_without_marker(self):
        root, search_path, screen_path = self.fixture(identity_case=True)
        root = Path(root)
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["rounds"]["round_001"].pop("retrieval_contract_version")
        search = valid_search_result()
        search.update({
            "retrieval_contract_version": 2,
            "task_key": "search:round_001",
            "attempt_id": "attempt_001",
            "round_id": "round_001",
            "search_goal": "gap_search",
        })
        screen = valid_screen_result()
        screen.update({
            "retrieval_contract_version": 2,
            "task_key": "screen:round_001",
            "attempt_id": "attempt_001",
            "round_id": "round_001",
            "search_goal": "gap_search",
        })
        search_path.write_text(json.dumps(search, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        screen_path.write_text(json.dumps(screen, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("contract-5" in error or "migration marker" in error for error in errors))

    def test_marker_three_contract5_gap_round_cannot_use_v2(self):
        root, search_path, screen_path = self.fixture(identity_case=True)
        search = valid_search_result()
        search.update({
            "retrieval_contract_version": 2,
            "task_key": "search:round_001",
            "attempt_id": "attempt_001",
            "round_id": "round_001",
            "search_goal": "gap_search",
        })
        screen = valid_screen_result()
        screen.update({
            "retrieval_contract_version": 2,
            "task_key": "screen:round_001",
            "attempt_id": "attempt_001",
            "round_id": "round_001",
            "search_goal": "gap_search",
        })
        search_path.write_text(json.dumps(search, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        screen_path.write_text(json.dumps(screen, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("current contract-5 gap" in error or "retrieval_contract_version" in error for error in errors))

    def test_missing_marker_cannot_be_hidden_by_unselecting_v2_attempts(self):
        root, search_path, screen_path = self.fixture(identity_case=True)
        root = Path(root)
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["rounds"]["round_001"].pop("retrieval_contract_version")
        state["tasks"]["search:round_001"]["selected_attempt"] = None
        state["tasks"]["screen:round_001"]["selected_attempt"] = None
        search = valid_search_result()
        search.update({
            "retrieval_contract_version": 2,
            "task_key": "search:round_001",
            "attempt_id": "attempt_001",
            "round_id": "round_001",
            "search_goal": "gap_search",
        })
        screen = valid_screen_result()
        screen.update({
            "retrieval_contract_version": 2,
            "task_key": "screen:round_001",
            "attempt_id": "attempt_001",
            "round_id": "round_001",
            "search_goal": "gap_search",
        })
        search_path.write_text(json.dumps(search, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        screen_path.write_text(json.dumps(screen, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertTrue(VALIDATOR.validate_task_workspace(root))

    def test_screen_v3_coverage_feature_ids_must_be_selected_feature_ids(self):
        root, _, screen_path = self.fixture(identity_case=True)
        screen = json.loads(screen_path.read_text(encoding="utf-8"))
        screen["coverage_observations"]["covered_feature_ids"] = ["fabricated"]
        screen_path.write_text(json.dumps(screen, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("covered_feature_ids" in error for error in errors))

    def test_screen_v3_accepted_track_coverage_cannot_be_false(self):
        root, _, screen_path, _ = epo_fallback_fixture(
            tempfile.mkdtemp(dir=self.tempdir.name), ["EP-1", "EP-2", "EP-3"]
        )
        screen = json.loads(screen_path.read_text(encoding="utf-8"))
        screen["coverage_observations"]["machine_translation_track_accepted"] = False
        screen_path.write_text(json.dumps(screen, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(errors)

    def test_screen_v3_track_sets_are_bound_to_real_patsnap_provenance(self):
        root, _, screen_path = self.fixture(identity_case=True)
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertEqual(errors, [])

        screen = json.loads(screen_path.read_text(encoding="utf-8"))
        coverage = screen["coverage_observations"]
        coverage["native_expression_track_attempted"] = True
        coverage["native_expression_track_accepted"] = True
        screen_path.write_text(json.dumps(screen, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("track" in error or "authoritative" in error for error in errors))

    def test_screen_v3_matched_features_and_coverage_are_exact(self):
        root, _, screen_path = self.fixture(identity_case=True)
        screen = json.loads(screen_path.read_text(encoding="utf-8"))
        screen["high_relevance"][0]["matched_features"] = ["F1", "F1"]
        screen_path.write_text(json.dumps(screen, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("matched_features" in error or "feature" in error for error in errors))

        root, _, screen_path = self.fixture(identity_case=True)
        screen = json.loads(screen_path.read_text(encoding="utf-8"))
        screen["coverage_observations"]["covered_feature_ids"] = []
        screen_path.write_text(json.dumps(screen, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("covered_feature_ids" in error or "re_search_needed" in error for error in errors))

    def test_screen_counts_only_evidence_backed_incidental_match(self):
        result = valid_screen_result()
        result.update({
            "retrieval_contract_version": 3,
            "task_key": "screen:round_001",
            "attempt_id": "attempt_001",
            "round_id": "round_001",
            "search_goal": "gap_search",
            "candidate_rankings": [{"candidate_key": "D1"}],
        })
        candidate = {
            "doc_id": "D1",
            "doc_type": "patent",
            "title": "Candidate",
            "relevance_score": 0.9,
            "matched_features": ["F2"],
            "unmatched_features": [],
            "technical_field_match": True,
            "reason": "high relevance with direct evidence",
        }
        result["high_relevance"] = [candidate]
        result["new_candidate_doc_ids"] = ["D1"]
        result["coverage_observations"].update({
            "covered_feature_ids": ["F2"],
            "unsearched_essential_feature_ids": [],
            "gap_features_for_search": ["F1"],
        })
        result["re_search_needed"] = True
        result["summary"] = "Coverage incomplete; re-search is required."
        result["re_search_suggestion"] = {"reason": "search F1", "keyword_adjustment": "add F1"}
        errors = []
        VALIDATOR._m4_validate_screen_business(
            Path("."), Path("screen.json"), result, errors,
            selected_feature_ids={"F1", "F2"},
            accepted_feature_ids={"F1"},
        )
        self.assertEqual(errors, [])

        result["coverage_observations"]["covered_feature_ids"] = ["F2"]
        result["high_relevance"][0]["matched_features"] = []
        errors = []
        VALIDATOR._m4_validate_screen_business(
            Path("."), Path("screen.json"), result, errors,
            selected_feature_ids={"F1", "F2"},
            accepted_feature_ids={"F1"},
        )
        self.assertTrue(any("covered_feature_ids" in error for error in errors))

    def test_screen_gap_uses_retrieval_subset_not_omitted_legal_feature(self):
        result = valid_screen_result()
        result.update({
            "retrieval_contract_version": 3,
            "task_key": "screen:round_001",
            "attempt_id": "attempt_001",
            "round_id": "round_001",
            "search_goal": "gap_search",
            "candidate_rankings": [{"candidate_key": "D1"}],
        })
        result["high_relevance"] = [{
            "doc_id": "D1",
            "doc_type": "patent",
            "title": "Candidate",
            "relevance_score": 0.9,
            # F2 remains legal provenance but was intentionally not a retrieval target.
            "matched_features": ["F2"],
            "unmatched_features": [],
            "technical_field_match": True,
            "reason": "high relevance with direct evidence",
        }]
        result["new_candidate_doc_ids"] = ["D1"]
        result["coverage_observations"].update({
            "covered_feature_ids": [],
            "unsearched_essential_feature_ids": [],
            "gap_features_for_search": ["F1"],
        })
        result["re_search_needed"] = True
        result["summary"] = "Coverage incomplete; re-search is required."
        result["re_search_suggestion"] = {"reason": "search F1", "keyword_adjustment": "add F1"}
        errors = []
        VALIDATOR._m4_validate_screen_business(
            Path("."), Path("screen.json"), result, errors,
            selected_feature_ids={"F1", "F2"},
            accepted_feature_ids={"F1"},
            retrieval_feature_ids={"F1"},
        )
        self.assertEqual(errors, [])

    def test_bidirectional_pn_patent_id_alias_map_rejects_ambiguity(self):
        root, search_path, _ = self.fixture(identity_case=True)
        search = json.loads(search_path.read_text(encoding="utf-8"))
        p002_path = Path(root) / next(call["evidence_file"] for call in search["patsnap_calls"] if call["query_id"] == "q_zh" and call["role"] == "materialize")
        evidence = json.loads(p002_path.read_text(encoding="utf-8"))
        body = json.loads(evidence["response"]["body"])
        body["data"]["results"][1] = {"patent_id": "ID-2", "pn": "ＣＮ １ Ａ１"}
        evidence["response"]["body"] = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
        evidence["call_receipt"] = VALIDATOR._v3_receipt(evidence["request"], evidence["response"], evidence["recorded_at"])
        p002_path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("P002-derived" in error or "immutable P002 handoff" in error for error in errors))

    def test_p002_dedup_then_handoff_then_epo_log_then_screen(self):
        root, search_path, screen_path = self.fixture(identity_case=True)
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])
        search = json.loads(search_path.read_text(encoding="utf-8"))
        log = json.loads((Path(root) / search["enrichment_manifest"]["enriched_candidate_log"]).read_text(encoding="utf-8"))
        self.assertEqual([item["candidate_key"] for item in log["candidates"]], ["pn:cn100000001a1", "pn:cn100000002a1", "pn:cn100000003a1"])
        self.assertEqual(log["candidates"][0]["primary_provenance"]["language"], "zh")
        self.assertEqual([item["language"] for item in log["candidates"][0]["supplemental_provenance"]], ["en"])
        epo_file = search["enrichment_manifest"]["epo_abstract_evidence_file"]
        self.assertEqual([item["epo_abstract"]["evidence_file"] for item in log["candidates"]], [epo_file] * 3)
        self.assertEqual(json.loads(screen_path.read_text(encoding="utf-8"))["retrieval_contract_version"], 3)

    def test_epo_response_missing_extra_duplicate_and_mismatched_identity_fail_closed(self):
        mutations = {
            "missing": lambda evidence: evidence["results"].pop(),
            "extra": lambda evidence: evidence["results"].append({"requested_publication_number": "CN999999999A1", "status": "publication_not_found"}),
            "duplicate": lambda evidence: evidence["results"][1].update(requested_publication_number=evidence["results"][0]["requested_publication_number"]),
            "mismatched": lambda evidence: evidence["results"][0].update(publication_number="CN999999999A1"),
            "reordered": lambda evidence: evidence["results"].reverse(),
        }
        for name, mutate in mutations.items():
            with self.subTest(name=name):
                root, _, _ = self.fixture(identity_case=True)
                self.rewrite_epo(root, mutate)
                self.assertTrue(VALIDATOR.validate_task_workspace(root), name)

    def test_raw_epo_batch_projection_accepts_same_batch_duplicates_but_rejects_identity_errors(self):
        root, _, _ = self.fixture(count=101, identity_case=False)
        search = self.search_result(root)
        epo_path = Path(root) / search["enrichment_manifest"]["epo_abstract_evidence_file"]
        evidence = json.loads(epo_path.read_text(encoding="utf-8"))
        first = evidence["batches"][0]["publication_numbers"]
        second = evidence["batches"][1]["publication_numbers"]
        evidence["batches"][0]["response"]["body"] = _abstract_xml([first[0], second[0]])
        evidence["call_receipt"] = VALIDATOR._m4_v2_receipt(evidence)
        epo_path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertTrue(VALIDATOR.validate_task_workspace(root))

        root, _, _ = self.fixture(count=101, identity_case=False)
        search = self.search_result(root)
        epo_path = Path(root) / search["enrichment_manifest"]["epo_abstract_evidence_file"]
        evidence = json.loads(epo_path.read_text(encoding="utf-8"))
        first = evidence["batches"][0]["publication_numbers"]
        body = _abstract_xml(first + [first[0]], abstracts={number: f"summary-{index}" for index, number in enumerate(first)})
        marker = "<p>summary-0</p>"
        replacement = f"<p>Different duplicate text for {first[0]}</p>"
        position = body.rfind(marker)
        self.assertGreaterEqual(position, 0)
        body = body[:position] + body[position:].replace(marker, replacement, 1)
        evidence["batches"][0]["response"]["body"] = body
        evidence["call_receipt"] = VALIDATOR._m4_v2_receipt(evidence)
        epo_path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])

        def ambiguous(value):
            number = value["batches"][0]["publication_numbers"][0]
            body = _abstract_xml([number])
            value["batches"][0]["response"]["body"] = body.replace(
                "</document-id>",
                "</document-id><document-id document-id-type=\"docdb\"><country>CN</country><doc-number>100000000</doc-number><kind>A1</kind></document-id>",
                1,
            )

        for mutation in (
            lambda value: value["batches"][0]["response"].update(body=_abstract_xml([value["batches"][0]["publication_numbers"][0], "CN999999999A1"])),
            ambiguous,
        ):
            case_root, _, _ = self.fixture(count=101, identity_case=False)
            case_search = self.search_result(case_root)
            case_path = Path(case_root) / case_search["enrichment_manifest"]["epo_abstract_evidence_file"]
            case_evidence = json.loads(case_path.read_text(encoding="utf-8"))
            mutation(case_evidence)
            case_evidence["call_receipt"] = VALIDATOR._m4_v2_receipt(case_evidence)
            case_path.write_text(json.dumps(case_evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            self.assertTrue(VALIDATOR.validate_task_workspace(case_root))

    def test_same_batch_duplicate_projection_selects_abstract_pair_and_first_metadata(self):
        number = "CN1A1"
        body = _abstract_xml_variants(number, [
            ("fr", "", "Title first", "20240101"),
            ("fr", "French abstract", "Title later", "20240101"),
            ("en", "", "Title empty english", "20240101"),
            ("en", "English abstract", "Title english", "20240101"),
            ("de", "German abstract", "Title last", "20240101"),
        ])
        docdb = _docdb_number(number)
        batches = [{
            "publication_numbers": [number],
            "docdb_numbers": [docdb],
            "request_body": docdb,
            "response": {"http_status": 200, "body": body},
        }]
        self.assertEqual(VALIDATOR._m4_v2_project_epo_batches(batches, [number]), [{
            "requested_publication_number": number,
            "status": "found",
            "publication_number": number,
            "abstract": "English abstract",
            "abstract_language": "en",
            "title": "Title first",
            "publication_date": "20240101",
        }])

    def test_epo_raw_publication_dates_are_real_and_strictly_before_cutoff(self):
        for date in ("20240201", "20240202", "20240230", ""):
            with self.subTest(date=date):
                root, _, _ = self.fixture(identity_case=True)

                def mutate(evidence, date=date):
                    replacement = f"<date>{date}</date>"
                    evidence["batches"][0]["response"]["body"] = evidence["batches"][0]["response"]["body"].replace("<date>20240101</date>", replacement, 1)

                self.rewrite_epo(root, mutate)
                self.assertTrue(VALIDATOR.validate_task_workspace(root))

    def test_epo_invalid_date_with_cutoff_projects_unavailable_but_real_cutoff_date_is_hard(self):
        body = _abstract_xml(["CN1A1", "CN2A1"])
        body = body.replace("<date>20240101</date>", "<date>not-a-date</date>", 1)
        numbers = ["CN1A1", "CN2A1"]
        docdb = [_docdb_number(value) for value in numbers]
        batches = [{
            "publication_numbers": numbers,
            "docdb_numbers": docdb,
            "request_body": "\n".join(docdb),
            "response": {"http_status": 200, "body": body},
        }]
        projected = VALIDATOR._m4_v2_project_epo_batches(batches, numbers, "20240201")
        self.assertEqual(projected[0], {
            "requested_publication_number": "CN1A1",
            "status": "publication_date_unavailable",
            "publication_number": "CN1A1",
        })
        self.assertEqual(projected[1]["status"], "found")

        cutoff_body = _abstract_xml(["CN1A1"]).replace("<date>20240101</date>", "<date>20240201</date>", 1)
        with self.assertRaisesRegex(ValueError, "strictly before"):
            VALIDATOR._m4_v2_parse_epo_abstract_xml(cutoff_body, "20240201")

    def test_epo_duplicate_invalid_date_is_nonfatal_and_valid_date_wins(self):
        parsed = VALIDATOR._m4_v2_parse_epo_abstract_xml(_abstract_xml_variants("CN1A1", [
            ("en", "invalid", "First", "not-a-date"),
            ("en", "valid", "Second", "20240101"),
        ]))
        merged = VALIDATOR._m4_v2_merge_epo_abstract(parsed[0], parsed[1])
        self.assertFalse(merged["publication_date_unavailable"])
        self.assertEqual(merged["publication_date"], "20240101")

        parsed = VALIDATOR._m4_v2_parse_epo_abstract_xml(_abstract_xml_variants("CN1A1", [
            ("en", "", "First", ""),
            ("en", "", "Second", "not-a-date"),
        ]))
        merged = VALIDATOR._m4_v2_merge_epo_abstract(parsed[0], parsed[1])
        self.assertTrue(merged["publication_date_unavailable"])
        self.assertEqual(merged["publication_date"], "not-a-date")

    def test_epo_duplicate_publication_conflicting_dates_fail_closed(self):
        number = "CN1A1"
        body = _abstract_xml_variants(number, [("en", "first", "Title", "20240101"), ("en", "second", "Title", "20240102")])
        batches = [{
            "publication_numbers": [number],
            "docdb_numbers": [_docdb_number(number)],
            "request_body": _docdb_number(number),
            "response": {"http_status": 200, "body": body},
        }]
        with self.assertRaises(ValueError):
            VALIDATOR._m4_v2_project_epo_batches(batches, [number], "20240201")

    def test_a_a_echo_for_a_c_keeps_exact_requested_statuses(self):
        requested = ["CN1547358A", "CN1282339C"]
        body = _abstract_xml([requested[0], requested[0]])
        docdb = [_docdb_number(value) for value in requested]
        batches = [{
            "publication_numbers": requested,
            "docdb_numbers": docdb,
            "request_body": "\n".join(docdb),
            "response": {"http_status": 200, "body": body},
        }]
        projected = VALIDATOR._m4_v2_project_epo_batches(batches, requested)
        self.assertEqual([item["requested_publication_number"] for item in projected], requested)
        self.assertEqual(projected[0]["status"], "found")
        self.assertEqual(projected[0]["publication_number"], requested[0])
        self.assertEqual(projected[1], {
            "requested_publication_number": requested[1],
            "status": "provider_no_record",
        })

    def test_cross_batch_duplicate_remains_fail_closed(self):
        first, second = "CN1A1", "CN2A1"
        first_docdb, second_docdb = _docdb_number(first), _docdb_number(second)
        batches = [
            {
                "publication_numbers": [first],
                "docdb_numbers": [first_docdb],
                "request_body": first_docdb,
                "response": {"http_status": 200, "body": _abstract_xml([first])},
            },
            {
                "publication_numbers": [second],
                "docdb_numbers": [second_docdb],
                "request_body": second_docdb,
                "response": {"http_status": 200, "body": _abstract_xml([first])},
            },
        ]
        with self.assertRaises(ValueError):
            VALIDATOR._m4_v2_project_epo_batches(batches, [first, second])

    def test_epo_abstract_batches_are_at_most_100(self):
        root, _, _ = self.fixture(count=100)
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])
        root, _, _ = self.fixture(count=101)
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])
        search = self.search_result(root)
        epo_path = Path(root) / search["enrichment_manifest"]["epo_abstract_evidence_file"]
        evidence = json.loads(epo_path.read_text(encoding="utf-8"))
        first = evidence["batches"][0]
        first["publication_numbers"].append(first["publication_numbers"][0])
        first["docdb_numbers"].append(first["docdb_numbers"][0])
        first["request_body"] = "\n".join(first["docdb_numbers"])
        evidence["call_receipt"] = VALIDATOR._m4_v2_receipt(evidence)
        epo_path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("EPO batch" in error or "100" in error for error in errors))

    def test_screen_provider_caps_are_per_query_and_provider(self):
        root, _, screen_path = self.fixture(count=3)
        screen = json.loads(screen_path.read_text(encoding="utf-8"))
        screen["candidate_rankings"][0]["rank"] = 101
        screen_path.write_text(json.dumps(screen, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertTrue(VALIDATOR.validate_task_workspace(root))

        root, _, screen_path = self.fixture(count=150, split_batches=True)
        screen = json.loads(screen_path.read_text(encoding="utf-8"))
        screen_path.write_text(json.dumps(screen, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])
        screen["candidate_rankings"][-1]["rank"] = 151
        screen_path.write_text(json.dumps(screen, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertTrue(VALIDATOR.validate_task_workspace(root))

    def test_cap_unlock_requires_followup_probe_and_is_query_local(self):
        zh = {"cap": 100, "over": 0, "last_accepted": None}
        en = {"cap": 100, "over": 0, "last_accepted": None}
        for _ in range(2):
            VALIDATOR._v3_probe_state(zh, {"total": 151})
        VALIDATOR._v3_probe_state(en, {"total": 151})
        self.assertEqual(zh["cap"], 150)
        self.assertIsNone(zh["last_accepted"])
        self.assertEqual(en["cap"], 100)
        VALIDATOR._v3_probe_state(zh, {"total": 151})
        self.assertIsNone(zh["last_accepted"])
        VALIDATOR._v3_probe_state(zh, {"total": 150})
        self.assertIsNotNone(zh["last_accepted"])
        VALIDATOR._v3_probe_state(zh, {"total": 151})
        self.assertIsNone(zh["last_accepted"])
        VALIDATOR._v3_probe_state(zh, {"total": 150})
        self.assertIsNotNone(zh["last_accepted"])

    def test_epo_80_passes_81_fails_and_selected_current_v2_is_rejected(self):
        root, _, screen_path, _ = epo_fallback_fixture(
            tempfile.mkdtemp(dir=self.tempdir.name), [f"EP-{index}" for index in range(1, 81)]
        )
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])
        screen = json.loads(screen_path.read_text(encoding="utf-8"))
        screen["candidate_rankings"][-1]["rank"] = 81
        screen_path.write_text(json.dumps(screen, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertNotEqual(VALIDATOR.validate_task_workspace(root), [])

        root, _, _ = self.fixture(count=3)
        state_path = Path(root) / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        legacy_rel = "attempts/screen_round_001/attempt_legacy_001/result.json"
        legacy_path = Path(root) / legacy_rel
        legacy_path.parent.mkdir(parents=True, exist_ok=True)
        legacy = valid_screen_result()
        legacy.update({"retrieval_contract_version": 2, "task_key": "screen:round_001", "attempt_id": "attempt_legacy_001", "round_id": "round_001", "search_goal": "gap_search"})
        legacy_path.write_text(json.dumps(legacy, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        state["tasks"]["screen:round_001"] = {"agent": "screen", "selected_attempt": "attempt_legacy_001", "attempts": [{"attempt_id": "attempt_legacy_001", "attempt_dir": "attempts/screen_round_001/attempt_legacy_001", "output_file": legacy_rel, "artifact_files": [], "status": "completed"}]}
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertTrue(VALIDATOR.validate_task_workspace(root))

        state["tasks"]["screen:round_001"]["selected_attempt"] = None
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertTrue(VALIDATOR.validate_task_workspace(root))

    def test_screen_cannot_skip_v2_enrichment_or_append_p002_after_screen(self):
        root, search_path, _ = self.fixture(identity_case=True)
        search = json.loads(search_path.read_text(encoding="utf-8"))
        search.pop("enrichment_manifest")
        search_path.write_text(json.dumps(search, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        screen_path = Path(root) / "attempts/screen_round_001/attempt_001/result.json"
        screen = json.loads(screen_path.read_text(encoding="utf-8"))
        screen["input_search"]["sha256"] = hashlib.sha256(search_path.read_bytes()).hexdigest()
        screen_path.write_text(json.dumps(screen, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("enrichment_manifest" in error or "enrichment manifest" in error for error in errors))

        root, search_path, screen_path = self.fixture(identity_case=True)
        search = self.search_result(root)
        en_query = next(item for item in search["patsnap_queries"] if item["query_id"] == "q_en")
        evidence_path = Path(root) / "attempts/search_round_001/attempt_001/evidence/late_p002_probe.json"
        write_v3_evidence(
            evidence_path,
            en_query["query_text"],
            "20240201",
            3,
            evidence_schema_version=3,
            recorded_at="2026-08-10T00:00:30Z",
        )
        evidence_relative = str(evidence_path.relative_to(root))
        search["patsnap_calls"].append({"query_id": "q_en", "role": "probe", "evidence_file": evidence_relative})
        search_path.write_text(json.dumps(search, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        state_path = Path(root) / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["tasks"]["search:round_001"]["attempts"][0]["artifact_files"].append(evidence_relative)
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        screen = json.loads(screen_path.read_text(encoding="utf-8"))
        screen["input_search"]["sha256"] = hashlib.sha256(search_path.read_bytes()).hexdigest()
        screen_path.write_text(json.dumps(screen, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("materialize" in error or "P002" in error for error in errors))

    def test_epo_receipt_binds_recorded_at(self):
        root, _, _ = self.fixture(identity_case=True)
        search = self.search_result(root)
        path = Path(root) / search["enrichment_manifest"]["epo_abstract_evidence_file"]
        evidence = json.loads(path.read_text(encoding="utf-8"))
        evidence["recorded_at"] = "2026-08-10T00:00:30Z"
        path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertTrue(any("call_receipt mismatch" in error for error in VALIDATOR.validate_task_workspace(root)))

    def test_schema3_receipt_binds_recorded_at(self):
        root, _, _ = self.fixture(identity_case=True)
        search = self.search_result(root)
        path = Path(root) / search["patsnap_calls"][0]["evidence_file"]
        evidence = json.loads(path.read_text(encoding="utf-8"))
        evidence["recorded_at"] = "2026-08-10T00:00:30Z"
        path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertTrue(any("call_receipt mismatch" in error for error in VALIDATOR.validate_task_workspace(root)))

        root, _, _ = self.fixture(identity_case=True)
        search = self.search_result(root)
        path = Path(root) / search["patsnap_calls"][0]["evidence_file"]
        evidence = json.loads(path.read_text(encoding="utf-8"))
        evidence["recorded_at"] = {}
        path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertTrue(VALIDATOR.validate_task_workspace(root))

    def test_epo_without_abstract_is_provider_complete_but_needs_screen_exclusion(self):
        root, _, _ = self.fixture(identity_case=True)
        def remove_abstract(evidence):
            numbers = evidence["batches"][0]["publication_numbers"]
            number = numbers[0]
            abstracts = {item["requested_publication_number"]: item["abstract"] for item in evidence["results"] if item.get("abstract")}
            evidence["batches"][0]["response"]["body"] = _abstract_xml(numbers, abstracts=abstracts, empty={number})
            evidence["results"][0]["status"] = "abstract_unavailable"
            evidence["results"][0].pop("abstract", None)
        self.rewrite_epo(root, remove_abstract)
        result = self.search_result(root)
        log_path = Path(root) / result["enrichment_manifest"]["enriched_candidate_log"]
        log = json.loads(log_path.read_text(encoding="utf-8"))
        log["candidates"][0]["epo_abstract"]["status"] = "abstract_unavailable"
        log_path.write_text(json.dumps(log, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("EPO abstract" in error or "without an EPO abstract" in error for error in errors), errors)

    def test_screen_rankings_must_be_complete_and_exact(self):
        root, _, screen_path = self.fixture(identity_case=True)
        screen = json.loads(screen_path.read_text(encoding="utf-8"))
        screen["candidate_rankings"].pop()
        screen_path.write_text(json.dumps(screen, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertTrue(any("exactly cover" in error for error in VALIDATOR.validate_task_workspace(root)))

        root, _, screen_path = self.fixture(identity_case=True)
        screen = json.loads(screen_path.read_text(encoding="utf-8"))
        screen["candidate_rankings"][0]["candidate_key"] = "patent_id:fake"
        screen_path.write_text(json.dumps(screen, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertTrue(any("exact P002" in error or "exactly cover" in error for error in VALIDATOR.validate_task_workspace(root)))

    def test_screen_accepts_canonical_aliases_optional_gap_signal_and_relative_pointer(self):
        root, _, screen_path = self.fixture(identity_case=True)
        root = Path(root)
        screen = json.loads(screen_path.read_text(encoding="utf-8"))
        log = json.loads((root / "attempts/search_round_001/attempt_001/enriched_candidates.json").read_text(encoding="utf-8"))
        aliases = [candidate["identity"]["pn"] for candidate in log["candidates"]]
        retained = screen["high_relevance"]
        retained[0]["doc_id"] = aliases[0]
        retained[1]["doc_id"] = aliases[1]
        moved = retained.pop()
        moved["doc_id"] = aliases[2]
        moved["relevance_score"] = 0.6
        moved["target_feature_signal"] = "structured proxy signal"
        screen["low_relevance"] = [moved]
        screen["new_candidate_doc_ids"] = aliases
        screen["need_fulltext"] = [{
            "doc_id": aliases[0],
            "doc_type": "patent",
            "source_round_id": "round_001",
            "search_goal": "gap_search",
            "d_result_file": str(screen_path.relative_to(root)),
        }]
        screen_path.write_text(json.dumps(screen, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])

    def test_screen_round_ownership_is_required(self):
        root, _, screen_path = self.fixture(identity_case=True)
        state_path = Path(root) / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["rounds"]["round_001"]["screen_task_key"] = "screen:other"
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertTrue(any("authoritative round" in error or "round task" in error for error in VALIDATOR.validate_task_workspace(root)))

    def test_screen_v3_business_contract_is_not_optional_shell(self):
        root, _, screen_path = self.fixture(identity_case=True)
        screen = json.loads(screen_path.read_text(encoding="utf-8"))
        screen.pop("is_valid_round")
        screen_path.write_text(json.dumps(screen, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        receipt = VALIDATOR.validate_task_workspace_diagnostics(root)
        self.assertTrue(any("is_valid_round" in item["message"] for item in receipt["warnings"]))

        root, _, screen_path = self.fixture(identity_case=True)
        screen = json.loads(screen_path.read_text(encoding="utf-8"))
        screen["new_candidate_doc_ids"] = ["doc-1"]
        item = {"doc_id": "doc-1", "doc_type": "patent", "title": "d", "relevance_score": 0.9, "matched_features": ["F1"], "unmatched_features": [], "technical_field_match": True, "reason": "r"}
        screen["high_relevance"] = [item]
        screen["low_relevance"] = [dict(item)]
        screen_path.write_text(json.dumps(screen, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertTrue(any("mutually exclusive" in error for error in VALIDATOR.validate_task_workspace(root)))

    def test_screen_is_valid_round_is_exactly_relevant_partition_truth(self):
        root, _, screen_path = self.fixture(identity_case=True)
        screen = json.loads(screen_path.read_text(encoding="utf-8"))
        screen["is_valid_round"] = False
        screen_path.write_text(json.dumps(screen, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        receipt = VALIDATOR.validate_task_workspace_diagnostics(root)
        self.assertTrue(any("is_valid_round" in item["message"] for item in receipt["warnings"]))

        root, _, screen_path = self.fixture(identity_case=True)
        screen = json.loads(screen_path.read_text(encoding="utf-8"))
        ranked = list(dict.fromkeys(item["candidate_key"] for item in screen["candidate_rankings"]))
        screen["is_valid_round"] = False
        screen["high_relevance"] = []
        screen["low_relevance"] = []
        screen["not_relevant"] = [{"doc_id": key} for key in ranked]
        screen["new_candidate_doc_ids"] = ranked
        screen["coverage_observations"].update({
            "covered_feature_ids": [],
            "unsearched_essential_feature_ids": [],
            "gap_features_for_search": ["F1"],
        })
        screen["re_search_needed"] = True
        screen["re_search_suggestion"] = {"reason": "no relevant candidate", "keyword_adjustment": "broaden F1"}
        screen["summary"] = "Coverage incomplete; re-search is required."
        screen_path.write_text(json.dumps(screen, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])

        screen["is_valid_round"] = True
        screen_path.write_text(json.dumps(screen, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        receipt = VALIDATOR.validate_task_workspace_diagnostics(root)
        self.assertTrue(any("is_valid_round" in item["message"] for item in receipt["warnings"]))

    def test_v2_raw_enriched_alias_and_replay_fail_closed(self):
        root, search_path, screen_path = self.fixture(identity_case=True)
        search = self.search_result(root)
        log_path = Path(root) / search["enrichment_manifest"]["enriched_candidate_log"]
        real_log = log_path.with_name("enriched_real.json")
        log_path.rename(real_log)
        os.symlink(real_log.name, log_path)
        self.assertTrue(VALIDATOR.validate_task_workspace(root))

        root, search_path, screen_path = self.fixture(identity_case=True)
        search = self.search_result(root)
        p002 = Path(root) / search["patsnap_calls"][1]["evidence_file"]
        log_path = Path(root) / search["enrichment_manifest"]["enriched_candidate_log"]
        log_path.unlink()
        os.link(p002, log_path)
        self.assertTrue(VALIDATOR.validate_task_workspace(root))

        root, search_path, screen_path = self.fixture(identity_case=True)
        search = self.search_result(root)
        epo_relative = search["enrichment_manifest"]["epo_abstract_evidence_file"]
        epo_path = Path(root) / epo_relative
        copied = epo_path.with_name("epo_abstract_copy.json")
        copied.write_bytes(epo_path.read_bytes())
        copied_relative = str(copied.relative_to(root))
        search["enrichment_manifest"]["epo_abstract_evidence_file"] = copied_relative
        search_path.write_text(json.dumps(search, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        state_path = Path(root) / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["tasks"]["search:round_001"]["attempts"][0]["artifact_files"].append(copied_relative)
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        screen = json.loads(screen_path.read_text(encoding="utf-8"))
        screen["input_search"]["sha256"] = hashlib.sha256(search_path.read_bytes()).hexdigest()
        screen_path.write_text(json.dumps(screen, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("output_file" in error or "EPO" in error for error in errors))

        root, search_path, screen_path = self.fixture(identity_case=True)
        search = self.search_result(root)
        source_relative = search["enrichment_manifest"]["epo_abstract_evidence_file"]
        source_path = Path(root) / source_relative
        replay_path = source_path.with_name("epo_receipt_replay.json")
        replay = json.loads(source_path.read_text(encoding="utf-8"))
        replay["request"]["output_file"] = str(replay_path.resolve())
        replay["call_receipt"] = VALIDATOR._m4_v2_receipt(replay)
        replay_relative = str(replay_path.relative_to(root))
        replay_path.write_text(json.dumps(replay, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        search["enrichment_manifest"]["epo_abstract_evidence_file"] = replay_relative
        search_path.write_text(json.dumps(search, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        state_path = Path(root) / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["tasks"]["search:round_001"]["attempts"][0]["artifact_files"].append(replay_relative)
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        screen = json.loads(screen_path.read_text(encoding="utf-8"))
        screen["input_search"]["sha256"] = hashlib.sha256(search_path.read_bytes()).hexdigest()
        screen_path.write_text(json.dumps(screen, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("output_file" in error or "EPO" in error for error in errors))


class TaskWorkspaceValidationTest(unittest.TestCase):
    def make_task(self, attempt_status="completed", selected="attempt_001"):
        root = Path(self.tempdir.name)
        attempt_dir = root / "attempts" / "fetch_paper_001" / "attempt_001"
        artifact = attempt_dir / "artifacts" / "fulltext.md"
        artifact.parent.mkdir(parents=True)
        artifact.write_text("verified paper text", encoding="utf-8")

        output = attempt_dir / "result.json"
        paper_text = "verified paper text"
        output.write_text(json.dumps({
            "task_key": "fetch:paper_001",
            "attempt_id": "attempt_001",
            "task_id": "test-task",
            "mode": "paper_doi",
            "doc_id": "NPL:paper_001",
            "external_doc_id": "paper_001",
            "source_type": "scholar_paper",
            "doi": "{doi}",
            "title": "Test Paper",
            "status": "success",
            "method": "annas_article_download_ocr",
            "downloaded_file": "downloads/paper.pdf",
            "char_count": len(paper_text),
            "identity_check": {
                "status": "passed",
                "expected_title": "Test Paper",
                "observed_title": "Test Paper",
                "observed_doi": "{doi}",
                "evidence": "header",
            },
            "attempts": [{"source": "annas_article_download", "status": "success"}],
            "error_code": None,
            "error": None,
            "file_path": str(artifact.relative_to(root)),
        }), encoding="utf-8")

        state = {
            "contract_version": 5,
            "search_source_priority": {
                "status": "resolved",
                "preferred": "patent",
                "fallback": "paper",
                "basis": "feature_recommendation",
            },
            "search_gap_exists": False,
            "search_gap_source_files": [],
            "gap_source_routes": {},
            "search_loops": {"gap_search": {"status": "not_started"}},
            "paper_search_loops": {"gap_search": {"status": "not_started"}},
            "tasks": {
                "fetch:paper_001": {
                    "agent": "fetch",
                    "selected_attempt": selected,
                    "attempts": [{
                        "attempt_id": "attempt_001",
                        "attempt_dir": str(attempt_dir.relative_to(root)),
                        "output_file": str(output.relative_to(root)),
                        "artifact_files": [str(artifact.relative_to(root))],
                        "status": attempt_status,
                    }],
                }
            },
            "running_tasks": [],
        }
        (root / "workflow_state.json").write_text(json.dumps(state), encoding="utf-8")
        return root

    def add_judge(self, root):
        output = root / "attempts" / "judge" / "attempt_001" / "result.json"
        output.parent.mkdir(parents=True)
        output.write_text(json.dumps({
            "task_key": "judge",
            "attempt_id": "attempt_001",
        }), encoding="utf-8")
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["tasks"]["judge"] = {
            "agent": "judge",
            "selected_attempt": "attempt_001",
            "attempts": [{
                "attempt_id": "attempt_001",
                "attempt_dir": "attempts/judge/attempt_001",
                "output_file": "attempts/judge/attempt_001/result.json",
                "artifact_files": [],
                "status": "completed",
            }],
        }
        state_path.write_text(json.dumps(state), encoding="utf-8")

    def add_retrieval_task(self, root, attempt_id="attempt_001", result=None, agent="search"):
        task_key = f"{agent}:round_001"
        output = root / "attempts" / f"{agent}_round_001" / attempt_id / "result.json"
        output.parent.mkdir(parents=True)
        payload = {"task_key": task_key, "attempt_id": attempt_id}
        payload.update(result or {})
        output.write_text(json.dumps(payload), encoding="utf-8")
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["tasks"][task_key] = {
            "agent": agent,
            "selected_attempt": attempt_id,
            "attempts": [{
                "attempt_id": attempt_id,
                "attempt_dir": str(output.parent.relative_to(root)),
                "output_file": str(output.relative_to(root)),
                "artifact_files": [],
                "status": "completed",
            }],
        }
        state_path.write_text(json.dumps(state), encoding="utf-8")

    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tempdir.cleanup()

    def test_completed_selected_paper_attempt_passes(self):
        self.assertEqual(VALIDATOR.validate_task_workspace(self.make_task()), [])

    def test_user_authorized_override_is_audited(self):
        root = self.make_task()
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        attempt = state["tasks"]["fetch:paper_001"]["attempts"][0]
        attempt["user_authorized_override"] = {
            "authorized_by": "user",
            "scope": ["retry_limit", "agent_role"],
            "reason": "continue from the current checkpoint",
            "executor": "coordinator",
        }
        state_path.write_text(json.dumps(state), encoding="utf-8")
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])

        attempt["user_authorized_override"]["scope"] = []
        state_path.write_text(json.dumps(state), encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("override scope" in error for error in errors))

    def test_user_accepted_copy_skips_feature_semantics_but_keeps_copy_audit(self):
        root = self.make_task()
        source = root / "attempts/feature/attempt_001/result.json"
        copied = root / "attempts/feature/attempt_002/result.json"
        source.parent.mkdir(parents=True)
        copied.parent.mkdir(parents=True)
        payload = {
            "task_key": "feature",
            "attempt_id": "attempt_001",
            "retrieval_contract_version": 2,
            "atomic_features": [{"id": "F1", "translation_variants_en": ["one"]}],
        }
        source.write_text(json.dumps(payload), encoding="utf-8")
        payload["attempt_id"] = "attempt_002"
        copied.write_text(json.dumps(payload), encoding="utf-8")
        source_hash = hashlib.sha256(source.read_bytes()).hexdigest()
        copied_hash = hashlib.sha256(copied.read_bytes()).hexdigest()
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["tasks"]["feature"] = {
            "agent": "feature", "status": "completed", "selected_attempt": "attempt_002",
            "attempts": [
                {
                    "attempt_id": "attempt_001", "status": "failed",
                    "attempt_dir": "attempts/feature/attempt_001",
                    "output_file": "attempts/feature/attempt_001/result.json",
                    "input_files": [], "artifact_files": [], "result_sha256": source_hash,
                },
                {
                    "attempt_id": "attempt_002", "status": "completed",
                    "attempt_dir": "attempts/feature/attempt_002",
                    "output_file": "attempts/feature/attempt_002/result.json",
                    "input_files": [], "artifact_files": [], "result_sha256": copied_hash,
                    "copied_from_attempt_id": "attempt_001",
                    "copied_from_result_sha256": source_hash,
                    "user_authorized_override": {
                        "authorized_by": "user",
                        "scope": ["retry_limit", "attempt_copy", "manual_accept"],
                        "reason": "manual acceptance",
                        "executor": "coordinator",
                    },
                },
            ],
        }
        state_path.write_text(json.dumps(state), encoding="utf-8")

        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])
        state["tasks"]["feature"]["attempts"][1]["user_authorized_override"]["scope"].remove("retry_limit")
        state_path.write_text(json.dumps(state), encoding="utf-8")
        self.assertTrue(any(
            "retry_limit/attempt_copy/manual_accept" in error
            for error in VALIDATOR.validate_task_workspace(root)
        ))

    def test_selected_target_requires_canonical_task_info(self):
        root = self.make_task()
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["target_patent"] = {"selected_f_attempt": "attempt_001"}
        state_path.write_text(json.dumps(state), encoding="utf-8")

        errors = VALIDATOR.validate_task_workspace(root)

        self.assertTrue(any("run scripts/build_task_info.py" in error for error in errors))

    def test_state_require_ocr_rejects_pypdf_override_after_dual_failure(self):
        root = self.make_task()
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["tasks"]["fetch:paper_001"]["attempts"][0]["require_ocr"] = True
        result_path = root / "attempts/fetch_paper_001/attempt_001/result.json"
        result = json.loads(result_path.read_text(encoding="utf-8"))
        result["require_ocr"] = True
        result["attempts"] = [
            {"source": "annas_article_download", "status": "success"},
            {"source": "paddleocr_vl", "status": "failed"},
            {"source": "deepseek_ocr_2", "status": "failed", "error": "permission_denied"},
            {"source": "pypdf", "status": "success"},
        ]
        result_path.write_text(json.dumps(result), encoding="utf-8")
        state_path.write_text(json.dumps(state), encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("successful OCR source" in error for error in errors))

    def test_report_markdown_requires_real_line_breaks(self):
        root = self.make_task()
        (root / "attempts" / "report" / "attempt_001").mkdir(parents=True)
        report = root / "report.md"
        report.write_text("# Report\n\nBody", encoding="utf-8")
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["tasks"]["report"] = {
            "agent": "report",
            "selected_attempt": "attempt_001",
            "attempts": [{
                "attempt_id": "attempt_001",
                "attempt_dir": "attempts/report/attempt_001",
                "output_file": "report.md",
                "artifact_files": [],
                "status": "completed",
            }],
        }
        state_path.write_text(json.dumps(state), encoding="utf-8")
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])

        report.write_text(r"# Report\n\nBody", encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("real line breaks" in error for error in errors))

        wrappers = [
            json.dumps({"result": "# Report\n\nBody"}, indent=2),
            "\n".join(json.dumps({"result": "# Report\n\nBody"}) for _ in range(3)),
        ]
        for wrapper in wrappers:
            with self.subTest(wrapper=wrapper):
                report.write_text(wrapper, encoding="utf-8")
                errors = VALIDATOR.validate_task_workspace(root)
                self.assertTrue(any("not JSON/JSONL" in error for error in errors))

    def test_pending_priority_passes_before_search_starts(self):
        root = self.make_task()
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["search_source_priority"] = {
            "status": "pending", "preferred": None, "fallback": None, "basis": None,
        }
        state["tasks"] = {}
        state_path.write_text(json.dumps(state), encoding="utf-8")
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])

    def test_contract6_source_semantics_accepts_authoritative_coverage_without_legacy_alias(self):
        state = {
            "contract_version": 6,
            "coverage_gap_exists": False,
            "search_work_pending": False,
            "search_gap_source_files": [],
            "search_source_priority": {
                "status": "pending",
                "preferred": None,
                "fallback": None,
                "basis": None,
            },
            "tasks": {},
            "rounds": {},
            "paper_rounds": {},
        }
        errors = []
        VALIDATOR.validate_search_source_semantics(Path("workflow_state.json"), state, errors)
        self.assertEqual(errors, [])

    def test_source_semantics_rejects_missing_authoritative_and_legacy_gap_flags(self):
        state = {
            "contract_version": 6,
            "search_work_pending": False,
            "search_gap_source_files": [],
            "search_source_priority": {
                "status": "pending",
                "preferred": None,
                "fallback": None,
                "basis": None,
            },
            "tasks": {},
            "rounds": {},
            "paper_rounds": {},
        }
        errors = []
        VALIDATOR.validate_search_source_semantics(Path("workflow_state.json"), state, errors)
        self.assertTrue(any(
            "coverage_gap_exists or legacy search_gap_exists must be boolean" in error
            for error in errors
        ))

    def test_contract6_coverage_gap_keeps_judge_route_gate_without_legacy_alias(self):
        root = self.make_task()
        self.add_judge(root)
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state.pop("search_gap_exists")
        state["coverage_gap_exists"] = True
        state["search_gap_source_files"] = ["attempts/compare_D1/attempt_001/result.json"]
        state["gap_source_routes"] = {
            "gap_route_001": {
                "status": "running",
                "target_feature_ids": ["F4"],
                "source_files": ["attempts/compare_D1/attempt_001/result.json"],
                "preferred": "patent",
                "fallback": "paper",
                "confidence": "high",
                "reason_codes": ["device_structure_or_relationship"],
                "source_progress": {"patent": "completed", "paper": "not_started"},
                "completion_reason": None,
            }
        }
        state["search_loops"]["gap_search"] = {
            "status": "completed",
            "termination_reason": "stagnation_with_incomplete_coverage",
        }
        state["paper_search_loops"]["gap_search"] = {"status": "not_needed"}
        state_path.write_text(json.dumps(state), encoding="utf-8")

        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("judge started before gap route" in error for error in errors))
        self.assertFalse(any("search_gap_exists must be boolean" in error for error in errors))

    def test_gap_exists_without_completion_keeps_legacy_gap_routing_readable(self):
        root = self.make_task()
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["contract_version"] = 4
        state.pop("gap_source_routes")
        state["search_gap_exists"] = True
        state["search_loops"]["gap_search"] = {"status": "running"}
        state_path.write_text(json.dumps(state), encoding="utf-8")
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])

    def test_selected_running_attempt_fails(self):
        errors = VALIDATOR.validate_task_workspace(
            self.make_task(attempt_status="running")
        )
        self.assertTrue(any("selects non-completed attempt" in error for error in errors))

    def test_unregistered_running_attempt_fails(self):
        root = self.make_task()
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["running_tasks"] = [{
            "task_key": "fetch:paper_002",
            "agent": "fetch",
            "attempt_id": "attempt_001",
            "attempt_dir": "attempts/fetch_paper_002/attempt_001",
            "output_file": "attempts/fetch_paper_002/attempt_001/result.json",
            "input_files": [],
            "status": "running",
        }]
        state_path.write_text(json.dumps(state), encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("is not registered in tasks" in error for error in errors))

    def test_selected_gap_signal_requires_search_gap_exists(self):
        root = self.make_task()
        self.add_judge(root)
        compare = root / "attempts" / "compare_D1" / "attempt_001" / "result.json"
        compare.parent.mkdir(parents=True)
        compare.write_text(json.dumps({
            "confirmed_partial": False,
            "gap_features_for_search": ["F4"],
        }), encoding="utf-8")
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["rounds"] = {
            "R1": {"selected_a_result_file": "attempts/compare_D1/attempt_001/result.json"}
        }
        state["search_loops"]["novelty_search"] = {
            "status": "completed",
            "termination_reason": "stagnation_with_incomplete_coverage",
        }
        state_path.write_text(json.dumps(state), encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("selected results expose a search gap" in error for error in errors))

    def test_judge_requires_fallback_after_preferred_gap_stagnates(self):
        root = self.make_task()
        self.add_judge(root)
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["search_gap_exists"] = True
        state["search_gap_source_files"] = ["attempts/compare_D1/attempt_001/result.json"]
        state["gap_source_routes"] = {
            "gap_route_001": {
                "status": "running",
                "target_feature_ids": ["F4"],
                "source_files": ["attempts/compare_D1/attempt_001/result.json"],
                "preferred": "patent",
                "fallback": "paper",
                "confidence": "high",
                "reason_codes": ["device_structure_or_relationship"],
                "source_progress": {"patent": "completed", "paper": "not_started"},
                "completion_reason": None,
            }
        }
        state["search_loops"]["gap_search"] = {
            "status": "completed",
            "termination_reason": "stagnation_with_incomplete_coverage",
        }
        state["paper_search_loops"]["gap_search"] = {"status": "not_needed"}
        state_path.write_text(json.dumps(state), encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("judge started before gap route" in error for error in errors))

    def test_gap_route_overrides_global_priority(self):
        root = self.make_task()
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["search_gap_exists"] = True
        state["search_gap_source_files"] = ["attempts/compare_D1/attempt_001/result.json"]
        state["gap_source_routes"] = {
            "gap_route_001": {
                "status": "running",
                "target_feature_ids": ["F7"],
                "source_files": ["attempts/compare_D1/attempt_001/result.json"],
                "preferred": "paper",
                "fallback": "patent",
                "confidence": "high",
                "reason_codes": ["algorithm_or_mathematical_mechanism"],
                "source_progress": {"paper": "not_started", "patent": "running"},
                "completion_reason": None,
            }
        }
        state_path.write_text(json.dumps(state), encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("fallback patent started before preferred paper" in error for error in errors))

    def test_patent_gap_route_can_override_global_paper_priority(self):
        root = self.make_task()
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["search_source_priority"].update({"preferred": "paper", "fallback": "patent"})
        state["search_gap_exists"] = False
        state["search_gap_source_files"] = ["attempts/compare_D1/attempt_001/result.json"]
        state["gap_source_routes"] = {
            "gap_route_001": {
                "status": "running",
                "target_feature_ids": ["F9"],
                "source_files": ["attempts/compare_D1/attempt_001/result.json"],
                "preferred": "patent",
                "fallback": "paper",
                "confidence": "high",
                "reason_codes": ["engineering_control_or_integration"],
                "source_progress": {"patent": "running", "paper": "not_started"},
                "completion_reason": None,
            }
        }
        state["search_loops"]["gap_search"] = {"status": "running"}
        state_path.write_text(json.dumps(state), encoding="utf-8")
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])

    def test_paper_priority_applies_to_novelty_search(self):
        root = self.make_task()
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["search_source_priority"].update({"preferred": "paper", "fallback": "patent"})
        state["paper_search_loops"]["novelty_search"] = {"status": "not_started"}
        state["search_loops"]["novelty_search"] = {"status": "running"}
        state_path.write_text(json.dumps(state), encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("fallback patent novelty_search started" in error for error in errors))

    def test_fallback_not_needed_requires_coverage_reason(self):
        root = self.make_task()
        self.add_judge(root)
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["search_gap_exists"] = True
        state["search_gap_source_files"] = ["attempts/compare_D1/attempt_001/result.json"]
        state["gap_source_routes"] = {
            "gap_route_001": {
                "status": "completed",
                "target_feature_ids": ["F4"],
                "source_files": ["attempts/compare_D1/attempt_001/result.json"],
                "preferred": "patent",
                "fallback": "paper",
                "confidence": "high",
                "reason_codes": ["device_structure_or_relationship"],
                "source_progress": {"patent": "completed", "paper": "not_needed"},
                "completion_reason": None,
            }
        }
        state["search_loops"]["gap_search"] = {
            "status": "completed",
            "coverage_complete": True,
        }
        state["paper_search_loops"]["gap_search"] = {"status": "not_needed"}
        state_path.write_text(json.dumps(state), encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("completion_reason" in error for error in errors))

    def test_gap_search_cannot_start_without_route(self):
        root = self.make_task()
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["search_gap_exists"] = True
        state["search_loops"]["gap_search"] = {"status": "running"}
        state_path.write_text(json.dumps(state), encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("before gap_source_routes resolved" in error for error in errors))

    def test_low_confidence_gap_route_uses_global_default(self):
        root = self.make_task()
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["search_gap_exists"] = True
        state["search_gap_source_files"] = ["attempts/compare_D1/attempt_001/result.json"]
        state["gap_source_routes"] = {
            "gap_route_001": {
                "status": "resolved",
                "target_feature_ids": ["F4", "F7"],
                "source_files": ["attempts/compare_D1/attempt_001/result.json"],
                "preferred": "paper",
                "fallback": "patent",
                "confidence": "low",
                "reason_codes": ["mixed_or_uncertain_default"],
                "source_progress": {"paper": "not_started", "patent": "not_started"},
                "completion_reason": None,
            }
        }
        state_path.write_text(json.dumps(state), encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("low confidence must use search_source_priority" in error for error in errors))

    def test_new_retrieval_attempt_requires_contract_version(self):
        root = self.make_task()
        self.add_retrieval_task(root)
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(errors)

    def test_feature_v2_dispatch_passes_through_task_workspace(self):
        root = self.make_task()
        self.add_retrieval_task(root, agent="feature", result=valid_feature_result(version=2))
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])

    def test_feature_v3_dispatch_passes_through_task_workspace(self):
        root = self.make_task()
        task_info = valid_task_info()
        task_info_path = root / "task_info.json"
        task_info_path.write_text(json.dumps(task_info, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        result = valid_feature_result(task_info=task_info)
        result["task_info_sha256"] = hashlib.sha256(task_info_path.read_bytes()).hexdigest()
        result["atomic_features"][0].update({
            "synonyms_cn": ["5G通信"],
            "key_terms_cn": ["温度/压力传感器", "锂离子电池-热管理"],
        })
        self.add_retrieval_task(root, agent="feature", result=result)
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])

    def test_task_workspace_rejects_punctuation_only_synonyms_cn(self):
        root = self.make_task()
        result = valid_feature_result()
        result["atomic_features"][0]["synonyms_cn"] = ["，。；"]
        self.add_retrieval_task(root, agent="feature", result=result)
        receipt = VALIDATOR.validate_task_workspace_diagnostics(root)
        self.assertTrue(any("clean synonyms_cn" in item["message"] for item in receipt["warnings"]))

    def test_task_workspace_rejects_punctuation_wrapped_key_terms_cn(self):
        root = self.make_task()
        result = valid_feature_result()
        result["atomic_features"][0]["key_terms_cn"] = ["。中。", "；文；"]
        self.add_retrieval_task(root, agent="feature", result=result)
        receipt = VALIDATOR.validate_task_workspace_diagnostics(root)
        self.assertTrue(any("clean term syntax" in item["message"] for item in receipt["warnings"]))

    def test_pseudolegacy_retrieval_attempt_cannot_bypass_contract(self):
        root = self.make_task()
        self.add_retrieval_task(root, attempt_id="attempt_legacy_001")
        self.assertTrue(VALIDATOR.validate_task_workspace(root))

    def test_legacy_feature_attempt_remains_valid(self):
        root = self.make_task()
        self.add_retrieval_task(
            root,
            attempt_id="attempt_legacy_001",
            agent="feature",
            result=valid_feature_result(version=2),
        )
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])

    def test_attempt_output_cannot_escape_workspace(self):
        root = self.make_task()
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["tasks"]["fetch:paper_001"]["attempts"][0]["output_file"] = "../outside.json"
        state_path.write_text(json.dumps(state), encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("path escapes workspace" in error for error in errors))

    def test_fetch_success_artifact_must_stay_in_attempt_dir(self):
        root = self.make_task()
        outside = root / "outside.md"
        outside.write_text("verified paper text", encoding="utf-8")
        result_path = root / "attempts" / "fetch_paper_001" / "attempt_001" / "result.json"
        result = json.loads(result_path.read_text(encoding="utf-8"))
        result["file_path"] = "outside.md"
        result_path.write_text(json.dumps(result), encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("success artifact must stay inside attempt_dir" in error for error in errors))

    def test_comparative_fetch_state_origin_prevents_result_legacy_downgrade(self):
        root = self.make_task()
        (root / "task_info.json").write_text(
            json.dumps(valid_task_info(), ensure_ascii=False), encoding="utf-8"
        )
        attempt_dir = root / "attempts/fetch_CN2A/attempt_001"
        artifact = attempt_dir / "artifacts/fulltext.md"
        artifact.parent.mkdir(parents=True)
        artifact.write_text("full text", encoding="utf-8")
        screen_file = root / "attempts/screen_round_001/attempt_001/result.json"
        screen_file.parent.mkdir(parents=True)
        screen_rel = str(screen_file.relative_to(root))
        screen_file.write_text(json.dumps({
            "need_fulltext": [{
                "doc_id": "CN2A",
                "doc_type": "patent",
                "source_round_id": "round_001",
                "search_goal": "novelty_search",
                "d_result_file": screen_rel,
            }],
            "optional_fulltext": [],
        }), encoding="utf-8")
        result = VALIDATOR.FETCH_VALIDATOR.template_for_mode(
            "comparative_docs",
            VALIDATOR.FETCH_VALIDATOR.load_contract(),
            input_origin="screen_selected",
            task_id="CN123A",
        )
        result.update({
            "task_key": "fetch_CN2A",
            "attempt_id": "attempt_001",
            "status": "success",
            "method": "google_patents_pdf",
            "file_path": str(artifact.relative_to(root)),
            "char_count": len("full text"),
            "attempts": [{
                "source": "google_patents",
                "status": "success",
                "identity_match": True,
                "complete": True,
                "source_url": "https://patents.google.com/patent/CN2A/en",
            }, {
                "source": "google_patents_pdf",
                "status": "success",
            }],
            "error_code": None,
            "error": None,
            "batch_id": "batch_001",
            "doc_id": "CN2A",
            "source_round_id": "round_001",
            "search_goal": "novelty_search",
            "d_result_file": screen_rel,
            "publication_date": "20200101",
            "filing_date": "20190101",
            "priority_dates": ["20190101"],
            "has_formula": False,
            "formula_count": 0,
        })
        result_path = attempt_dir / "result.json"
        result_path.write_text(json.dumps(result), encoding="utf-8")
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state_attempt = {
            "attempt_id": "attempt_001",
            "status": "completed",
            "input_origin": "screen_selected",
            "attempt_dir": str(attempt_dir.relative_to(root)),
            "output_file": str(result_path.relative_to(root)),
            "input_files": [screen_rel],
            "artifact_files": [str(artifact.relative_to(root))],
        }
        state["tasks"]["fetch_CN2A"] = {
            "agent": "fetch",
            "status": "completed",
            "selected_attempt": "attempt_001",
            "attempts": [state_attempt],
        }
        state_path.write_text(json.dumps(state), encoding="utf-8")
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])

        legacy_state_attempt = json.loads(json.dumps(state_attempt))
        del legacy_state_attempt["input_origin"]
        direct_errors = []
        VALIDATOR.validate_fetch_attempt(
            root,
            attempt_dir,
            result_path,
            "fetch_CN2A",
            "attempt_001",
            legacy_state_attempt,
            result,
            direct_errors,
        )
        self.assertTrue(any("presence must match" in error for error in direct_errors))

        downgraded = json.loads(json.dumps(result))
        del downgraded["input_origin"]
        direct_errors = []
        VALIDATOR.validate_fetch_attempt(
            root,
            attempt_dir,
            result_path,
            "fetch_CN2A",
            "attempt_001",
            state_attempt,
            downgraded,
            direct_errors,
        )
        self.assertTrue(any("missing fields: input_origin" in error for error in direct_errors))
        result_path.write_text(json.dumps(downgraded), encoding="utf-8")
        self.assertTrue(any(
            "missing fields: input_origin" in error
            for error in VALIDATOR.validate_task_workspace(root)
        ))

        result_path.write_text(json.dumps(result), encoding="utf-8")
        state_attempt["input_files"] = []
        state_path.write_text(json.dumps(state), encoding="utf-8")
        self.assertTrue(any(
            "d_result_file must occur exactly once" in error
            for error in VALIDATOR.validate_task_workspace(root)
        ))

        pdf = b"%PDF-1.7\nlocal patent"
        digest = hashlib.sha256(pdf).hexdigest()
        source_copy = root / f"manual_inputs/patent_pdf/{digest}.pdf"
        source_copy.parent.mkdir(parents=True)
        source_copy.write_bytes(pdf)
        source_rel = str(source_copy.relative_to(root))
        result.update({
            "input_origin": "user_local_pdf",
            "method": "local_pdf_ocr",
            "batch_id": None,
            "d_result_file": None,
            "attempts": [{
                "source": "local_pdf",
                "status": "success",
                "source_copy_path": source_rel,
                "source_copy_sha256": digest,
                "observed_publication_number": "CN2A",
            }, {
                "source": "paddleocr_vl",
                "status": "success",
            }],
        })
        state_attempt.update({"input_origin": "user_local_pdf", "input_files": [source_rel]})
        result_path.write_text(json.dumps(result), encoding="utf-8")
        state_path.write_text(json.dumps(state), encoding="utf-8")
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])
        state_attempt["input_files"] = [source_rel, source_rel]
        state_path.write_text(json.dumps(state), encoding="utf-8")
        self.assertTrue(any(
            "source_copy_path must occur exactly once" in error
            for error in VALIDATOR.validate_task_workspace(root)
        ))
        result.update({"status": "partial", "file_path": None, "char_count": None})
        result["attempts"][0]["status"] = "failed"
        state_attempt["input_files"] = []
        result_path.write_text(json.dumps(result), encoding="utf-8")
        state_path.write_text(json.dumps(state), encoding="utf-8")
        self.assertTrue(any(
            "source_copy_path must occur exactly once" in error
            for error in VALIDATOR.validate_task_workspace(root)
        ))

    def test_staged_paper_and_external_fetch_inputs_are_state_bound(self):
        root = self.make_task()
        state = json.loads((root / "workflow_state.json").read_text(encoding="utf-8"))
        paper_attempt = state["tasks"]["fetch:paper_001"]["attempts"][0]
        paper_result_path = root / paper_attempt["output_file"]
        paper_result = json.loads(paper_result_path.read_text(encoding="utf-8"))
        paper_payload = b"paper source"
        paper_digest = hashlib.sha256(paper_payload).hexdigest()
        paper_source = f"manual_inputs/paper_fulltext/{paper_digest}.md"
        (root / paper_source).parent.mkdir(parents=True)
        (root / paper_source).write_bytes(paper_payload)
        paper_result.update({
            "method": "manual_fulltext_ocr",
            "attempts": [{
                "source": "manual_fulltext",
                "status": "success",
                "source_copy_path": paper_source,
                "source_copy_sha256": paper_digest,
            }],
        })
        paper_attempt["input_files"] = []
        errors = []
        VALIDATOR.validate_fetch_attempt(
            root,
            root / paper_attempt["attempt_dir"],
            paper_result_path,
            "fetch:paper_001",
            "attempt_001",
            paper_attempt,
            paper_result,
            errors,
        )
        marker = "manual_fulltext source_copy_path must occur exactly once"
        self.assertTrue(any(marker in error for error in errors))
        paper_attempt["input_files"] = [paper_source]
        errors = []
        VALIDATOR.validate_fetch_attempt(
            root,
            root / paper_attempt["attempt_dir"],
            paper_result_path,
            "fetch:paper_001",
            "attempt_001",
            paper_attempt,
            paper_result,
            errors,
        )
        self.assertFalse(any(marker in error for error in errors), errors)

        paper_result.update({
            "status": "failed",
            "file_path": None,
            "char_count": None,
            "error_code": "manual_identity_failed",
            "error": "manual source could not be verified",
        })
        paper_result["attempts"][0]["status"] = "failed"
        errors = []
        VALIDATOR.validate_fetch_attempt(
            root,
            root / paper_attempt["attempt_dir"],
            paper_result_path,
            "fetch:paper_001",
            "attempt_001",
            paper_attempt,
            paper_result,
            errors,
        )
        self.assertFalse(any(marker in error for error in errors), errors)
        paper_attempt["input_files"] = []
        errors = []
        VALIDATOR.validate_fetch_attempt(
            root,
            root / paper_attempt["attempt_dir"],
            paper_result_path,
            "fetch:paper_001",
            "attempt_001",
            paper_attempt,
            paper_result,
            errors,
        )
        self.assertTrue(any(marker in error for error in errors), errors)

        external_dir = root / "attempts/fetch_external_001/attempt_001"
        external_artifact = external_dir / "artifacts/fulltext.md"
        external_artifact.parent.mkdir(parents=True)
        external_artifact.write_text("external text", encoding="utf-8")
        external_source = "manual_inputs/external_document/" + "b" * 64 + ".txt"
        (root / external_source).parent.mkdir(parents=True, exist_ok=True)
        (root / external_source).write_text("external source", encoding="utf-8")
        external_result = VALIDATOR.FETCH_VALIDATOR.template_for_mode(
            "external_document", VALIDATOR.FETCH_VALIDATOR.load_contract()
        )
        external_result.update({
            "task_key": "fetch:external_001",
            "attempt_id": "attempt_001",
            "task_id": "test-task",
            "status": "success",
            "method": "local_text",
            "file_path": str(external_artifact.relative_to(root)),
            "char_count": len("external text"),
            "attempts": [{"source": "local_text", "status": "success"}],
            "error_code": None,
            "error": None,
            "external_doc_id": "external_001",
            "source_type": "registered_document",
            "source_path": external_source,
        })
        external_attempt = {
            "attempt_id": "attempt_001",
            "attempt_dir": str(external_dir.relative_to(root)),
            "output_file": str((external_dir / "result.json").relative_to(root)),
            "input_files": [],
            "artifact_files": [str(external_artifact.relative_to(root))],
            "status": "completed",
        }
        errors = []
        VALIDATOR.validate_fetch_attempt(
            root,
            external_dir,
            external_dir / "result.json",
            "fetch:external_001",
            "attempt_001",
            external_attempt,
            external_result,
            errors,
        )
        marker = "staged external_document source_path must occur exactly once"
        self.assertTrue(any(marker in error for error in errors))
        external_attempt["input_files"] = [external_source]
        errors = []
        VALIDATOR.validate_fetch_attempt(
            root,
            external_dir,
            external_dir / "result.json",
            "fetch:external_001",
            "attempt_001",
            external_attempt,
            external_result,
            errors,
        )
        self.assertFalse(any(marker in error for error in errors))

    def test_selected_review_support_is_separate_from_prior_art_documents(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            support_id = "architecture-notes"
            attempt_dir = root / f"attempts/fetch_support_{support_id}/attempt_001"
            fulltext = attempt_dir / "artifacts/fulltext.md"
            fulltext.parent.mkdir(parents=True)
            fulltext.write_text("# Architecture notes\n\nUser context.", encoding="utf-8")
            result_path = attempt_dir / "result.json"
            result = {
                "task_key": f"fetch_support_{support_id}",
                "attempt_id": "attempt_001",
                "mode": "review_support_document",
                "status": "success",
                "support_doc_id": support_id,
                "title": "Architecture notes",
                "classification": "review_support",
                "file_path": str(fulltext.relative_to(root)),
            }
            result_path.write_text(json.dumps(result), encoding="utf-8")
            attempt = {
                "attempt_id": "attempt_001",
                "attempt_dir": str(attempt_dir.relative_to(root)),
                "output_file": str(result_path.relative_to(root)),
                "status": "completed",
                "artifact_files": [str(fulltext.relative_to(root))],
            }
            pointer = {
                "classification": "review_support",
                "title": "Architecture notes",
                "task_key": f"fetch_support_{support_id}",
                "selected_attempt": "attempt_001",
                "result_file": str(result_path.relative_to(root)),
                "result_sha256": hashlib.sha256(result_path.read_bytes()).hexdigest(),
                "fulltext_file": str(fulltext.relative_to(root)),
                "fulltext_sha256": hashlib.sha256(fulltext.read_bytes()).hexdigest(),
            }
            state = {
                "tasks": {
                    f"fetch_support_{support_id}": {
                        "agent": "fetch",
                        "status": "completed",
                        "selected_attempt": "attempt_001",
                        "attempts": [attempt],
                    }
                },
                "documents": {},
                "review_support_documents": {support_id: pointer},
            }
            errors = []
            selected = VALIDATOR.validate_review_support_documents(root, state, errors)
            self.assertEqual(errors, [])
            self.assertEqual(selected, [{
                "support_doc_id": support_id,
                "title": "Architecture notes",
                "path": str(fulltext.relative_to(root)),
                "sha256": pointer["fulltext_sha256"],
            }])

            state["documents"]["D1"] = {"task_key": f"fetch_support_{support_id}"}
            errors = []
            VALIDATOR.validate_review_support_documents(root, state, errors)
            self.assertTrue(any("must not appear in prior-art documents" in error for error in errors))

    def test_runtime_binding_is_validated_with_the_exact_running_attempt(self):
        root = self.make_task()
        state_path = root / "workflow_state.json"
        terminal = json.loads(state_path.read_text(encoding="utf-8"))
        terminal_attempt = terminal["tasks"]["fetch:paper_001"]["attempts"][0]
        terminal_attempt.update({"runtime_task_id": "ses_runtime_1", "runtime_generation": 1})
        state_path.write_text(json.dumps(terminal), encoding="utf-8")
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])

        task = terminal["tasks"]["fetch:paper_001"]
        task.update({"status": "running", "selected_attempt": None})
        attempt = task["attempts"][0]
        attempt.update({"status": "running", "input_files": []})
        marker = {
            "task_key": "fetch:paper_001",
            "agent": "fetch",
            "attempt_id": "attempt_001",
            "attempt_dir": attempt["attempt_dir"],
            "output_file": attempt["output_file"],
            "input_files": [],
            "status": "running",
            "runtime_task_id": "ses_runtime_1",
            "runtime_generation": 1,
        }
        terminal["running_tasks"] = [marker]
        state_path.write_text(json.dumps(terminal), encoding="utf-8")
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])

        invalid_states = {}
        missing_pair = json.loads(json.dumps(terminal))
        del missing_pair["running_tasks"][0]["runtime_generation"]
        invalid_states["recorded together"] = missing_pair
        mismatched_marker = json.loads(json.dumps(terminal))
        mismatched_marker["running_tasks"][0]["runtime_task_id"] = "ses_runtime_2"
        invalid_states["does not match its attempt"] = mismatched_marker
        wrong_generation = json.loads(json.dumps(terminal))
        wrong_generation["tasks"]["fetch:paper_001"]["attempts"][0]["runtime_generation"] = 2
        wrong_generation["running_tasks"][0]["runtime_generation"] = 2
        invalid_states["contiguous from 1"] = wrong_generation
        reused_id = json.loads(json.dumps(terminal))
        reused_id["tasks"]["compare:D2"] = {
            "agent": "compare",
            "status": "failed",
            "selected_attempt": None,
            "attempts": [{
                "attempt_id": "attempt_001",
                "status": "failed",
                "attempt_dir": "attempts/compare_D2/attempt_001",
                "output_file": "attempts/compare_D2/attempt_001/result.json",
                "artifact_files": [],
                "runtime_task_id": "ses_runtime_1",
                "runtime_generation": 1,
            }],
        }
        invalid_states["same agent"] = reused_id
        wrong_input = json.loads(json.dumps(terminal))
        wrong_input["running_tasks"][0]["input_files"] = ["wrong.json"]
        invalid_states["exactly match"] = wrong_input

        for expected, state in invalid_states.items():
            with self.subTest(expected=expected):
                state_path.write_text(json.dumps(state), encoding="utf-8")
                self.assertTrue(any(expected in error for error in VALIDATOR.validate_task_workspace(root)))

        legacy = json.loads(json.dumps(terminal))
        for record in (
            legacy["tasks"]["fetch:paper_001"]["attempts"][0],
            legacy["running_tasks"][0],
        ):
            del record["runtime_task_id"]
            del record["runtime_generation"]
        state_path.write_text(json.dumps(legacy), encoding="utf-8")
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])


    def test_reply_v1_coordinator_cleanup_exclusivity_marker(self):
        """Verify the coordinator Reply V1 boundary explicitly forbids coordinator-side unlink of old deliveries."""
        ref_text = (VALIDATOR.ROOT / ".agents/skills/patent-workflow/references/reply-office-action.md").read_text(encoding="utf-8")
        self.assertIn("协调者交付边界", ref_text)
        self.assertIn("协调者绝对不得直接 unlink、删除、清理或覆盖任何旧 attempt-local 输出", ref_text)
        self.assertIn("删除/清理**仅**由", ref_text)
        self.assertIn("验证当前 reply candidate 的轮次、outcome、路径和哈希后执行", ref_text)
        skill_text = (VALIDATOR.ROOT / ".agents/skills/patent-workflow/SKILL.md").read_text(encoding="utf-8")
        self.assertIn("Reply Office Action", skill_text)
        self.assertIn("只加载各自 routed reference", (VALIDATOR.ROOT / ".codex/agents/coordinator.toml").read_text(encoding="utf-8"))

    def test_reply_v1_claim_anchor_coordinator_contract(self):
        """Reply claim-anchor behavior remains in its routed versioned reference."""
        root = VALIDATOR.ROOT / ".agents/skills/patent-workflow/references"
        reply = (root / "reply-office-action.md").read_text(encoding="utf-8")
        recovery = (root / "attempt-recovery.md").read_text(encoding="utf-8")
        for marker in (
            "claim_anchor.py",
            "--bind-claim-anchor --expected-revision",
            "claim_anchors.json",
            "input_files",
            "artifact_files",
            "claim_anchor_*",
            "start_reply_stage_attempt.py",
            "--verify",
        ):
            self.assertIn(marker, reply + recovery)


    def test_reply_v1_task_completed_requires_selected_attempt(self):
        """Reply V1 task status=completed without selected_attempt must fail validation."""
        root = self.make_task()
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["tasks"]["amendment-review:oa_03"] = {
            "agent": "amendment-review",
            "reply_round_id": "oa_03_reply",
            "attempts": [{
                "attempt_id": "attempt_001", "status": "completed",
                "attempt_dir": "attempts/amendment_review_oa_03/attempt_001",
                "output_file": "attempts/amendment_review_oa_03/attempt_001/result.json",
            }],
            "status": "completed",
        }
        state_path.write_text(json.dumps(state), encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("status=completed must have selected_attempt" in error for error in errors),
                        "completed reply V1 task without selected_attempt must fail")

    def test_reply_v1_task_failed_without_selection_is_valid(self):
        """Reply V1 task status=failed without selected_attempt is valid (failed no-selection)."""
        root = self.make_task()
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["tasks"]["reply-review:oa_03"] = {
            "agent": "reply-review",
            "reply_round_id": "oa_03_reply",
            "attempts": [{
                "attempt_id": "attempt_001", "status": "failed",
                "attempt_dir": "attempts/reply_review_oa_03/attempt_001",
                "output_file": "attempts/reply_review_oa_03/attempt_001/result.json",
            }],
            "status": "failed",
        }
        state_path.write_text(json.dumps(state), encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertFalse(any("status=completed must have selected_attempt" in error for error in errors),
                         "failed reply V1 task without selected_attempt must pass")

    def test_reply_v1_task_without_status_is_legacy_valid(self):
        """Reply V1 task without explicit status must not be rejected."""
        root = self.make_task()
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["tasks"]["reply:oa_03"] = {
            "agent": "reply",
            "reply_round_id": "oa_03_reply",
            "attempts": [{
                "attempt_id": "attempt_001", "status": "completed",
                "attempt_dir": "attempts/reply_oa_03/attempt_001",
                "output_file": "attempts/reply_oa_03/attempt_001/result.md",
                "delivery_file": "reply_rounds/oa_03_reply/oa_03_office_action_response.md",
            }],
        }
        state_path.write_text(json.dumps(state), encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertFalse(any("status=completed must have selected_attempt" in error for error in errors),
                         "legacy task without status must not be rejected")

    def test_amendment_review_paired_enum_rules(self):
        """Verify the amendment-review agent prompt states all allowed claims_basis/hypothesis pairs."""
        text = (VALIDATOR.ROOT / ".codex/agents/amendment-review.toml").read_text(encoding="utf-8")
        self.assertIn("`claims_basis.kind` 与 `hypothesis.status` 的允许配对", text)
        self.assertIn("`claims_basis.kind = authoritative` 仅可与 `hypothesis.status`", text)
        self.assertIn("`claims_basis.kind = hypothetical` 仅可与 `hypothesis.status = unique` 配对", text)
        self.assertIn("`hypothesis.status = unique` 仅在 agent 实际采纳", text)
        self.assertIn("{claim_number, full_text}", text)

    def test_workspace_health_treats_corrupt_state_as_error(self):
        workspace = Path(self.tempdir.name) / "workspace-health"
        case = workspace / "CN1A"
        case.mkdir(parents=True)
        (case / "workflow_state.json").write_text('{"contract_version": 5,}', encoding="utf-8")
        errors, warnings = VALIDATOR.inspect_workspace(workspace)
        self.assertTrue(any("unreadable JSON" in error for error in errors))
        self.assertEqual(warnings, [])

    def test_workspace_health_keeps_legacy_shape_as_warning(self):
        workspace = Path(self.tempdir.name) / "workspace-health"
        case = workspace / "CN1A"
        case.mkdir(parents=True)
        (case / "workflow_state.json").write_text(json.dumps({"contract_version": 3}), encoding="utf-8")
        errors, warnings = VALIDATOR.inspect_workspace(workspace)
        self.assertEqual(errors, [])
        self.assertTrue(any("contract_version migration required" in warning for warning in warnings))


if __name__ == "__main__":
    unittest.main()
