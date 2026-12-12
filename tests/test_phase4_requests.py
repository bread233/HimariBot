"""Phase 4 OneBot routing and failure handling with an offline transport."""
import asyncio
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.plugins.nonebot_plugin_codex_chat import image_generation
from src.maisaka import direct_requests, image_threads
from src.maisaka import reasoning_engine as core
from src.maisaka.request_context import RequestRegistry, RequestState
from src.maisaka.request_router import Router
from src.maisaka.runtime import MaisakaHeartFlowChatting
from src.outbound import OutboundCapture, has_outbound_capture
from src.services import send_service


def message(mid, text="你好", *, direct=True, quote=None):
    parts = [] if quote is None else [type("ReplyComponent", (), {"target_message_id": quote})()]
    return SimpleNamespace(
        message_id=mid, session_id="group", timestamp=datetime.now(), processed_plain_text=text,
        is_at=direct, is_mentioned=direct, raw_message=SimpleNamespace(components=parts),
        message_info=SimpleNamespace(user_info=SimpleNamespace(user_id="u1"), additional_config={"at_bot": direct}),
    )


@pytest.fixture
def runtime(monkeypatch, tmp_path):
    monkeypatch.setattr(image_threads, "_DB", tmp_path / "threads.sqlite")
    monkeypatch.setattr(image_generation, "image_request_claimed", lambda *_: False)
    monkeypatch.setattr(core, "load_image_task", lambda *_: None)
    monkeypatch.setattr(core, "clear_image_clarification", lambda *_: None)
    monkeypatch.setattr(core, "pending_clarification_for_message", lambda *_: None)
    rt = MaisakaHeartFlowChatting.__new__(MaisakaHeartFlowChatting)
    rt.session_id = "group"
    rt.log_prefix = "[test]"
    rt.chat_stream = SimpleNamespace(platform="onebot.v11", is_group_session=True)
    rt._running = True
    rt.requests = RequestRegistry(rt.session_id)
    rt.router = Router(rt.requests, core._IMAGE_REQUEST_PATTERN, rt, core._IMAGE_NEW_REQUEST_PATTERN)
    rt._answered_msg_ids = set()
    rt._chat_history = []
    rt.message_cache = []
    rt._last_processed_index = 0
    rt._agent_state = rt._STATE_STOP
    rt._force_next_timing_continue = False
    rt._force_next_timing_message_id = ""
    rt._ensure_background_tasks_running = lambda: None
    rt._record_external_message_interval = lambda *_: None
    rt._update_message_trigger_state = lambda *_: None
    rt._schedule_message_turn = lambda: None
    rt._is_reply_effect_tracking_enabled = lambda: False
    rt._update_stage_status = lambda *_: None
    rt.is_action_tool_currently_available = lambda _: True
    rt._tool_registry = SimpleNamespace(list_tools=AsyncMock(return_value=[]))
    rt._reasoning_engine = core.MaisakaReasoningEngine(rt)
    rt._reasoning_engine._ingest_messages = AsyncMock()
    rt._reasoning_engine._store_tool_execution_record = AsyncMock()
    rt._reasoning_engine._sync_image_tasks = lambda *_: None
    rt._reasoning_engine._run_interruptible_planner = AsyncMock(side_effect=AssertionError("unexpected Planner"))
    rt.run_sub_agent = AsyncMock(side_effect=AssertionError("unexpected action model"))
    return rt


async def dispatch(rt, msg):
    await rt.register_message(msg)
    return next(pair for pair in rt.router._direct.values() if pair[0].source_message_id == msg.message_id)


def successful_reply(tool="reply", **kwargs):
    return core.ToolExecutionResult(tool, True, structured_content={"success": True, **kwargs})


