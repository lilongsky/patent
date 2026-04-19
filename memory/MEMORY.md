---
name: patent
description: 专利新颖性/创造性审查辅助工具项目
type: project
---

# Patent 项目记忆

## 项目概述
- 路径：`/Users/longskyli/Desktop/patent`
- 用途：专利新颖性和创造性审查的 AI 辅助工具
- 状态：配置/改进阶段，尚未正式运行

## 技术栈
- Claude Code (CLI)
- MCP servers: epo, aminer_mcp, pdf, memory, sequential-thinking
- Python (mcp_servers_mac/)

## MCP 配置
- epo: 欧洲专利局检索
- aminer_mcp: 学术论文检索
- pdf: PDF 文本提取（mcp_servers_mac/mcp_pdf/）
- memory: 记忆系统（当前目录）
- sequential-thinking: 结构化推理

## 已知问题/待处理
- pdf MCP 之前连接失败，已修复（`-m mcp_pdf.main` → `main.py`）
- memory MCP 之前需要 Node.js，现已解决
- 项目仍处于配置阶段，正式运行前需确认上下文稳定
