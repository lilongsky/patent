#!/usr/bin/env python3
"""OpenClaw MCP Server for AMiner Paper Search"""

import json
import hashlib
import os
import stat
import sys
import httpx
from pathlib import Path
from typing import Optional, List, Any, Mapping


# Make direct ``python aminer_mcp/main.py`` execution resolve the shared
# workspace guard from the checkout that owns this MCP copy.
if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

try:
    from mcp_workspace import WorkspaceError, atomic_write_text, validate_workspace_root, workspace_file
except ModuleNotFoundError as exc:  # pragma: no cover - broken local checkout
    raise RuntimeError("mcp_workspace.py is required for the AMiner service") from exc

API_URL = "https://datacenter.aminer.cn/gateway/open_platform/api/paper/qa/search"
PAPER_SEARCH_API_URL = "https://datacenter.aminer.cn/gateway/open_platform/api/paper/search"
SEARCH_PRO_API_URL = "https://datacenter.aminer.cn/gateway/open_platform/api/paper/search/pro"
DETAIL_API_URL = "https://datacenter.aminer.cn/gateway/open_platform/api/paper/detail"
INFO_API_URL = "https://datacenter.aminer.cn/gateway/open_platform/api/paper/info"
PERSON_SEARCH_API_URL = "https://datacenter.aminer.cn/gateway/open_platform/api/person/search"

CAPTURE_SCHEMA_VERSION = "paper-aminer-call-record-v1"
CAPTURE_RECEIPT_SCHEMA_VERSION = "paper-aminer-call-receipt-v1"
CAPTURE_TOOL_API = {
    "search_papers": ("mcp__aminer_mcp__search_papers", "paper_qa_search"),
    "search_papers_pro": ("mcp__aminer_mcp__search_papers_pro", "paper_search_pro"),
    "search_papers_by_title": ("mcp__aminer_mcp__search_papers_by_title", "paper_search_free"),
    "get_paper_info": ("mcp__aminer_mcp__get_paper_info", "paper_info"),
}
CAPTURE_FIELDS = {
    "workspace_root",
    "attempt_dir",
    "raw_file",
    "task_key",
    "attempt_id",
    "ordinal",
    "local_call_id",
}

# These fields carry an actual search constraint. Pagination, ordering and
# the optional capture envelope must not turn an otherwise empty call into a
# provider request. QA also retains legacy Python-only search fields; its MCP
# schema continues to advertise only the existing public fields.
SEARCH_PAPERS_QUERY_FIELDS = (
    "query",
    "topic_high",
    "topic_middle",
    "topic_low",
    "title",
    "doi",
    "year",
    "author_terms",
    "org_terms",
    "author_id",
    "org_id",
    "venue_ids",
)
SEARCH_PAPERS_PRO_QUERY_FIELDS = (
    "title",
    "keyword",
    "abstract",
    "author",
    "org",
    "venue",
)


def _capture_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "description": "Opt-in immutable Paper call capture; provider payload is written to raw_file and only a compact receipt is returned.",
        "additionalProperties": False,
        "required": sorted(CAPTURE_FIELDS),
        "properties": {
            "workspace_root": {"type": "string", "description": "Absolute case workspace root."},
            "attempt_dir": {"type": "string", "description": "Absolute registered Paper attempt directory."},
            "raw_file": {"type": "string", "description": "Absolute new JSON call-record path below attempt_dir."},
            "task_key": {"type": "string", "description": "Paper task identity."},
            "attempt_id": {"type": "string", "description": "Paper attempt identity."},
            "ordinal": {"type": "integer", "minimum": 1, "description": "One-based call ordinal within the attempt."},
            "local_call_id": {"type": "string", "description": "Unique local call identity within the attempt."},
        },
    }


class CaptureError(ValueError):
    """Raised when an opt-in Paper capture cannot be safely prepared."""


def _stable_json_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _json_sha256(value: Any) -> str:
    return hashlib.sha256(_stable_json_bytes(value)).hexdigest()


def _has_nonempty_search_value(value: Any) -> bool:
    """Return whether a value contains a usable search constraint."""

    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, Mapping):
        return any(_has_nonempty_search_value(item) for item in value.values())
    if isinstance(value, (list, tuple, set)):
        return any(_has_nonempty_search_value(item) for item in value)
    return bool(value)


def _missing_search_criteria_error(tool_name: str, fields: tuple[str, ...]) -> dict[str, Any]:
    return {
        "error_code": "AMINER_EMPTY_SEARCH_CRITERIA",
        "failure_origin": "local_validation",
        "provider_calls_used": 0,
        "error": (
            f"{tool_name} requires at least one non-empty search criterion: "
            f"{', '.join(fields)}. No provider request was made."
        )
    }


def _regular_directory(path: Path, label: str) -> Path:
    try:
        info = path.lstat()
    except FileNotFoundError as exc:
        raise CaptureError(f"{label} must be an existing directory") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise CaptureError(f"{label} must be a real directory")
    return path.resolve(strict=True)


