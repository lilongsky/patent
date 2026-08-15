import asyncio
import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


deepseek = load_module(
    "deepseek_ocr_lmstudio",
    ROOT / "mcp_servers_mac" / "deepseek_ocr_lmstudio" / "main.py",
)
paddle = load_module(
    "paddleocr_direct",
    ROOT / "mcp_servers_mac" / "paddleocr_direct" / "main.py",
)


def test_tool_name_and_input_schema_match_paddleocr():
    assert deepseek.TOOLS[0]["name"] == paddle.TOOLS[0]["name"]
    assert deepseek.TOOLS[0]["inputSchema"] == paddle.TOOLS[0]["inputSchema"]


def test_output_summary_matches_paddle_contract(tmp_path):
    source = tmp_path / "page.png"
    source.write_bytes(b"image placeholder")
    output = tmp_path / "ocr.md"

    with (
        mock.patch.dict(os.environ, {"PATENT_WORKSPACE_ROOT": str(tmp_path)}),
        mock.patch.object(deepseek, "_ensure_backend", return_value="deepseek-ocr-2"),
        mock.patch.object(deepseek, "_unload_backend") as unload,
        mock.patch.object(deepseek, "_iter_page_images", return_value=["one", "two"]),
        mock.patch.object(deepseek, "_chat_completion", side_effect=["first", "second"]),
    ):
        result = json.loads(deepseek._lmstudio_ocr(str(source), str(output), "image"))

    assert result == {
        "status": "success",
        "output_file": str(output),
        "char_count": len("first\n\nsecond"),
    }
    assert output.read_text(encoding="utf-8") == "first\n\nsecond"
    unload.assert_called_once_with("deepseek-ocr-2")


def test_markdown_fence_is_removed_only_when_it_wraps_entire_response():
    assert deepseek._strip_markdown_fence("```markdown\n# 标题\n```") == "# 标题"
    assert deepseek._strip_markdown_fence("text\n```\ncode\n```") == "text\n```\ncode\n```"


def test_grounding_coordinates_are_removed_from_markdown():
    raw = "<|ref|>text<|/ref|><|det|>[[120, 55, 333, 75]]<|/det|>\n正文"
    assert deepseek._strip_markdown_fence(raw) == "正文"


def test_known_placeholder_hallucination_is_removed():
    assert deepseek._strip_markdown_fence("请在此处输入以下内容：\n\n正文") == "正文"


def test_default_prompt_prioritizes_formulas_and_tables_not_images():
    assert "formulas as LaTeX" in deepseek.PROMPT
    assert "tables as HTML" in deepseek.PROMPT
    assert "Ignore ordinary images" in deepseek.PROMPT


def test_lifecycle_loads_configured_model_through_rest_api():
    with (
        mock.patch.object(deepseek, "_server_ready", return_value=True),
        mock.patch.object(deepseek, "_loaded_instance_id", return_value=None),
        mock.patch.object(
            deepseek,
            "_management_request",
            return_value={"instance_id": "deepseek-ocr-2"},
        ) as request,
    ):
        assert deepseek._ensure_backend() == "deepseek-ocr-2"

    request.assert_called_once_with("models/load", {
        "model": "deepseek-ocr-2",
        "context_length": 8192,
        "parallel": 1,
    })


def test_lifecycle_does_not_start_lmstudio_when_server_is_down():
    with mock.patch.object(deepseek, "_server_ready", return_value=False):
        try:
            deepseek._ensure_backend()
        except RuntimeError as exc:
            assert "start its local server once" in str(exc)
        else:
            raise AssertionError("expected unavailable LM Studio API to fail closed")


def test_ocr_paths_must_stay_within_workspace(tmp_path):
    outside = tmp_path.parent / "outside.pdf"
    with mock.patch.dict(os.environ, {"PATENT_WORKSPACE_ROOT": str(tmp_path)}):
        assert paddle._workspace_path(str(tmp_path / "inside.pdf"), "input_data") == (tmp_path / "inside.pdf")
        try:
            deepseek._workspace_path(str(outside), "input_data")
        except ValueError as exc:
            assert "PATENT_WORKSPACE_ROOT" in str(exc)
        else:
            raise AssertionError("expected path outside workspace to fail")


def test_strict_workspace_root_rejects_output_before_ocr_network(tmp_path):
    caller = tmp_path / "container"
    case = caller / "patent" / "workspace" / "CN1A1"
    case.mkdir(parents=True)
    (case / "workflow_state.json").write_text("{}", encoding="utf-8")
    source = case / "input.pdf"
    source.write_bytes(b"pdf")
    outside = tmp_path / "outside.md"

    with mock.patch.dict(os.environ, {"MCP_CALLER_WORKSPACE_ROOT": str(caller)}):
        with mock.patch.object(deepseek, "_ensure_backend") as ensure:
            try:
                deepseek._lmstudio_ocr(str(source), str(outside), "pdf", str(case))
            except ValueError as exc:
                assert "workspace_root" in str(exc)
            else:
                raise AssertionError("workspace escape was accepted")
        ensure.assert_not_called()

    with mock.patch.dict(os.environ, {"MCP_CALLER_WORKSPACE_ROOT": str(caller)}):
        called = False

        async def fake_ocr(_path):
            nonlocal called
            called = True
            return "unused"

        with mock.patch.object(paddle, "_call_aistudio", side_effect=fake_ocr):
            try:
                asyncio.run(paddle._paddleocr_vl(str(source), str(outside), "pdf", str(case)))
            except ValueError as exc:
                assert "workspace_root" in str(exc)
            else:
                raise AssertionError("PaddleOCR workspace escape was accepted")
        assert not called


class OcrWorkspaceContractTest(unittest.TestCase):
    def test_both_ocr_tools_require_workspace_root(self):
        for module in (deepseek, paddle):
            self.assertIn("workspace_root", module.TOOLS[0]["inputSchema"]["required"])

    def test_both_ocr_tools_reject_escape_before_network(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            caller = base / "container"
            case = caller / "patent" / "workspace" / "CN1A1"
            case.mkdir(parents=True)
            (case / "workflow_state.json").write_text("{}", encoding="utf-8")
            source = case / "input.pdf"
            source.write_bytes(b"pdf")
            outside = base / "outside.md"
            with mock.patch.dict(os.environ, {"MCP_CALLER_WORKSPACE_ROOT": str(caller)}):
                with mock.patch.object(deepseek, "_ensure_backend") as ensure:
                    with self.assertRaises(ValueError):
                        deepseek._lmstudio_ocr(str(source), str(outside), "pdf", str(case))
                    ensure.assert_not_called()
                called = False

                async def fake_ocr(_path):
                    nonlocal called
                    called = True
                    return "unused"

                with mock.patch.object(paddle, "_call_aistudio", side_effect=fake_ocr):
                    with self.assertRaises(ValueError):
                        asyncio.run(paddle._paddleocr_vl(str(source), str(outside), "pdf", str(case)))
                self.assertFalse(called)
