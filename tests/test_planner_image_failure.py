"""Planner 生图失败反馈链路的隔离集成回归测试（不连接 QQ、Docker 或 LLM）。"""

import ast
import runpy
import asyncio
import re
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[1]
ENGINE = ROOT / "src/plugins/nonebot_plugin_codex_chat/maibot_core/maisaka/reasoning_engine.py"


@pytest.fixture(autouse=True)
def isolated_receipts(monkeypatch):
    from src.plugins.nonebot_plugin_codex_chat.maibot_core.services.send_cooldown import _shared

    monkeypatch.setattr(_shared, "uncertain_targets", {})


class _Result:
    def __init__(self, tool_name, success, error_message="", metadata=None, structured_content=None):
        self.tool_name = tool_name
        self.success = success
        self.error_message = error_message
        self.metadata = metadata or {}
        self.structured_content = structured_content or {}

    def get_history_content(self):
        return self.error_message or ("执行成功" if self.success else "执行失败")


class _Registry:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.invocations = []

    async def list_tools(self, _context):
        return [SimpleNamespace(name=name) for name in ("generate_image", "reply", "finish", "no_action")]

    async def invoke(self, invocation, _context):
        self.invocations.append(invocation.tool_name)
        name, result = self.outcomes.pop(0)
        assert invocation.tool_name == name
        return result


def _call(name, msg_id="new"):
    return SimpleNamespace(func_name=name, args={"msg_id": msg_id}, call_id=f"call_{name}")


def _message(msg_id, *, session_id="session", age_seconds=0, direct=False):
    return SimpleNamespace(
        message_id=msg_id, session_id=session_id,
        timestamp=datetime.fromtimestamp(time.time() - age_seconds),
        is_at=direct, is_mentioned=direct,
        message_info=SimpleNamespace(additional_config={}),
    )


class _Sender:
    class DeliveryUncertainError(Exception):
        pass

    def __init__(self):
        self.calls = []
        self.error = None
        self.result = SimpleNamespace(message_id="sent")

    async def _send_to_target_with_message(self, **kwargs):
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return self.result


def _engine(outcomes):
    """执行真实的 _handle_tool_calls 和历史写回方法，隔离外部服务。"""
    from src.plugins.nonebot_plugin_codex_chat.maibot_core.bootstrap import bootstrap_src_alias
    bootstrap_src_alias()
    from src.maisaka.runtime import MaisakaHeartFlowChatting
    from src.maisaka.request_context import RequestScope
    from src.maisaka.reasoning_engine import MaisakaReasoningEngine, _can_yield_to_pending

    tree = ast.parse(ENGINE.read_text(encoding="utf-8"))
    cls = next(node for node in tree.body if isinstance(node, ast.ClassDef)
               and node.name == "MaisakaReasoningEngine")
    names = {"_handle_tool_calls", "_append_tool_execution_result", "_visible_delivery_succeeded",
             "_notify_pending_image_failures", "_notify_unanswered_direct_reply"}
    methods = [node for node in cls.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
               and node.name in names]
    assert len(methods) == len(names)
    for method in methods:
        method.decorator_list = []
    sender = _Sender()
    claimed = set()
    target_guard = runpy.run_path(str(ENGINE.with_name("reply_target_guard.py")))
    scope = {
        "_can_yield_to_pending": _can_yield_to_pending,
        "time": time, "datetime": datetime,
        "evaluate_runtime_target": target_guard["evaluate_runtime_target"],
        "is_active_direct_reply_target": target_guard["is_active_direct_reply_target"],
        "global_config": SimpleNamespace(chat=SimpleNamespace(reply_target_max_age_seconds=180)),
        "image_request_claimed": lambda _sid, msg_id: msg_id in claimed,
        "clear_image_clarification": lambda *_: None,
        "load_image_task": lambda *_: None,
        "update_image_task": lambda *_args, **_kwargs: None,
        "save_image_clarification": lambda *_args, **_kwargs: True,
        "pending_clarification_for_message": lambda *_: None,
        "_IMAGE_REQUEST_PATTERN": re.compile(r"画|绘制|生图"),
        "_unsubmitted_image_request_after_search": lambda runtime, msg, _now: (
            msg.message_id if runtime._active_web_search_queries
            and "画" in (getattr(msg, "processed_plain_text", "") or "") else None
        ),
        "clarification_user_id": lambda *_: "u1",
        "validate_image_request_authorization": lambda runtime, target, **kwargs: target is not None,
        "image_thread_for_message": lambda *_: None,
        "send_service": sender,
        "MessageSequence": lambda parts: SimpleNamespace(components=parts),
        "TextComponent": type("TextComponent", (SimpleNamespace,), {"__init__": lambda self, value: SimpleNamespace.__init__(self, text=value)}),
        "AtComponent": type("AtComponent", (), {}),
        "ToolExecutionResult": _Result, "ToolResultMessage": SimpleNamespace,
        "ToolCall": SimpleNamespace, "SessionMessage": SimpleNamespace, "Any": object,
        "VISIBLE_TOOL_NAMES": {"reply", "send_image", "send_emoji"},
        "HISTORY_SILENT_TOOL_NAMES": {"finish"},
        "TIMING_GATE_TOOL_NAMES": {"continue", "wait", "no_action"},
        "HISTORY_DEFERRED_TOOL_RESULT_NAMES": {"wait"},
        "all_send_results_confirmed": lambda _results: False,
        "logger": SimpleNamespace(info=lambda *_: None, warning=lambda *_: None,
                                  exception=lambda *_: None),
    }
    helper = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_requires_direct_reply")
    exec(compile(ast.Module(body=[helper, *methods], type_ignores=[]), str(ENGINE), "exec"), scope)

    class Engine:
        _pending_image_failure_ids = MaisakaReasoningEngine._pending_image_failure_ids
        _handle_tool_calls = scope["_handle_tool_calls"]
        _append_tool_execution_result = scope["_append_tool_execution_result"]
        _visible_delivery_succeeded = staticmethod(scope["_visible_delivery_succeeded"])
        _notify_pending_image_failures = scope["_notify_pending_image_failures"]
        _notify_unanswered_direct_reply = scope["_notify_unanswered_direct_reply"]
        _prepare_image_reply = MaisakaReasoningEngine._prepare_image_reply

        def _sync_image_tasks(self, _messages):
            # run_loop isolation: lifecycle state transitions are covered by test_image_task_state.
            return None

        def __init__(self):
            self.registry = _Registry(outcomes)
            self.pending_messages = []
            self.messages = {"new": _message("new")}
            self.message_cache = list(self.messages.values())
            self.sender = sender
            self.claimed = claimed
            self._runtime = MaisakaHeartFlowChatting.__new__(MaisakaHeartFlowChatting)
            self._runtime.__dict__.update(
                _tool_registry=self.registry, _chat_history=[], _answered_msg_ids=set(),
                requests=RequestScope("session"), session_id="session",
                chat_stream=SimpleNamespace(platform="onebot.v11"),
                log_prefix="[test]",
                _force_next_timing_continue=False, _force_next_timing_message_id="",
                is_action_tool_currently_available=lambda _: True,
                _update_stage_status=lambda *_, **__: None,
                find_source_message_by_id=lambda msg_id: self.messages.get(msg_id),
                message_cache=self.message_cache,
                _has_pending_messages=lambda: bool(self.pending_messages),
            )
            self._runtime.requests.start(self.messages["new"], self.message_cache)

        def _build_tool_execution_context(self, *_):
            return None

        def _build_tool_availability_context(self):
            return None

        def _build_tool_invocation(self, call, _thought):
            return SimpleNamespace(tool_name=call.func_name, arguments=dict(call.args), call_id=call.call_id)

        def _check_visible_target(self, invocation, _anchor):
            return invocation.arguments.get("msg_id", ""), object(), ""

        async def _store_tool_execution_record(self, *_):
            return None

        def _build_tool_result_history_content(self, _call, result):
            return result.get_history_content()

        def _append_tool_result_media_messages(self, *_):
            return None

        def _build_tool_result_summary(self, call, result):
            return f"{call.func_name}: {result.get_history_content()}"

        def _build_tool_monitor_result(self, *_args, **_kwargs):
            return {}

        def _remove_tool_call_from_history(self, *_):
            return None

        def _check_ocr_finish_guard_conditions(self, *_):
            return None

    return Engine()


