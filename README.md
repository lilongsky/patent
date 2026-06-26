# Autonomous Patent Review System (基于 Claude Code 的自动化专利审查系统)

本项目是一个基于 **Claude Code** 驱动的多智能体（Multi-Agent）协作自动化专利审查流水线。当前版本启用 EPO 专利检索、Google Patents 优先的专利全文抓取和 OCR 结构化提取；内置 AMiner 与 Anna's Archive 分支暂时停用，但可接收项目外部工具写入的 `prior_art_literature.json`。

## 🌟 核心特性

- **多智能体协作 (Agent A-F)**：系统拆分为 6 个专职 Agent；`workflow_state.json` 仅作为协调任务账本，业务细节由各 Agent 结果文件承载。
- **智能化检索纠偏**：内置双向验证机制（Agent D），对检索结果的质量进行评估，如果不达标会自动向检索组提供修改意见并触发重试。
- **规范化 EPO CQL**：prox 查询使用 OPS 官方字段重复语法，并在 MCP 本地预校验，避免错误查询消耗配额。
- **动态兜底策略**：全文抓取严格按 Google Patents 页面/PDF、其他公开来源、EPO 结构化全文的顺序执行。
- **单文献并发全文获取**：每个 Agent F 只处理一篇文献，同轮多篇由协调者并发启动，单篇失败不会拖累整批。
- **外部非专利结果接入**：若外部工具生成 `prior_art_literature.json`，Agent B 会按本项目 cutoff 和证据层级重新核验后纳入分析。
- **无缝 OCR 提取**：集成了 PaddleOCR 视觉模型，自动完成从 PDF 原文件到高质量文本的解析。

## 🛠 MCP (Model Context Protocol) 插件说明

当前执行路径使用 EPO 和 PaddleOCR-VL。AMiner 与 Anna's Archive 配置保留，但不会被 Agent 调用。

1. **EPO MCP (`epo-ops-mcp`)**
   - **功能**：欧洲专利局（EPO）官方数据库接入，支持 CQL（Contextual Query Language）精确检索、专利摘要和权利要求提取。
   - **基于**：EPO OPS (Open Patent Services) API v3.2，采用 Go 语言实现，包含自动重试、配额监控和鉴权管理。
2. **AMiner MCP (`aminer_mcp`，暂时停用)**
   - **功能**：学术论文与期刊的精准检索，补全 DOI 与摘要信息。
   - **基于**：AMiner 官方 API，Python 编写。
3. **Anna's Archive MCP (`annas-mcp`，暂时停用)**
   - **功能**：基于 DOI 或关键词的学术文献与书籍全文下载及哈希校验。
   - **基于**：Anna's Archive 开源影子图书馆 API 体系。
4. **PaddleOCR-VL MCP (`PaddleOCR-VL`)**
   - **功能**：PDF 解析与视觉 OCR 提取，将非结构化文档（如旧专利扫描件）转化为高质量可读文本。
   - **基于**：百度 PaddleOCR 模型（部署于 AI Studio 云端服务端点）。

## ⚙️ 安装与配置

