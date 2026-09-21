#!/bin/zsh
# Launch the Patent profile with its ccLoad credentials and project MCP env.
set -e
patent_root="${0:A:h:h}"
patent_gateway_env="${PATENT_GATEWAY_ENV:-$HOME/.config/patent-ccload/patent.env}"
patent_mcp_env="$patent_root/.codex/mcp.local.env"
patent_source_codex_home="${PATENT_SOURCE_CODEX_HOME:-$HOME/.codex-patent-cli}"
patent_runtime_root="${PATENT_RUNTIME_ROOT:-$patent_root/.local/runtime}"
patent_codex_bin="${PATENT_CODEX_BIN:-codex}"
patent_profile_name="patent"
patent_is_worktree=false
if [[ -f "$patent_root/.git" ]]; then
  patent_is_worktree=true
fi
patent_isolated_home=false
if [[ -n "${PATENT_CODEX_HOME:-}" ]]; then
  patent_codex_home="$PATENT_CODEX_HOME"
  patent_isolated_home=true
elif $patent_is_worktree; then
  patent_codex_home="$patent_runtime_root/codex-home"
  patent_isolated_home=true
else
  patent_codex_home="$patent_source_codex_home"
fi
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
if [[ "$patent_isolated_home" = true && "$patent_codex_home" = "$patent_source_codex_home" ]]; then
  print -u2 "Patent CODEX_HOME must be isolated from the source profile: $patent_codex_home"
  exit 1
fi
if [[ ! -r "$patent_source_codex_home/config.toml" || ! -r "$patent_source_codex_home/patent.config.toml" ]]; then
  print -u2 "Patent source Codex profile is incomplete: $patent_source_codex_home"
  exit 1
fi
if [[ "$patent_isolated_home" = true && ! -r "$patent_source_codex_home/patent-ccload-model-catalog.json" ]]; then
  print -u2 "Patent source Codex model catalog is missing: $patent_source_codex_home/patent-ccload-model-catalog.json"
  exit 1
fi
if [[ "$patent_isolated_home" = false ]]; then
  # Keep the source CODEX_HOME, including its session history and identity, but
  # layer a checkout-specific profile so the source symlink's relative role
  # paths are never resolved from CODEX_HOME itself.  The digest also keeps
  # concurrent main checkouts/worktrees from sharing a mutable profile file.
  patent_profile_name="patent-runtime-$(printf '%s' "$patent_root" | shasum -a 256 | cut -c1-12)"
fi
patent_target_config=""
if [[ "$patent_isolated_home" = true ]]; then
  mkdir -p "$patent_codex_home"
  chmod 700 "$patent_codex_home"
  # Copy only the profile inputs needed by this invocation.  Runtime databases,
  # locks, histories and sessions remain local to the isolated CODEX_HOME.
  patent_target_config="$patent_codex_home/config.toml"
fi
patent_target_profile="$patent_codex_home/${patent_profile_name}.config.toml"
python3 - "$patent_source_codex_home/config.toml" "$patent_source_codex_home/patent.config.toml" "$patent_target_config" "$patent_target_profile" "$patent_root" "$patent_root/.codex/agents/coordinator.toml" "$patent_isolated_home" <<'PY'
from __future__ import annotations

import json
import re
import sys
import tempfile
import tomllib
from pathlib import Path


source_config, source_profile, target_config_raw, target_profile, root, coordinator_contract, inject_coordinator_raw = sys.argv[1:]
source_config = Path(source_config)
source_profile = Path(source_profile)
target_config = Path(target_config_raw) if target_config_raw else None
target_profile = Path(target_profile)
root = Path(root)
coordinator_contract = Path(coordinator_contract)
inject_coordinator = inject_coordinator_raw == "true"
root = root.resolve()
roles = (
    "feature", "search", "screen", "fetch", "compare", "judge", "report",
    "paper", "pscreen", "amendment-review", "reply-review", "reply",
)


def render(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    text = re.sub(
        r'(?m)^\[projects\."[^"\n]*/patent"\]$',
        f'[projects.{json.dumps(str(root))}]',
        text,
        count=1,
    )
    for role in roles:
        pattern = rf'(?m)^config_file\s*=\s*"[^"]*/{re.escape(role)}\.toml"\s*$'
        replacement = f'config_file = {json.dumps(str(root / ".codex" / "agents" / f"{role}.toml"))}'
        text = re.sub(pattern, lambda _: replacement, text)
    if path == source_profile and inject_coordinator:
        coordinator = tomllib.loads(coordinator_contract.read_text(encoding="utf-8"))
        instructions = coordinator.get("developer_instructions")
        if not isinstance(instructions, str) or not instructions:
            raise SystemExit("coordinator contract has no developer_instructions string")
        replacement = "developer_instructions = " + json.dumps(instructions, ensure_ascii=False)
        text, count = re.subn(
            r'(?s)^developer_instructions\s*=\s*""".*?"""',
            lambda _: replacement,
            text,
            count=1,
        )
        if count == 0:
            text = replacement + "\n\n" + text
    return text


def write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        stream.write(text)
        temporary = Path(stream.name)
    temporary.chmod(0o600)
    temporary.replace(path)
    path.chmod(0o600)


if target_config is not None:
    write_atomic(target_config, render(source_config))
write_atomic(target_profile, render(source_profile))
PY
if [[ "$patent_isolated_home" = true ]]; then
  cp -p "$patent_source_codex_home/patent-ccload-model-catalog.json" "$patent_codex_home/patent-ccload-model-catalog.json"
  chmod 600 "$patent_codex_home/patent-ccload-model-catalog.json"
fi
export CODEX_HOME="$patent_codex_home"
cd "$patent_root"
# A stale caller-provided project variable can otherwise make MCP children
# bind to the production checkout; the launcher must inherit this checkout.
export CLAUDE_PROJECT_DIR="$patent_root"
"$patent_root/scripts/build_epo_mcp.sh"
# Project the configured catalog into this checkout so coordinator native
# management tools stay direct without mutating the shared profile catalog.
patent_catalog_projection="$patent_root/.local/runtime/patent-ccload-model-catalog.json"
python3 "$patent_root/scripts/apply_codex_model_tool_policy.py" \
  --profile-config "$CODEX_HOME/${patent_profile_name}.config.toml" \
  --output "$patent_catalog_projection" >&2
# The installed profile historically points every specialist at the original
# checkout. Keep the profile/model selection in CODEX_HOME, but override only
# the role config paths for this checkout on the CLI invocation. This avoids
# mutating the global profile or copying a second role registry.
typeset -a role_config_overrides
role_config_overrides=(
  --profile "$patent_profile_name"
  -c
  "model_catalog_json=$patent_catalog_projection"
)
if [[ -n "${PATENT_CCLOAD_BASE_URL:-}" ]]; then
  role_config_overrides+=(-c "model_providers.ccload.base_url=$PATENT_CCLOAD_BASE_URL")
fi
for role in feature search screen fetch compare judge report paper pscreen amendment-review reply-review reply; do
  role_config_overrides+=(
    -c
    "agents.${role}.config_file=${patent_root}/.codex/agents/${role}.toml"
  )
done
# The parent shell may have cached a different `codex` path; honour this
# invocation's PATH so isolated test shims and pinned installations resolve
# deterministically.
rehash 2>/dev/null || true
exec "$patent_codex_bin" "${role_config_overrides[@]}" "$@"