async def _dispatch(engine, name):
    return await engine._handle_tool_calls([_call(name)], "生图请求", SimpleNamespace(message_id="new"))


async def _search(engine, query, *, drawing=True, category="general"):
    call = SimpleNamespace(
        func_name="web_search", args={"query": query, "category": category},
        call_id=f"search_{category}_{query}",
    )
    anchor = SimpleNamespace(
        message_id="new", processed_plain_text="帮我画一个角色" if drawing else "搜索资料"
    )
    return await engine._handle_tool_calls([call], "检索角色", anchor)


def test_duplicate_web_search_is_blocked_before_network_and_returns_actionable_result():
    engine = _engine([("web_search", _Result("web_search", True))])
    asyncio.run(_search(engine, "角色官方立绘"))
    assert engine.registry.invocations == ["web_search"]
    asyncio.run(_search(engine, "  角色官方立绘  "))
    assert engine.registry.invocations == ["web_search"]
    assert not engine._runtime._chat_history[-1].success
    assert "调用 reply" in engine._runtime._chat_history[-1].content


def test_image_search_budget_blocks_second_distinct_query_but_not_general_search():
    engine = _engine([
        ("web_search", _Result("web_search", True)),
        ("web_search", _Result("web_search", True)),
        ("web_search", _Result("web_search", True)),
    ])
    asyncio.run(_search(engine, "角色身份"))
    asyncio.run(_search(engine, "官方立绘"))
    asyncio.run(_search(engine, "换词继续搜"))
    assert engine.registry.invocations == ["web_search"]
    assert "一次检索" in engine._runtime._chat_history[-1].content
    asyncio.run(_search(engine, "其他话题", drawing=False))
    assert len(engine.registry.invocations) == 2


def test_unrelated_search_ignores_old_image_task_budget():
    engine = _engine([("web_search", _Result("web_search", True)) for _ in range(3)])
    engine._handle_tool_calls.__globals__["load_image_task"] = lambda *_: {
        "original_msg_id": "old", "status": "searching",
        "search_queries": ["general:旧关键词1", "general:旧关键词2"],
    }
    for query in ("新问题A", "新问题B", "新问题C"):
        asyncio.run(_search(engine, query, drawing=False))
    assert engine.registry.invocations == ["web_search"] * 3


def test_image_search_different_categories_still_share_one_attempt():
    engine = _engine([
        ("web_search", _Result("web_search", True)),
        ("web_search", _Result("web_search", True)),
    ])
    asyncio.run(_search(engine, "祀 官方资料", category="general"))
    asyncio.run(_search(engine, "祀 官方资料", category="images"))
    assert engine.registry.invocations == ["web_search"]


def test_unresolved_image_search_sends_clarification_once():
    engine = _engine([])
    asyncio.run(engine._notify_pending_image_failures(unresolved_search_msg_id="new"))
    assert len(engine.sender.calls) == 1
    assert "请提供一张参考图" in engine.sender.calls[0]["processed_plain_text"]
    assert engine._runtime._answered_msg_ids == {"new"}
    asyncio.run(engine._notify_pending_image_failures(unresolved_search_msg_id="new"))
    assert len(engine.sender.calls) == 1


def _failed_image():
    return _Result("generate_image", False, "参考图无效")


def test_image_failure_then_reply_records_error_and_sends_once():
    engine = _engine([
        ("generate_image", _failed_image()),
        ("reply", _Result("reply", True, structured_content={"success": True})),
    ])
    paused, _, _, _ = asyncio.run(_dispatch(engine, "generate_image"))
    assert not paused
    assert [(item.tool_name, item.success) for item in engine._runtime._chat_history] == [
        ("generate_image", False)]
    assert "参考图无效" in engine._runtime._chat_history[0].content
    paused, reason, _, _ = asyncio.run(_dispatch(engine, "reply"))
    assert paused and reason == "finish"
    assert engine.registry.invocations == ["generate_image", "reply"]
    assert engine._runtime._answered_msg_ids == {"new"}
    assert not engine.sender.calls


@pytest.mark.parametrize("terminal", ["finish", "no_action"])
def test_image_failure_then_terminal_action_notifies_once(terminal):
    engine = _engine([
        ("generate_image", _failed_image()),
        (terminal, _Result(terminal, True, metadata={"pause_execution": True})),
    ])
    assert not asyncio.run(_dispatch(engine, "generate_image"))[0]
    paused, reason, _, _ = asyncio.run(_dispatch(engine, terminal))
    assert paused and reason == terminal
    assert engine.registry.invocations == ["generate_image", terminal]
    assert not engine.sender.calls  # 退出循环前不得提前发送
    assert any(item.tool_name == "generate_image" and not item.success
               for item in engine._runtime._chat_history)
    asyncio.run(engine._notify_pending_image_failures())
    assert engine._runtime._answered_msg_ids == {"new"}
    assert len(engine.sender.calls) == 1
    assert engine.sender.calls[0]["reply_message"] is engine.messages["new"]


def test_image_failure_at_last_round_notifies_once():
    source = ENGINE.read_text(encoding="utf-8")
    runtime = (ROOT / "src/plugins/nonebot_plugin_codex_chat/maibot_core/maisaka/runtime.py").read_text(encoding="utf-8")
    max_rounds = next(node.value.value for node in ast.parse(runtime).body
                      if isinstance(node, ast.Assign) and any(
                          isinstance(target, ast.Name) and target.id == "MAX_INTERNAL_ROUNDS"
                          for target in node.targets))
    assert max_rounds == 10
    assert "while round_index < self._runtime._max_internal_rounds:" in source
    assert 'cycle_end_reason = "max_rounds"' in source
    assert '"empty_planner_response", "max_rounds",' in source
    engine = _engine([("generate_image", _failed_image())])
    round_index = max_rounds - 1
    paused, _, _, _ = asyncio.run(_dispatch(engine, "generate_image"))
    assert not paused and round_index + 1 == max_rounds
    assert engine.registry.invocations == ["generate_image"]
    asyncio.run(engine._notify_pending_image_failures())  # 对应循环退出时的 max_rounds 分支
    assert engine._runtime._answered_msg_ids == {"new"}
    assert len(engine.sender.calls) == 1


def test_failed_parameters_then_corrected_image_job_pauses_without_reply():
    engine = _engine([
        ("generate_image", _failed_image()),
        ("generate_image", _Result("generate_image", True, metadata={"pause_execution": True})),
    ])
    assert not asyncio.run(_dispatch(engine, "generate_image"))[0]
    paused, reason, _, _ = asyncio.run(_dispatch(engine, "generate_image"))
    assert paused and reason == "generate_image"
    assert engine.registry.invocations == ["generate_image", "generate_image"]
    assert not engine._pending_image_failure_ids
    asyncio.run(engine._notify_pending_image_failures())
    assert not engine._runtime._answered_msg_ids
    assert not engine.sender.calls


