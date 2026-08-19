# EPO Patent Search MCP Server

自实现 JSON-RPC over stdio 的 EPO 专利搜索 MCP 服务器，兼容 Claude Code。

## 安装

```bash
cd /Users/longskyli/Desktop/OpenCode/patent/mcp_servers_mac
uv sync
```

## 环境变量

在 `mcp_servers/.env` 中配置：

```env
# 方式1: 直接使用 access_token
EPO_ACCESS_TOKEN=your_access_token

# 方式2: 使用 client_credentials 获取 token
EPO_CLIENT_KEY=your_client_key
EPO_CLIENT_SECRET=your_client_secret
```

## 使用方法

### 直接运行

```bash
cd /Users/longskyli/Desktop/OpenCode/patent/mcp_servers_mac
EPO_CLIENT_KEY=xxx EPO_CLIENT_SECRET=xxx .venv/bin/python -m mcp_epo_patent.main
```

### 测试请求

```bash
# Initialize
echo '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"test","version":"1.0"}}}' | python main.py

# List tools
echo '{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}' | python main.py

# Search patents
echo '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"search_patents","arguments":{"keywords":"neural network","max_results":2}}}' | python main.py

# Search with filters
echo '{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"search_patents","arguments":{"keywords":"neural network","search_in":"title","max_results":2}}}' | python main.py

# Search with date filter
echo '{"jsonrpc":"2.0","id":5,"method":"tools/call","params":{"name":"search_patents","arguments":{"keywords":"neural network","max_results":2,"pub_date_before":"20230101"}}}' | python main.py
```

## search_patents 参数

| 参数 | 类型 | 必填 | 默认值 | 说明 |
|------|------|------|--------|------|
| keywords | string | 是 | - | 关键词或完整CQL检索式 |
| search_in | string | 否 | title_and_abstract | 搜索范围: title / abstract / title_and_abstract |
| max_results | integer | 否 | 100 | 最大返回条数 (1-100) |
| pub_date_before | string | 否 | - | 公开日上限，格式 YYYYMMDD |

## CQL 检索式示例

```python
# 简单关键词
keywords="neural network"

# 完整 CQL 检索式
keywords="ti=plastic AND ab=machine"

# 日期过滤（自动添加）
pub_date_before="20230101"  # 生成: AND pd within "19000101 20230101"
```

## API 基础信息

- Base URL: `https://ops.epo.org/3.2/rest-services`
- 认证: OAuth2 client_credentials
- Token 有效期: 1199 秒（提前60秒刷新）
