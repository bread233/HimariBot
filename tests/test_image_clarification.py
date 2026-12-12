"""Persistent, per-user image clarification workflow regression tests."""
import importlib.util
import sys
from unittest.mock import patch
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

MODULE = (
    Path(__file__).resolve().parents[1]
    / "src/plugins/nonebot_plugin_codex_chat/maibot_core/maisaka/image_clarification.py"
)


def _load():
    spec = importlib.util.spec_from_file_location("testable_image_clarification", MODULE)
    module = importlib.util.module_from_spec(spec)
    # This file is loaded without the NoneBot package; inject only its pure state dependency.
    task_spec = importlib.util.spec_from_file_location(
        "isolated_image_task_state", MODULE.with_name("image_task_state.py")
    )
    task_module = importlib.util.module_from_spec(task_spec)
    task_spec.loader.exec_module(task_module)
    with patch.dict(sys.modules, {
        "src.plugins.nonebot_plugin_codex_chat.maibot_core.maisaka.image_task_state": task_module,
    }):
        spec.loader.exec_module(module)
    return module


def _message(msg_id, text, *, user="u1", epoch=None, with_image=False):
    parts = [SimpleNamespace(text=text)]
    if with_image:
        parts.append(type("ImageComponent", (), {})())
    return SimpleNamespace(
        message_id=msg_id,
        message_info=SimpleNamespace(user_info=SimpleNamespace(user_id=user)),
        raw_message=SimpleNamespace(components=parts),
        timestamp=datetime.fromtimestamp(time.time() if epoch is None else epoch),
    )


def _runtime(active_id, *, platform="onebot.v11", session="group1"):
    return SimpleNamespace(
        session_id=session,
        chat_stream=SimpleNamespace(platform=platform),
        _active_reply_request_ids={active_id},
    )


def test_explicit_new_request_does_not_match_style_followup():
    import ast
    import re
    path = MODULE.with_name("reasoning_engine.py")
    tree = ast.parse(path.read_text(encoding="utf-8"))
    pattern = next(node.value.args[0].value for node in ast.walk(tree)
                   if isinstance(node, ast.Assign)
                   and any(isinstance(t, ast.Name) and t.id == "_IMAGE_NEW_REQUEST_PATTERN"
                           for t in node.targets))
    rule = re.compile(pattern)
    assert rule.search("帮我画一只狗")
    assert rule.search("画一张风景")
    assert not rule.search("画成动漫风格")
    assert not rule.search("黑色，眼睛大一点")


def test_clarification_saved_and_followup_resumes_across_module_loads(tmp_path, monkeypatch):
    store = _load()
    monkeypatch.setattr(store, "_ROOT", tmp_path)
    now = time.time()
    original = _message("m1", "画一个杰米", epoch=now - 30)
    assert store.save_image_clarification("group1", original, "是哪个作品的杰米？", now=now)
    followup = _message("m2", "街霸6", epoch=now + 5)
    assert store.pending_clarification_for_message(_runtime("m2"), followup, now=now + 5)["original_request"] == "画一个杰米"
    reloaded = _load()
    monkeypatch.setattr(reloaded, "_ROOT", tmp_path)
    assert reloaded.pending_clarification_for_message(_runtime("m2"), followup, now=now + 5)["question"] == "是哪个作品的杰米？"
    assert reloaded.pending_clarification_for_message(_runtime("m1"), original, now=now) is None


def test_isolated_by_user_and_session_and_active_target(tmp_path, monkeypatch):
    store = _load()
    monkeypatch.setattr(store, "_ROOT", tmp_path)
    original = _message("m1", "帮我画一个角色")
    assert store.save_image_clarification("group1", original, "哪部作品？")
    another = _message("m2", "街霸6", user="u2")
    assert store.pending_clarification_for_message(_runtime("m2"), another) is None
    own = _message("m2", "街霸6")
    assert store.pending_clarification_for_message(_runtime("m2", session="group2"), own) is None
    assert store.pending_clarification_for_message(_runtime("other"), own) is None
    assert store.pending_clarification_for_message(_runtime("m2", platform="cli"), own) is None