def test_successful_image_submission_skips_following_reply_in_same_batch():
    engine = _engine([
        ("generate_image", _Result("generate_image", True, metadata={"pause_execution": True})),
    ])
    calls = [_call("generate_image"), _call("reply")]
    paused, reason, _, _ = asyncio.run(engine._handle_tool_calls(
        calls, "生图请求", SimpleNamespace(message_id="new"),
    ))
    assert paused and reason == "generate_image"
    assert engine.registry.invocations == ["generate_image"]
    assert not engine._runtime._answered_msg_ids


def test_reply_after_confirmed_reply_is_blocked_by_answered_ids():
    engine = _engine([("reply", _Result("reply", True, structured_content={"success": True}))])
    assert asyncio.run(_dispatch(engine, "reply"))[0]
    paused, reason, _, _ = asyncio.run(_dispatch(engine, "reply"))
    assert paused and reason == "finish"
    assert engine.registry.invocations == ["reply"]


@pytest.mark.parametrize("case", [
    "inactive", "answered", "claimed", "wrong_platform", "missing",
    "cross_session", "expired", "superseded",
])
def test_image_failure_notice_rejects_invalid_target_or_existing_delivery(case):
    engine = _engine([("generate_image", _failed_image())])
    assert not asyncio.run(_dispatch(engine, "generate_image"))[0]
    target = engine.messages["new"]
    if case == "inactive":
        engine._runtime._active_reply_request_ids.clear()
    elif case == "answered":
        engine._runtime._answered_msg_ids.add("new")
    elif case == "claimed":
        engine.claimed.add("new")
    elif case == "wrong_platform":
        engine._runtime.chat_stream.platform = "cli"
    elif case == "missing":
        engine.messages.pop("new")
    elif case == "cross_session":
        target.session_id = "other"
    elif case == "expired":
        target.timestamp = datetime.fromtimestamp(time.time() - 3600)
    elif case == "superseded":
        target.timestamp = datetime.fromtimestamp(time.time() - 2)
        engine.message_cache.append(_message("later"))
    asyncio.run(engine._notify_pending_image_failures())
    assert not engine.sender.calls
    assert not engine._pending_image_failure_ids


def test_expired_active_direct_target_allows_failure_notice():
    engine = _engine([("generate_image", _failed_image())])
    engine.messages["new"] = _message("new", age_seconds=3600, direct=True)
    engine.message_cache[:] = [engine.messages["new"]]
    rt = engine._runtime
    rt.requests.finish(rt.current_request)
    rt.requests.start(engine.messages["new"], engine.message_cache)
    assert rt.current_request.request_kind == "Direct"
    asyncio.run(_dispatch(engine, "generate_image"))
    asyncio.run(engine._notify_pending_image_failures())
    assert len(engine.sender.calls) == 1
    assert engine._runtime._answered_msg_ids == {"new"}


@pytest.mark.parametrize("mode", ["failed", "uncertain", "exception"])
def test_image_failure_notice_never_retries_on_send_failure(mode):
    engine = _engine([("generate_image", _failed_image())])
    asyncio.run(_dispatch(engine, "generate_image"))
    if mode == "failed":
        engine.sender.result = None
    elif mode == "uncertain":
        engine.sender.error = engine.sender.DeliveryUncertainError()
    else:
        engine.sender.error = RuntimeError("send failed")
    asyncio.run(engine._notify_pending_image_failures())
    asyncio.run(engine._notify_pending_image_failures())
    assert len(engine.sender.calls) == 1
    assert not engine._runtime._answered_msg_ids
    assert not engine._pending_image_failure_ids


def test_two_image_failures_only_notify_their_own_active_targets():
    engine = _engine([
        ("generate_image", _failed_image()),
        ("generate_image", _failed_image()),
    ])
    engine.messages["new"].is_at = True
    engine.messages["other"] = _message("other", direct=True)
    engine._runtime._active_reply_request_ids.add("other")
    engine.message_cache[:] = [engine.messages["new"], engine.messages["other"]]
    calls = [_call("generate_image", "new"), _call("generate_image", "other")]
    assert not asyncio.run(engine._handle_tool_calls(
        calls, "生图请求", SimpleNamespace(message_id="new"),
    ))[0]
    asyncio.run(engine._notify_pending_image_failures())
    assert len(engine.sender.calls) == 2
    assert {call["reply_message"].message_id for call in engine.sender.calls} == {"new", "other"}
    assert engine._runtime._answered_msg_ids == {"new", "other"}


def test_timing_gate_no_action_uses_same_failure_notice():
    source = ENGINE.read_text(encoding="utf-8")
    assert 'cycle_end_detail = "Timing Gate 选择 no_action，本轮不会进入 Planner。"' in source
    assert '"finish", "tool_pause:no_action", "timing_no_action",' in source



def test_image_failure_notice_skips_uningested_new_message():
    engine = _engine([("generate_image", _failed_image())])
    asyncio.run(_dispatch(engine, "generate_image"))
    engine.pending_messages.append(_message("later"))
    asyncio.run(engine._notify_pending_image_failures())
    assert not engine.sender.calls
    assert not engine._pending_image_failure_ids


def test_image_failure_notice_rechecks_pending_after_target_guard():
    engine = _engine([("generate_image", _failed_image())])
    asyncio.run(_dispatch(engine, "generate_image"))
    scope = engine._notify_pending_image_failures.__globals__
    original_guard = scope["evaluate_runtime_target"]

    def guard_with_new_message(*args):
        engine.pending_messages.append(_message("later"))
        return original_guard(*args)

    scope["evaluate_runtime_target"] = guard_with_new_message
    asyncio.run(engine._notify_pending_image_failures())
    assert not engine.sender.calls
    assert not engine._pending_image_failure_ids


class _PlannerAbort(Exception):
    pass


