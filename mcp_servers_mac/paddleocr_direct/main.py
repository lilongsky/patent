#!/usr/bin/env python3
"""
PaddleOCR Direct MCP Server

Calls AI Studio via PaddleOCR's async API SDK, with an opt-in legacy
/layout-parsing fallback for older private deployments.
Key feature: output_file parameter writes extracted text to disk,
returning only a small JSON summary — avoiding large document text
from flooding the conversation context.
"""

import asyncio
import base64
import json
import os
import pathlib
import sys
import urllib.request
from typing import Optional

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from mcp_workspace import atomic_write_text, workspace_file

SERVER_URL = os.environ.get("PADDLEOCR_SERVER_URL", "").rstrip("/")
ACCESS_TOKEN = (
    os.environ.get("PADDLEOCR_MCP_AISTUDIO_ACCESS_TOKEN")
    or os.environ.get("PADDLEOCR_ACCESS_TOKEN", "")
)
TIMEOUT = int(os.environ.get("PADDLEOCR_TIMEOUT", "300"))
MODEL = os.environ.get("PADDLEOCR_MCP_MODEL", "PaddleOCR-VL-1.6")
AISTUDIO_BASE_URL = os.environ.get("PADDLEOCR_MCP_AISTUDIO_BASE_URL")
AISTUDIO_REQUEST_TIMEOUT = float(
    os.environ.get("PADDLEOCR_MCP_AISTUDIO_REQUEST_TIMEOUT", "120")
)
AISTUDIO_POLL_TIMEOUT = float(
    os.environ.get("PADDLEOCR_MCP_AISTUDIO_POLL_TIMEOUT", str(TIMEOUT))
)
USE_LEGACY_LAYOUT_PARSING = os.environ.get(
    "PADDLEOCR_USE_LEGACY_LAYOUT_PARSING", ""
).lower() in {"1", "true", "yes"}


class SDKUnavailableError(RuntimeError):
    """Raised when the PaddleOCR async API SDK is not installed."""


def _workspace_path(
    value: str, parameter: str, workspace_root: Optional[str] = None
) -> pathlib.Path:
    if workspace_root is not None:
        return workspace_file(value, workspace_root, parameter, must_exist=parameter == "input_data")
    root_value = os.environ.get("PATENT_WORKSPACE_ROOT")
    if not root_value:
        raise RuntimeError("PATENT_WORKSPACE_ROOT must be set for OCR file access")
    path = pathlib.Path(value)
    if not path.is_absolute():
        raise ValueError(f"{parameter} must be an absolute path under PATENT_WORKSPACE_ROOT")
    root = pathlib.Path(root_value).resolve()
    resolved = path.resolve()
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"{parameter} must stay under PATENT_WORKSPACE_ROOT") from exc
    return resolved


# ---------------------------------------------------------------------------
# Core API call
# ---------------------------------------------------------------------------

async def _call_aistudio_sdk(file_path: str) -> str:
    """Call PaddleOCR's AI Studio async SDK and return concatenated markdown."""
    try:
        from paddleocr import AsyncPaddleOCRClient, PaddleOCRVLOptions
        from paddleocr._api_client._core import resolve_document_model
    except ImportError as exc:
        raise SDKUnavailableError(
            "paddleocr>=3.7.0 is required for the AI Studio async API. "
            "Run `uv sync` in mcp_servers_mac/paddleocr_direct, or set "
            "PADDLEOCR_USE_LEGACY_LAYOUT_PARSING=true to use the old endpoint."
        ) from exc

    if not ACCESS_TOKEN:
        raise RuntimeError(
            "Missing PADDLEOCR_ACCESS_TOKEN or PADDLEOCR_MCP_AISTUDIO_ACCESS_TOKEN"
        )

    path = pathlib.Path(file_path)
    if not path.exists():
        raise FileNotFoundError(f"File not found: {file_path}")

    client = AsyncPaddleOCRClient(
        token=ACCESS_TOKEN,
        base_url=AISTUDIO_BASE_URL,
        request_timeout=AISTUDIO_REQUEST_TIMEOUT,
        poll_timeout=AISTUDIO_POLL_TIMEOUT,
    )
    try:
        result = await client.parse_document(
            model=resolve_document_model(MODEL),
            file_path=str(path),
            options=PaddleOCRVLOptions(
                use_doc_orientation_classify=False,
                use_doc_unwarping=False,
                use_chart_recognition=True,
                use_seal_recognition=True,
            ),
        )
    finally:
        await client.close()

    parts = [
        page.markdown_text
        for page in result.pages
        if getattr(page, "markdown_text", "").strip()
    ]
    return "\n\n".join(parts)