def _reject_symlink_components(path: Path, root: Path, label: str) -> None:
    """Reject a capture path whose existing components include a symlink."""

    resolved = path.resolve(strict=True)
    try:
        relative = resolved.relative_to(root)
    except ValueError as exc:
        raise CaptureError(f"{label} must stay inside workspace_root") from exc
    current = root
    for part in relative.parts:
        current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError as exc:
            raise CaptureError(f"{label} has a missing path component") from exc
        if stat.S_ISLNK(info.st_mode):
            raise CaptureError(f"{label} cannot contain a symlink")


def _capture_context(value: Any, tool_name: str) -> dict[str, Any] | None:
    """Validate one caller-supplied attempt capture without touching a provider."""

    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise CaptureError("capture must be an object")
    unknown = sorted(set(value) - CAPTURE_FIELDS)
    if unknown:
        raise CaptureError(f"capture has unknown fields: {', '.join(unknown)}")
    missing = sorted(CAPTURE_FIELDS - set(value))
    if missing:
        raise CaptureError(f"capture is missing: {', '.join(missing)}")

    workspace_root = value.get("workspace_root")
    attempt_dir = value.get("attempt_dir")
    raw_file = value.get("raw_file")
    for field in ("workspace_root", "attempt_dir", "raw_file"):
        item = value.get(field)
        if not isinstance(item, str) or not item.strip() or not Path(item).is_absolute():
            raise CaptureError(f"capture.{field} must be an absolute path")
    for field in ("task_key", "attempt_id", "local_call_id"):
        item = value.get(field)
        if not isinstance(item, str) or not item.strip():
            raise CaptureError(f"capture.{field} must be a non-empty string")
    ordinal = value.get("ordinal")
    if isinstance(ordinal, bool) or not isinstance(ordinal, int) or ordinal < 1:
        raise CaptureError("capture.ordinal must be a positive integer")

    try:
        root = validate_workspace_root(workspace_root)
        attempt = _regular_directory(Path(attempt_dir), "capture.attempt_dir")
        raw_path = workspace_file(raw_file, workspace_root, "capture.raw_file", must_exist=False)
    except (WorkspaceError, OSError, ValueError) as exc:
        raise CaptureError(str(exc)) from exc

    try:
        attempt.relative_to(root)
    except ValueError as exc:
        raise CaptureError("capture.attempt_dir must stay inside workspace_root") from exc
    _reject_symlink_components(attempt, root, "capture.attempt_dir")
    _reject_symlink_components(raw_path.parent, root, "capture.raw_file")
    try:
        raw_path.parent.resolve(strict=True).relative_to(attempt)
    except (FileNotFoundError, ValueError) as exc:
        raise CaptureError("capture.raw_file must stay inside capture.attempt_dir") from exc
    if raw_path.parent.resolve(strict=True) == attempt:
        # Keep call records in the attempt's existing logs directory so the
        # resulting pointer is directly usable by the Paper ledger contract.
        raise CaptureError("capture.raw_file must be inside a child directory of capture.attempt_dir")
    if raw_path.suffix.lower() != ".json":
        raise CaptureError("capture.raw_file must be a JSON file")

    public_tool, api = CAPTURE_TOOL_API[tool_name]
    return {
        "workspace_root": root,
        "attempt_dir": attempt,
        "raw_path": raw_path,
        "raw_file": raw_path.relative_to(root).as_posix(),
        "task_key": value["task_key"],
        "attempt_id": value["attempt_id"],
        "ordinal": ordinal,
        "local_call_id": value["local_call_id"],
        "tool": public_tool,
        "api": api,
    }


def _capture_status(provider_payload: Any, *, http_status: int | None, provider_error: bool = False) -> str:
    if provider_error or (http_status is not None and not 200 <= http_status < 300):
        return "error"
    if provider_payload is None or provider_payload == [] or provider_payload == {}:
        return "no_data"
    if isinstance(provider_payload, Mapping):
        if provider_payload.get("error") or provider_payload.get("success") is False or provider_payload.get("status") is False:
            return "error"
        error_code = provider_payload.get("error_code")
        if error_code not in (None, 0, "0", ""):
            return "error"
        code = provider_payload.get("code")
        if code not in (None, 0, 200, "0", "200", ""):
            return "error"
        if provider_payload.get("data") is None and "data" in provider_payload:
            return "no_data"
        for key in ("results", "papers", "items", "records", "hits"):
            value = provider_payload.get(key)
            if isinstance(value, list) and not value:
                return "no_data"
        data = provider_payload.get("data")
        if isinstance(data, list) and not data:
            return "no_data"
        if isinstance(data, Mapping):
            for key in ("results", "papers", "items", "records", "hits"):
                value = data.get(key)
                if isinstance(value, list) and not value:
                    return "no_data"
            for key in ("total", "count", "result_count", "total_count"):
                value = data.get(key)
                if isinstance(value, (int, float)) and not isinstance(value, bool) and value == 0:
                    return "no_data"
    return "success"