def test_expiry_cancellation_and_new_draw_request(tmp_path, monkeypatch):
    store = _load()
    monkeypatch.setattr(store, "_ROOT", tmp_path)
    now = time.time()
    original = _message("m1", "画一个杰米", epoch=now)
    assert store.save_image_clarification("group1", original, "哪个作品？", now=now)
    assert store.load_image_clarification("group1", "u1", now=now + store.TTL_SECONDS + 1) is None
    assert store.save_image_clarification("group1", original, "哪个作品？", now=now)
    cancel = _message("m2", "不用画了", epoch=now + 2)
    assert store.pending_clarification_for_message(_runtime("m2"), cancel, now=now + 2) is None
    assert store.load_image_clarification("group1", "u1", now=now + 2) is None
    assert store.save_image_clarification("group1", original, "哪个作品？", now=now)
    new_draw = _message("m3", "帮我画一只猫", epoch=now + 3)
    assert store.pending_clarification_for_message(_runtime("m3"), new_draw, now=now + 3) is not None
    assert store.load_image_clarification("group1", "u1", now=now + 3)["original_request"] == "画一个杰米"
    assert store.save_image_clarification("group1", original, "哪个作品？", now=now)
    assert store.pending_clarification_for_message(
        _runtime("m4"), _message("m4", "算了", epoch=now + 4), now=now + 4
    ) is None
    assert store.load_image_clarification("group1", "u1", now=now + 4) is None


def test_second_question_retains_original_request_and_reference(tmp_path, monkeypatch):
    store = _load()
    monkeypatch.setattr(store, "_ROOT", tmp_path)
    now = time.time()
    original = _message("m1", "按这张图画一个角色", with_image=True, epoch=now)
    assert store.save_image_clarification("group1", original, "哪个角色？", now=now)
    answer = _message("m2", "杰米", epoch=now + 5)
    assert store.save_image_clarification("group1", answer, "哪个作品？", now=now + 5)
    record = store.load_image_clarification("group1", "u1", now=now + 5)
    assert record["original_msg_id"] == "m1"
    assert record["original_request"] == "按这张图画一个角色"
    assert record["reference_required"] is True
    assert record["question"] == "哪个作品？"
    assert record["supplements"] == ["杰米"]


def test_plain_messages_are_candidates_for_llm_not_keyword_decisions(tmp_path, monkeypatch):
    store = _load()
    monkeypatch.setattr(store, "_ROOT", tmp_path)
    now = time.time()
    assert store.save_image_clarification("group1", _message("m1", "画一个杰米"), "哪个作品？", now=now)
    for index, content in enumerate(("街霸6", "画成动漫风格", "别画成动漫风格", "今天天气怎么样", "帮我画一只猫"), start=2):
        candidate = _message(f"m{index}", content, epoch=now + index)
        pending = store.pending_clarification_for_message(_runtime(f"m{index}"), candidate, now=now + index)
        assert pending["original_request"] == "画一个杰米"
    # 只有 Planner 确认是新任务时才替换旧任务，而不是关键词自动删除。
    assert store.save_image_clarification(
        "group1", _message("m6", "帮我画一只猫"), "什么品种？", new_request=True, now=now + 7
    )
    fresh = store.load_image_clarification("group1", "u1", now=now + 7)
    assert fresh["original_request"] == "帮我画一只猫"
    assert fresh["original_msg_id"] == "m6"
    assert fresh["supplements"] == []


