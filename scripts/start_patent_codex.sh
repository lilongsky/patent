#!/bin/zsh
# Launch the Patent profile with its ccLoad credentials and project MCP env.
set -e
patent_root="${0:A:h:h}"
patent_gateway_env="$HOME/.config/patent-ccload/patent.env"
patent_mcp_env="$patent_root/.codex/mcp.local.env"
if [[ ! -r "$patent_gateway_env" || "$(stat -f '%Lp' "$patent_gateway_env")" != "600" ]]; then
  print -u2 "Patent ccLoad environment must exist with mode 0600: $patent_gateway_env"
  exit 1
fi
if [[ ! -r "$patent_mcp_env" ]]; then
  print -u2 "Missing Patent MCP environment: $patent_mcp_env"
  exit 1
fi
set -a
source "$patent_mcp_env"
source "$patent_gateway_env"
set +a
if [[ -z "$CCLOAD_API_KEY" ]]; then
  print -u2 "CCLOAD_API_KEY is missing from Patent ccLoad environment"
  exit 1
fi
export CODEX_HOME="$HOME/.codex-patent-cli"
cd "$patent_root"
"$patent_root/scripts/build_epo_mcp.sh"
# Project the configured catalog into this checkout so coordinator native
# management tools stay direct without mutating the shared profile catalog.
patent_catalog_projection="$patent_root/.local/runtime/patent-ccload-model-catalog.json"
python3 "$patent_root/scripts/apply_codex_model_tool_policy.py" \
  --profile-config "$CODEX_HOME/patent.config.toml" \
  --output "$patent_catalog_projection" >&2
# The installed profile historically points every specialist at the original
# checkout. Keep the profile/model selection in CODEX_HOME, but override only
# the role config paths for this checkout on the CLI invocation. This avoids
# mutating the global profile or copying a second role registry.
typeset -a role_config_overrides
role_config_overrides=(
  --profile patent
  -c
  "model_catalog_json=$patent_catalog_projection"
)
for role in feature search screen fetch compare judge report paper pscreen amendment-review reply-review reply; do
  role_config_overrides+=(
    -c
    "agents.${role}.config_file=${patent_root}/.codex/agents/${role}.toml"
  )
done
exec codex "${role_config_overrides[@]}" "$@"
