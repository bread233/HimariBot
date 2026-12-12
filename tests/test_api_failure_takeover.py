"""API failure takeover regression tests (isolated from production dependencies)."""
import ast
import asyncio
import base64
from pathlib import Path
from types import SimpleNamespace


ROOT = Path(__file__).resolve().parents[1] / "src/plugins/nonebot_plugin_codex_chat/maibot_core"


def _function(path, name, class_name=None):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    nodes = tree.body
    if class_name:
        nodes = next(node.body for node in nodes if isinstance(node, ast.ClassDef) and node.name == class_name)
    node = next(node for node in nodes if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name)
    node.body = [item for item in node.body if not isinstance(item, (ast.Import, ast.ImportFrom))]
    return node


def test_bridge_uses_primary_vlm_before_codex_and_falls_back_on_failure():
    node = _function(ROOT / "bridge.py", "_describe_inbound_images")
    class ImageComponent:
        def __init__(self):
            self.binary_data = b"fake-png"
            self.binary_hash = "abc"
            self.content = "[图片]"
    events = []
    state = {"failed": False}
    async def primary(*_):
        events.append("primary")
        return None
    async def codex(**_):
        events.append("codex")
        return SimpleNamespace(ok=True, text="备用描述", source="codex_cli_image")
    async def save(*_):
        events.append("save")
        return True
    log = SimpleNamespace(info=lambda *a, **k: None, warning=lambda *a, **k: None)
    scope = dict(Any=object, asyncio=asyncio, MAX_INLINE_VISION_IMAGES=1, ImageComponent=ImageComponent,
                 _orchestrator_vlm_fallback=primary, describe_image=codex,
                 primary_vlm_available=lambda: not state["failed"],
                 mark_primary_vlm_failed=lambda: state.__setitem__("failed", True),
                 _should_describe_image=lambda *_: True, _guess_image_mime=lambda *_: "image/png",
                 _load_bridge_inline_vision_prompt=lambda: "describe",
                 _save_inline_image_description_to_db=save, get_logger=lambda *_: log)
    exec(compile(ast.Module(body=[node], type_ignores=[]), "<bridge>", "exec"), scope)
    image = ImageComponent()
    asyncio.run(scope["_describe_inbound_images"]([image]))
    assert events == ["primary", "codex", "save"]
    assert "备用描述" in image.content
    assert state["failed"]
    events.clear()
    image = ImageComponent()
    asyncio.run(scope["_describe_inbound_images"]([image]))
    assert events == ["codex", "save"]
    state["failed"] = False  # 模拟重启后重新尝试原 API
    events.clear()
    async def healthy_primary(*_):
        events.append("primary")
        return "原 API 描述"
    scope["_orchestrator_vlm_fallback"] = healthy_primary
    image = ImageComponent()
    asyncio.run(scope["_describe_inbound_images"]([image]))
    assert events == ["primary", "save"]
    assert "原 API 描述" in image.content


def test_image_manager_falls_back_to_codex_when_primary_raises():
    node = _function(ROOT / "chat/image_system/image_manager.py", "_generate_image_description", "ImageManager")
    events = []
    state = {"failed": False}
    async def fail_primary(*_):
        events.append("primary")
        raise RuntimeError("API unavailable")
    async def codex(**_):
        events.append("codex")
        return SimpleNamespace(ok=True, text="备用识图")
    scope = dict(asyncio=asyncio, prompt_manager=SimpleNamespace(get_prompt=lambda *_: "prompt",
                 render_prompt=lambda *_: asyncio.sleep(0, result="prompt")),
                 base64=base64, vlm=SimpleNamespace(generate_response_for_image=fail_primary),
                 describe_image=codex, logger=SimpleNamespace(warning=lambda *_: None),
                 primary_vlm_available=lambda: not state["failed"],
                 mark_primary_vlm_failed=lambda: state.__setitem__("failed", True))
    exec(compile(ast.fix_missing_locations(ast.Module(body=[ast.ClassDef(name="ImageManager", bases=[], keywords=[],
         body=[node], decorator_list=[])], type_ignores=[])), "<image_manager>", "exec"), scope)
    manager = scope["ImageManager"]()
    assert asyncio.run(manager._generate_image_description(b"image", "png")) == "备用识图"
    assert events == ["primary", "codex"]
    assert state["failed"]
    events.clear()
    assert asyncio.run(manager._generate_image_description(b"image", "png")) == "备用识图"
    assert events == ["codex"]
    state["failed"] = False  # 模拟重启
    events.clear()
    async def healthy_primary(*_):
        events.append("primary")
        return SimpleNamespace(response="原 API 描述")
    scope["vlm"].generate_response_for_image = healthy_primary
    assert asyncio.run(manager._generate_image_description(b"image", "png")) == "原 API 描述"
    assert events == ["primary"]


