#!/usr/bin/env python3
"""Small stdio MCP adapter for MiniMax Token Plan web search.

The upstream ``minimax-coding-plan-mcp`` package currently exposes an image
tool alongside ``web_search`` and has had dependency regressions across MCP
SDK releases.  Patent uses only web search, so this adapter keeps the local
contract narrow and talks to MiniMax's documented HTTP endpoint directly.

Only JSON-RPC/MCP messages are written to stdout.  Credentials are read from
the process environment populated by the caller's explicit local env file;
this module never reads a global client configuration or searches a workspace.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import socket
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping


# Make direct ``python mcp_servers_mac/minimax_websearch/main.py`` execution
# work without requiring an installed package.  The launcher keeps cwd bound
# to the checkout, but imports should not depend on that implementation detail.
if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

try:
    from mcp_workspace import WorkspaceError, atomic_write_text, workspace_file
except ModuleNotFoundError:  # ``python -m mcp_servers_mac...`` from checkout root
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from mcp_workspace import WorkspaceError, atomic_write_text, workspace_file


TOOL_NAME = "web_search"
PUBLIC_TOOL_NAME = "mcp__minimax__web_search"
API_PATH = "/v1/coding_plan/search"
DEFAULT_API_HOST = "https://api.minimax.cn"
DEFAULT_TIMEOUT_SECONDS = 30.0
RECEIPT_SCHEMA_VERSION = 1

SUCCESS_OUTCOMES = {"accepted", "zero_results"}
FAILURE_OUTCOMES = {"provider_failure", "transport_failure", "service_failure"}
OUTCOMES = SUCCESS_OUTCOMES | FAILURE_OUTCOMES

_OPEN_URL: Callable[..., Any] = urllib.request.urlopen


class MiniMaxServiceError(RuntimeError):
    """A local adapter/configuration error that must not become zero results."""


class MiniMaxTransportError(RuntimeError):
    """The request could not reach MiniMax or did not complete."""


class MiniMaxProviderError(RuntimeError):
    """MiniMax returned an HTTP/API-level failure."""

    def __init__(self, message: str, provider_raw: dict[str, Any] | None = None):
        super().__init__(message)
        self.provider_raw = provider_raw or {}


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace(
        "+00:00", "Z"
    )


def _query_sha256(query: str) -> str:
    return hashlib.sha256(query.encode("utf-8")).hexdigest()


def _safe_text(value: Any, secret: str | None = None, *, limit: int = 16_000) -> str:
    """Render an error/body without ever echoing the API key."""

    text = str(value)
    if secret:
        text = text.replace(secret, "<redacted>")
    if len(text) > limit:
        text = text[:limit] + "…"
    return text


def _redact(value: Any, secret: str | None) -> Any:
    """Recursively redact a configured key from provider-returned strings."""

    if not secret:
        return value
    if isinstance(value, str):
        return value.replace(secret, "<redacted>")
    if isinstance(value, list):
        return [_redact(item, secret) for item in value]
    if isinstance(value, dict):
        return {str(key): _redact(item, secret) for key, item in value.items()}
    return value


def _api_settings() -> tuple[str, str, float]:
    api_key = os.environ.get("MINIMAX_API_KEY", "").strip()
    if not api_key:
        raise MiniMaxServiceError("MINIMAX_API_KEY is required")

    api_host = os.environ.get("MINIMAX_API_HOST", DEFAULT_API_HOST).strip()
    parsed = urllib.parse.urlsplit(api_host)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise MiniMaxServiceError("MINIMAX_API_HOST must be an HTTP(S) URL")
    if parsed.username or parsed.password:
        raise MiniMaxServiceError("MINIMAX_API_HOST must not contain user info")
    api_host = api_host.rstrip("/")

    timeout_value = os.environ.get(
        "MINIMAX_WEBSEARCH_TIMEOUT", str(DEFAULT_TIMEOUT_SECONDS)
    ).strip()
    try:
        timeout = float(timeout_value)
    except ValueError as exc:
        raise MiniMaxServiceError("MINIMAX_WEBSEARCH_TIMEOUT must be a positive number") from exc
    if timeout <= 0:
        raise MiniMaxServiceError("MINIMAX_WEBSEARCH_TIMEOUT must be a positive number")
    return api_key, api_host, timeout


def _response_body(response: Any) -> tuple[int | None, bytes, dict[str, str]]:
    status = getattr(response, "status", None)
    if status is None:
        status = getattr(response, "code", None)
    raw = response.read()
    if isinstance(raw, str):
        raw = raw.encode("utf-8")
    headers: dict[str, str] = {}
    response_headers = getattr(response, "headers", None)
    if response_headers is not None:
        try:
            headers = {str(key): str(value) for key, value in response_headers.items()}
        except AttributeError:
            headers = {}
    return status if isinstance(status, int) else None, bytes(raw), headers


def _provider_request(
    query: str,
    api_key: str,
    api_host: str,
    timeout: float,
    *,
    opener: Callable[..., Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Call the documented endpoint and return ``(JSON, transport metadata)``."""

    url = f"{api_host}{API_PATH}"
    request = urllib.request.Request(
        url,
        data=json.dumps({"q": query}, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "MM-API-Source": "Minimax-MCP",
        },
        method="POST",
    )
    request_open = opener or _OPEN_URL
    try:
        response = request_open(request, timeout=timeout)
        status, raw_body, _headers = _response_body(response)
    except urllib.error.HTTPError as exc:
        status = exc.code
        try:
            raw_body = exc.read()
        except http.client.HTTPException as read_exc:
            raise MiniMaxTransportError(
                f"MiniMax transport failure: {_safe_text(read_exc, api_key)}"
            ) from read_exc
        except OSError:
            raw_body = b""
        body = _decode_public_body(raw_body, api_key)
        raise MiniMaxProviderError(
            f"MiniMax HTTP error {status}: {_safe_text(body, api_key)}",
            {"http_status": status, "body": body},
        ) from exc
    except (http.client.HTTPException, urllib.error.URLError, TimeoutError, socket.timeout, OSError) as exc:
        raise MiniMaxTransportError(
            f"MiniMax transport failure: {_safe_text(exc, api_key)}"
        ) from exc

    body = _decode_public_body(raw_body, api_key)
    if status is not None and not 200 <= status < 300:
        raise MiniMaxProviderError(
            f"MiniMax HTTP error {status}: {_safe_text(body, api_key)}",
            {"http_status": status, "body": body},
        )
    if not isinstance(body, dict):
        raise MiniMaxServiceError("MiniMax response must be a JSON object")
    return body, {"http_status": status} if status is not None else {}