def _loop_engine(outcomes, planner_steps, *, max_rounds=10):
    """真实执行 run_loop 的正常结束和异常分支；仅替换外部依赖。"""
    engine = _engine(outcomes)
    from src.maisaka.request_context import RequestState
    from src.maisaka.request_router import Router
    from src.maisaka.reasoning_engine import _can_yield_to_pending
    engine._runtime.requests.finish(engine._runtime.current_request)
    tree = ast.parse(ENGINE.read_text(encoding="utf-8"))
    cls = next(node for node in tree.body if isinstance(node, ast.ClassDef)
               and node.name == "MaisakaReasoningEngine")
    method = next(node for node in cls.body if isinstance(node, ast.AsyncFunctionDef)
                  and node.name == "run_loop")
    method.decorator_list = []

    async def noop(*_args, **_kwargs):
        return None

    scope = {
        "asyncio": asyncio, "time": time, "datetime": datetime,
        "traceback": __import__("traceback"),
        "logger": SimpleNamespace(
            info=lambda *_: None, warning=lambda *_: None, debug=lambda *_: None,
            error=lambda *_: None, exception=lambda *_: None,
        ),
        "RequestState": RequestState,
        "Router": Router, "_can_yield_to_pending": _can_yield_to_pending,
        "TIMING_GATE_TOOL_NAMES": {"continue", "wait", "no_action"},
        "_only_existing_image_jobs": lambda *_: False,
        "is_active_direct_reply_target": runpy.run_path(str(ENGINE.with_name("reply_target_guard.py")))["is_active_direct_reply_target"],
        "image_request_claimed": lambda *_: False,
        "VISIBLE_TOOL_NAMES": {"reply", "send_image", "send_emoji"},
        "_IMAGE_REQUEST_PATTERN": re.compile(r"画|绘制|生图"),
        "get_image_job_status": lambda *_: None,
        "pending_clarification_for_message": lambda *_: None,
        "load_image_task": lambda *_: None,
        "clarification_user_id": lambda *_: "u1",
        "_unsubmitted_image_request_after_search": lambda *_: None,
        "emit_cycle_start": noop, "emit_cycle_end": noop,
        "emit_planner_finalized": noop, "emit_timing_gate_result": noop,
        "resolve_enable_visual_planner": lambda: True,
        "ReqAbortException": _PlannerAbort,
        "RespNotOkException": type("_ResponseError", (Exception,), {}),
        "ChatResponse": lambda **kw: SimpleNamespace(prompt_html_uri=None, **kw),
        "AssistantMessage": lambda **kw: SimpleNamespace(**kw),
    }
    scope["_requires_direct_reply"] = engine._notify_unanswered_direct_reply.__globals__["_requires_direct_reply"]
    helper = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_should_continue_direct_tools")
    scope.update(Any=object, SessionMessage=object)
    exec(compile(ast.Module(body=[helper], type_ignores=[]), str(ENGINE), "exec"), scope)
    scope["_extract_planner_tool_calls_json"] = lambda text: [] if text == '{"tool_calls":[]}' else None
    scope["_parse_planner_fallback_text_tool_calls"] = lambda *_: []
    exec(compile(ast.Module(body=[method], type_ignores=[]), str(ENGINE), "exec"), scope)
    type(engine).run_loop = scope["run_loop"]

    async def ingest(_messages):
        return None

    async def refresh():
        return 0

    async def tools():
        return ([{"name": name} for name in ("generate_image", "finish", "no_action")], "")

    async def injected(**_kwargs):
        return []

    steps = iter(planner_steps)

    async def planner(**_kwargs):
        step = next(steps)
        if isinstance(step, BaseException):
            raise step
        content = step if step in ('{"tool_calls":[]}', "invalid output") else ""
        calls = [] if step == "empty" or content else [_call(step)]
        return SimpleNamespace(
            content=content, tool_calls=calls, raw_message=SimpleNamespace(content=content),
            request_messages=[], selected_history_count=0, tool_count=3,
            prompt_tokens=0, completion_tokens=0, total_tokens=0,
            model_name="fake", prompt_section=None, prompt_html_uri=None,
        )

    async def end_cycle(_cycle):
        engine.cycle_count += 1
        if engine.cycle_count >= len(planner_steps):
            engine._runtime._running = False
        return SimpleNamespace(time_records={})

    engine.cycle_count = 0
    engine.pending_messages[:] = [engine.messages["new"]]
    runtime = engine._runtime
    runtime._running = True
    runtime._STATE_RUNNING, runtime._STATE_STOP, runtime._STATE_WAIT = "running", "stop", "wait"
    runtime._agent_state = runtime._STATE_RUNNING
    runtime._max_internal_rounds = max_rounds
    runtime._internal_turn_queue = asyncio.Queue()
    runtime._internal_turn_queue.put_nowait("message")
    runtime._is_reply_frequency_silent = lambda: False
    runtime._collect_pending_messages = lambda: [
        engine.pending_messages.pop(0) for _ in range(len(engine.pending_messages))
    ]
    runtime._wait_for_message_quiet_period = noop
    runtime._wait_for_timing_gate_non_continue_cooldown = noop
    runtime._log_cycle_started = lambda *_: None
    runtime._render_context_usage_panel = lambda **_: None
    runtime._consume_force_next_timing_continue_reason = lambda: None
    runtime._log_internal_loop_cancelled = lambda: None
    engine._drain_ready_turn_triggers = lambda _: (True, False, False, False)
    runtime._schedule_image_resume = lambda: None
    runtime._schedule_message_turn = lambda: runtime._internal_turn_queue.put_nowait("message") if engine.pending_messages else None

    async def chat_loop_step(history, **kwargs):
        return await engine._run_interruptible_planner(**kwargs)

    runtime._chat_loop_service = SimpleNamespace(chat_loop_step=chat_loop_step)
    engine._is_independent_timing_gate_enabled = lambda: False
    engine._ingest_messages = ingest
    engine._refresh_chat_history_visual_placeholders = refresh
    engine._build_action_tool_definitions = tools
    engine._build_planner_injected_user_messages = injected
    engine._run_interruptible_planner = planner
    engine._should_replace_reasoning = lambda _: False
    engine._should_retry_planner_after_interrupt = lambda **_: False
    engine._start_cycle = lambda: SimpleNamespace(cycle_id="test", time_records={})
    engine._end_cycle = end_cycle
    return engine


def _image_loop(tmp_path, monkeypatch, steps, outcomes):
    from src.maisaka import image_threads as store, reasoning_engine as core
    from src.maisaka.request_router import Router
    from src.maisaka.runtime import MaisakaHeartFlowChatting as RT

    monkeypatch.setattr(store, "_DB", tmp_path / "thread.sqlite")
    monkeypatch.setattr(core, "load_image_task", lambda *_: None)
    engine = _loop_engine(outcomes, steps, max_rounds=1)
    rt = engine._runtime
    rt._last_processed_index = 0
    rt._deferred_message_turn_task = None
    for name in ("_has_pending_messages", "_collect_pending_messages", "_schedule_message_turn"):
        setattr(rt, name, getattr(RT, name).__get__(rt))
    engine.run_loop.__globals__["image_thread_for_message"] = store.thread_for_message
    engine._sync_image_tasks = core.MaisakaReasoningEngine._sync_image_tasks.__get__(engine)
    router = Router(rt.requests, core._IMAGE_REQUEST_PATTERN, rt, core._IMAGE_NEW_REQUEST_PATTERN)
    root = engine.messages["root"] = _message("root", direct=True)
    root.message_info.additional_config = {"at_bot": True}
    tid = store.create_thread("session", "u", "root")["id"]
    question = store.record_question(tid, "session", "u", ["q"], "画猫", "颜色？")
    rt.message_cache.clear()

    def enqueue(mid, text):
        msg = engine.messages[mid] = _message(mid)
        msg.message_info.user_info = SimpleNamespace(user_id="u")
        msg.processed_plain_text = text
        msg.raw_message = SimpleNamespace(components=[type("ReplyComponent", (), {"target_message_id": "q"})()])
        rt.message_cache.append(msg)
        assert router.enqueue(msg)
        assert rt.requests.pending[mid].image_thread_id == tid

    return engine, router, enqueue, tid, question