def test_mention_uses_reply_tool_while_automatic_planner_waits(runtime):
    async def scenario():
        rt = runtime
        blocked, release_social, direct_entered, release_direct = (asyncio.Event() for _ in range(4))
        delivered = []

        async def planner(**_):
            assert rt.current_request.request_kind == "Social"
            blocked.set()
            await release_social.wait()

        async def invoke(call, execution):
            assert call.tool_name == "reply"
            target = execution.metadata["anchor_message"]
            assert call.arguments["msg_id"] == rt.current_request.source_message_id == target.message_id
            assert not has_outbound_capture()
            if target.message_id == "first":
                direct_entered.set()
                await release_direct.wait()
            delivered.append(target.message_id)
            return successful_reply()

        async def automatic():
            anchor = message("social", direct=False)
            request = rt.requests.start(anchor, [anchor])
            try:
                await Router.workers["Social"].run(rt._reasoning_engine)
            finally:
                rt.requests.finish(request)

        rt._reasoning_engine._run_interruptible_planner = planner
        rt._tool_registry.invoke = invoke
        social = asyncio.create_task(automatic())
        try:
            await blocked.wait()
            with OutboundCapture() as capture:
                first, t1 = await dispatch(rt, message("first"))
                await direct_entered.wait()
                second, t2 = await dispatch(rt, message("second"))
                await t2
                assert not capture.messages
            assert delivered == ["second"] and not social.done() and not t1.done()
            assert second.state == RequestState.COMPLETED
            assert not rt._has_pending_messages()
            await rt.register_message(message("second"))
            assert len(rt.router._direct) == 1
            release_direct.set()
            await t1
            assert first.state == RequestState.COMPLETED and delivered == ["second", "first"]
            assert not rt.requests.pending
        finally:
            release_social.set()
            await social
            await rt.router.stop_direct()
    asyncio.run(asyncio.wait_for(scenario(), 3))


@pytest.mark.parametrize("tool_raised", [False, True])
def test_direct_failure_sends_one_model_notice(runtime, monkeypatch, tool_raised):
    if tool_raised:
        runtime._tool_registry.invoke = AsyncMock(side_effect=RuntimeError("internal failure"))
    else:
        runtime._tool_registry.invoke = AsyncMock(return_value=core.ToolExecutionResult("reply", False))
    render = AsyncMock(return_value="刚才没能生成回复，稍后再试一下吧。")
    send = AsyncMock(return_value=SimpleNamespace(message_id="notice"))
    monkeypatch.setattr(direct_requests, "render_failure_notice", render)
    monkeypatch.setattr(send_service, "_send_to_target_with_message", send)

    async def scenario():
        source = message("failed")
        request, task = await dispatch(runtime, source)
        await task
        await runtime.register_message(source)
        assert request.state == RequestState.FAILED and request.failure_notified
        assert request.confirmed_ids == {"failed"}
        render.assert_awaited_once_with("group", "这次没有成功生成回复，请稍后再试。")
        send.assert_awaited_once()
        assert send.call_args.kwargs["reply_message"] is source
        assert send.call_args.kwargs["processed_plain_text"] == render.return_value
        runtime._reasoning_engine._run_interruptible_planner.assert_not_awaited()
    asyncio.run(asyncio.wait_for(scenario(), 3))


def test_uncertain_successful_reply_does_not_emit_second_message(runtime, monkeypatch):
    async def invoke(*_):
        return core.ToolExecutionResult("reply", False, metadata={"pause_execution": True, "delivery_uncertain": True})
    runtime._tool_registry.invoke = invoke
    send = AsyncMock()
    monkeypatch.setattr(send_service, "_send_to_target_with_message", send)
    async def scenario():
        request, task = await dispatch(runtime, message("uncertain"))
        await task
        assert request.state == RequestState.DELIVERY_UNKNOWN
        send.assert_not_awaited()
    asyncio.run(asyncio.wait_for(scenario(), 3))


def test_direct_web_search_follows_fixed_search_then_reply(runtime):
    sent = []
    async def invoke(call, execution):
        sent.append(call.tool_name)
        if call.tool_name == "web_search":
            return core.ToolExecutionResult("web_search", True, content="测试资料")
        assert call.arguments["msg_id"] == "search"
        assert "测试资料" in call.arguments["reference_info"]
        return successful_reply()
    runtime._tool_registry.invoke = invoke

    async def scenario():
        request, task = await dispatch(runtime, message("search", "请帮我搜索绘图素材"))
        await task
        assert sent == ["web_search", "reply"]
        assert request.state == RequestState.COMPLETED
        runtime._reasoning_engine._run_interruptible_planner.assert_not_awaited()
    asyncio.run(asyncio.wait_for(scenario(), 3))


def test_explicit_recall_uses_shared_memory_and_source(runtime):
    calls = []

    async def invoke(call, _):
        calls.append(call.tool_name)
        if call.tool_name == "query_memory":
            assert call.arguments["respect_filter"] is True
            return core.ToolExecutionResult("query_memory", True, content="上次聊的是周末散步。")
        assert "周末散步" in call.arguments["reference_info"]
        assert call.arguments["msg_id"] == "recall"
        return successful_reply()

    runtime._tool_registry.invoke = invoke

    async def scenario():
        request, task = await dispatch(runtime, message("recall", "记得上次聊什么吗"))
        await task
        assert calls == ["query_memory", "reply"] and request.state == RequestState.COMPLETED
        runtime._reasoning_engine._run_interruptible_planner.assert_not_awaited()
    asyncio.run(asyncio.wait_for(scenario(), 3))


