"""绘图请求在搜索后的继续决策：无 QQ/LLM/网络依赖的回归测试。"""
import ast
import re
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
ENGINE = ROOT / "src/plugins/nonebot_plugin_codex_chat/maibot_core/maisaka/reasoning_engine.py"
PROMPTS = ROOT / "src/plugins/nonebot_plugin_codex_chat/maibot_core/prompts/zh-CN"


class TextComponent:
    def __init__(self, text):
        self.text = text


def _helper():
    tree = ast.parse(ENGINE.read_text(encoding="utf-8"))
    selected = [
        node for node in tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id in {"_IMAGE_REQUEST_PATTERN", "_IMAGE_CANCEL_PATTERN"} for t in node.targets)
    ]
    selected += [
        node for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "_unsubmitted_image_request_after_search"
    ]
    scope = {
        "re": re,
        "Any": object,
        "SessionMessage": object,
        "TextComponent": TextComponent,
        "image_request_claimed": lambda _sid, msg_id: msg_id in claimed,
        "load_image_task": lambda *_: {"original_msg_id": "original", "status": "searching", "job_id": ""},
        "clarification_user_id": lambda *_: "u1",
        "image_thread_for_message": lambda *_: None,
    }
    claimed = set()
    exec(compile(ast.Module(body=selected, type_ignores=[]), str(ENGINE), "exec"), scope)
    return scope["_unsubmitted_image_request_after_search"], claimed


def _message(msg_id, text, user="u1", *, age=0, direct=True):
    return SimpleNamespace(
        message_id=msg_id,
        message_info=SimpleNamespace(user_info=SimpleNamespace(user_id=user)),
        raw_message=SimpleNamespace(components=[TextComponent(text)]),
        timestamp=datetime.fromtimestamp(time.time() - age),
        is_at=direct,
        is_mentioned=direct,
    )


def _runtime(messages, anchor):
    return SimpleNamespace(
        session_id="group",
        chat_stream=SimpleNamespace(platform="onebot.v11"),
        _active_reply_request_ids={anchor.message_id},
        _active_web_search_queries={"street fighter 6 jamie"},
        _current_action_tool_names={"generate_image", "web_search"},
        message_cache=messages,
    )


def test_image_search_does_not_reactivate_original_after_clarification():
    check, claimed = _helper()
    original = _message("original", "画一个杰米 剧终", age=75)
    clarification = _message("clarification", "街霸6", age=0, direct=False)
    runtime = _runtime([original, clarification], clarification)
    assert check(runtime, clarification, time.time()) is None  # clarification is not the original request
    intermediate = _message("intermediate", "已收到", age=20)
    runtime.message_cache = [original, intermediate, clarification]
    claimed.add("intermediate")
    assert check(runtime, clarification, time.time()) is None
    claimed.remove("intermediate")
    claimed.add("clarification")
    assert check(runtime, clarification, time.time()) is None


def test_image_search_not_retriggered_for_cancellation_or_unrelated_search():
    check, claimed = _helper()
    original = _message("original", "帮我画个杰米", age=40)
    cancellation = _message("new", "别画了", age=0)
    runtime = _runtime([original, cancellation], cancellation)
    assert check(runtime, cancellation, time.time()) is None
    unrelated = _message("new", "查一下天气", age=0, user="u2")
    runtime = _runtime([original, unrelated], unrelated)
    assert check(runtime, unrelated, time.time()) is None
    runtime = _runtime([original], original)
    runtime._active_web_search_queries.clear()
    assert check(runtime, original, time.time()) is None
    runtime._active_web_search_queries.add("jamie")
    claimed.add("original")
    assert check(runtime, original, time.time()) is None


def test_image_search_does_not_resume_stale_or_unaddressed_requests():
    check, _ = _helper()
    original = _message("old", "画一个杰米", age=450)
    clarification = _message("new", "街霸6", age=0)
    assert check(_runtime([original, clarification], clarification), clarification, time.time()) is None
    original = _message("old", "画一个杰米", age=40, direct=False)
    assert check(_runtime([original, clarification], clarification), clarification, time.time()) is None


def test_quoted_thread_search_resumes_only_its_own_unsubmitted_job():
    check, _ = _helper()
    answer = _message("luna-answer", "王者荣耀", direct=False)
    runtime = _runtime([answer], answer)
    thread = {"status": "planning", "job_id": None}
    check.__globals__["image_thread_for_message"] = (
        lambda session, msg_id: thread if (session, msg_id) == ("group", "luna-answer") else None
    )
    assert check(runtime, answer, time.time()) == "luna-answer"
    thread["status"] = "queued"
    assert check(runtime, answer, time.time()) is None
    thread["status"] = "planning"
    thread["job_id"] = "existing-job"
    assert check(runtime, answer, time.time()) is None


def test_planner_and_timing_prompts_include_image_completion_rules():
    planner = (PROMPTS / "maisaka_chat.prompt").read_text(encoding="utf-8")
    timing = (PROMPTS / "maisaka_timing_gate.prompt").read_text(encoding="utf-8")
    assert "reply, finish, generate_image" in planner
    assert "generate_image" in timing and "web_search" in timing
    assert "image_pending_timing_gate_continue" in ENGINE.read_text(encoding="utf-8")
    adapter = (ROOT / "src/plugins/nonebot_plugin_codex_chat/maibot_core/codex_llm_adapter.py").read_text(encoding="utf-8")
    assert '"generate_image",' in adapter
    assert '"web_search",' in adapter