@pytest.mark.parametrize("arrival", ["single", "queued", "during_planner", "late_receipt"])
def test_real_loop_uses_latest_authorized_image_reply(tmp_path, monkeypatch, arrival):
    from src.maisaka import image_threads as store, reasoning_engine as core

    finish = ("finish", _Result("finish", True, metadata={"pause_execution": True}))
    steps = ["finish"] * (2 if arrival == "during_planner" else 1)
    outcomes = [finish]
    if arrival == "late_receipt":
        steps.insert(0, "reply")
        outcomes.insert(0, ("reply", _Result(
            "reply", True, metadata={"pause_execution": True, "sent_message_ids": ["new-q"]},
            structured_content={"success": True, "reply_text": "尺寸？"},
        )))
    engine, _, enqueue, tid, question = _image_loop(tmp_path, monkeypatch, steps, outcomes)
    rt = engine._runtime
    if arrival == "late_receipt":
        receipts = []

        def record(*args, **kwargs):
            saved = store.record_question(*args, **kwargs)
            receipts.append((kwargs, saved))
            return saved

        engine._handle_tool_calls.__globals__.update(
            record_image_thread_question=record, clarification_user_id=core.clarification_user_id,
            image_thread_for_message=core.image_thread_for_message,
        )
        engine._check_visible_target = core.MaisakaReasoningEngine._check_visible_target.__get__(engine)

        async def after_send(invocation, *_):
            if invocation.tool_name == "reply":
                enqueue("two", "横向")

        engine._store_tool_execution_record = after_send
    enqueue("one", "蓝色")
    if arrival == "queued":
        enqueue("two", "横向")
    planned = []
    planner = engine._run_interruptible_planner

    async def plan(**kwargs):
        planned.append(rt.current_request.source_message_id)
        if arrival == "during_planner" and planned == ["one"]:
            enqueue("two", "横向")
        assert store.expire_due_threads(now=question["deadline"] + 1) == []
        response = await planner(**kwargs)
        if arrival == "late_receipt" and planned == ["one"]:
            response.tool_calls[0].args = {"msg_id": "one", "image_clarification": True}
        return response

    engine._run_interruptible_planner = plan
    async def run():
        await asyncio.wait_for(engine.run_loop(), 2)
    asyncio.run(run())
    if arrival == "late_receipt":
        assert receipts == [({"expected_version": question["version"] + 1, "source_id": "one"}, None)]
        assert store.thread_for_message("session", "two")["latest_reply"] == "two"
        assert store.thread_for_message("session", "new-q") is None
        assert store.get_thread(tid)["status"] == "planning"
    assert planned == {"single": ["one"], "queued": ["two"]}.get(arrival, ["one", "two"])
    assert store.thread_context(tid)["supplements"] == (["蓝色"] if arrival == "single" else ["蓝色", "横向"])
    assert not rt.requests.pending and not rt.requests._active
    assert store.timeout_notice_status(tid) is None


@pytest.mark.parametrize("mode", ["recover", "locked", "uncertain", "missing", "permanent"])
def test_enqueued_image_read_failure_is_bounded(tmp_path, monkeypatch, mode):
    import sqlite3
    from src.maisaka import image_threads as store, reasoning_engine as core

    finish = ("finish", _Result("finish", True, metadata={"pause_execution": True}))
    engine, router, enqueue, tid, _ = _image_loop(tmp_path, monkeypatch, ["finish"], [finish])
    rt = engine._runtime
    enqueue("one", "蓝色")
    first = rt.requests.pending["one"]
    if mode != "recover":
        later = engine.messages["later"] = _message("later", direct=True)
        later.processed_plain_text = "hello"
        rt.message_cache.append(later)
        assert router.enqueue(later)
    if mode == "uncertain":
        engine.sender.error = _Sender.DeliveryUncertainError()
    reads = []
    original = core._read_image_thread

    def read(session, mid):
        reads.append(mid)
        if mode == "missing":
            return None
        if mode == "permanent":
            raise sqlite3.OperationalError("disk I/O error")
        if mode == "recover" and len(reads) < 3:
            raise sqlite3.OperationalError("database is locked")
        return original(session, mid)

    monkeypatch.setattr(core, "_read_image_thread", read)
    planned = []
    planner = engine._run_interruptible_planner

    async def plan(**kwargs):
        planned.append(rt.current_request.source_message_id)
        return await planner(**kwargs)

    engine._run_interruptible_planner = plan
    db = sqlite3.connect(store._DB)
    try:
        if mode in ("locked", "uncertain"):
            db.execute("BEGIN EXCLUSIVE")
        asyncio.run(asyncio.wait_for(engine.run_loop(), 4))
    finally:
        db.close()
    assert reads == ["one"] * (1 if mode in ("missing", "permanent") else 3)
    assert planned == (["one"] if mode == "recover" else ["later"])
    notices = [c for c in engine.sender.calls if c["reply_message"].message_id == "one"]
    if mode in ("recover", "missing"):
        assert not notices
    else:
        assert len(notices) == 1 and "没有提交绘图" in notices[0]["processed_plain_text"]
    assert first.state.value == {"uncertain": "DELIVERY_UNKNOWN", "missing": "CANCELLED",
                                 "recover": "COMPLETED"}.get(mode, "FAILED")
    assert first.image_snapshot is None
    assert not rt.requests.pending and not rt.requests._active
    assert store.get_thread(tid)["job_id"] is None


@pytest.mark.parametrize("failure", ["none", "planner", "ingest", "prefix"])
def test_real_loop_dispatches_two_mentions_even_after_planner_error(failure):
    fail_first = failure in {"planner", "ingest"}
    from src.maisaka.request_router import Router
    from src.maisaka.request_context import RequestState
    from src.maisaka.runtime import MaisakaHeartFlowChatting

    finish = ("finish", _Result("finish", True, metadata={"pause_execution": True}))
    steps = [RuntimeError("first failed") if failure == "planner" else "finish", "finish"]
    engine = _loop_engine([finish, finish], steps[1:] if failure == "ingest" else steps, max_rounds=1)
    if failure in {"ingest", "prefix"}:
        async def ingest(batch):
            broken = "new" if failure == "ingest" else "prefix"
            if any(item.message_id == broken for item in batch):
                raise RuntimeError("history unavailable")
        engine._ingest_messages = ingest
    rt = engine._runtime
    first = engine.messages["new"]
    first.is_at = True
    first.processed_plain_text = "first"
    second = engine.messages["next"] = _message("next", direct=True)
    second.processed_plain_text = "second"
    rt.message_cache.append(second)
    rt._last_processed_index = 0
    rt._deferred_message_turn_task = None
    rt._has_pending_messages = MaisakaHeartFlowChatting._has_pending_messages.__get__(rt)
    rt._collect_pending_messages = MaisakaHeartFlowChatting._collect_pending_messages.__get__(rt)
    rt._schedule_message_turn = MaisakaHeartFlowChatting._schedule_message_turn.__get__(rt)
    router = Router(rt.requests, re.compile("画"))
    if failure == "prefix":
        prefix = _message("prefix")
        rt.message_cache.insert(0, prefix)
        assert router.enqueue(prefix)
    assert router.enqueue(first) and router.enqueue(second)
    left, right = rt.requests.pending.values()
    engine._is_independent_timing_gate_enabled = lambda: True

    async def run():
        await asyncio.wait_for(engine.run_loop(), timeout=2)

    asyncio.run(run())
    assert engine.cycle_count == (1 if failure == "ingest" else 2)
    if failure == "ingest":
        assert left.state == RequestState.CANCELLED
    else:
        assert left.state == (RequestState.FAILED if fail_first else RequestState.COMPLETED)
    assert right.state == RequestState.COMPLETED
    assert not rt.requests.pending and not rt.requests._active
    ids = [call["reply_message"].message_id for call in engine.sender.calls]
    assert ids == (["next"] if fail_first else ["new", "next"])


@pytest.mark.parametrize("terminal", ["empty", "finish", "no_action"])
def test_real_run_loop_image_failure_normal_exit_notifies_once(terminal):
    outcomes = [("generate_image", _failed_image())]
    if terminal != "empty":
        outcomes.append((terminal, _Result(terminal, True, metadata={"pause_execution": True})))
    engine = _loop_engine(outcomes, ["generate_image", terminal])
    asyncio.run(engine.run_loop())
    assert engine.cycle_count == 2
    assert len(engine.sender.calls) == 1
    assert engine._runtime._answered_msg_ids == {"new"}
    assert not engine._pending_image_failure_ids


def test_real_run_loop_image_failure_max_rounds_notifies_once():
    engine = _loop_engine(
        [("generate_image", _failed_image()) for _ in range(10)],
        ["generate_image"] * 10, max_rounds=10,
    )
    asyncio.run(engine.run_loop())
    assert engine.cycle_count == 10
    assert len(engine.sender.calls) == 1
    assert engine._runtime._answered_msg_ids == {"new"}


