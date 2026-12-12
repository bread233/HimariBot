import ast
from pathlib import Path
from types import SimpleNamespace


def test_pending_image_requires_real_active_task():
    path = Path(__file__).resolve().parents[1] / "src/plugins/nonebot_plugin_codex_chat/maibot_core/maisaka/chat_history_visual_refresher.py"
    fn = next(node for node in ast.parse(path.read_text(encoding="utf-8")).body
              if isinstance(node, ast.FunctionDef) and node.name == "_is_image_component_pending")
    fn.body = [node for node in fn.body if not isinstance(node, ast.ImportFrom)]
    tasks = {}
    scope = {"ImageComponent": object, "image_manager": SimpleNamespace(_pending_description_tasks=tasks),
             "_lookup_cached_image_description": lambda _: ""}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), str(path), "exec"), scope)
    pending = scope["_is_image_component_pending"]
    image = SimpleNamespace(binary_hash="hash", binary_data=b"image")
    assert not pending(image)  # 有图片数据不等于后台正在识别
    tasks["hash"] = SimpleNamespace(done=lambda: False)
    assert pending(image)
    tasks["hash"] = SimpleNamespace(done=lambda: True)
    assert not pending(image)


