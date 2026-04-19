#!/usr/bin/env python3
"""EPO Patent Search MCP Server - 自实现 JSON-RPC over stdio"""

import json
import os
import sys
import asyncio
from typing import Optional

from .tools import search_patents as do_search_patents, get_patent_fulltext as do_get_patent_fulltext


async def search_patents_handler(
    keywords: str,
    max_results: int = 100,
    pub_date_before: Optional[str] = None,
    output_file: Optional[str] = None,
) -> dict:
    """执行专利搜索并返回格式化结果"""
    result = await do_search_patents(
        keywords=keywords,
        max_results=max_results,
        pub_date_before=pub_date_before,
        output_file=output_file,
    )
    return {"content": [{"type": "text", "text": result}]}


async def get_patent_fulltext_handler(
    doc_id: str,
    format: str = "text-only",
) -> dict:
    """获取专利全文"""
    result = await do_get_patent_fulltext(
        doc_id=doc_id,
        format=format,
    )
    return {"content": [{"type": "text", "text": result}]}


async def handle_request(request: dict) -> Optional[dict]:
    """Handle MCP request"""
    method = request.get("method", "")
    req_id = request.get("id")

    if method == "tools/list":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "tools": [
                    {
                        "name": "search_patents",
                        "description": "Search patents via EPO OPS API using CQL. Args: keywords (complete CQL expression with field prefixes, e.g. 'ti=machine learning AND ab=neural network'), max_results (1-100, default: 100), pub_date_before (YYYYMMDD, optional), output_file (optional path to save full results).",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "keywords": {
                                    "type": "string",
                                    "description": "完整 CQL 检索式，必须包含字段前缀（ti=、ab=、ta= 等），如 '(ti=machine learning AND ab=neural network)'"
                                },
                                "max_results": {
                                    "type": "integer",
                                    "minimum": 1,
                                    "maximum": 100,
                                    "default": 100,
                                    "description": "最大返回条数"
                                },
                                "pub_date_before": {
                                    "type": "string",
                                    "description": "公开日上限，格式 YYYYMMDD"
                                },
                                "output_file": {
                                    "type": "string",
                                    "description": "可选，将完整结果保存到此文件路径（建议以 workspace/<task_id>/search_logs/round_X.json 命名）"
                                }
                            },
                            "required": ["keywords"]
                        }
                    },
                    {
                        "name": "get_patent_fulltext",
                        "description": "Get patent fulltext via EPO OPS API. Args: doc_id (str, e.g. EP1000000A1), format (text-only or fulltext+xml, default: text-only).",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "doc_id": {
                                    "type": "string",
                                    "description": "专利号，如 EP3416029A1、US20220138450A1"
                                },
                                "format": {
                                    "type": "string",
                                    "enum": ["text-only", "fulltext+xml"],
                                    "default": "text-only",
                                    "description": "返回格式"
                                }
                            },
                            "required": ["doc_id"]
                        }
                    }
                ]
            }
        }

    if method == "tools/call":
        params = request.get("params", {})
        tool_name = params.get("name", "")
        arguments = params.get("arguments", {})

        if tool_name == "search_patents":
            result = await search_patents_handler(
                keywords=arguments.get("keywords", ""),
                max_results=arguments.get("max_results", 100),
                pub_date_before=arguments.get("pub_date_before"),
                output_file=arguments.get("output_file"),
            )
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": result
            }

        if tool_name == "get_patent_fulltext":
            result = await get_patent_fulltext_handler(
                doc_id=arguments.get("doc_id", ""),
                format=arguments.get("format", "text-only"),
            )
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": result
            }

    return None


async def main_async():
    """Async main loop - process stdio input in a single event loop"""
    from dotenv import load_dotenv
    server_dir = os.path.dirname(os.path.abspath(__file__))
    # 尝试从多个位置加载 .env
    load_dotenv(os.path.join(server_dir, ".env"))
    load_dotenv(os.path.join(server_dir, "..", "..", "mcp_servers", ".env"))
    load_dotenv(os.path.join(os.path.expanduser("~"), "Desktop", "patent", "mcp_servers", ".env"))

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
    """Main entry point"""
    asyncio.run(main_async())


if __name__ == "__main__":
    main()