def test_real_run_loop_repeated_image_search_ends_with_one_visible_question():
    engine = _loop_engine([
        ("web_search", _Result("web_search", True)),
        ("finish", _Result("finish", True, metadata={"pause_execution": True})),
    ], ["web_search", "web_search", "finish"], max_rounds=3)
    engine.messages["new"].processed_plain_text = "帮我画祀"
    original_invocation = engine._build_tool_invocation

    def build_invocation(call, thought):
        invocation = original_invocation(call, thought)
        if call.func_name == "web_search":
            invocation.arguments = {"query": "祀 官方立绘"}
        return invocation

    engine._build_tool_invocation = build_invocation
    engine.run_loop.__globals__["_unsubmitted_image_request_after_search"] = (
        lambda runtime, anchor, _now: anchor.message_id
        if runtime._active_web_search_queries else None
    )
    asyncio.run(engine.run_loop())
    assert engine.registry.invocations == ["web_search", "finish"]
    assert len(engine.sender.calls) == 1
    assert "参考图" in engine.sender.calls[0]["processed_plain_text"]
    assert engine._runtime._answered_msg_ids == {"new"}


@pytest.mark.parametrize("interrupted", [False, True])
def test_new_message_preserves_old_direct_image_failure(interrupted):
    steps = ["generate_image", _PlannerAbort("new message"), "finish"] if interrupted else ["generate_image", "finish"]
    engine = _loop_engine([
        ("generate_image", _failed_image()),
        ("finish", _Result("finish", True, metadata={"pause_execution": True})),
    ], steps)
    engine.messages["new"].is_at = engine.messages["new"].is_mentioned = True
    later = _message("later")
    engine.messages["later"] = later
    engine.message_cache.append(later)
    if interrupted:
        engine._should_retry_planner_after_interrupt = lambda **_: True
    method = "_run_interruptible_planner" if interrupted else "_end_cycle"
    original = getattr(engine, method)
    async def inject_new_message(*args, **kwargs):
        if interrupted and engine.cycle_count == 1:
            engine.pending_messages.append(later)
        result = await original(*args, **kwargs)
        if not interrupted and engine.cycle_count == 1:
            engine.pending_messages.append(later)
        return result
    setattr(engine, method, inject_new_message)
    asyncio.run(engine.run_loop())
    assert len(engine.sender.calls) == 1
    assert engine.sender.calls[0]["reply_message"].message_id == "new"
    assert engine.pending_messages == [later]
    assert not engine._pending_image_failure_ids


def test_unrelated_chat_does_not_inherit_old_image_task_notice():
    engine = _loop_engine([
        ("finish", _Result("finish", True, metadata={"pause_execution": True})),
    ], ["finish"])
    engine.messages["new"].processed_plain_text = "羽毛笔 嘿嘿"
    engine.run_loop.__globals__["load_image_task"] = lambda *_: {
        "status": "searching", "original_msg_id": "old-drawing-request",
    }
    asyncio.run(engine.run_loop())
    assert not engine.sender.calls
    assert not engine._runtime._answered_msg_ids


def test_real_run_loop_wait_defers_image_failure_notice():
    engine = _loop_engine(
        [
            ("generate_image", _failed_image()),
            ("wait", _Result("wait", True, metadata={"pause_execution": True})),
        ],
        ["generate_image", "wait"],
    )
    asyncio.run(engine.run_loop())
    assert engine.cycle_count == 2
    assert not engine.sender.calls


def test_real_run_loop_skips_failure_notice_if_new_message_arrives_at_exit():
    engine = _loop_engine(
        [("generate_image", _failed_image())],
        ["generate_image", "empty"],
    )
    original_end_cycle = engine._end_cycle

    async def end_with_new_message(cycle):
        result = await original_end_cycle(cycle)
        if engine.cycle_count == 2:
            engine.pending_messages.append(_message("later"))
        return result

    engine._end_cycle = end_with_new_message
    asyncio.run(engine.run_loop())
    assert engine.cycle_count == 2
    assert not engine.sender.calls
    assert not engine._pending_image_failure_ids


@pytest.mark.parametrize("failure", ["interrupted", "exception", "cancelled"])
def test_real_run_loop_does_not_notify_on_interruption_or_error(failure):
    error = {
        "interrupted": _PlannerAbort("new message"),
        "exception": RuntimeError("planner failed"),
        "cancelled": asyncio.CancelledError(),
    }[failure]
    engine = _loop_engine(
        [("generate_image", _failed_image())],
        ["generate_image", error],
    )
    if failure == "interrupted":
        asyncio.run(engine.run_loop())
    else:
        with pytest.raises((RuntimeError, asyncio.CancelledError)):
            asyncio.run(engine.run_loop())
    assert engine.cycle_count == 2
    assert not engine.sender.calls
    assert not engine._pending_image_failure_ids


def test_claimed_image_reply_is_suppressed_not_counted_as_delivery():
    reply_source = (ROOT / "src/plugins/nonebot_plugin_codex_chat/maibot_core/maisaka/builtin_tool/reply.py").read_text(encoding="utf-8")
    assert "image_request_claimed(tool_ctx.runtime.session_id, target_message_id)" in reply_source
    assert '"suppressed": True' in reply_source
    engine = _engine([("reply", _Result("reply", True, structured_content={
        "suppressed": True, "reason": "image_job_claimed"}))])
    paused, _, _, _ = asyncio.run(_dispatch(engine, "reply"))
    assert not paused
    assert not engine._runtime._answered_msg_ids
    assert engine.registry.invocations == ["reply"]


def test_real_run_loop_resume_uses_original_request_not_new_chat():
    engine = _loop_engine(
        [("finish", _Result("finish", True, metadata={"pause_execution": True}))],
        ["finish"],
    )
    original = engine.messages["new"]
    engine.pending_messages.clear()
    runtime = engine._runtime
    runtime._internal_turn_queue = asyncio.Queue()
    runtime._internal_turn_queue.put_nowait("image_resume")
    runtime._image_resume_candidate = lambda: original
    runtime._pending_wait_tool_call_id = None
    runtime._has_pending_messages = lambda: False
    engine._drain_ready_turn_triggers = lambda _: (False, False, False, True)
    claims = []
    engine.run_loop.__globals__["claim_image_resume"] = lambda session, uid, msg: (claims.append((session, uid, msg)) or True)
    asyncio.run(engine.run_loop())
    assert engine.cycle_count == 1
    assert len(claims) == 1 and claims[0][-1] == original.message_id
    assert not engine.sender.calls


def test_real_run_loop_refuses_repeated_resume_claim():
    engine = _loop_engine([], [])
    engine.pending_messages.clear()
    runtime = engine._runtime
    runtime._internal_turn_queue = asyncio.Queue()
    runtime._internal_turn_queue.put_nowait("image_resume")
    runtime._image_resume_candidate = lambda: engine.messages["new"]
    runtime._has_pending_messages = lambda: False
    engine._drain_ready_turn_triggers = lambda _: (False, False, False, True)
    engine.run_loop.__globals__["claim_image_resume"] = lambda *_: False
    async def stop_after_claim(*_):
        runtime._running = False
    runtime._internal_turn_queue.get = stop_after_claim
    asyncio.run(engine.run_loop())
    assert engine.cycle_count == 0
    assert not engine.sender.calls