def test_failed_embedding_probe_does_not_cache_default_dimension():
    path = ROOT / "A_memorix/core/embedding/api_adapter.py"
    node = _function(path, "_detect_dimension", "EmbeddingAPIAdapter")
    async def failed(*_, **__):
        return None
    log = SimpleNamespace(info=lambda *_: None, debug=lambda *_: None,
                          warning=lambda *_: None, error=lambda *_: None)
    scope = dict(logger=log, asyncio=asyncio)
    exec(compile(ast.fix_missing_locations(ast.Module(body=[ast.ClassDef(name="EmbeddingAPIAdapter", bases=[], keywords=[],
         body=[node], decorator_list=[])], type_ignores=[])), "<embedding>", "exec"), scope)
    adapter = scope["EmbeddingAPIAdapter"]()
    adapter.default_dimension = 1024
    adapter._dimension = None
    adapter._dimension_detected = False
    adapter._GLOBAL_DIMENSION_CACHE = {}
    adapter._resolve_candidate_model_names = lambda: ["configured"]
    adapter._dimension_cache_key = lambda: "configured"
    adapter._get_embedding_direct = failed
    assert asyncio.run(adapter._detect_dimension()) == 1024
    assert adapter._dimension_detected is False
    assert not adapter._GLOBAL_DIMENSION_CACHE
    async def recovered(*_, **__):
        return [0.1] * 768
    adapter._get_embedding_direct = recovered
    assert asyncio.run(adapter._detect_dimension()) == 768
    assert adapter._dimension_detected is True
    assert adapter._GLOBAL_DIMENSION_CACHE["configured"] == 768


def test_retrieval_failure_notifies_runtime_and_switches_sparse_only():
    path = ROOT / "A_memorix/core/retrieval/dual_path.py"
    methods = [_function(path, name, "DualPathRetriever") for name in (
        "set_embedding_failure_callback", "_notify_embedding_failure",
        "set_runtime_sparse_only", "_is_sparse_only_runtime",
    )]
    scope = {"logger": SimpleNamespace(warning=lambda *_: None)}
    tree = ast.fix_missing_locations(ast.Module(body=[
        ast.ClassDef(name="DualPathRetriever", bases=[], keywords=[], body=methods, decorator_list=[])
    ], type_ignores=[]))
    exec(compile(tree, "<retriever>", "exec"), scope)
    retriever = scope["DualPathRetriever"]()
    retriever.config = SimpleNamespace(sparse=SimpleNamespace(mode="auto"))
    retriever._runtime_sparse_only = False
    retriever.set_embedding_failure_callback(lambda reason: retriever.set_runtime_sparse_only(True))
    assert not retriever._is_sparse_only_runtime()
    retriever._notify_embedding_failure(RuntimeError("API unavailable"))
    assert retriever._is_sparse_only_runtime()


def test_invalid_or_wrong_dimension_embedding_triggers_sparse_degradation():
    path = ROOT / "A_memorix/core/retrieval/dual_path.py"
    node = _function(path, "_is_embedding_ready_for_vector_search", "DualPathRetriever")
    scope = {"Optional": __import__("typing").Optional,
             "np": SimpleNamespace(ndarray=object),
             "logger": SimpleNamespace(warning=lambda *_: None)}
    exec(compile(ast.Module(body=[node], type_ignores=[]), "<retriever>", "exec"), scope)
    states = []
    retriever = SimpleNamespace(
        _is_valid_embedding=lambda emb: emb != "invalid",
        _is_embedding_dimension_compatible=lambda emb: emb == "correct",
        _get_embedding_dim=lambda emb: 768,
        vector_store=SimpleNamespace(dimension=1024),
        _notify_embedding_failure=lambda exc: states.append(str(exc)),
    )
    assert not scope["_is_embedding_ready_for_vector_search"](retriever, "invalid", stage="test")
    assert "无效" in states[-1]
    assert not scope["_is_embedding_ready_for_vector_search"](retriever, "mismatch", stage="test")
    assert "维度不匹配" in states[-1]
    assert scope["_is_embedding_ready_for_vector_search"](retriever, "correct", stage="test")
    assert len(states) == 2


def test_recovery_does_not_leave_degraded_mode_before_vector_rebuild():
    path = ROOT / "A_memorix/core/runtime/sdk_memory_kernel.py"
    node = _function(path, "_recover_embedding_once", "SDKMemoryKernel")
    scope = {"time": SimpleNamespace(time=lambda: 100.0), "Dict": dict, "Any": object}
    tree = ast.fix_missing_locations(ast.Module(body=[
        ast.ClassDef(name="SDKMemoryKernel", bases=[], keywords=[], body=[node], decorator_list=[])
    ], type_ignores=[]))
    exec(compile(tree, "<kernel>", "exec"), scope)
    kernel = scope["SDKMemoryKernel"]()
    kernel._vector_persist_blocked_until_rebuild = True
    async def healthy_check(**_):
        return {"ok": True, "checked_at": 100.0}
    states = []
    kernel._refresh_runtime_self_check = healthy_check
    kernel._set_embedding_degraded = lambda **kw: states.append(kw)
    result = asyncio.run(kernel._recover_embedding_once())
    assert not result["recovered"]
    assert result["detail"] == "vector_rebuild_required"
    assert states[-1]["active"] is True


