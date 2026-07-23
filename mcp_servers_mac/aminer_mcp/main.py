#!/usr/bin/env python3
"""OpenClaw MCP Server for AMiner Paper Search"""

import json
import os
import sys
import httpx
from typing import Optional, List, Any

API_URL = "https://datacenter.aminer.cn/gateway/open_platform/api/paper/qa/search"
PAPER_SEARCH_API_URL = "https://datacenter.aminer.cn/gateway/open_platform/api/paper/search"
SEARCH_PRO_API_URL = "https://datacenter.aminer.cn/gateway/open_platform/api/paper/search/pro"
DETAIL_API_URL = "https://datacenter.aminer.cn/gateway/open_platform/api/paper/detail"
INFO_API_URL = "https://datacenter.aminer.cn/gateway/open_platform/api/paper/info"
PERSON_SEARCH_API_URL = "https://datacenter.aminer.cn/gateway/open_platform/api/person/search"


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


def search_papers(
    query: Optional[str] = None,
    topic_high: Optional[List[str]] = None,
    topic_middle: Optional[List[str]] = None,
    topic_low: Optional[List[str]] = None,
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
) -> dict:
    """Search papers via AMiner API.

    Priority: query > topic_high > topic_middle > topic_low
    - query: 自然语言搜索（较慢），会将问题拆分关键词后查找论文。传入此参数时，topic_high/middle/low 会被忽略。
    - topic_high/middle/low: 关键词列表搜索，高/中/低优先级关键词（AND 关系）。
    """

    token = get_token()
    if not token:
        return {"error": "AMINER_API_KEY or AMINER_TOKEN environment variable not set"}

    # Build request payload
    # query 参数优先：如果使用 query，则忽略 topic_* 参数
    use_query = bool(query)

    payload = {"use_topic": bool(use_query or topic_high or topic_middle or topic_low)}

    if use_query:
        # query 自然语言搜索，会被拆分为关键词
        payload["query"] = query
    elif topic_high:
        # Convert list of keywords to nested array format
        # [['keyword1', 'keyword2'], ['keyword3']] -> inner array is OR, outer is AND
        payload["topic_high"] = json.dumps([topic_high])
        if topic_middle:
            payload["topic_middle"] = json.dumps([topic_middle])
        if topic_low:
            payload["topic_low"] = json.dumps([topic_low])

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

    payload["size"] = min(size, 100)  # Max 100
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

    headers = {
        "Content-Type": "application/json;charset=utf-8",
        "Authorization": token,
        "X-Platform": "openclaw",
    }

    try:
        response = httpx.post(API_URL, json=payload, headers=headers, timeout=30.0)
        response.raise_for_status()
        return response.json()
    except httpx.HTTPStatusError as e:
        return {"error": f"HTTP error: {e.response.status_code}", "detail": e.response.text}
    except Exception as e:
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

    token = get_token()
    if not token:
        return {"error": "AMINER_API_KEY or AMINER_TOKEN environment variable not set"}

    headers = {
        "Authorization": token,
        "X-Platform": "openclaw",
    }

    params = {"page": page, "size": min(size, 100)}

    if title:
        params["title"] = title
    if keyword:
        params["keyword"] = keyword
    if abstract:
        params["abstract"] = abstract
    if author:
        params["author"] = author
    if org:
        params["org"] = org
    if venue:
        params["venue"] = venue
    if order:
        params["order"] = order

    try:
        response = httpx.get(SEARCH_PRO_API_URL, params=params, headers=headers, timeout=30.0)
        response.raise_for_status()
        return response.json()
    except httpx.HTTPStatusError as e:
        return {"error": f"HTTP error: {e.response.status_code}", "detail": e.response.text}
    except Exception as e:
        return {"error": str(e)}


def search_papers_by_title(
    title: str,
    page: int = 1,
    size: int = 10,
) -> dict:
    """Free title search.

    Use this for known-title lookup or one-shot DOI supplementation. This is
    not a broad topic search API.
    """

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
        response.raise_for_status()
        return response.json()
    except httpx.HTTPStatusError as e:
        return {"error": f"HTTP error: {e.response.status_code}", "detail": e.response.text}
    except Exception as e:
        return {"error": str(e)}


def get_paper_info(paper_ids: List[str]) -> dict:
    """Get paper information via AMiner API.

    Returns title, volume, journal name, authors, year, etc.
    Takes up to 100 paper IDs at a time.
    """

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
        response.raise_for_status()
        return response.json()
    except httpx.HTTPStatusError as e:
        return {"error": f"HTTP error: {e.response.status_code}", "detail": e.response.text}
    except Exception as e:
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
                        "description": "Search academic papers via AMiner Paper QA Search API (/api/paper/qa/search, natural-language or topic mode). Use concise natural-language queries (about 50-100 Chinese chars or equivalent) or topic_* arrays. Priority: query > topic_high > topic_middle > topic_low. Returns paper id/title/doi when available; not abstracts.",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "query": {"type": "string", "description": "Concise natural-language search query. Takes priority over topic_* params. The backend splits it into metadata keywords."},
                                "topic_high": {"type": "array", "items": {"type": "string"}, "description": "High priority keywords (AND relation). Ignored if query is provided."},
                                "topic_middle": {"type": "array", "items": {"type": "string"}, "description": "Medium priority keywords. Ignored if query is provided."},
                                "topic_low": {"type": "array", "items": {"type": "string"}, "description": "Low priority keywords. Ignored if query is provided."},
                                "title": {"type": "array", "items": {"type": "string"}, "description": "Title keywords search"},
                                "year": {"type": "array", "items": {"type": "number"}, "description": "Year range, e.g. [2020, 2024]"},
                                "sci_flag": {"type": "boolean", "description": "Filter SCI papers only"},
                                "size": {"type": "integer", "default": 20, "description": "Number of results (max 100)"},
                                "offset": {"type": "integer", "default": 0, "description": "Result offset"},
                                "author_terms": {"type": "array", "items": {"type": "string"}, "description": "Author name search"},
                                "org_terms": {"type": "array", "items": {"type": "string"}, "description": "Organization search"},
                                "force_citation_sort": {"type": "boolean", "default": False, "description": "Sort by citation count"},
                                "force_year_sort": {"type": "boolean", "default": False, "description": "Sort by year"},
                            },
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
                            },
                            "required": ["title"],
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
                            },
                        }
                    },
                    {
                        "name": "get_paper_info",
                        "description": "Free batch paper info (/api/paper/info). Parameters: ids (list of paper IDs, max 100). Returns lightweight metadata including abstract_slice, title, authors, venue, year. abstract_slice is not a full abstract.",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "ids": {"type": "array", "items": {"type": "string"}, "description": "List of paper IDs (max 100)"},
                            },
                            "required": ["ids"],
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