### 1. 环境依赖
- [Claude Code CLI](https://github.com/anthropics/claude-code)
- Python 3.10+ (搭配 `uv` 包管理器)
- Go 1.20+ (编译 epo-ops-mcp)
- Git

### 2. 初始化项目
```bash
git clone https://github.com/lilongsky/patent.git
cd patent
```

### 3. 配置密钥 (Secrets)
由于项目中包含多个外部服务的调用，你需要配置自己的 API 密钥。我们提供了一个配置模板：

```bash
# 复制模板配置
cp .claude/settings.example.json .claude/settings.local.json
```

编辑 `.claude/settings.local.json`，填入你个人的服务密钥：
- `EPO_CLIENT_KEY` / `EPO_CLIENT_SECRET` (在 EPO 开发者平台获取)
- `AMINER_TOKEN`（可选，当前执行路径不使用）
- `ANNAS_SECRET_KEY`（可选，当前执行路径不使用）
- `PADDLEOCR_MCP_AISTUDIO_ACCESS_TOKEN`（PaddleOCR AI Studio 访问令牌；旧名 `PADDLEOCR_ACCESS_TOKEN` 仍兼容）

*(注意：`.claude/settings.local.json` 已经被添加至 `.gitignore`，请勿将你的私有配置推送到公开仓库)*

### 4. 编译/启动 MCP
本项目使用 `uv` 运行 Python 服务，并通过本地二进制启动部分 Go MCP。确保 `mcp_servers_mac` 目录下的执行环境已准备完毕。

#### MCP 二进制来源与 settings 对应关系

`.claude/settings.example.json` 中的 `mcpServers.*.command` 使用了本机绝对路径示例。复制为 `.claude/settings.local.json` 后，请按你自己的仓库位置和系统架构调整路径。

当前专利-only 流程无需安装或配置 AMiner、Anna's Archive；以下相关配置仅为后续恢复非专利检索保留。

| MCP | settings 中的命令路径 | 来源/获取方式 | 相关环境变量 |
| --- | --- | --- | --- |
| EPO OPS MCP | `mcp_servers_mac/epo-ops-mcp/epo-ops-mcp` | 本仓库保留 Go 源码：`mcp_servers_mac/epo-ops-mcp/{main.go,go.mod,go.sum}`。在该目录执行 `go build -o epo-ops-mcp .` 生成适配当前系统的二进制。其底层参考来源为 [patent-dev/epo-ops](https://github.com/patent-dev/epo-ops)。 | `EPO_CLIENT_KEY`, `EPO_CLIENT_SECRET` |
| Anna's Archive MCP | `mcp_servers_mac/annas-mcp/annas-mcp` | 本仓库不提交平台相关二进制。请从上游 [iosifache/annas-mcp](https://github.com/iosifache/annas-mcp) 的 [GitHub Releases](https://github.com/iosifache/annas-mcp/releases) 下载与你系统匹配的可执行文件，或从源码自行构建，并放到 settings 指定路径。 | `ANNAS_SECRET_KEY`, `ANNAS_DOWNLOAD_PATH`, `ANNAS_BASE_URL` |

示例：

```bash
# EPO OPS MCP: 本地构建
cd mcp_servers_mac/epo-ops-mcp
go build -o epo-ops-mcp .

# Anna's Archive MCP: 下载或构建后放置到该路径，并确保可执行
mkdir -p mcp_servers_mac/annas-mcp
chmod +x mcp_servers_mac/annas-mcp/annas-mcp
```

> 说明：`mcp_servers_mac/annas-mcp/annas-mcp` 和 `mcp_servers_mac/epo-ops-mcp/epo-ops-mcp` 是本地构建/下载产物，已在 `.gitignore` 中忽略。这样可以避免把 macOS arm64 等特定平台二进制提交到仓库，同时保留 settings 中稳定的本地放置约定。

## 🚀 使用方法

通过 Claude Code 进入特定专利的分析任务：

```bash
# 启动 Claude Code
claude

# 在交互行中输入指令，例如：
> "启动专利分析流程，目标专利号为 {publication_number}，请严格按照 CLAUDE.md 中定义的标准流程执行。"
```

系统将会自动创建 `workspace/{publication_number}/` 目录，并按序唤醒 Agent A 至 F 进行操作。

## ⚠️ 注意事项

1. **EPO 请求频率限制**：EPO OPS 接口每周的免费额度限制为 4GB 数据量。在进行大规模 Bulk 下载时请注意控制 `max_results` 和并发量，MCP 内部已配置动态限流，但仍需谨慎。
2. **语言限制**：受限于底层数据库支持，所有的 EPO CQL 专利检索**必须**采用英文并严格遵守右截断（如 `generat*`）语法。
3. **prox 语法**：使用 `ta=foo prox/distance<=3 ta=bar`，不要使用 `ta=(foo prox/distance<=3 bar)`。
   `prox/distance` 与 `prox/unit=sentence` 均受 OPS Published-data 支持；若出现“不支持 prox”的错误，优先检查是否仍在使用旧 MCP 二进制或错误的字段内简写。
4. **断点续传机制**：整个流程为文件状态机驱动（State Machine）。如果由于网络原因中断，你只需要让 Claude "检查工作区文件并继续断点恢复"，系统会读取 JSON 状态及其指向的结果文件，从中断的 Agent 处自动继续。