def _decode_public_body(raw_body: bytes, secret: str | None) -> Any:
    text = raw_body.decode("utf-8", errors="replace")
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return _safe_text(text, secret)
    return _redact(parsed, secret)


def _status_code(base_resp: Mapping[str, Any]) -> int | None:
    code = base_resp.get("status_code")
    if isinstance(code, bool):
        return None
    if isinstance(code, int):
        return code
    if isinstance(code, str) and code.strip().isdigit():
        return int(code.strip())
    return None


def _published_at(item: Mapping[str, Any]) -> str | None:
    for key in ("published_at", "publishedAt", "date", "published_date", "publish_date"):
        value = item.get(key)
        if value is None:
            continue
        if isinstance(value, str):
            return value if value.strip() else None
        return _safe_text(value)
    return None


def _normalize_organic(organic: Any) -> list[dict[str, Any]]:
    if not isinstance(organic, list):
        raise MiniMaxServiceError("MiniMax response organic field must be an array")
    normalized: list[dict[str, Any]] = []
    for index, item in enumerate(organic):
        if not isinstance(item, Mapping):
            raise MiniMaxServiceError(f"MiniMax organic item {index} must be an object")
        title = item.get("title")
        snippet = item.get("snippet")
        if not isinstance(title, str) or not title.strip():
            raise MiniMaxServiceError(f"MiniMax organic item {index} has no title")
        if snippet is None:
            # Some valid provider hits have no summary. Preserve the candidate
            # with an explicit empty snippet so downstream code can classify it
            # as a lead without inventing text.
            snippet = ""
        elif not isinstance(snippet, str):
            raise MiniMaxServiceError(f"MiniMax organic item {index} has an invalid snippet")
        url = item.get("link", item.get("url"))
        if not isinstance(url, str) or not url.strip():
            raise MiniMaxServiceError(f"MiniMax organic item {index} has no URL")
        parsed = urllib.parse.urlsplit(url.strip())
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
            raise MiniMaxServiceError(
                f"MiniMax organic item {index} URL must be absolute HTTP(S)"
            )
        normalized.append(
            {
                "title": title,
                "url": url.strip(),
                "snippet": snippet,
                "published_at": _published_at(item),
            }
        )
    return normalized


