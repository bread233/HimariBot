import ast
import asyncio
from pathlib import Path
from types import SimpleNamespace


def test_missing_embedding_model_never_marks_default_dimension_as_detected():
    path = Path(__file__).resolve().parents[1] / "src/plugins/nonebot_plugin_codex_chat/maibot_core/A_memorix/core/embedding/api_adapter.py"
    cls = next(node for node in ast.parse(path.read_text(encoding="utf-8")).body
               if isinstance(node, ast.ClassDef) and node.name == "EmbeddingAPIAdapter")
    cls.body = [node for node in cls.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and node.name in {"_detect_dimension", "is_model_loaded"}]
    scope = {"logger": SimpleNamespace(warning=lambda *_: None)}
    exec(compile(ast.Module(body=[cls], type_ignores=[]), str(path), "exec"), scope)
    adapter = scope["EmbeddingAPIAdapter"]()
    adapter.default_dimension, adapter._dimension, adapter._dimension_detected = 1024, 512, True
    adapter._resolve_candidate_model_names = lambda: []
    assert not adapter.is_model_loaded
    assert asyncio.run(adapter._detect_dimension()) == 1024
    assert adapter._dimension is None and not adapter._dimension_detected
    adapter._resolve_candidate_model_names = lambda: ["real-embedding-model"]
    assert adapter.is_model_loaded
