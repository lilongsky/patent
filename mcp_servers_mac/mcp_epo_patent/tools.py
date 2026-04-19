"""MCP 工具定义"""

import json
import os
from typing import Optional

from .epo_client import EPOClient

# 全局客户端实例
_client: Optional[EPOClient] = None


def get_client() -> EPOClient:
    """获取或创建 EPO 客户端实例"""
    global _client
    if _client is None:
        access_token = os.environ.get("EPO_ACCESS_TOKEN")
        client_key = os.environ.get("EPO_CLIENT_KEY")
        client_secret = os.environ.get("EPO_CLIENT_SECRET")

        _client = EPOClient(
            access_token=access_token,
            client_key=client_key,
            client_secret=client_secret,
        )
    return _client


VALID_FIELD_PREFIXES = {'ti', 'ab', 'ta', 'pn', 'pd', 'pa', 'in', 'cpc'}


def validate_cql(query: str) -> None:
    """校验 CQL 检索式，不合法时抛出 ValueError。

    规则：
    1. 必须包含至少一个合法字段前缀（ti=、ab=、ta= 等）
    2. 括号必须平衡
    """
    if not query or not query.strip():
        raise ValueError("CQL 检索式不能为空")

    has_field = any(f"{f}=" in query for f in VALID_FIELD_PREFIXES)
    if not has_field:
        raise ValueError(
            f"CQL 必须包含字段前缀（ti=、ab=、ta= 等），收到裸关键词：{query!r}。"
            f"示例：(ti=machine learning AND ab=neural network)"
        )

    depth = 0
    for ch in query:
        if ch == '(':
            depth += 1
        elif ch == ')':
            depth -= 1
        if depth < 0:
            raise ValueError("CQL 括号不平衡：多余的右括号")
    if depth != 0:
        raise ValueError(f"CQL 括号不平衡：缺少 {depth} 个右括号")


async def search_patents(
    keywords: str,
    max_results: int = 100,
    pub_date_before: Optional[str] = None,
    output_file: Optional[str] = None,
) -> str:
    """
    搜索专利

    Args:
        keywords: 完整 CQL 检索式，必须包含字段前缀（ti=、ab=、ta= 等）
        max_results: 最大返回条数 (默认100，范围1-100)
        pub_date_before: 可选，公开日上限 (格式 YYYYMMDD)
        output_file: 可选，将完整结果保存到此文件路径（绝对路径或工作区相对路径）

    Returns:
        JSON 格式的专利列表摘要。若提供 output_file，则仅返回总数和保存路径。
    """
    validate_cql(keywords)

    client = get_client()

    # 计算分页范围
    start = 1
    end = min(max_results, 100)

    # 执行搜索
    results, total = await client.search_patents(
        query=keywords,
        start=start,
        end=end,
        pub_date_before=pub_date_before,
    )

    # 格式化结果
    formatted_results = []
    for r in results:
        formatted_results.append({
            "id": r.publication_number,
            "title": r.title,
            "abstract": r.abstract,
            "publication_date": r.publication_date,
        })

    output = {
        "results": formatted_results,
        "total_results": total,
        "range": f"{start}-{min(end, len(results))}",
    }

    # 如果指定了输出文件，则保存并返回简化结果
    if output_file:
        try:
            # 确保父目录存在
            os.makedirs(os.path.dirname(os.path.abspath(output_file)), exist_ok=True)
            with open(output_file, 'w', encoding='utf-8') as f:
                json.dump(output, f, ensure_ascii=False, indent=2)
            
            # 返回精简摘要以节省 token
            summary = {
                "total_results": total,
                "saved_to": output_file,
                "preview": formatted_results[:3] if len(formatted_results) > 0 else []
            }
            return json.dumps(summary, ensure_ascii=False, indent=2)
        except Exception as e:
            # 如果保存失败，记录错误但仍返回结果
            output["error"] = f"Failed to save to {output_file}: {str(e)}"

    return json.dumps(output, ensure_ascii=False, indent=2)


async def get_patent_fulltext(
    doc_id: str,
    format: str = "text-only",
) -> str:
    """
    获取专利全文

    Args:
        doc_id: 专利号，如 EP3416029A1、US20220138450A1
        format: 格式，text-only（默认）或 fulltext+xml

    Returns:
        专利全文文本（权利要求和说明书）
    """
    client = get_client()

    result = await client.get_patent_fulltext(
        doc_id=doc_id,
        format=format,
    )

    return json.dumps({"doc_id": doc_id, "fulltext": result}, ensure_ascii=False, indent=2)