def _classify_provider_response(
    payload: Any,
    *,
    secret: str,
) -> tuple[str, str, list[dict[str, Any]], dict[str, Any], str | None]:
    """Return ``provider_status, outcome, organic, raw, error``."""

    raw = _redact(payload, secret)
    if not isinstance(payload, dict):
        return "error", "service_failure", [], {}, "MiniMax response must be a JSON object"
    base_resp = payload.get("base_resp")
    if not isinstance(base_resp, Mapping):
        return "error", "service_failure", [], raw, "MiniMax response is missing base_resp"
    code = _status_code(base_resp)
    if code is None:
        return "error", "service_failure", [], raw, "MiniMax response base_resp.status_code is invalid"
    if code != 0:
        message = base_resp.get("status_msg")
        detail = f": {_safe_text(message, secret)}" if message else ""
        return "error", "provider_failure", [], raw, f"MiniMax provider error {code}{detail}"
    try:
        organic = _normalize_organic(payload.get("organic"))
    except MiniMaxServiceError as exc:
        return "error", "service_failure", [], raw, _safe_text(exc, secret)
    outcome = "accepted" if organic else "zero_results"
    return "success", outcome, organic, raw, None


def _safe_receipt_path(workspace_root: str | None, output_file: str | None) -> Path | None:
    if output_file is None:
        return None
    if not isinstance(output_file, str) or not output_file.strip():
        raise WorkspaceError("output_file is required when provided")
    if not isinstance(workspace_root, str) or not workspace_root.strip():
        raise WorkspaceError("workspace_root is required when output_file is provided")
    return workspace_file(output_file, workspace_root, "output_file", must_exist=False)