def _gate_under_test(original_id="original", clarification=False):
    from typing import Any, Literal, Optional
    cls = next(n for n in ast.parse(ENGINE.read_text(encoding="utf-8")).body
               if isinstance(n, ast.ClassDef) and n.name == "MaisakaReasoningEngine")
    fn = next(n for n in cls.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "_run_timing_gate")
    scope = {
        "Any": Any, "Literal": Literal, "Optional": Optional, "SessionMessage": object,
        "ChatResponse": object, "ToolCall": object, "TIMING_GATE_MAX_ATTEMPTS": 3,
        "get_timing_tools": lambda *_: [{"name": n} for n in ("continue", "no_action", "wait")],
        "_build_timing_gate_tool_call": lambda n: SimpleNamespace(func_name=n),
        "pending_clarification_for_message": lambda *_: {"original_msg_id": original_id} if clarification else None,
        "_unsubmitted_image_request_after_search": lambda *_: None,
        "load_image_task": lambda *_: {"original_msg_id": original_id, "status": "searching"},
        "clarification_user_id": lambda *_: "u1", "time": time,
        "validate_image_request_authorization": lambda runtime, target, **kwargs: bool(getattr(target, "is_at", False)),
        "image_thread_for_message": lambda *_: None,
        "logger": SimpleNamespace(info=lambda *_: None, warning=lambda *_: None),
    }
    exec(compile(ast.Module(body=[fn], type_ignores=[]), str(ENGINE), "exec"), scope)
    class Gate:
        _run_timing_gate = scope["_run_timing_gate"]
        def __init__(self):
            self._image_gate_override_count = 0
            self._runtime = SimpleNamespace(_force_next_timing_continue=False,
                _active_reply_request_ids={"ordinary", "original"}, session_id="session",
                log_prefix="[test]", _chat_history=[])
        def _build_tool_availability_context(self): return None
        def _build_timing_gate_system_prompt(self): return ""
        async def _run_timing_gate_sub_agent(self, **_):
            return SimpleNamespace(tool_calls=[SimpleNamespace(func_name="no_action")], content="")
        async def _invoke_tool_call(self, call, *_args, **_kwargs):
            return SimpleNamespace(tool_name=call.func_name), SimpleNamespace(metadata={"timing_action": call.func_name}), None
        def _build_tool_result_summary(self, *_): return "ok"
        def _build_tool_monitor_result(self, *_args, **_kwargs): return {}
        def _append_timing_gate_execution_result(self, *_): return None
    return Gate()


def test_timing_gate_unrelated_chat_does_not_force_old_image():
    gate = _gate_under_test()
    msg = SimpleNamespace(message_id="ordinary", is_at=False, is_mentioned=False)
    assert asyncio.run(gate._run_timing_gate(msg))[0] == "no_action"
    assert gate._image_gate_override_count == 0


def test_timing_gate_original_image_override_once():
    gate = _gate_under_test()
    msg = SimpleNamespace(message_id="original", is_at=True, is_mentioned=True)
    assert asyncio.run(gate._run_timing_gate(msg))[0] == "continue"
    assert asyncio.run(gate._run_timing_gate(msg))[0] == "no_action"
    assert gate._image_gate_override_count == 1


def test_timing_gate_unrelated_clarification_does_not_force():
    gate = _gate_under_test(clarification=True)
    msg = SimpleNamespace(message_id="ordinary", is_at=False, is_mentioned=False)
    assert asyncio.run(gate._run_timing_gate(msg))[0] == "no_action"


def test_delivery_uncertain_job_never_restarts_planner():
    from typing import Any
    fn = next(n for n in ast.parse(ENGINE.read_text(encoding="utf-8")).body
              if isinstance(n, ast.FunctionDef) and n.name == "_only_existing_image_jobs")
    scope = {"Any": Any, "SessionMessage": object}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), str(ENGINE), "exec"), scope)
    messages = [SimpleNamespace(message_id="original")]
    lookup = lambda _session, _msg: {"status": "delivery_uncertain"}
    assert scope["_only_existing_image_jobs"]("session", messages, lookup)


def test_search_helper_rejects_old_image_on_unrelated_chat():
    from typing import Any
    fn = next(n for n in ast.parse(ENGINE.read_text(encoding="utf-8")).body
              if isinstance(n, ast.FunctionDef) and n.name == "_unsubmitted_image_request_after_search")
    class Text:
        def __init__(self, text): self.text = text
    scope = {
        "Any": Any, "SessionMessage": object, "TextComponent": Text,
        "load_image_task": lambda *_: {"original_msg_id": "original", "status": "searching", "job_id": ""},
        "clarification_user_id": lambda *_: "u1", "image_request_claimed": lambda *_: False,
        "image_thread_for_message": lambda *_: None,
        "_IMAGE_REQUEST_PATTERN": re.compile("画"), "_IMAGE_CANCEL_PATTERN": re.compile("取消"),
    }
    exec(compile(ast.Module(body=[fn], type_ignores=[]), str(ENGINE), "exec"), scope)
    def message(msg_id, content):
        return SimpleNamespace(message_id=msg_id, timestamp=datetime.now(), is_at=True,
            raw_message=SimpleNamespace(components=[Text(content)]),
            message_info=SimpleNamespace(user_info=SimpleNamespace(user_id="u1")))
    original, ordinary = message("original", "画一个角色"), message("ordinary", "羽毛笔 嘿嘿")
    runtime = SimpleNamespace(session_id="session", chat_stream=SimpleNamespace(platform="onebot.v11"),
        _active_web_search_queries={"general:角色"}, _current_action_tool_names={"generate_image"},
        _active_reply_request_ids={"original", "ordinary"}, message_cache=[original, ordinary])
    assert scope["_unsubmitted_image_request_after_search"](runtime, ordinary, time.time()) is None
    assert scope["_unsubmitted_image_request_after_search"](runtime, original, time.time()) == "original"


@pytest.mark.parametrize("step, direct, bare, count, notices", [
    ('{"tool_calls":[]}', False, False, 1, 0),
    ('{"tool_calls":[]}', True, True, 1, 0),
    ('{"tool_calls":[]}', True, False, 2, 1),
    ("invalid output", False, False, 2, 0),
    ("invalid output", True, False, 2, 1),
])
def test_planner_empty_and_invalid_exit(step, direct, bare, count, notices):
    engine = _loop_engine([], [step] * count)
    msg = engine.messages["new"]
    msg.is_at = direct
    msg.processed_plain_text = "问题" if not bare else ""
    if bare:
        scope = engine._notify_unanswered_direct_reply.__globals__
        msg.raw_message = SimpleNamespace(components=[scope["AtComponent"]()])
    asyncio.run(engine.run_loop())
    assert engine.cycle_count == count
    assert len(engine.sender.calls) == notices


def test_direct_mention_finish_retries_once_then_reports_failure():
    engine = _loop_engine(
        [("finish", _Result("finish", True, metadata={"pause_execution": True}))] * 2,
        ["finish", "finish"], max_rounds=2,
    )
    engine.messages["new"].is_at = True
    engine.messages["new"].processed_plain_text = "DeepSeek 是什么？"
    asyncio.run(engine.run_loop())
    assert engine.cycle_count == 2
    assert len(engine.sender.calls) == 1
    assert engine.sender.calls[0]["reply_message"].message_id == "new"
    assert engine._runtime._answered_msg_ids == {"new"}


