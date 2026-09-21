from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
POLICY_PATH = ROOT / ".codex" / "model-tool-policy.json"
SCRIPT_PATH = ROOT / "scripts" / "apply_codex_model_tool_policy.py"
SPEC = importlib.util.spec_from_file_location("apply_codex_model_tool_policy", SCRIPT_PATH)
assert SPEC and SPEC.loader
POLICY = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(POLICY)


def _minimal_catalog(policy: dict) -> dict:
    models = []
    for slug, settings in policy["models"].items():
        model = {"slug": slug, "supports_search_tool": True}
        if "multi_agent_version" in settings:
            model["multi_agent_version"] = "v1"
        for field in settings["remove_fields"]:
            model[field] = "legacy"
        models.append(model)
    return {"models": models}


def test_coordinator_policy_only_changes_search_tool_surface():
    policy = POLICY.load_policy(POLICY_PATH)

    coordinator = policy["models"]["patent.coordinator"]
    assert coordinator == {"supports_search_tool": False, "remove_fields": []}


def test_fetch_policy_disables_search_tool_without_removing_other_metadata():
    policy = POLICY.load_policy(POLICY_PATH)

    fetch = policy["models"]["patent.fetch"]
    assert fetch == {"supports_search_tool": False, "remove_fields": []}

    catalog = _minimal_catalog(policy)
    fetch_model = next(item for item in catalog["models"] if item["slug"] == "patent.fetch")
    fetch_model.update({"context_window": 256000, "provider": "fixed-provider"})
    projected, changed = POLICY.apply_policy(catalog, policy)

    assert changed is True
    fetch_model = next(item for item in projected["models"] if item["slug"] == "patent.fetch")
    assert fetch_model["supports_search_tool"] is False
    assert fetch_model["context_window"] == 256000
    assert fetch_model["provider"] == "fixed-provider"


def test_apply_policy_preserves_coordinator_missing_multi_agent_version():
    policy = POLICY.load_policy(POLICY_PATH)
    catalog = _minimal_catalog(policy)

    projected, changed = POLICY.apply_policy(catalog, policy)

    assert changed is True
    coordinator = next(item for item in projected["models"] if item["slug"] == "patent.coordinator")
    assert coordinator["supports_search_tool"] is False
    assert "multi_agent_version" not in coordinator

    specialist = next(item for item in projected["models"] if item["slug"] == "patent.search")
    assert specialist["supports_search_tool"] is False
    assert specialist["multi_agent_version"] == "disabled"


def test_output_reads_profile_catalog_and_leaves_source_unchanged(tmp_path):
    policy = POLICY.load_policy(POLICY_PATH)
    source = tmp_path / "patent-ccload-model-catalog.json"
    profile = tmp_path / "patent.config.toml"
    output = tmp_path / "runtime" / "patent-ccload-model-catalog.json"
    source.write_text(json.dumps(_minimal_catalog(policy), indent=2) + "\n", encoding="utf-8")
    original = source.read_bytes()
    profile.write_text("[agents]\nenabled = true\n", encoding="utf-8")
    (tmp_path / "config.toml").write_text(
        'model_catalog_json = "patent-ccload-model-catalog.json"\n',
        encoding="utf-8",
    )

    completed = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "--profile-config",
            str(profile),
            "--policy",
            str(POLICY_PATH),
            "--output",
            str(output),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert source.read_bytes() == original
    projected = json.loads(output.read_text(encoding="utf-8"))
    coordinator = next(item for item in projected["models"] if item["slug"] == "patent.coordinator")
    assert coordinator["supports_search_tool"] is False
    assert "multi_agent_version" not in coordinator
    result = json.loads(completed.stdout)
    assert result["catalog"] == str(source)
    assert result["output"] == str(output)
    assert result["written"] is True


def test_output_rejects_the_source_catalog_path(tmp_path):
    policy = POLICY.load_policy(POLICY_PATH)
    source = tmp_path / "patent-ccload-model-catalog.json"
    profile = tmp_path / "patent.config.toml"
    source.write_text(json.dumps(_minimal_catalog(policy), indent=2) + "\n", encoding="utf-8")
    profile.write_text('model_catalog_json = "patent-ccload-model-catalog.json"\n', encoding="utf-8")

    completed = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "--profile-config",
            str(profile),
            "--policy",
            str(POLICY_PATH),
            "--output",
            str(source),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 2
    assert "--output must differ from the source catalog" in completed.stderr