def _receipt_result(
    *,
    query: str,
    provider_status: str,
    outcome: str,
    organic: list[dict[str, Any]],
    provider_raw: Any,
    error: str | None,
    api_key: str | None,
    receipt_path: Path | None,
    receipt_root: str | None = None,
) -> dict[str, Any]:
    if outcome not in OUTCOMES:
        raise MiniMaxServiceError(f"unsupported search outcome: {outcome}")
    if provider_status == "success" and outcome not in SUCCESS_OUTCOMES:
        raise MiniMaxServiceError("successful MiniMax response has a failure outcome")
    if provider_status == "error" and outcome not in FAILURE_OUTCOMES:
        raise MiniMaxServiceError("failed MiniMax response has a success outcome")
    query_hash = _query_sha256(query)
    receipt: dict[str, Any] = {
        "schema_version": RECEIPT_SCHEMA_VERSION,
        "evidence_schema_version": RECEIPT_SCHEMA_VERSION,
        "provider": "minimax",
        "tool": PUBLIC_TOOL_NAME,
        "recorded_at": _utc_now(),
        "query": _redact(query, api_key),
        "query_sha256": query_hash,
        "provider_status": provider_status,
        "outcome": outcome,
        "organic": _redact(organic, api_key) if provider_status == "success" else [],
        "provider_raw": _redact(provider_raw if isinstance(provider_raw, dict) else {}, api_key),
    }
    if error:
        receipt["error"] = _safe_text(error, api_key)

    result = dict(receipt)
    result["query_id"] = query_hash
    result["status"] = "completed" if provider_status == "success" else "failed"
    if error:
        result["error"] = _safe_text(error, api_key)
    if receipt_path is not None:
        receipt_text = json.dumps(receipt, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        atomic_write_text(receipt_path, receipt_text, prefix=".minimax-")
        if receipt_root is not None:
            result["receipt_file"] = str(
                receipt_path.relative_to(Path(receipt_root).resolve())
            )
        else:
            result["receipt_file"] = str(receipt_path)
        result["receipt_sha256"] = hashlib.sha256(receipt_text.encode("utf-8")).hexdigest()
    return result


def _failure_result(
    *,
    query: str,
    outcome: str,
    error: str,
    api_key: str | None,
    provider_raw: Any = None,
    receipt_path: Path | None = None,
    receipt_root: str | None = None,
) -> dict[str, Any]:
    return _receipt_result(
        query=query,
        provider_status="error",
        outcome=outcome,
        organic=[],
        provider_raw=provider_raw if isinstance(provider_raw, dict) else {},
        error=error,
        api_key=api_key,
        receipt_path=receipt_path,
        receipt_root=receipt_root,
    )


def web_search(
    query: str,
    *,
    workspace_root: str | None = None,
    output_file: str | None = None,
    opener: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Search MiniMax and optionally publish one immutable workflow receipt.

    ``workspace_root`` and ``output_file`` are optional together.  When an
    output path is supplied both must be explicit absolute paths accepted by
    :func:`mcp_workspace.workspace_file`; an existing path is never replaced.
    The returned object contains the receipt fields and, when written,
    ``receipt_file``/``receipt_sha256`` plus ``query_id``.
    """

    query_text = query.strip() if isinstance(query, str) else ""
    query_error = None
    if not isinstance(query, str) or not query_text:
        query_error = "query is required"

    receipt_path: Path | None = None
    try:
        receipt_path = _safe_receipt_path(workspace_root, output_file)
    except (WorkspaceError, ValueError) as exc:
        # Path failures are local service failures and must never call MiniMax.
        return _failure_result(
            query=query_text,
            outcome="service_failure",
            error=_safe_text(exc),
            api_key=None,
            receipt_path=None,
            receipt_root=workspace_root,
        )

    if query_error:
        return _failure_result(
            query=query_text,
            outcome="service_failure",
            error=query_error,
            api_key=None,
            receipt_path=receipt_path,
            receipt_root=workspace_root,
        )

    api_key: str | None = None
    try:
        api_key, api_host, timeout = _api_settings()
        payload, transport_metadata = _provider_request(
            query_text,
            api_key,
            api_host,
            timeout,
            opener=opener,
        )
        provider_status, outcome, organic, raw, error = _classify_provider_response(
            payload,
            secret=api_key,
        )
        if transport_metadata:
            # Keep only public response metadata; do not add headers or auth.
            raw = dict(raw)
            raw.setdefault("_transport", transport_metadata)
        return _receipt_result(
            query=query_text,
            provider_status=provider_status,
            outcome=outcome,
            organic=organic,
            provider_raw=raw,
            error=error,
            api_key=api_key,
            receipt_path=receipt_path,
            receipt_root=workspace_root,
        )
    except MiniMaxProviderError as exc:
        return _failure_result(
            query=query_text,
            outcome="provider_failure",
            error=_safe_text(exc, api_key),
            api_key=api_key,
            provider_raw=exc.provider_raw,
            receipt_path=receipt_path,
            receipt_root=workspace_root,
        )
    except MiniMaxTransportError as exc:
        return _failure_result(
            query=query_text,
            outcome="transport_failure",
            error=_safe_text(exc, api_key),
            api_key=api_key,
            provider_raw={"error_type": "transport_failure"},
            receipt_path=receipt_path,
            receipt_root=workspace_root,
        )
    except MiniMaxServiceError as exc:
        return _failure_result(
            query=query_text,
            outcome="service_failure",
            error=_safe_text(exc, api_key),
            api_key=api_key,
            provider_raw={"error_type": "service_failure"},
            receipt_path=receipt_path,
            receipt_root=workspace_root,
        )
    except (WorkspaceError, OSError, ValueError) as exc:
        return _failure_result(
            query=query_text,
            outcome="service_failure",
            error=_safe_text(exc, api_key),
            api_key=api_key,
            provider_raw={"error_type": "service_failure"},
            receipt_path=None,
            receipt_root=workspace_root,
        )


def _tool_list() -> dict[str, Any]:
    return {
        "tools": [
            {
                "name": TOOL_NAME,
                "description": (
                    "Search the public web through MiniMax. Results are candidate "
                    "leads with source URLs, titles, snippets, and optional dates; "
                    "they are not verified patent or paper evidence. "
                    "If output_file is supplied, one immutable receipt is written."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "Public web search query.",
                        },
                        "workspace_root": {
                            "type": "string",
                            "description": "Absolute case workspace root for a receipt.",
                        },
                        "output_file": {
                            "type": "string",
                            "description": "Absolute new receipt path under workspace_root.",
                        },
                    },
                    "required": ["query"],
                    "additionalProperties": False,
                },
            }
        ]
    }


def _tool_call(arguments: Any) -> tuple[dict[str, Any], bool]:
    if not isinstance(arguments, dict):
        result = _failure_result(
            query="",
            outcome="service_failure",
            error="tool arguments must be an object",
            api_key=None,
        )
        return result, True
    result = web_search(
        arguments.get("query", ""),
        workspace_root=arguments.get("workspace_root"),
        output_file=arguments.get("output_file"),
    )
    return result, result.get("status") == "failed"


def _response(req_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def handle_request(request: Mapping[str, Any]) -> dict[str, Any] | None:
    """Handle one parsed JSON-RPC message."""

    method = request.get("method")
    req_id = request.get("id")
    if method == "initialize":
        requested_version = (request.get("params") or {}).get("protocolVersion")
        version = requested_version if isinstance(requested_version, str) else "2024-11-05"
        return _response(
            req_id,
            {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "minimax", "version": "1.0.0"},
            },
        )
    if method == "notifications/initialized":
        return None
    if method == "ping":
        return _response(req_id, {})
    if method == "tools/list":
        return _response(req_id, _tool_list())
    if method == "tools/call":
        params = request.get("params")
        if not isinstance(params, dict):
            return _error(req_id, -32602, "tools/call params must be an object")
        if params.get("name") != TOOL_NAME:
            return _error(req_id, -32602, f"unknown tool: {params.get('name')!r}")
        result, is_error = _tool_call(params.get("arguments", {}))
        payload: dict[str, Any] = {
            "content": [
                {
                    "type": "text",
                    "text": json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True),
                }
            ]
        }
        if is_error:
            payload["isError"] = True
        return _response(req_id, payload)
    if req_id is None:
        return None
    return _error(req_id, -32601, f"method not found: {method!r}")


def main() -> None:
    """Run JSON-RPC over newline-delimited stdio."""

    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            request = json.loads(line)
            if not isinstance(request, dict):
                raise ValueError("JSON-RPC request must be an object")
            response = handle_request(request)
        except json.JSONDecodeError:
            response = _error(None, -32700, "invalid JSON")
        except ValueError as exc:
            response = _error(None, -32600, _safe_text(exc))
        if response is not None:
            sys.stdout.write(json.dumps(response, ensure_ascii=False, separators=(",", ":")) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