def _call_aistudio_legacy(file_path: str) -> str:
    """Call AIStudio /layout-parsing and return concatenated markdown text."""
    path = pathlib.Path(file_path)
    if not path.exists():
        raise FileNotFoundError(f"File not found: {file_path}")
    if not SERVER_URL:
        raise RuntimeError("Missing PADDLEOCR_SERVER_URL for legacy /layout-parsing")
    if not ACCESS_TOKEN:
        raise RuntimeError("Missing PADDLEOCR_ACCESS_TOKEN")

    file_type = 0 if path.suffix.lower() == ".pdf" else 1

    with open(file_path, "rb") as f:
        file_b64 = base64.b64encode(f.read()).decode("ascii")

    payload = json.dumps({
        "file": file_b64,
        "fileType": file_type,
        "useDocOrientationClassify": False,
        "useDocUnwarping": False,
    }).encode("utf-8")

    req = urllib.request.Request(
        f"{SERVER_URL}/layout-parsing",
        data=payload,
        headers={
            "Authorization": f"token {ACCESS_TOKEN}",
            "Content-Type": "application/json",
        },
        method="POST",
    )

    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        data = json.loads(resp.read().decode("utf-8"))

    err_code = data.get("errorCode", 0)
    if err_code != 0:
        raise RuntimeError(
            f"AIStudio API error {err_code}: {data.get('errorMsg', 'unknown')}"
        )

    pages = data["result"]["layoutParsingResults"]
    parts = [p["markdown"]["text"] for p in pages if p.get("markdown", {}).get("text", "").strip()]
    return "\n\n".join(parts)


async def _call_aistudio(file_path: str) -> str:
    """Call AI Studio using the async SDK, with optional legacy fallback."""
    if USE_LEGACY_LAYOUT_PARSING:
        return await asyncio.to_thread(_call_aistudio_legacy, file_path)

    try:
        return await _call_aistudio_sdk(file_path)
    except SDKUnavailableError:
        if SERVER_URL:
            return await asyncio.to_thread(_call_aistudio_legacy, file_path)
        raise


# ---------------------------------------------------------------------------
# Tool implementation
# ---------------------------------------------------------------------------

async def _paddleocr_vl(
    input_data: str,
    output_file: Optional[str] = None,
    file_type: Optional[str] = None,
    workspace_root: Optional[str] = None,
) -> str:
    """
    Extract markdown from a PDF/image via AIStudio API.

    - input_data: absolute local file path under workspace_root
    - output_file: if given, write text there and return JSON summary only
    - file_type: "pdf" | "image" (auto-detected from extension when omitted)
    """
    source = _workspace_path(input_data, "input_data", workspace_root)
    output_path = (
        _workspace_path(output_file, "output_file", workspace_root)
        if output_file
        else None
    )
    markdown = await _call_aistudio(str(source))

    if output_path is not None:
        atomic_write_text(output_path, markdown, prefix=".paddleocr-")
        return json.dumps(
            {
                "status": "success",
                "output_file": str(output_file),
                "char_count": len(markdown),
            },
            ensure_ascii=False,
        )

    return markdown


# ---------------------------------------------------------------------------
# MCP JSON-RPC server
# ---------------------------------------------------------------------------

TOOLS = [
    {
        "name": "paddleocr_vl",
        "description": (
            "Extract structured markdown (tables as HTML, formulas as $$…$$ LaTeX) from a local "
            "PDF or image file using PaddleOCR-VL via AIStudio API.\n\n"
            "IMPORTANT: Always pass output_file when the extracted text should be saved to disk. "
            "This writes the full content directly to the file and returns only a small JSON "
            "summary {status, output_file, char_count}, preventing large document text from "
            "entering the conversation context."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "input_data": {
                    "type": "string",
                    "description": "Absolute path to a local PDF or image under workspace_root.",
                },
                "output_file": {
                    "type": "string",
                    "description": (
                        "Absolute path under workspace_root where extracted markdown should be written. "
                        "When provided, returns {status, output_file, char_count} instead of full text. "
                        "Recommended for all patent full-text extraction to avoid context overflow."
                    ),
                },
                "file_type": {
                    "type": "string",
                    "enum": ["pdf", "image"],
                    "description": "File type override. Auto-detected from file extension when omitted.",
                },
                "workspace_root": {
                    "type": "string",
                    "description": "Absolute existing case directory under the caller's workspace/ directory; it must contain workflow_state.json.",
                },
            },
            "required": ["input_data", "workspace_root"],
        },
    }
]


async def _handle(request: dict) -> Optional[dict]:
    method = request.get("method", "")
    req_id = request.get("id")

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "paddleocr-direct", "version": "1.0.0"},
            },
        }

    if method in ("notifications/initialized", "notifications/cancelled"):
        return None  # no response for notifications

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}

    if method == "tools/call":
        args = request.get("params", {}).get("arguments", {})
        name = request.get("params", {}).get("name", "")

        if name == "paddleocr_vl":
            try:
                text = await _paddleocr_vl(
                    input_data=args["input_data"],
                    output_file=args.get("output_file"),
                    file_type=args.get("file_type"),
                    workspace_root=args["workspace_root"],
                )
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"content": [{"type": "text", "text": text}]},
                }
            except Exception as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(
                                    {"status": "error", "error": str(exc)},
                                    ensure_ascii=False,
                                ),
                            }
                        ],
                        "isError": True,
                    },
                }

    # Unknown method — return JSON-RPC method-not-found error
    if req_id is not None:
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }
    return None


async def _main():
    loop = asyncio.get_event_loop()
    reader = asyncio.StreamReader()
    await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)

    while True:
        try:
            line = await reader.readline()
        except Exception:
            break
        if not line:
            break
        line = line.strip()
        if not line:
            continue

        req_id = None
        try:
            request = json.loads(line)
            req_id = request.get("id")
            response = await _handle(request)
            if response is not None:
                sys.stdout.write(json.dumps(response) + "\n")
                sys.stdout.flush()
        except json.JSONDecodeError:
            continue
        except Exception as exc:
            err = {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32603, "message": str(exc)},
            }
            sys.stdout.write(json.dumps(err) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    asyncio.run(_main())