def _provider_json(response: Any) -> tuple[Any, str | None]:
    try:
        return response.json(), None
    except (ValueError, json.JSONDecodeError):
        text = getattr(response, "text", "")
        return {"error": "provider response was not JSON", "raw_text": text}, "provider response was not JSON"


def _capture_record(
    capture: dict[str, Any],
    request_payload: Any,
    provider_payload: Any,
    *,
    status: str,
    error: str | None = None,
) -> dict[str, Any]:
    request_sha256 = _json_sha256(request_payload)
    response_sha256 = _json_sha256(provider_payload)
    record = {
        "schema_version": CAPTURE_SCHEMA_VERSION,
        "local_call_id": capture["local_call_id"],
        "ordinal": capture["ordinal"],
        "tool": capture["tool"],
        "api": capture["api"],
        "request": request_payload,
        "response": provider_payload,
        "request_sha256": request_sha256,
        "response_sha256": response_sha256,
        "status": status,
    }
    text = json.dumps(record, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    try:
        atomic_write_text(capture["raw_path"], text, prefix=".aminer-call-")
    except (WorkspaceError, OSError, ValueError) as exc:
        raise CaptureError(str(exc)) from exc
    receipt = {
        "schema_version": CAPTURE_RECEIPT_SCHEMA_VERSION,
        "task_key": capture["task_key"],
        "attempt_id": capture["attempt_id"],
        "ordinal": capture["ordinal"],
        "local_call_id": capture["local_call_id"],
        "tool": capture["tool"],
        "api": capture["api"],
        "status": status,
        "raw_file": capture["raw_file"],
        "raw_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "request_sha256": request_sha256,
        "response_sha256": response_sha256,
    }
    if error:
        receipt["error"] = error
    return receipt


def _captured_http_result(
    response: Any,
    capture: dict[str, Any],
    request_payload: Any,
) -> dict[str, Any]:
    provider_payload, decode_error = _provider_json(response)
    status_code = getattr(response, "status_code", None)
    provider_error = bool(decode_error)
    if isinstance(provider_payload, Mapping):
        provider_error = provider_error or bool(provider_payload.get("error")) or provider_payload.get("success") is False or provider_payload.get("status") is False
    status = _capture_status(provider_payload, http_status=status_code, provider_error=provider_error)
    error = decode_error
    if status_code is not None and not 200 <= status_code < 300:
        error = f"HTTP error: {status_code}"
    elif status == "error" and not error:
        error = "AMiner provider returned an error payload"
    return _capture_record(capture, request_payload, provider_payload, status=status, error=error)


def _captured_transport_error(
    capture: dict[str, Any],
    request_payload: Any,
    error: Exception,
) -> dict[str, Any]:
    provider_payload = None
    return _capture_record(
        capture,
        request_payload,
        provider_payload,
        status="error",
        error="AMiner transport failure before provider JSON was available",
    )


def get_token() -> Optional[str]:
    """Return the AMiner token without exposing it."""
    return os.environ.get("AMINER_API_KEY") or os.environ.get("AMINER_TOKEN")


def tool_response(req_id: Any, result: dict) -> dict:
    """Encode API failures as MCP tool failures instead of ordinary text."""
    payload: dict[str, Any] = {
        "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=2)}]
    }
    if result.get("error"):
        payload["isError"] = True
    return {"jsonrpc": "2.0", "id": req_id, "result": payload}


def _encode_topic_groups(value: Optional[List[str] | List[List[str]]]) -> Optional[str]:
    """Encode QA topic groups while preserving the legacy flat-list contract.

    AMiner expects a JSON string containing an array of groups.  Terms within
    one group are alternatives (OR); groups are combined by the provider
    (AND).  The original MCP contract accepted a flat list and wrapped it in
    one group, so keep that behavior for existing callers and accept nested
    lists when callers need multiple required concepts.
    """

    if not value:
        return None
    if all(isinstance(item, str) for item in value):
        groups: List[List[str]] = [value]  # legacy: one OR group
    elif all(isinstance(item, list) for item in value):
        groups = value
        if not all(all(isinstance(term, str) for term in group) for group in groups):
            raise ValueError("topic groups must contain only strings")
    else:
        raise ValueError("topic input must be a flat string list or nested string lists")
    return json.dumps(groups)


def _build_search_papers_payload(
    query: Optional[str] = None,
    topic_high: Optional[List[str] | List[List[str]]] = None,
    topic_middle: Optional[List[str] | List[List[str]]] = None,
    topic_low: Optional[List[str] | List[List[str]]] = None,
    title: Optional[List[str]] = None,
    doi: Optional[str] = None,
    year: Optional[List[int]] = None,
    sci_flag: Optional[bool] = None,
    n_citation_flag: Optional[bool] = None,
    size: int = 20,
    offset: int = 0,
    force_citation_sort: bool = False,
    force_year_sort: bool = False,
    author_terms: Optional[List[str]] = None,
    org_terms: Optional[List[str]] = None,
    author_id: Optional[List[str]] = None,
    org_id: Optional[List[str]] = None,
    venue_ids: Optional[List[str]] = None,
) -> dict[str, Any]:
    use_query = bool(query)
    payload: dict[str, Any] = {"use_topic": bool(use_query or topic_high or topic_middle or topic_low)}
    if use_query:
        payload["query"] = query
    else:
        for field, value in (
            ("topic_high", topic_high),
            ("topic_middle", topic_middle),
            ("topic_low", topic_low),
        ):
            encoded = _encode_topic_groups(value)
            if encoded is not None:
                payload[field] = encoded
    if title:
        payload["title"] = title
        payload["use_topic"] = False
    if doi:
        payload["doi"] = doi
    if year:
        payload["year"] = year
    if sci_flag is not None:
        payload["sci_flag"] = sci_flag
    if n_citation_flag is not None:
        payload["n_citation_flag"] = n_citation_flag
    payload["size"] = min(size, 100)
    payload["offset"] = offset
    if force_citation_sort:
        payload["force_citation_sort"] = True
    if force_year_sort:
        payload["force_year_sort"] = True
    if author_terms:
        payload["author_terms"] = author_terms
    if org_terms:
        payload["org_terms"] = org_terms
    if author_id:
        payload["author_id"] = author_id
    if org_id:
        payload["org_id"] = org_id
    if venue_ids:
        payload["venue_ids"] = venue_ids
    return payload


def _build_search_papers_pro_params(
    title: Optional[str] = None,
    keyword: Optional[str] = None,
    abstract: Optional[str] = None,
    author: Optional[str] = None,
    org: Optional[str] = None,
    venue: Optional[str] = None,
    order: Optional[str] = None,
    page: int = 0,
    size: int = 10,
) -> dict[str, Any]:
    params: dict[str, Any] = {"page": page, "size": min(size, 100)}
    for key, value in (
        ("title", title),
        ("keyword", keyword),
        ("abstract", abstract),
        ("author", author),
        ("org", org),
        ("venue", venue),
        ("order", order),
    ):
        if value:
            params[key] = value
    return params


def _capture_or_error(value: Any, tool_name: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    try:
        return _capture_context(value, tool_name), None
    except CaptureError as exc:
        return None, {"error": str(exc)}


def search_papers(
    query: Optional[str] = None,
    topic_high: Optional[List[str] | List[List[str]]] = None,
    topic_middle: Optional[List[str] | List[List[str]]] = None,
    topic_low: Optional[List[str] | List[List[str]]] = None,
    title: Optional[List[str]] = None,
    doi: Optional[str] = None,
    year: Optional[List[int]] = None,
    sci_flag: Optional[bool] = None,
    n_citation_flag: Optional[bool] = None,
    size: int = 20,
    offset: int = 0,
    force_citation_sort: bool = False,
    force_year_sort: bool = False,
    author_terms: Optional[List[str]] = None,
    org_terms: Optional[List[str]] = None,
    author_id: Optional[List[str]] = None,
    org_id: Optional[List[str]] = None,
    venue_ids: Optional[List[str]] = None,
    capture: Any = None,
) -> dict:
    """Search papers via AMiner API.

    - query: 自然语言搜索（较慢），会将问题拆分关键词后查找论文。传入此参数时，topic_high/middle/low 会被忽略。
    - topic_high/middle/low: 主题词分组。为兼容历史调用，平面字符串列表会编码为一个
      OR 组；嵌套列表表示内层 OR、组之间 AND。middle/low 会独立透传，即使 high 缺失。
    """

    capture_context, capture_error = _capture_or_error(capture, "search_papers")
    if capture_error:
        return capture_error

    if not any(
        _has_nonempty_search_value(value)
        for value in (
            query,
            topic_high,
            topic_middle,
            topic_low,
            title,
            doi,
            year,
            author_terms,
            org_terms,
            author_id,
            org_id,
            venue_ids,
        )
    ):
        return _missing_search_criteria_error("search_papers", SEARCH_PAPERS_QUERY_FIELDS)

    token = get_token()
    if not token:
        return {"error": "AMINER_API_KEY or AMINER_TOKEN environment variable not set"}

    payload = _build_search_papers_payload(
        query=query,
        topic_high=topic_high,
        topic_middle=topic_middle,
        topic_low=topic_low,
        title=title,
        doi=doi,
        year=year,
        sci_flag=sci_flag,
        n_citation_flag=n_citation_flag,
        size=size,
        offset=offset,
        force_citation_sort=force_citation_sort,
        force_year_sort=force_year_sort,
        author_terms=author_terms,
        org_terms=org_terms,
        author_id=author_id,
        org_id=org_id,
        venue_ids=venue_ids,
    )

    headers = {
        "Content-Type": "application/json;charset=utf-8",
        "Authorization": token,
        "X-Platform": "openclaw",
    }

    try:
        response = httpx.post(API_URL, json=payload, headers=headers, timeout=30.0)
        if capture_context is not None:
            return _captured_http_result(response, capture_context, payload)
        response.raise_for_status()
        return response.json()
    except httpx.HTTPStatusError as e:
        if capture_context is not None:
            return _captured_http_result(e.response, capture_context, payload)
        return {"error": f"HTTP error: {e.response.status_code}", "detail": e.response.text}
    except (httpx.RequestError, TimeoutError, OSError) as e:
        if capture_context is not None:
            try:
                return _captured_transport_error(capture_context, payload, e)
            except CaptureError as capture_exc:
                return {"error": str(capture_exc)}
        return {"error": str(e)}
    except CaptureError as e:
        return {"error": str(e)}
    except Exception as e:
        if capture_context is not None:
            try:
                return _captured_transport_error(capture_context, payload, e)
            except CaptureError as capture_exc:
                return {"error": str(capture_exc)}
        return {"error": str(e)}


def search_papers_pro(
    title: Optional[str] = None,
    keyword: Optional[str] = None,
    abstract: Optional[str] = None,
    author: Optional[str] = None,
    org: Optional[str] = None,
    venue: Optional[str] = None,
    order: Optional[str] = None,
    page: int = 0,
    size: int = 10,
    capture: Any = None,
) -> dict:
    """Search papers via AMiner Pro API (GET request, cheaper and faster).

    Use this for keyword search and abstract search when you only need
    paper title, ID, and DOI. Returns up to 100 results per query.

    Parameters:
    - title: Search in paper titles
    - keyword: Search in keywords
    - abstract: Search in abstracts
    - author: Search by author name
    - org: Search by organization
    - venue: Search by journal/conference name
    - order: Sort by "year" or "n_citation" (descending)
    - page: Page number (starting from 0)
    - size: Number of results per page (max 100)
    """

    capture_context, capture_error = _capture_or_error(capture, "search_papers_pro")
    if capture_error:
        return capture_error

    if not any(
        _has_nonempty_search_value(value) for value in (title, keyword, abstract, author, org, venue)
    ):
        return _missing_search_criteria_error(
            "search_papers_pro", SEARCH_PAPERS_PRO_QUERY_FIELDS
        )

    token = get_token()
    if not token:
        return {"error": "AMINER_API_KEY or AMINER_TOKEN environment variable not set"}

    headers = {
        "Authorization": token,
        "X-Platform": "openclaw",
    }

    params = _build_search_papers_pro_params(
        title=title,
        keyword=keyword,
        abstract=abstract,
        author=author,
        org=org,
        venue=venue,
        order=order,
        page=page,
        size=size,
    )

    try:
        response = httpx.get(SEARCH_PRO_API_URL, params=params, headers=headers, timeout=30.0)
        if capture_context is not None:
            return _captured_http_result(response, capture_context, params)
        response.raise_for_status()
        return response.json()
    except httpx.HTTPStatusError as e:
        if capture_context is not None:
            return _captured_http_result(e.response, capture_context, params)
        return {"error": f"HTTP error: {e.response.status_code}", "detail": e.response.text}
    except (httpx.RequestError, TimeoutError, OSError) as e:
        if capture_context is not None:
            try:
                return _captured_transport_error(capture_context, params, e)
            except CaptureError as capture_exc:
                return {"error": str(capture_exc)}
        return {"error": str(e)}
    except CaptureError as e:
        return {"error": str(e)}
    except Exception as e:
        if capture_context is not None:
            try:
                return _captured_transport_error(capture_context, params, e)
            except CaptureError as capture_exc:
                return {"error": str(capture_exc)}
        return {"error": str(e)}


def search_papers_by_title(
    title: str,
    page: int = 1,
    size: int = 10,
    capture: Any = None,
) -> dict:
    """Free title search.

    Use this for known-title lookup or one-shot DOI supplementation. This is
    not a broad topic search API.
    """

    capture_context, capture_error = _capture_or_error(capture, "search_papers_by_title")
    if capture_error:
        return capture_error

    token = get_token()
    if not token:
        return {"error": "AMINER_API_KEY or AMINER_TOKEN environment variable not set"}

    if not title:
        return {"error": "title is required"}

    headers = {
        "Authorization": token,
        "X-Platform": "openclaw",
    }

    params = {"title": title, "page": max(page, 1), "size": min(size, 20)}

    try:
        response = httpx.get(PAPER_SEARCH_API_URL, params=params, headers=headers, timeout=30.0)
        if capture_context is not None:
            return _captured_http_result(response, capture_context, params)
        response.raise_for_status()
        return response.json()
    except httpx.HTTPStatusError as e:
        if capture_context is not None:
            return _captured_http_result(e.response, capture_context, params)
        return {"error": f"HTTP error: {e.response.status_code}", "detail": e.response.text}
    except (httpx.RequestError, TimeoutError, OSError) as e:
        if capture_context is not None:
            try:
                return _captured_transport_error(capture_context, params, e)
            except CaptureError as capture_exc:
                return {"error": str(capture_exc)}
        return {"error": str(e)}
    except CaptureError as e:
        return {"error": str(e)}
    except Exception as e:
        if capture_context is not None:
            try:
                return _captured_transport_error(capture_context, params, e)
            except CaptureError as capture_exc:
                return {"error": str(capture_exc)}
        return {"error": str(e)}


def get_paper_info(paper_ids: List[str], capture: Any = None) -> dict:
    """Get paper information via AMiner API.

    Returns title, volume, journal name, authors, year, etc.
    Takes up to 100 paper IDs at a time.
    """

    capture_context, capture_error = _capture_or_error(capture, "get_paper_info")
    if capture_error:
        return capture_error

    token = get_token()
    if not token:
        return {"error": "AMINER_API_KEY or AMINER_TOKEN environment variable not set"}

    if not paper_ids:
        return {"error": "paper_ids is required (list of paper IDs)"}

    if len(paper_ids) > 100:
        return {"error": "Maximum 100 paper IDs at a time"}

    headers = {
        "Content-Type": "application/json;charset=utf-8",
        "Authorization": token,
        "X-Platform": "openclaw",
    }

    payload = {"ids": paper_ids}

    try:
        response = httpx.post(INFO_API_URL, json=payload, headers=headers, timeout=30.0)
        if capture_context is not None:
            return _captured_http_result(response, capture_context, payload)
        response.raise_for_status()
        return response.json()
    except httpx.HTTPStatusError as e:
        if capture_context is not None:
            return _captured_http_result(e.response, capture_context, payload)
        return {"error": f"HTTP error: {e.response.status_code}", "detail": e.response.text}
    except (httpx.RequestError, TimeoutError, OSError) as e:
        if capture_context is not None:
            try:
                return _captured_transport_error(capture_context, payload, e)
            except CaptureError as capture_exc:
                return {"error": str(capture_exc)}
        return {"error": str(e)}
    except CaptureError as e:
        return {"error": str(e)}
    except Exception as e:
        if capture_context is not None:
            try:
                return _captured_transport_error(capture_context, payload, e)
            except CaptureError as capture_exc:
                return {"error": str(capture_exc)}
        return {"error": str(e)}


def get_paper_detail(paper_id: str) -> dict:
    """Get detailed paper information including DOI via AMiner detail API.

    Takes a single paper ID and returns title, authors, DOI, ISSN, issue,
    org, journal name, year, abstract, keywords, etc.
    """

    token = get_token()
    if not token:
        return {"error": "AMINER_API_KEY or AMINER_TOKEN environment variable not set"}

    if not paper_id:
        return {"error": "paper_id is required"}

    headers = {
        "Authorization": token,
        "X-Platform": "openclaw",
    }

    params = {"id": paper_id}

    try:
        response = httpx.get(DETAIL_API_URL, params=params, headers=headers, timeout=30.0)
        response.raise_for_status()
        return response.json()
    except httpx.HTTPStatusError as e:
        return {"error": f"HTTP error: {e.response.status_code}", "detail": e.response.text}
    except Exception as e:
        return {"error": str(e)}


def search_scholars(
    name: Optional[str] = None,
    org: Optional[str] = None,
    org_id: Optional[List[str]] = None,
    size: int = 10,
    offset: int = 0,
) -> dict:
    """Search scholars via AMiner API.

    Parameters:
    - name: Scholar name
    - org: Organization name
    - org_id: Organization ID array
    - size: Number of results (max 10)
    - offset: Starting position (max 0, meaning no offset)
    """

    token = get_token()
    if not token:
        return {"error": "AMINER_API_KEY or AMINER_TOKEN environment variable not set"}

    headers = {
        "Content-Type": "application/json;charset=utf-8",
        "Authorization": token,
        "X-Platform": "openclaw",
    }

    payload = {}
    if name:
        payload["name"] = name
    if org:
        payload["org"] = org
    if org_id:
        payload["org_id"] = org_id
    payload["size"] = min(size, 10)
    payload["offset"] = min(offset, 0)  # offset must be 0

    try:
        response = httpx.post(PERSON_SEARCH_API_URL, json=payload, headers=headers, timeout=30.0)
        response.raise_for_status()
        return response.json()
    except httpx.HTTPStatusError as e:
        return {"error": f"HTTP error: {e.response.status_code}", "detail": e.response.text}
    except Exception as e:
        return {"error": str(e)}


def _handle_request(request: dict) -> Optional[dict]:
    """Handle MCP request"""
    method = request.get("method", "")
    req_id = request.get("id")

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "AMiner Paper Search", "version": "1.0.0"}
            }
        }

    if method == "tools/list":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "tools": [
                    {
                        "name": "search_papers",
                        "description": "Search academic papers via AMiner Paper QA Search API (/api/paper/qa/search, natural-language or topic mode). Use concise natural-language queries (about 50-100 Chinese chars or equivalent) or topic_* arrays. A query takes precedence over topic_* fields. For topic_* values, a flat list remains one legacy OR group; nested groups use inner OR and outer AND. Returns paper id/title/doi when available; not abstracts.",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "query": {"type": "string", "description": "Concise natural-language search query. Takes priority over topic_* params. The backend splits it into metadata keywords."},
                                "topic_high": {"anyOf": [{"type": "array", "items": {"type": "string"}}, {"type": "array", "items": {"type": "array", "items": {"type": "string"}}}], "description": "High-priority topic groups. A flat list is kept as one legacy OR group; nested groups use inner OR and outer AND. Ignored if query is provided."},
                                "topic_middle": {"anyOf": [{"type": "array", "items": {"type": "string"}}, {"type": "array", "items": {"type": "array", "items": {"type": "string"}}}], "description": "Medium-priority topic groups. A flat list is one legacy OR group; nested groups use inner OR and outer AND. Ignored if query is provided."},
                                "topic_low": {"anyOf": [{"type": "array", "items": {"type": "string"}}, {"type": "array", "items": {"type": "array", "items": {"type": "string"}}}], "description": "Low-priority topic groups. A flat list is one legacy OR group; nested groups use inner OR and outer AND. Ignored if query is provided."},
                                "title": {"type": "array", "items": {"type": "string"}, "description": "Title keywords search"},
                                "year": {"type": "array", "items": {"type": "number"}, "description": "Provider year array. AMiner's interpretation is provider-defined; do not treat this as the final prior-art cutoff."},
                                "sci_flag": {"type": "boolean", "description": "Filter SCI papers only"},
                                "size": {"type": "integer", "default": 20, "description": "Number of results (max 100)"},
                                "offset": {"type": "integer", "default": 0, "description": "Result offset"},
                                "author_terms": {"type": "array", "items": {"type": "string"}, "description": "Author name search"},
                                "org_terms": {"type": "array", "items": {"type": "string"}, "description": "Organization search"},
                                "force_citation_sort": {"type": "boolean", "default": False, "description": "Sort by citation count"},
                                "force_year_sort": {"type": "boolean", "default": False, "description": "Sort by year"},
                                "capture": {"$ref": "#/$defs/paperCapture"},
                            },
                            "anyOf": [
                                {"required": [field]}
                                for field in (
                                    "query",
                                    "topic_high",
                                    "topic_middle",
                                    "topic_low",
                                    "title",
                                    "year",
                                    "author_terms",
                                    "org_terms",
                                )
                            ],
                            "$defs": {"paperCapture": _capture_schema()},
                        }
                    },
                    {
                        "name": "search_papers_by_title",
                        "description": "Free AMiner title search (/api/paper/search). Use for known-title lookup or one-shot DOI supplementation after another search returns a title without DOI. Not suitable for broad topic search. page starts at 1; size max 20. Returns title/id/doi/year/first_author/venue_name when available.",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "title": {"type": "string", "description": "Known or near-exact paper title"},
                                "page": {"type": "integer", "default": 1, "description": "Page number (starting from 1)"},
                                "size": {"type": "integer", "default": 10, "description": "Number of results per page (max 20)"},
                                "capture": {"$ref": "#/$defs/paperCapture"},
                            },
                            "required": ["title"],
                            "$defs": {"paperCapture": _capture_schema()},
                        }
                    },
                    {
                        "name": "search_papers_pro",
                        "description": "Search papers via AMiner Paper Search Pro API (/api/paper/search/pro, 0.01 yuan/query). Use for keyword/field search, not long natural-language questions. Prefer 2-5 focused English terms or field-specific title/abstract text. Returns title, id, doi when available, total count; not abstracts.",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "title": {"type": "string", "description": "Search in paper titles"},
                                "keyword": {"type": "string", "description": "Search in keywords"},
                                "abstract": {"type": "string", "description": "Search in abstracts"},
                                "author": {"type": "string", "description": "Search by author name"},
                                "org": {"type": "string", "description": "Search by organization"},
                                "venue": {"type": "string", "description": "Search by journal/conference name"},
                                "order": {"type": "string", "description": "Sort by 'year' or 'n_citation' (descending)"},
                                "page": {"type": "integer", "default": 0, "description": "Page number (starting from 0)"},
                                "size": {"type": "integer", "default": 10, "description": "Number of results per page (max 100)"},
                                "capture": {"$ref": "#/$defs/paperCapture"},
                            },
                            "anyOf": [{"required": [field]} for field in SEARCH_PAPERS_PRO_QUERY_FIELDS],
                            "$defs": {"paperCapture": _capture_schema()},
                        }
                    },
                    {
                        "name": "get_paper_info",
                        "description": "Free batch paper info (/api/paper/info). Parameters: ids (list of paper IDs, max 100). Returns lightweight metadata including abstract_slice, title, authors, venue, year. abstract_slice is not a full abstract.",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "ids": {"type": "array", "items": {"type": "string"}, "description": "List of paper IDs (max 100)"},
                                "capture": {"$ref": "#/$defs/paperCapture"},
                            },
                            "required": ["ids"],
                            "$defs": {"paperCapture": _capture_schema()},
                        }
                    },
                    {
                        "name": "get_paper_detail",
                        "description": "Paid single-paper detail API (/api/paper/detail, 0.01 yuan/query). Parameters: id (paper ID). Returns full abstract/keywords/authors/doi/venue/year when available. Use only when full metadata is necessary; do not call by default just to get more information.",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "id": {"type": "string", "description": "Paper ID from AMiner search results"},
                            },
                            "required": ["id"],
                        }
                    },
                    {
                        "name": "search_scholars",
                        "description": "Search scholars via AMiner API (free). Parameters: name (scholar name), org (organization), org_id (organization IDs), size (max 10), offset (must be 0). Returns: id, name, name_zh, org, org_zh, n_citation, interests, total.",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string", "description": "Scholar name"},
                                "org": {"type": "string", "description": "Organization name"},
                                "org_id": {"type": "array", "items": {"type": "string"}, "description": "Organization ID array"},
                                "size": {"type": "integer", "default": 10, "description": "Number of results (max 10)"},
                                "offset": {"type": "integer", "default": 0, "description": "Starting position (must be 0)"},
                            },
                        }
                    }
                ]
            }
        }

    if method == "tools/call":
        params = request.get("params", {})
        tool_name = params.get("name", "")
        arguments = params.get("arguments", {})

        if tool_name == "search_papers":
            result = search_papers(
                query=arguments.get("query"),
                topic_high=arguments.get("topic_high"),
                topic_middle=arguments.get("topic_middle"),
                topic_low=arguments.get("topic_low"),
                title=arguments.get("title"),
                year=arguments.get("year"),
                sci_flag=arguments.get("sci_flag"),
                size=arguments.get("size", 20),
                offset=arguments.get("offset", 0),
                author_terms=arguments.get("author_terms"),
                org_terms=arguments.get("org_terms"),
                force_citation_sort=arguments.get("force_citation_sort", False),
                force_year_sort=arguments.get("force_year_sort", False),
                capture=arguments.get("capture"),
            )

            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=2)}]
                }
            }

        if tool_name == "search_papers_pro":
            result = search_papers_pro(
                title=arguments.get("title"),
                keyword=arguments.get("keyword"),
                abstract=arguments.get("abstract"),
                author=arguments.get("author"),
                org=arguments.get("org"),
                venue=arguments.get("venue"),
                order=arguments.get("order"),
                page=arguments.get("page", 0),
                size=arguments.get("size", 10),
                capture=arguments.get("capture"),
            )

            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=2)}]
                }
            }

        if tool_name == "search_papers_by_title":
            result = search_papers_by_title(
                title=arguments.get("title", ""),
                page=arguments.get("page", 1),
                size=arguments.get("size", 10),
                capture=arguments.get("capture"),
            )

            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=2)}]
                }
            }

        if tool_name == "get_paper_info":
            result = get_paper_info(
                paper_ids=arguments.get("ids", []),
                capture=arguments.get("capture"),
            )

            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=2)}]
                }
            }

        if tool_name == "get_paper_detail":
            result = get_paper_detail(
                paper_id=arguments.get("id", ""),
            )

            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=2)}]
                }
            }

        if tool_name == "search_scholars":
            result = search_scholars(
                name=arguments.get("name"),
                org=arguments.get("org"),
                org_id=arguments.get("org_id"),
                size=arguments.get("size", 10),
                offset=arguments.get("offset", 0),
            )

            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=2)}]
                }
            }

    return None


def handle_request(request: dict) -> Optional[dict]:
    response = _handle_request(request)
    if not isinstance(response, dict):
        return response
    result = response.get("result")
    content = result.get("content") if isinstance(result, dict) else None
    if not isinstance(content, list) or not content:
        return response
    text = content[0].get("text") if isinstance(content[0], dict) else None
    try:
        payload = json.loads(text) if isinstance(text, str) else None
    except json.JSONDecodeError:
        return response
    if isinstance(payload, dict) and payload.get("error"):
        return tool_response(response.get("id"), payload)
    return response


def main():
    """Main loop - process stdio input"""
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue

        try:
            request = json.loads(line)
            response = handle_request(request)
            if response:
                print(json.dumps(response), flush=True)
        except json.JSONDecodeError:
            continue
        except Exception as e:
            print(json.dumps({"error": str(e)}), flush=True)


if __name__ == "__main__":
    main()
