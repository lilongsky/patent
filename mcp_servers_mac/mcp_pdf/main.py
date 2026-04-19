#!/usr/bin/env python3
"""PDF Extractor MCP Server - Extract text from PDF files using PyMuPDF"""

import asyncio
import json
import sys
from typing import Optional


def extract_pdf_text(file_path: str) -> str:
    """Extract text from PDF file using PyMuPDF (sync, PyMuPDF is not async)"""
    import fitz  # PyMuPDF
    doc = fitz.open(file_path)
    full_text = ""
    for page in doc:
        text = page.get_text()
        if text:
            full_text += text + "\n"
    doc.close()
    return full_text


async def handle_request(request: dict) -> Optional[dict]:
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
                "serverInfo": {"name": "PDF Extractor (PyMuPDF)", "version": "1.0.0"}
            }
        }

    if method == "tools/list":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "tools": [
                    {
                        "name": "extract_pdf_text",
                        "description": "Extract text from PDF file using PyMuPDF. Args: file_path (str, absolute path to PDF). Returns empty string for scanned image PDFs.",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "file_path": {
                                    "type": "string",
                                    "description": "PDF文件绝对路径"
                                }
                            },
                            "required": ["file_path"]
                        }
                    }
                ]
            }
        }

    if method == "tools/call":
        params = request.get("params", {})
        tool_name = params.get("name", "")
        arguments = params.get("arguments", {})

        if tool_name == "extract_pdf_text":
            try:
                text = extract_pdf_text(arguments.get("file_path", ""))
            except Exception as e:
                text = f"Error: {e}"
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": [{"type": "text", "text": text}]}
            }

    return None


async def main_async():
    """Async main loop - single event loop for all requests"""
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue

        req_id = None
        try:
            request = json.loads(line)
            req_id = request.get("id")
            response = await handle_request(request)
            if response:
                print(json.dumps(response), flush=True)
        except json.JSONDecodeError:
            continue
        except Exception as e:
            print(json.dumps({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32603, "message": str(e)}}), flush=True)


def main():
    asyncio.run(main_async())


if __name__ == "__main__":
    main()
