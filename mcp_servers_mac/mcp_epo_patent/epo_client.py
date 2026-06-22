"""EPO OPS API 客户端"""

import re
import httpx
import base64
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Optional


def normalize_patent_id(doc_id: str) -> str:
    """
    规范化专利号格式。

    US 公开申请号标准格式为：US + YYYY(4位) + NNNNNNN(7位序列号) + 种类码
    例如 US20240281603A1，共11位数字。
    EPO/CPC 检索结果有时返回10位格式（序列号只有6位，缺少前导零），
    如 US2024281603A1 → 应规范为 US20240281603A1。
    """
    match = re.match(r'^(US)(\d{10})(A\d|B\d)$', doc_id, re.IGNORECASE)
    if match:
        prefix, number, kind = match.groups()
        # 在年份(前4位)和序列号之间插入前导零，使序列号达到7位
        number = number[:4] + '0' + number[4:]
        return prefix.upper() + number + kind.upper()
    return doc_id


@dataclass
class PatentResult:
    """专利搜索结果"""
    title: str
    abstract: str
    publication_number: str
    publication_date: Optional[str] = None


class EPOClient:
    """EPO OPS API 客户端"""

    BASE_URL = "https://ops.epo.org/3.2/rest-services"
    TOKEN_URL = "https://ops.epo.org/3.2/auth/accesstoken?grant_type=client_credentials"
    TOKEN_EXPIRES_IN = 1199  # 约20分钟

    def __init__(
        self,
        access_token: Optional[str] = None,
        client_key: Optional[str] = None,
        client_secret: Optional[str] = None,
    ):
        self._access_token = access_token
        self._client_key = client_key
        self._client_secret = client_secret
        self._token_expires_at = 0  # Unix timestamp
        self._client = httpx.AsyncClient(timeout=60.0)

    async def close(self):
        """关闭 HTTP 客户端"""
        await self._client.aclose()

    async def get_access_token(self) -> str:
        """使用 client_credentials 获取 access_token"""
        if not self._client_key or not self._client_secret:
            raise ValueError("client_key and client_secret are required for OAuth2")

        credentials = base64.b64encode(
            f"{self._client_key}:{self._client_secret}".encode()
        ).decode()

        headers = {
            "Authorization": f"Basic {credentials}",
            "Content-Type": "application/x-www-form-urlencoded",
        }

        data = {"grant_type": "client_credentials"}

        response = await self._client.post(self.TOKEN_URL, headers=headers, data=data)
        response.raise_for_status()

        resp_data = response.json()
        token = resp_data["access_token"]

        # 记录 token 和过期时间
        import time
        self._access_token = token
        self._token_expires_at = time.time() + self.TOKEN_EXPIRES_IN - 60  # 提前60秒刷新

        return token

    def _is_token_valid(self) -> bool:
        """检查 token 是否有效且未过期"""
        if not self._access_token:
            return False
        import time
        return time.time() < self._token_expires_at

    def _ensure_valid_token(self) -> str:
        """检查 token 是否有效"""
        if not self._access_token:
            raise ValueError("No access token available. Provide access_token or client credentials.")
        return self._access_token

    async def _get_valid_token(self) -> str:
        """获取有效token（检查过期，必要时刷新）"""
        if self._client_key and self._client_secret and not self._is_token_valid():
            await self.get_access_token()
        return self._ensure_valid_token()

    async def search_patents(
        self,
        query: str,
        start: int = 1,
        end: int = 25,
        pub_date_before: Optional[str] = None,
    ) -> tuple[list[PatentResult], int]:
        """
        搜索专利

        Args:
            query: 检索式, 如 "ti=plastic AND ab=machine"
            start: 起始位置
            end: 结束位置
            pub_date_before: 可选，格式 YYYYMMDD，限制公开日在此日期之前

        Returns:
            (专利结果列表, 总结果数)
        """
        token = await self._get_valid_token()

        # 构建查询参数
        cql_query = query
        if pub_date_before:
            # 使用 pd within "YYYYMMDD YYYYMMDD" 格式
            cql_query = f"{query} AND pd within \"19000101 {pub_date_before}\""

        # 使用默认 biblio 端点（自动包含 abstract）
        params = {
            "q": cql_query,
        }

        url = f"{self.BASE_URL}/published-data/search/biblio"

        # 按分页批次获取结果，每批最多 PAGE_SIZE 条
        # 503 = SERVER.LimitedServerResources（range 过大），需减小批次重试
        PAGE_SIZE = 25
        all_results: list[PatentResult] = []
        total_results = 0
        page_start = start

        import asyncio

        while page_start <= end:
            page_end = min(page_start + PAGE_SIZE - 1, end)
            page_size = page_end - page_start + 1

            headers = {
                "Authorization": f"Bearer {token}",
                "Accept": "application/xml",
                # X-OPS-Range 是官方 header（文档 3.1.1 Range control）
                "X-OPS-Range": f"{page_start}-{page_end}",
            }

            # 503 时减半 page_size 重试，最多 3 次
            current_end = page_end
            for attempt in range(3):
                headers["X-OPS-Range"] = f"{page_start}-{current_end}"
                response = await self._client.get(url, params=params, headers=headers)
                if response.status_code == 503:
                    # 减小 range 重试
                    current_end = page_start + (current_end - page_start) // 2
                    if current_end < page_start:
                        current_end = page_start
                    await asyncio.sleep(2)
                    continue
                response.raise_for_status()
                break

            page_results, page_total = self._parse_xml_response(response.text, page_start, current_end)
            all_results.extend(page_results)
            if total_results == 0:
                total_results = page_total

            if not page_results or current_end >= end:
                break
            page_start = current_end + 1

        return all_results, total_results

    def _parse_xml_response(
        self, xml_text: str, start: int, end: int
    ) -> tuple[list[PatentResult], int]:
        """解析 XML 响应"""
        results = []
        total_results = 0

        try:
            # 定义命名空间 URI
            OPS_NS = 'http://ops.epo.org'
            EPO_NS = 'http://www.epo.org/exchange'

            root = ET.fromstring(xml_text)

            # 提取总结果数
            biblio_search = root.find(f'.//{{{OPS_NS}}}biblio-search')
            if biblio_search is not None:
                total_results_str = biblio_search.get('total-result-count', '0')
                total_results = int(total_results_str)

            # 解析每个结果 - biblio 响应结构（自动包含 abstract）
            for ex_doc in root.iter(f'{{{EPO_NS}}}exchange-document'):
                title = ""
                abstract = ""
                pub_number = ""
                pub_date = ""

                # 获取 bibliographic-data
                bib_data = ex_doc.find(f'{{{EPO_NS}}}bibliographic-data')
                if bib_data is None:
                    continue

                # 获取 publication-reference
                pub_ref = bib_data.find(f'{{{EPO_NS}}}publication-reference')
                if pub_ref is not None:
                    # 获取 docdb 格式的公开号
                    for doc_id in pub_ref.findall(f'{{{EPO_NS}}}document-id'):
                        id_type = doc_id.get('document-id-type', '')
                        if id_type == 'docdb':
                            country = doc_id.find(f'{{{EPO_NS}}}country')
                            doc_num = doc_id.find(f'{{{EPO_NS}}}doc-number')
                            kind = doc_id.find(f'{{{EPO_NS}}}kind')
                            if country is not None and doc_num is not None:
                                pub_number = f"{country.text}{doc_num.text}"
                                if kind is not None:
                                    pub_number += kind.text
                                pub_number = normalize_patent_id(pub_number)
                            date_elem = doc_id.find(f'{{{EPO_NS}}}date')
                            if date_elem is not None:
                                pub_date = date_elem.text
                            break

                # 获取标题 - invention-title 在 bibliographic-data 下
                # 可能有两个 invention-title（不同语言），取第一个
                for inv_title in bib_data.findall(f'{{{EPO_NS}}}invention-title'):
                    if inv_title.text:
                        title = inv_title.text
                        break

                # 获取摘要 - abstract 在 exchange-document 层（与 bibliographic-data 同级）
                # 可能有两个 abstract（不同语言），取第一个有内容的
                for abs_elem in ex_doc.findall(f'{{{EPO_NS}}}abstract'):
                    abs_text = ""
                    for p in abs_elem.iter():
                        if p.text and p.text.strip():
                            abs_text += p.text.strip() + " "
                    abs_text = abs_text.strip()
                    if abs_text:
                        abstract = abs_text
                        break

                results.append(PatentResult(
                    title=title,
                    abstract=abstract,
                    publication_number=pub_number,
                    publication_date=pub_date,
                ))

        except Exception as e:
            print(f"解析错误: {e}")

        return results, total_results

    async def get_patent_fulltext(
        self,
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
        doc_id = normalize_patent_id(doc_id)
        token = await self._get_valid_token()

        # 解析专利号，确定 type 和 number
        # doc_id 格式如：EP3416029A1、US20220138450A1、{publication_number}
        # type 可以是 docdb 或 epodoc
        country = doc_id[:2] if len(doc_id) >= 2 else "EP"
        doc_number = doc_id[2:] if len(doc_id) > 2 else doc_id
        # 去掉最后可能有的 A1/A2 等
        if len(doc_number) > 6 and doc_number[-2:] in ['A1', 'A2', 'B1', 'B2', 'C1', 'C2']:
            kind = doc_number[-2:]
            doc_number = doc_number[:-2]
        else:
            kind = None

        # 使用 docdb 类型
        doc_type = "docdb"

        # 构建 docdb 引用格式：country.doc_number.kind
        if kind:
            docdb_ref = f"{country}.{doc_number}.{kind}"
        else:
            docdb_ref = f"{country}.{doc_number}"

        base_url = f"{self.BASE_URL}/published-data/publication/{doc_type}/{docdb_ref}"
        params = {"format": format}
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/xml",
        }

        # EPO OPS 的实际全文端点是 /claims 和 /description（不是 /fulltext）
        parts = []

        claims_resp = await self._client.get(f"{base_url}/claims", params=params, headers=headers)
        if claims_resp.status_code == 200:
            claims_text = self._extract_fulltext_section(claims_resp.text)
            if claims_text:
                parts.append("【权利要求书】\n" + claims_text)

        desc_resp = await self._client.get(f"{base_url}/description", params=params, headers=headers)
        if desc_resp.status_code == 200:
            desc_text = self._extract_fulltext_section(desc_resp.text)
            if desc_text:
                parts.append("【说明书】\n" + desc_text)

        if not parts:
            raise Exception(f"No fulltext available for {doc_id} (claims: {claims_resp.status_code}, description: {desc_resp.status_code})")

        return "\n\n".join(parts)

    def _extract_fulltext_section(self, xml_text: str) -> str:
        """从 /claims 或 /description 响应中提取纯文本"""
        try:
            FTXT_NS = "http://www.epo.org/fulltext"
            root = ET.fromstring(xml_text)

            # 收集所有文本段落：claim-text、p、heading 等
            texts = []
            for elem in root.iter():
                if elem.tag in (
                    f"{{{FTXT_NS}}}claim-text",
                    f"{{{FTXT_NS}}}p",
                    f"{{{FTXT_NS}}}heading",
                ):
                    text = "".join(elem.itertext()).strip()
                    if text:
                        texts.append(text)

            return "\n\n".join(texts)

        except Exception as e:
            print(f"解析全文响应错误: {e}")
            return ""
