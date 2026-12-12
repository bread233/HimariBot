import ast
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).parents[1] / "maibot_core/maisaka"


@pytest.fixture
def policy():
    class AtComponent:
        pass

    class TextComponent:
        def __init__(self, text):
            self.text = text

    scope = dict(Any=Any, SessionMessage=object, AtComponent=AtComponent,
                 TextComponent=TextComponent)
    for filename, names in [
        ("reply_target_guard.py", {"is_direct_reply_target", "is_active_direct_reply_target"}),
        ("reasoning_engine.py", {"_can_yield_to_pending", "_requires_direct_reply", "_should_continue_direct_tools"}),
    ]:
        tree = ast.parse((ROOT / filename).read_text(encoding="utf-8"))
        nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names]
        exec(compile(ast.Module(body=nodes, type_ignores=[]), filename, "exec"), scope)
    return scope


@pytest.mark.parametrize("tool", ["ocr_image", "web_search", "query_memory",
                                  "query_jargon", "view_complex_message"])
@pytest.mark.parametrize("state", ["active", "answered", "pending", "claimed",
                                   "ordinary", "bare_at", "stale", "failed"])
def test_continuation_policy(policy, tool, state):
    runtime = SimpleNamespace(session_id="group", _active_reply_request_ids={"1"},
                              _answered_msg_ids=set(), _has_pending_messages=lambda: state == "pending")
    anchor = SimpleNamespace(message_id="1", is_at=state != "ordinary",
                             raw_message=SimpleNamespace(components=[
                                 policy["AtComponent"](),
                                 policy["TextComponent"]("" if state == "bare_at" else "translate"),
                             ]))
    if state == "answered":
        runtime._answered_msg_ids.add("1")
    if state == "stale":
        runtime._active_reply_request_ids.clear()
    policy["image_request_claimed"] = lambda *_: state == "claimed"
    result = {"tool_name": tool, "success": state != "failed"}
    assert policy["_should_continue_direct_tools"](runtime, anchor, [result]) == (state == "active")


@pytest.mark.parametrize("tool", ["reply", "send_emoji", "generate_image", "finish", "wait"])
def test_terminal_tools_do_not_grant_continuation(policy, tool):
    runtime = SimpleNamespace(session_id="group", _active_reply_request_ids={"1"},
                              _answered_msg_ids=set(), _has_pending_messages=lambda: False)
    anchor = SimpleNamespace(message_id="1", is_at=True)
    policy["image_request_claimed"] = lambda *_: False
    assert not policy["_should_continue_direct_tools"](runtime, anchor, [{"tool_name": tool, "success": True}])