@pytest.mark.parametrize("interrupted", [False, True])
def test_ordinary_chat_keeps_direct_search_and_validation_state(interrupted):
    steps = ["query_memory", _PlannerAbort("incoming"), "wait"] if interrupted else ["query_memory", "wait"]
    engine = _loop_engine([
        ("query_memory", _Result("query_memory", True)),
        ("wait", _Result("wait", True, metadata={"pause_execution": True})),
    ], steps)
    engine.messages["new"].is_at = True
    engine.messages["new"].processed_plain_text = "请查资料"
    engine._should_retry_planner_after_interrupt = lambda **_: True
    planner = engine._run_interruptible_planner
    runtime = engine._runtime
    observed = []

    async def receive(**kwargs):
        if engine.cycle_count == 0:
            runtime._active_web_search_queries.add("general:abc")
            runtime._image_validation_failures.add(("new",))
        if engine.cycle_count == int(interrupted):
            engine.pending_messages.append(_message("ordinary"))
        observed.append((set(runtime._active_web_search_queries), set(runtime._image_validation_failures)))
        return await planner(**kwargs)

    engine._run_interruptible_planner = receive
    asyncio.run(engine.run_loop())
    assert observed[-1] == ({"general:abc"}, {("new",)})
    assert not runtime._active_reply_request_ids
    assert not runtime._active_web_search_queries


@pytest.mark.parametrize("incoming", [None, "ordinary", "direct"])
def test_gate_and_continuation_follow_current_request(incoming):
    from src.maisaka.reasoning_engine import MaisakaReasoningEngine

    engine = _loop_engine([
        ("query_memory", _Result("query_memory", True)),
        ("wait", _Result("wait", True, metadata={"pause_execution": True})),
    ], ["query_memory", "wait"])
    engine.messages["new"].is_at = True
    engine.messages["new"].processed_plain_text = "search"
    engine._is_independent_timing_gate_enabled = lambda: True
    engine._mark_timing_gate_completed = MaisakaReasoningEngine._mark_timing_gate_completed
    engine._build_tool_monitor_result = lambda call, *_args, **_kwargs: {
        "tool_name": call.func_name, "success": True,
    }
    observed, gates = [], []
    planner, end = engine._run_interruptible_planner, engine._end_cycle

    async def gate(anchor):
        gates.append(anchor.message_id)
        return "continue", SimpleNamespace(
            content="", tool_calls=[], prompt_tokens=0, selected_history_count=0,
            model_name="", prompt_section=None, request_messages=[], tool_count=1,
            completion_tokens=0, total_tokens=0,
        ), [], []

    async def plan(**kwargs):
        request = engine._runtime.current_request
        observed.append((request.request_id, request.planner_round, request.source_message_id,
                         [m.tool_name for m in request.tool_history]))
        return await planner(**kwargs)

    async def enqueue(cycle):
        if engine.cycle_count == 0:
            assert engine._runtime.current_request.continuation_anchor_id == "new"
            if incoming:
                engine.pending_messages.append(_message(incoming, direct=incoming == "direct"))
        return await end(cycle)

    engine._run_timing_gate = gate
    engine._run_interruptible_planner = plan
    engine._end_cycle = enqueue
    asyncio.run(engine.run_loop())
    assert engine._runtime.current_request is None
    assert observed[1] == (observed[0][0], 2, "new", ["query_memory"])
    assert gates == []
    assert [msg.message_id for msg in engine.pending_messages] == ([incoming] if incoming else [])


def test_direct_mention_interrupted_by_ordinary_chat_keeps_original_target():
    engine = _loop_engine(
        [("finish", _Result("finish", True, metadata={"pause_execution": True}))],
        [_PlannerAbort("new message"), "finish"], max_rounds=1,
    )
    engine.messages["new"].is_at = True
    engine.messages["new"].processed_plain_text = "DeepSeek 是什么？"
    engine._should_retry_planner_after_interrupt = lambda **_: True
    original_planner = engine._run_interruptible_planner
    async def interrupted_planner(**kwargs):
        if engine.cycle_count == 0:
            engine.pending_messages.append(_message("ordinary"))
        return await original_planner(**kwargs)
    engine._run_interruptible_planner = interrupted_planner
    asyncio.run(engine.run_loop())
    assert engine.cycle_count == 2
    assert len(engine.sender.calls) == 1
    assert engine.sender.calls[0]["reply_message"].message_id == "new"


@pytest.mark.parametrize("direct,text", [(False, "普通聊天"), (True, "画一个角色")])
def test_unrelated_chat_and_image_request_do_not_get_generic_direct_notice(direct, text):
    engine = _loop_engine(
        [("finish", _Result("finish", True, metadata={"pause_execution": True}))],
        ["finish"], max_rounds=1,
    )
    engine.messages["new"].is_at = direct
    engine.messages["new"].processed_plain_text = text
    asyncio.run(engine.run_loop())
    assert not engine.sender.calls


def test_direct_mention_successful_reply_never_sends_failure_notice():
    engine = _loop_engine(
        [("reply", _Result("reply", True, structured_content={"success": True}))],
        ["reply"], max_rounds=1,
    )
    engine.messages["new"].is_at = True
    engine.messages["new"].processed_plain_text = "你好"
    asyncio.run(engine.run_loop())
    assert engine.registry.invocations == ["reply"]
    assert engine._runtime._answered_msg_ids == {"new"}
    assert not engine.sender.calls


def test_direct_mention_in_batch_before_ordinary_chat_keeps_mention_target():
    engine = _loop_engine(
        [("finish", _Result("finish", True, metadata={"pause_execution": True}))],
        ["finish"], max_rounds=1,
    )
    engine.messages["new"].is_at = True
    engine.messages["new"].processed_plain_text = "你好"
    ordinary = _message("ordinary")
    engine.pending_messages.append(ordinary)
    engine.message_cache.append(ordinary)
    asyncio.run(engine.run_loop())
    assert len(engine.sender.calls) == 1
    assert engine.sender.calls[0]["reply_message"].message_id == "new"


def test_direct_mention_failure_notice_transport_uncertain_is_not_retried():
    engine = _loop_engine(
        [("finish", _Result("finish", True, metadata={"pause_execution": True}))],
        ["finish"], max_rounds=1,
    )
    engine.messages["new"].is_at = True
    engine.messages["new"].processed_plain_text = "你好"
    engine.sender.error = engine.sender.DeliveryUncertainError()
    asyncio.run(engine.run_loop())
    assert len(engine.sender.calls) == 1
    assert not engine._runtime._answered_msg_ids



@pytest.mark.parametrize("name", ["ocr_image", "web_search", "query_memory"])
def test_fallback_tool_result_survives_history_cleanup(name):
    engine = _loop_engine([], ["invalid output"])
    call = _call(name)
    engine.run_loop.__globals__["_parse_planner_fallback_text_tool_calls"] = lambda *_: [call]
    class Assistant(SimpleNamespace):
        pass
    class Result(SimpleNamespace):
        pass
    class SessionBacked(SimpleNamespace):
        pass
    scope = dict(AssistantMessage=Assistant, ToolResultMessage=Result,
                 SessionBackedMessage=SessionBacked, LLMContextMessage=object)
    tree = ast.parse(ENGINE.with_name("history_utils.py").read_text(encoding="utf-8"))
    names = {"drop_orphan_tool_results", "_collect_available_tool_call_ids",
             "_collect_folded_tool_history_call_ids", "_is_orphan_tool_result_media_message"}
    exec(compile(ast.Module(body=[n for n in tree.body if isinstance(n, ast.FunctionDef)
                                and n.name in names], type_ignores=[]), "<history>", "exec"), scope)
    async def handle(calls, *_):
        history = engine._runtime._chat_history
        history[-1] = Assistant(tool_calls=getattr(history[-1], "tool_calls", []))
        result = Result(tool_call_id=calls[0].call_id, content="Deal 13 damage.")
        orphan = Result(tool_call_id="orphan", content="orphan")
        selected, removed = scope["drop_orphan_tool_results"]([*history, result, orphan])
        assert result in selected and orphan not in selected and removed == 1
        return True, "finish", [], []
    engine._handle_tool_calls = handle
    asyncio.run(engine.run_loop())
