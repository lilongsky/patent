#!/bin/zsh
# Build the EPO MCP from this checkout before Patent Codex starts.
set -e

patent_root="${0:A:h:h}"
epo_root="$patent_root/mcp_servers_mac/epo-ops-mcp"
epo_binary="$epo_root/epo-ops-mcp"

if ! command -v go >/dev/null 2>&1; then
  print -u2 "Go is required to build the EPO MCP: $epo_root"
  exit 1
fi
if [[ ! -f "$epo_root/go.mod" ]]; then
  print -u2 "EPO MCP source is missing go.mod: $epo_root"
  exit 1
fi

go build -C "$epo_root" -o "$epo_binary" .
if [[ ! -x "$epo_binary" ]]; then
  print -u2 "Go build did not produce an executable EPO MCP: $epo_binary"
  exit 1
fi