def test_multiple_plain_followups_preserve_confirmed_supplements(tmp_path, monkeypatch):
    store = _load()
    monkeypatch.setattr(store, "_ROOT", tmp_path)
    now = time.time()
    assert store.save_image_clarification("group1", _message("m1", "画一个杰米"), "哪个作品？", now=now)
    assert store.save_image_clarification("group1", _message("m2", "街霸6"), "什么风格？", now=now + 1)
    assert store.save_image_clarification("group1", _message("m3", "画成动漫风格"), "什么姿势？", now=now + 2)
    pending = store.pending_clarification_for_message(
        _runtime("m4"), _message("m4", "站着就行", epoch=now + 3), now=now + 3
    )
    assert pending["original_msg_id"] == "m1"
    assert pending["supplements"] == ["街霸6", "画成动漫风格"]
    assert pending["question"] == "什么姿势？"


def test_only_explicit_draw_request_can_create_new_pending_state(tmp_path, monkeypatch):
    store = _load()
    monkeypatch.setattr(store, "_ROOT", tmp_path)
    assert not store.save_image_clarification("group1", _message("m1", "天气怎么样"), "想看什么？")
    assert store.load_image_clarification("group1", "u1") is None


def test_planner_injects_plain_followup_without_forcing_old_search_task():
    import ast
    import asyncio
    engine_path = MODULE.parent / "reasoning_engine.py"
    tree = ast.parse(engine_path.read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "MaisakaReasoningEngine")
    method = next(n for n in cls.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "_build_planner_injected_user_messages")
    async def profile(**_kwargs):
        return []
    pending = {"original_request": "画一个杰米", "question": "哪个作品？", "supplements": ["街霸6"]}
    scope = {"SessionMessage": object, "build_person_profile_injection_messages": profile,
             "pending_clarification_for_message": lambda *_: pending,
             "_read_image_thread": lambda *_: None, "sqlite3": __import__("sqlite3"),
             "image_reply_target_ids": lambda *_: [],
             "load_image_task": lambda *_: None,
             "clarification_user_id": lambda *_: "u1",
             "_unsubmitted_image_request_after_search": lambda *_: "old",
             "time": time, "logger": SimpleNamespace(debug=lambda *_: None)}
    exec(compile(ast.Module(body=[method], type_ignores=[]), str(engine_path), "exec"), scope)
    instance = SimpleNamespace(_runtime=SimpleNamespace(log_prefix="[test]", session_id="group1"))
    message = _message("new", "画成动漫风格")  # 没有 Reply / @Bot
    result = asyncio.run(scope[method.name](instance, anchor_message=message, source_messages=[message], deferred_tools_reminder=""))
    assert "街霸6" in result[0] and "new_image_request=false" in result[0]
    assert len(result) == 1  # 不允许旧 web_search 的强制生图提示覆盖语义判断

    instance._runtime._active_web_search_queries = {"角色 官方"}
    instance._runtime.request_history = [
        SimpleNamespace(tool_name="web_search", success=True, content="query=其他话题\\n不相关结果"),
        SimpleNamespace(tool_name="web_search", success=True, content="query=角色 官方\\n角色官方资料"),
    ]
    scope["ToolResultMessage"] = SimpleNamespace
    result = asyncio.run(scope[method.name](
        instance, anchor_message=message, source_messages=[message], deferred_tools_reminder=""
    ))
    assert len(result) == 2
    assert "web_search 已实际执行" in result[-1]
    assert "角色官方资料" in result[-1]
    assert "不相关结果" not in result[-1]
    assert "reply(image_clarification=true) 询问具体作品" in result[-1]


def test_prompts_require_direct_first_then_clarification():
    # MODULE = .../maibot_core/maisaka/image_clarification.py
    root = MODULE.parent.parent / "prompts/zh-CN"
    planner = (root / "maisaka_chat.prompt").read_text(encoding="utf-8")
    assert "generate_image（优先）" in planner
    assert "image_clarification=true" in planner
    engine = (MODULE.parent / "reasoning_engine.py").read_text(encoding="utf-8")
    assert "image_clarification_timing_continue" in engine
    assert "save_image_clarification" in engine
    assert "new_image_request=false" in planner
    assert "资料足够时 generate_image（优先）" in planner
    assert "普通动物、物品或场景直接使用用户原始描述" in engine
    assert "image_clarification_new_request=true" in engine