def test_relation_write_skips_failed_embedding_without_losing_metadata():
    from dataclasses import dataclass
    path = ROOT / "A_memorix/core/utils/relation_write_service.py"
    parsed = ast.parse(path.read_text(encoding="utf-8"))
    result_cls = next(node for node in parsed.body if isinstance(node, ast.ClassDef)
                      and node.name == "RelationWriteResult")
    service_cls = next(node for node in parsed.body if isinstance(node, ast.ClassDef)
                       and node.name == "RelationWriteService")
    service_cls.body = [node for node in service_cls.body
                        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                        and node.name in {"__init__", "ensure_relation_vector", "build_relation_vector_text"}]
    service_cls.body.insert(0, ast.Assign(targets=[ast.Name(id="ERROR_MAX_LEN", ctx=ast.Store())],
                                          value=ast.Constant(value=500)))
    scope = {"dataclass": dataclass, "Any": object, "Optional": object, "Dict": dict,
             "logger": SimpleNamespace(info=lambda *_: None, warning=lambda *_: None)}
    tree = ast.fix_missing_locations(ast.Module(body=[result_cls, service_cls], type_ignores=[]))
    exec(compile(tree, "<relation>", "exec"), scope)
    states = []
    async def fail_encode(*_):
        raise RuntimeError("API unavailable")
    metadata = SimpleNamespace(set_relation_vector_state=lambda *args, **kw: states.append(args))
    degraded = {"value": True}
    failures = []
    service = scope["RelationWriteService"](
        metadata_store=metadata, graph_store=None, vector_store=set(),
        embedding_manager=SimpleNamespace(encode=fail_encode),
        embedding_degraded_provider=lambda: degraded["value"],
        embedding_failure_callback=lambda reason: failures.append(reason),
    )
    result = asyncio.run(service.ensure_relation_vector("hash", "A", "喜欢", "B"))
    assert result.vector_state == "pending"
    assert states[-1] == ("hash", "pending")
    assert not failures
    degraded["value"] = False
    result = asyncio.run(service.ensure_relation_vector("hash", "A", "喜欢", "B"))
    assert result.vector_state == "failed"
    assert failures == ["API unavailable"]

    async def wrong_dimension(*_):
        raise ValueError("Dimension mismatch: 768 vs 1024")
    service.embedding_manager.encode = wrong_dimension
    result = asyncio.run(service.ensure_relation_vector("hash", "A", "喜欢", "B"))
    assert result.vector_state == "failed" and not result.vector_already_exists
    assert states[-1][1] == "failed"
    assert "Dimension mismatch" in failures[-1]

    class ConcurrentVectorStore:
        def __init__(self):
            self.ids = set()

        def __contains__(self, key):
            return key in self.ids

        def add(self, *, vectors, ids):
            self.ids.update(ids)
            raise ValueError("already present")

    class FakeEmbedding:
        def reshape(self, *_):
            return self

    async def encoded(*_):
        return FakeEmbedding()
    service.embedding_manager.encode = encoded
    service.vector_store = ConcurrentVectorStore()
    result = asyncio.run(service.ensure_relation_vector("hash", "A", "喜欢", "B"))
    assert result.vector_state == "ready" and result.vector_already_exists
    assert states[-1] == ("hash", "ready")


def test_embedding_self_check_skips_encode_after_failed_dimension_probe():
    path = ROOT / "A_memorix/core/utils/runtime_self_check.py"
    node = _function(path, "run_embedding_runtime_self_check")
    calls = []
    async def detect():
        calls.append("detect")
        return 1024
    async def encode(*_):
        calls.append("encode")
        raise RuntimeError("should not be called")
    from typing import Any, Optional, Dict
    scope = {
        "Any": Any, "Optional": Optional, "Dict": Dict, "asyncio": asyncio,
        "_DEFAULT_SAMPLE_TEXT": "test",
        "_get_config_value": lambda *args: 1024,
        "_safe_int": lambda value, default=0: int(value or default),
        "_get_requested_dimension": lambda *_: 1024,
        "_build_report": lambda **kw: kw,
        "time": SimpleNamespace(perf_counter=lambda: 1.0),
        "logger": SimpleNamespace(warning=lambda *_: None),
    }
    exec(compile(ast.Module(body=[node], type_ignores=[]), "<self_check>", "exec"), scope)
    manager = SimpleNamespace(_detect_dimension=detect, encode=encode, _dimension_detected=False)
    result = asyncio.run(scope["run_embedding_runtime_self_check"](
        config={}, vector_store=SimpleNamespace(dimension=1024), embedding_manager=manager
    ))
    assert not result["ok"] and result["code"] == "embedding_probe_failed"
    assert calls == ["detect"]