def test_latest_quoted_image_supplement_submits_without_planner(runtime):
    async def scenario():
        rt = runtime
        root = message("root", "画一只猫")
        old = rt.find_source_message_by_id
        rt.find_source_message_by_id = lambda mid: root if mid == "root" else old(mid)
        thread = image_threads.create_thread("group", "u1", "root")
        image_threads.record_question(thread["id"], "group", "u1", ["q"], "画猫", "什么颜色？")
        entered, release = asyncio.Event(), asyncio.Event()
        submitted = []
        prompts = []
        rt._reasoning_engine._build_planner_injected_user_messages = AsyncMock(return_value=["绘图上下文"])

        async def compose(**kwargs):
            prompts.append(kwargs["system_prompt"])
            if rt.current_request.source_message_id == "old":
                entered.set()
                await release.wait()
            return SimpleNamespace(content='{"action":"generate","prompt":"蓝色横构图的猫"}')

        async def invoke(call, execution):
            assert call.tool_name == "generate_image"
            submitted.append(call.arguments["msg_id"])
            return core.ToolExecutionResult("generate_image", True, metadata={"pause_execution": True})

        rt.run_sub_agent = compose
        rt._tool_registry.invoke = invoke
        first, t1 = await dispatch(rt, message("old", "蓝色", direct=False, quote="q"))
        await entered.wait()
        latest, t2 = await dispatch(rt, message("new", "横构图", direct=False, quote="q"))
        release.set()
        await asyncio.gather(t1, t2)
        assert latest.image_thread_id == first.image_thread_id == thread["id"]
        assert first.state == RequestState.CANCELLED and latest.state == RequestState.COMPLETED
        assert submitted == ["new"] and len(prompts) == 2
        assert image_threads.thread_context(thread["id"])["supplements"] == ["蓝色", "横构图"]
        rt._reasoning_engine._run_interruptible_planner.assert_not_awaited()
    asyncio.run(asyncio.wait_for(scenario(), 3))


def test_image_cancel_requires_a_target_when_two_threads_are_active(runtime):
    first = image_threads.create_thread("group", "u1", "img-a")
    second = image_threads.create_thread("group", "u1", "img-b")
    invoked = []

    async def invoke(call, _):
        invoked.append(call.arguments["reference_info"])
        return successful_reply()

    runtime._tool_registry.invoke = invoke

    async def scenario():
        _, task = await dispatch(runtime, message("ambiguous", "取消绘图"))
        await task
        assert "多个" in invoked[-1]
        assert image_threads.get_thread(first["id"])["status"] == "planning"
        assert image_threads.get_thread(second["id"])["status"] == "planning"
        _, task = await dispatch(runtime, message("cancel-specific", "取消绘图", quote="img-b"))
        await task
        assert "已取消" in invoked[-1]
        assert image_threads.get_thread(first["id"])["status"] == "planning"
        assert image_threads.get_thread(second["id"])["status"] == "cancelled"
    asyncio.run(asyncio.wait_for(scenario(), 3))


def test_automatic_tool_dispatch_rejects_explicit_only_actions(runtime):
    async def scenario():
        anchor = message("auto", direct=False)
        request = runtime.requests.start(anchor, [anchor])
        runtime._tool_registry.invoke = AsyncMock(side_effect=AssertionError("automatic task called drawing"))
        try:
            await runtime._reasoning_engine._handle_tool_calls(
                [core.ToolCall("generate", "generate_image", {"msg_id": "auto"})], "", anchor,
            )
            runtime._tool_registry.invoke.assert_not_awaited()
            assert request.tool_history[-1].success is False
            assert not runtime.blocks_automatic_tool("reply")
            assert not runtime.blocks_automatic_tool("send_emoji")
        finally:
            runtime.requests.finish(request)
    asyncio.run(asyncio.wait_for(scenario(), 3))


def test_memory_summary_keeps_messages_arriving_during_model_wait(runtime, monkeypatch):
    old = SimpleNamespace(message_id="old")
    kept = SimpleNamespace(message_id="kept")
    later = SimpleNamespace(message_id="direct-delivery")
    runtime._chat_history[:] = [old, kept]
    runtime._log_history_trimmed = lambda *_: None
    runtime._trigger_trimmed_history_learning = AsyncMock()
    monkeypatch.setattr(core.global_config.chat, "mid_term_memory", True)
    monkeypatch.setattr(core, "process_chat_history_after_cycle", lambda *_args, **_kwargs: SimpleNamespace(
        history=[kept], changed_count=1, removed_messages=[old], removed_count=1, remaining_context_count=1,
    ))

    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()
        async def summarize(*_, **__):
            entered.set()
            await release.wait()
            return None

        monkeypatch.setattr(core, "build_mid_term_memory_message", summarize)
        task = asyncio.create_task(runtime._reasoning_engine._post_process_chat_history_after_cycle(
            SimpleNamespace(time_records={}),
        ))
        await entered.wait()
        runtime._chat_history.append(later)
        release.set()
        await task
        assert runtime._chat_history == [kept, later]
    asyncio.run(asyncio.wait_for(scenario(), 3))


