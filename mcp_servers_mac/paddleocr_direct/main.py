#!/usr/bin/env python3
"""
PaddleOCR Direct MCP Server

Calls AIStudio layout-parsing API directly.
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

SERVER_URL = os.environ.get("PADDLEOCR_SERVER_URL", "").rstrip("/")
ACCESS_TOKEN = os.environ.get("PADDLEOCR_ACCESS_TOKEN", "")
TIMEOUT = int(os.environ.get("PADDLEOCR_TIMEOUT", "300"))

# ---------------------------------------------------------------------------
# Core API call
# ---------------------------------------------------------------------------

def _call_aistudio(file_path: str) -> str:
    """Call AIStudio /layout-parsing and return concatenated markdown text."""
    path = pathlib.Path(file_path)
    if not path.exists():
        raise FileNotFoundError(f"File not found: {file_path}")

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


# ---------------------------------------------------------------------------
# Tool implementation
# ---------------------------------------------------------------------------

def _paddleocr_vl(
    input_data: str,
    output_file: Optional[str] = None,
    file_type: Optional[str] = None,
) -> str:
    """
    Extract markdown from a PDF/image via AIStudio API.

    - input_data: absolute local file path
    - output_file: if given, write text there and return JSON summary only
    - file_type: "pdf" | "image" (auto-detected from extension when omitted)
    """
    markdown = _call_aistudio(input_data)

    if output_file:
        out = pathlib.Path(output_file)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(markdown, encoding="utf-8")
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
                    "description": "Absolute path to a local PDF or image file.",
                },
                "output_file": {
                    "type": "string",
                    "description": (
                        "Absolute path where extracted markdown should be written. "
                        "When provided, returns {status, output_file, char_count} instead of full text. "
                        "Recommended for all patent full-text extraction to avoid context overflow."
                    ),
                },
                "file_type": {
                    "type": "string",
                    "enum": ["pdf", "image"],
                    "description": "File type override. Auto-detected from file extension when omitted.",
                },
            },
            "required": ["input_data"],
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
                text = _paddleocr_vl(
                    input_data=args["input_data"],
                    output_file=args.get("output_file"),
                    file_type=args.get("file_type"),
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
