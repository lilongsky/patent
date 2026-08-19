import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("mcp_workspace", ROOT / "mcp_servers_mac/mcp_workspace.py")
WORKSPACE = importlib.util.module_from_spec(SPEC)
assert SPEC.loader
SPEC.loader.exec_module(WORKSPACE)


def make_case(root: Path, name: str = "CN1A1") -> Path:
    case = root / "patent" / "workspace" / name
    case.mkdir(parents=True)
    (case / "workflow_state.json").write_text("{}", encoding="utf-8")
    return case


def test_case_root_and_exact_file_boundary_matrix(tmp_path, monkeypatch):
    caller = tmp_path / "container"
    caller.mkdir()
    case = make_case(caller)
    sibling = make_case(caller, "CN2A1")
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.setenv("MCP_CALLER_WORKSPACE_ROOT", str(caller))

    assert WORKSPACE.validate_workspace_root(str(case)) == case.resolve()
    inside = case / "attempts" / "evidence.json"
    inside.parent.mkdir()
    assert WORKSPACE.workspace_file(str(inside), str(case), "output_file", must_exist=False) == inside

    rejected = [
        (str(sibling / "evidence.json"), "workspace_root"),
        ("relative.json", "absolute"),
        (str(outside / "evidence.json"), "inside workspace_root"),
    ]
    for path, marker in rejected:
        try:
            WORKSPACE.workspace_file(path, str(case), "output_file", must_exist=False)
        except ValueError as exc:
            assert marker in str(exc)
        else:
            raise AssertionError(f"accepted unsafe path: {path}")


def test_case_root_may_be_nested_under_caller(tmp_path, monkeypatch):
    caller = tmp_path / "project"
    case = caller / "workspace" / "isolated-run" / "CN1A1"
    case.mkdir(parents=True)
    (case / "workflow.sqlite").write_bytes(b"")
    monkeypatch.setenv("MCP_CALLER_WORKSPACE_ROOT", str(caller))

    assert WORKSPACE.validate_workspace_root(str(case)) == case.resolve()

    outside = caller / "not-workspace" / "CN2A1"
    outside.mkdir(parents=True)
    (outside / "workflow.sqlite").write_bytes(b"")
    with unittest.TestCase().assertRaisesRegex(ValueError, "MCP_CALLER_WORKSPACE_ROOT/workspace"):
        WORKSPACE.validate_workspace_root(str(outside))


def test_missing_state_and_symlink_escape_fail_closed(tmp_path, monkeypatch):
    caller = tmp_path / "caller"
    caller.mkdir()
    case = caller / "workspace" / "CN1A1"
    case.mkdir(parents=True)
    monkeypatch.setenv("MCP_CALLER_WORKSPACE_ROOT", str(caller))
    try:
        WORKSPACE.validate_workspace_root(str(case))
    except ValueError as exc:
        assert "workflow_state.json" in str(exc)
    else:
        raise AssertionError("case without state was accepted")

    (case / "workflow_state.json").write_text("{}", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    link = case / "link"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError:
        return
    try:
        WORKSPACE.workspace_file(str(link / "escaped.json"), str(case), "output_file", must_exist=False)
    except ValueError as exc:
        assert "inside workspace_root" in str(exc)
    else:
        raise AssertionError("symlink escape was accepted")


def test_atomic_text_write_is_non_overwriting(tmp_path):
    output = tmp_path / "result.md"
    WORKSPACE.atomic_write_text(output, "first\n", prefix=".test-")
    assert output.read_text(encoding="utf-8") == "first\n"
    try:
        WORKSPACE.atomic_write_text(output, "second\n", prefix=".test-")
    except ValueError as exc:
        assert "already exists" in str(exc)
    else:
        raise AssertionError("atomic publication replaced an existing result")
    assert output.read_text(encoding="utf-8") == "first\n"
    assert not list(tmp_path.glob(".test-*.tmp"))


class McpWorkspaceContractTest(unittest.TestCase):
    def test_nested_case_matrix_rejects_sibling_relative_and_escape(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            caller = base / "container"
            caller.mkdir()
            case = make_case(caller, "CN1A1")
            sibling = make_case(caller, "CN2A1")
            outside = base / "outside"
            outside.mkdir()
            with mock.patch.dict(os.environ, {"MCP_CALLER_WORKSPACE_ROOT": str(caller)}):
                self.assertEqual(WORKSPACE.validate_workspace_root(str(case)), case.resolve())
                for value in (str(sibling / "evidence.json"), "relative.json", str(outside / "evidence.json")):
                    with self.assertRaises(ValueError):
                        WORKSPACE.workspace_file(value, str(case), "output_file", must_exist=False)

                nested = caller / "workspace" / "isolated-run" / "CN3A1"
                nested.mkdir(parents=True)
                (nested / "workflow.sqlite").write_bytes(b"")
                self.assertEqual(WORKSPACE.validate_workspace_root(str(nested)), nested.resolve())

                wrong_parent = caller / "not-workspace" / "CN4A1"
                wrong_parent.mkdir(parents=True)
                (wrong_parent / "workflow.sqlite").write_bytes(b"")
                with self.assertRaisesRegex(ValueError, "MCP_CALLER_WORKSPACE_ROOT/workspace"):
                    WORKSPACE.validate_workspace_root(str(wrong_parent))

    def test_missing_state_and_symlink_escape_fail(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            caller = base / "caller"
            missing = caller / "workspace" / "CN1A1"
            missing.mkdir(parents=True)
            with mock.patch.dict(os.environ, {"MCP_CALLER_WORKSPACE_ROOT": str(caller)}):
                with self.assertRaisesRegex(ValueError, "workflow_state.json"):
                    WORKSPACE.validate_workspace_root(str(missing))
                (missing / "workflow_state.json").write_text("{}", encoding="utf-8")
                outside = base / "outside"
                outside.mkdir()
                try:
                    (missing / "escape").symlink_to(outside, target_is_directory=True)
                except OSError:
                    return
                with self.assertRaisesRegex(ValueError, "inside workspace_root"):
                    WORKSPACE.workspace_file(
                        str(missing / "escape" / "out.json"), str(missing), "output_file", must_exist=False
                    )

    def test_atomic_write_never_replaces(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "result.md"
            WORKSPACE.atomic_write_text(output, "first\n", prefix=".test-")
            with self.assertRaisesRegex(ValueError, "already exists"):
                WORKSPACE.atomic_write_text(output, "second\n", prefix=".test-")
            self.assertEqual(output.read_text(encoding="utf-8"), "first\n")
            self.assertEqual(list(output.parent.glob(".test-*.tmp")), [])