def test_automatic_models_leave_a_codex_slot_for_direct_work():
    from src.plugins.nonebot_plugin_codex_chat.codex_process import _Scheduler

    async def scenario():
        scheduler = _Scheduler()
        await scheduler.acquire(False, social=True)
        next_automatic = asyncio.create_task(scheduler.acquire(False, social=True))
        await asyncio.sleep(0)
        assert not next_automatic.done()
        await scheduler.acquire(False)
        assert scheduler.running == 2 and not next_automatic.done()
        scheduler.release(False, True)
        await asyncio.sleep(0)
        assert not next_automatic.done()
        scheduler.release(False, True, social=True)
        await next_automatic
        scheduler.release(False, True, social=True)
        assert scheduler.running == 0 and not scheduler.waiters
    asyncio.run(asyncio.wait_for(scenario(), 3))


def test_failed_ingress_sends_one_notice_for_explicit_message(monkeypatch):
    from src.plugins.nonebot_plugin_codex_chat.maibot_core import bridge
    from src.maisaka import direct_reply_notice

    monkeypatch.setattr(bridge, "_reported_ingress_failures", {})
    render = AsyncMock(return_value="刚才没能接收你的请求，请稍后再试。")
    monkeypatch.setattr(direct_reply_notice, "render_failure_notice", render)

    async def scenario():
        context = {"platform": "onebot.v11", "bot_self_id": "bot", "group_id": "group", "user_id": "u1"}
        addressed = SimpleNamespace(message_id="at", at_bot=True, **context)
        automatic = SimpleNamespace(message_id="auto", at_bot=False, **context)
        assert not (await bridge._report_ingress_failure(automatic)).should_reply
        first = await bridge._report_ingress_failure(addressed)
        assert first.should_reply and first.replies[0].reply_to_message_id == "at"
        assert not (await bridge._report_ingress_failure(addressed)).should_reply
        render.assert_awaited_once()

    asyncio.run(asyncio.wait_for(scenario(), 3))


def test_failed_background_image_uses_model_notice(monkeypatch):
    from src.maisaka import direct_reply_notice

    monkeypatch.setattr(image_generation, "load_image_job", lambda _: {"job_id": "job"})
    monkeypatch.setattr(image_generation, "image_task_cancelled", lambda *_: False)
    render = AsyncMock(return_value="画好了，但这次发不出去。")
    send = AsyncMock(return_value=SimpleNamespace(message_id="notice"))
    monkeypatch.setattr(direct_reply_notice, "render_failure_notice", render)
    monkeypatch.setattr(send_service, "_send_to_target_with_message", send)
    source = message("image-send-failed", "画一只猫")
    fallback = "图已生成，但这次没能发到 QQ，请稍后再试。"
    asyncio.run(image_generation._notify_failed_image("job", "group", "u1", source, True, fallback))
    render.assert_awaited_once_with("group", fallback)
    assert send.call_args.kwargs["reply_message"] is source
    assert send.call_args.kwargs["processed_plain_text"] == render.return_value


def test_failure_notice_renderer_uses_facts_or_falls_back(monkeypatch):
    from src.maisaka import direct_reply_notice
    from src.maisaka.chat_loop_service import MaisakaChatLoopService
    from src.services.llm_service import LLMServiceClient

    fallback = "这次绘图没有成功。"
    generate = AsyncMock(side_effect=[SimpleNamespace(response="这次画图失败啦。"), TimeoutError()])
    monkeypatch.setattr(MaisakaChatLoopService, "personality_prompt", "测试人格")
    monkeypatch.setattr(LLMServiceClient, "generate_response", generate)

    async def scenario():
        assert await direct_reply_notice.render_failure_notice("group", fallback) == "这次画图失败啦。"
        assert await direct_reply_notice.render_failure_notice("group", fallback) == fallback
        assert "测试人格" in generate.call_args.args[0] and fallback in generate.call_args.args[0]
    asyncio.run(asyncio.wait_for(scenario(), 3))
