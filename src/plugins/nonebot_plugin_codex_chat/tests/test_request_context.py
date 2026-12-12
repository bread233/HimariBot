import asyncio
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.plugins.nonebot_plugin_codex_chat import image_generation
from src.maisaka.context_messages import AssistantMessage, ToolResultMessage
from src.maisaka.history_post_processor import _trim_assistant_history_to_latest
from src.maisaka.history_utils import normalize_tool_result_order
from src.maisaka.reasoning_engine import MaisakaReasoningEngine, ToolCall, ToolExecutionResult
from src.maisaka.request_context import RequestContext, RequestScope, RequestState
from src.maisaka.request_router import Router
from src.maisaka.reasoning_engine import _IMAGE_REQUEST_PATTERN, _can_yield_to_pending
from src.maisaka.runtime import MaisakaHeartFlowChatting
from src.services.send_cooldown import _shared, delivery_is_uncertain


def message(mid, session="group", direct=True):
    return SimpleNamespace(
        message_id=mid, session_id=session, is_at=direct, is_mentioned=direct,
        processed_plain_text="ocr", timestamp=datetime.now(),
        message_info=SimpleNamespace(group_info=object(), user_info=SimpleNamespace(user_id="u" + mid)),
    )


def runtime(session="group"):
    rt = MaisakaHeartFlowChatting.__new__(MaisakaHeartFlowChatting)
    rt.session_id = session
    rt.requests = RequestScope(session)
    rt.chat_stream = SimpleNamespace(platform="onebot.v11", is_group_session=True)
    rt._answered_msg_ids = set()
    rt._chat_history = []
    rt.message_cache = []
    rt._update_stage_status = lambda *args: None
    rt.is_action_tool_currently_available = lambda _: True
    rt._tool_registry = SimpleNamespace(list_tools=AsyncMock(return_value=[]))
    rt._reasoning_engine = MaisakaReasoningEngine(rt)
    rt._reasoning_engine._store_tool_execution_record = AsyncMock()
    rt.log_prefix = "[test]"
    return rt


@pytest.mark.parametrize("same_session", [True, False])
def test_interleaved_requests_keep_tools_and_cancellation_local(same_session):
    async def scenario():
        left = runtime()
        right = left if same_session else runtime("other")
        shared = AssistantMessage("conversation", datetime.now())
        left._chat_history.append(shared)
        registry = left._tool_registry
        ready, release = asyncio.Event(), asyncio.Event()
        contexts = {}

        async def invoke(invocation, execution):
            mid = execution.metadata["anchor_message"].message_id
            assert execution.metadata["request_id"] == invocation.metadata["request_id"] == contexts[mid].request_id
            await asyncio.sleep(0)
            return ToolExecutionResult(invocation.tool_name, True, content=mid)

        async def work(rt, mid):
            anchor = message(mid, rt.session_id)
            request = rt.requests.start(anchor, [anchor])
            contexts[mid] = request
            assert request.user_id == "u" + mid and request.request_kind == "Direct"
            request.planner_round = int(mid)
            request.continuation_anchor_id = mid
            rt._active_web_search_queries.add(mid)
            rt._reasoning_engine._pending_image_failure_ids.add(mid)
            rt._tool_registry.invoke = invoke
            try:
                call = ToolCall("same-id", "query_memory", {})
                await rt._reasoning_engine._handle_tool_calls([call], "", anchor)
                if mid == "1":
                    ready.set()
                    await asyncio.Event().wait()
                await release.wait()
                assert rt.current_request is request
                assert rt._active_reply_request_ids == rt._active_web_search_queries == {mid}
                assert rt._reasoning_engine._pending_image_failure_ids == {mid}
                assert request.planner_round == 2 and request.continuation_anchor_id == mid
                assert [m.content for m in request.tool_history] == [mid]
                assert [m.content for m in rt.request_history if isinstance(m, ToolResultMessage)] == [mid]
                if same_session:
                    assert rt._tool_registry is registry
                    assert rt.request_history[0] is shared
                    assert len(rt._chat_history) == 3
                rt.record_delivery(mid)
            except asyncio.CancelledError:
                rt.requests.finish(request, RequestState.CANCELLED)
                raise
            else:
                rt.requests.finish(request)

        first = asyncio.create_task(work(left, "1"))
        second = asyncio.create_task(work(right, "2"))
        await ready.wait()
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        release.set()
        await second
        a, b = contexts.values()
        assert a.request_id != b.request_id and not a.active_reply_request_ids
        assert a.state == RequestState.CANCELLED and not a.confirmed_ids
        assert b.state == RequestState.COMPLETED and b.confirmed_ids == {"2"}
        assert right._answered_msg_ids == {"2"}
        assert not left.requests._active and not right.requests._active

    asyncio.run(asyncio.wait_for(scenario(), 3))


@pytest.mark.parametrize("unknown", [True, False])
def test_result_survives_cancellation_during_recording(monkeypatch, unknown):
    monkeypatch.setattr(_shared, "uncertain_targets", {})

    async def scenario():
        rt = runtime()
        anchor = message("1")
        rt.message_cache.append(anchor)
        request = rt.requests.start(anchor, [anchor])
        rt._tool_registry.invoke = AsyncMock(return_value=ToolExecutionResult(
            "reply", not unknown, structured_content={"success": not unknown},
            metadata={"delivery_uncertain": unknown, "pause_execution": True},
        ))
        engine = rt._reasoning_engine
        engine._store_tool_execution_record.side_effect = asyncio.CancelledError
        with pytest.raises(asyncio.CancelledError):
            await engine._handle_tool_calls([ToolCall("r", "reply", {"msg_id": "1"})], "", anchor)
        rt.requests.finish(request, RequestState.CANCELLED)
        assert request.state == (RequestState.DELIVERY_UNKNOWN if unknown else RequestState.COMPLETED)
        assert delivery_is_uncertain("group", "1") == unknown
        assert request.confirmed_ids == rt._answered_msg_ids == (set() if unknown else {"1"})
        later = message("2")
        other = rt.requests.start(later, [later])
        assert not other.uncertain_ids and not other.confirmed_ids
        assert not other.tool_history and not other.planner_round and other.continuation_anchor_id is None
        rt.requests.finish(other, RequestState.FAILED)
        assert other.state == RequestState.FAILED
        for state in RequestState:
            with pytest.raises(ValueError):
                request.transition(state)

    asyncio.run(scenario())


def test_cancel_pending_and_invalid_reactivation():
    request = RequestContext("s", "m", "u", "Poke", None)
    with pytest.raises(ValueError):
        request.transition(RequestState.COMPLETED)
    request.transition(RequestState.CANCELLED)
    with pytest.raises(ValueError):
        request.transition(RequestState.RUNNING)


def test_nested_request_cannot_clear_parent_or_merge_another_session():
    rt = runtime()
    first, second = message("a"), message("b")
    a = rt.requests.start(first, [first])
    a.web_search_queries.add("first")
    b = rt.requests.start(second, [second])
    with pytest.raises(RuntimeError):
        rt.requests.finish(a)
    with pytest.raises(ValueError):
        rt.requests.finish(b, RequestState.RUNNING)
    with pytest.raises(ValueError):
        rt.requests.merge([message("foreign", "other")], keep_direct=False)
    assert rt.current_request is b
    rt.record_delivery("b")
    rt.requests.finish(b)
    assert rt.current_request is a and a.web_search_queries == {"first"}
    assert not a.confirmed_ids and b.confirmed_ids == {"b"}
    rt.requests.finish(a)
    assert rt.current_request is None and rt._answered_msg_ids == {"b"}


def test_new_direct_does_not_erase_previous_evidence_or_inherit_authority(monkeypatch):
    monkeypatch.setattr(_shared, "uncertain_targets", {})
    rt = runtime()
    first, second = message("a"), message("b")
    old = rt.requests.start(first, [first])
    rt._reasoning_engine._append_tool_execution_result(
        ToolCall("q", "query_memory"), ToolExecutionResult("query_memory", True, content="evidence"),
    )
    rt.record_delivery("a", uncertain=True)
    new = rt.requests.merge([second], keep_direct=False)
    assert old.state == RequestState.DELIVERY_UNKNOWN and old.uncertain_ids == {"a"}
    assert old.tool_history[0].content == "evidence" and not old.active_reply_request_ids
    assert rt._active_reply_request_ids == {"b"} and not new.tool_history
    assert delivery_is_uncertain("group", "a") and not rt.request_history
    rt.requests.finish(new)
    with pytest.raises(ValueError):
        rt.requests.start(SimpleNamespace(message_id="foreign"), [])


def test_planner_fallback_keeps_direct_anchor_without_reordering_shared_history():
    async def scenario():
        rt = runtime()
        planner = AsyncMock()
        rt._chat_loop_service = SimpleNamespace(set_interrupt_flag=lambda _: None, chat_loop_step=planner)
        direct, ordinary = message("a"), message("b", direct=False)
        rt._chat_history.extend([direct, ordinary])
        request = rt.requests.start(ordinary, [direct, ordinary])
        await rt._reasoning_engine._run_interruptible_planner()
        assert planner.call_args.kwargs["direct_anchor_id"] == "a"
        assert planner.call_args.args[0] == rt._chat_history == [direct, ordinary]
        rt.requests.finish(request)
        request = rt.requests.start(ordinary, [ordinary])
        await rt._reasoning_engine._run_interruptible_planner()
        assert planner.call_args.kwargs["direct_anchor_id"] is None
        rt.requests.finish(request)

    asyncio.run(scenario())


def test_ocr_force_reply_only_uses_own_request():
    async def scenario():
        rt = runtime()
        engine = rt._reasoning_engine
        rt._tool_registry.invoke = AsyncMock(side_effect=[
            ToolExecutionResult("finish", True, metadata={"pause_execution": True}),
            ToolExecutionResult("finish", True, metadata={"pause_execution": True}),
            ToolExecutionResult("reply", True, structured_content={"success": True}),
        ])
        for mid in ("old", "new"):
            anchor = message(mid)
            rt.message_cache.append(anchor)
            request = rt.requests.start(anchor, [anchor])
            if mid == "new":
                await engine._handle_tool_calls([ToolCall("f", "finish")], "", anchor)
                assert rt._tool_registry.invoke.await_count == 1
            engine._append_tool_execution_result(ToolCall("o", "ocr_image"),
                                                 ToolExecutionResult("ocr_image", True, content=mid))
            if mid == "new":
                await engine._handle_tool_calls([ToolCall("f2", "finish")], "", anchor)
                assert request.confirmed_ids == {"new"}
                assert rt._tool_registry.invoke.call_args.args[0].arguments["msg_id"] == "new"
            rt.requests.finish(request)

    asyncio.run(scenario())


def test_history_folding_with_reused_tool_call_id():
    rt = runtime()
    pairs = []
    for mid in ("first", "next"):
        anchor = message(mid)
        request = rt.requests.start(anchor, [anchor])
        call = ToolCall("reused", "web_search")
        assistant = AssistantMessage("", datetime.now(), [call])
        assistant.request_id = request.request_id
        rt._reasoning_engine._append_tool_execution_result(call, ToolExecutionResult("web_search", True, content=mid))
        pairs.append((assistant, request.tool_history[0]))
        if mid == "first":
            rt.requests.finish(request)
    (a, x), (b, y) = pairs
    history, _ = normalize_tool_result_order([a, b, y, x])
    assert history == [a, x, b, y]
    _trim_assistant_history_to_latest(history, keep_count=1)
    rt._chat_history = history
    assert "first" in history[0].visible_text and "next" not in history[0].visible_text
    assert rt.request_history == [b, y]
    rt.requests.finish(request)


def test_queued_image_outlives_chat_and_cannot_borrow_next_binding(monkeypatch):
    async def scenario():
        rt = runtime()
        anchor = message("draw")
        old = rt.requests.start(anchor, [], resume=True)
        assert old.request_kind == "Image"
        ready = asyncio.Event()
        predecessor = asyncio.create_task(ready.wait())
        observed = []

        async def generate(job_id, *_):
            observed.append((job_id, rt.current_request))

        monkeypatch.setattr(image_generation, "_generate_and_send", generate)
        task = asyncio.create_task(image_generation._run_queued_image(
            predecessor, "job", "test", "", "group", anchor, False, "", None,
        ))
        await asyncio.sleep(0)
        rt.requests.finish(old)
        ordinary = message("chat", direct=False)
        other = rt.requests.start(ordinary, [ordinary])
        assert other.request_kind == "Social"
        ready.set()
        await task
        assert observed == [("job", None)] and rt.current_request is other
        rt.requests.finish(other)

    asyncio.run(scenario())


def test_router_splits_burst_without_losing_context_or_borrowing_authority():
    rt = runtime()
    router = Router(rt.requests, _IMAGE_REQUEST_PATTERN)
    rt._last_processed_index = 0
    first, second = message("a"), message("b")
    second.processed_plain_text = "帮我画一只猫"
    rt.message_cache = [message("intro", direct=False), first, message("chat", direct=False), second]
    for msg in rt.message_cache:
        assert router.enqueue(msg)
    assert not router.enqueue(first)
    with pytest.raises(ValueError):
        router.enqueue(message("other", session="foreign"))
    for mid, kind, prefix in [("a", "Direct", "intro"), ("b", "Image", "chat")]:
        reserved = rt.requests.pending[mid]
        assert reserved.state == RequestState.PENDING
        batch = rt._collect_pending_messages()
        assert [m.message_id for m in batch] == [prefix, mid]
        owner = rt.requests.start(batch[-1], batch)
        assert owner is reserved and owner.request_kind == kind
        assert rt._active_reply_request_ids == {mid}
        assert not _can_yield_to_pending(rt)
        assert not router.enqueue(batch[-1])
        with pytest.raises(RuntimeError):
            rt.requests.merge([message("new")], keep_direct=False)
        assert rt.current_request is owner
        rt.requests.finish(owner)
    assert not rt._has_pending_messages() and not rt.requests.pending


@pytest.mark.parametrize("kind", ["Social", "Direct", "Image"])
def test_worker_interrupt_scope_and_anchor(kind):
    async def scenario():
        rt = runtime()
        rt._planner_interrupt_flag = None
        msg = message("source", direct=kind != "Social")
        if kind == "Image":
            msg.processed_plain_text = "画一张图"
        router = Router(rt.requests, _IMAGE_REQUEST_PATTERN)
        assert router.enqueue(msg)
        owner = rt.requests.start(msg, [msg])
        assert owner.request_kind == kind

        async def planner(history, **kwargs):
            if kind == "Social":
                assert kwargs["planner_interrupt_flag"] is rt._planner_interrupt_flag
                assert isinstance(rt._planner_interrupt_flag, asyncio.Event)
            else:
                assert kwargs["direct_anchor_id"] == "source"
                assert rt._planner_interrupt_flag is None
                assert kwargs.get("planner_interrupt_flag") is None
            assert router.enqueue(message("next"))
            return "ok"

        rt._chat_loop_service = SimpleNamespace(chat_loop_step=planner)
        assert await router.workers[kind].run(rt._reasoning_engine) == "ok"
        assert rt._planner_interrupt_flag is None and rt.current_request is owner
        assert list(rt.requests.pending) == ["next"]
        rt.requests.finish(owner)
        queued = rt.requests.pending["next"]
        rt.requests.discard([queued.anchor_message])
        assert queued.state == RequestState.CANCELLED and not rt.requests.pending

    asyncio.run(scenario())


def test_poke_cancellation_does_not_close_direct():
    async def scenario():
        rt = runtime()
        msg = message("a")
        owner = rt.requests.start(msg, [msg])
        started = asyncio.Event()
        seen = []

        async def handle(request):
            seen.append(request)
            started.set()
            await asyncio.Event().wait()

        router = Router(rt.requests, _IMAGE_REQUEST_PATTERN)
        task = asyncio.create_task(router.poke(SimpleNamespace(group_id=1, user_id=2), handle))
        await asyncio.wait_for(started.wait(), 1)
        assert seen[0] in rt.requests._active.values()
        await router.stop_pokes()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert seen[0].request_kind == "Poke" and seen[0].state == RequestState.CANCELLED
        assert rt.current_request is owner and owner.state == RequestState.RUNNING
        rt.requests.finish(owner)

    asyncio.run(scenario())


def test_social_cannot_answer_a_previous_unanswered_mention():
    rt = runtime()
    old, current = message("old"), message("social", direct=False)
    rt.message_cache = [old, current]
    rt.find_source_message_by_id = {"old": old, "social": current}.get
    request = rt.requests.start(current, [current])
    check = rt._reasoning_engine._check_visible_target
    for tool in ("reply", "send_emoji", "send_image"):
        invocation = SimpleNamespace(tool_name=tool, arguments={"msg_id": "old"})
        assert check(invocation, current)[2] == "different_request"
    assert check(SimpleNamespace(tool_name="reply", arguments={"msg_id": "social"}), current)[2] == ""
    rt.requests.finish(request)


@pytest.mark.parametrize("direct,required,kind", [
    (False, False, "Social"), (False, True, "Direct"), (True, False, "Direct"),
])
def test_mention_policy_and_event_replay(monkeypatch, direct, required, kind):
    from src.maisaka import runtime as module

    rt = runtime()
    rt.router = Router(rt.requests, _IMAGE_REQUEST_PATTERN, rt)
    rt._running = rt._force_next_timing_continue = False
    rt._agent_state = rt._STATE_STOP
    rt._last_processed_index = 0
    rt._record_external_message_interval = lambda *_: None
    rt._is_reply_effect_tracking_enabled = lambda: False
    monkeypatch.setattr(module.global_config.chat, "mentioned_bot_reply", required)
    monkeypatch.setattr(module, "is_mentioned_bot_in_message", lambda _: (True, direct, 0))
    msg = message("mention", direct=direct)
    asyncio.run(rt.register_message(msg))
    batch = rt._collect_pending_messages()
    request = rt.requests.start(msg, batch)
    assert request.request_kind == kind
    rt.requests.finish(request)
    rt._force_next_timing_continue = False
    asyncio.run(rt.register_message(msg))
    assert not rt._has_pending_messages() and not rt._force_next_timing_continue
    assert not rt.router.enqueue(msg)
    other = runtime("other")
    assert Router(other.requests, _IMAGE_REQUEST_PATTERN).enqueue(message("mention", "other"))


@pytest.mark.parametrize("real_lock", [False, True])
def test_database_lock_keeps_direct_and_does_not_force_next_social(monkeypatch, tmp_path, real_lock):
    import sqlite3
    from src.maisaka import image_threads, runtime as module
    from src.maisaka.builtin_tool import generate_image

    rt = runtime()
    rt.router = Router(rt.requests, _IMAGE_REQUEST_PATTERN, rt)
    rt._running = rt._force_next_timing_continue = False
    rt._last_processed_index = 0
    rt._agent_state = rt._STATE_STOP
    rt._is_reply_effect_tracking_enabled = lambda: False
    rt._record_external_message_interval = lambda *_: None
    monkeypatch.setattr(module, "is_mentioned_bot_in_message", lambda m: (m.is_at, m.is_at, int(m.is_at)))
    def locked(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(image_threads, "_DB", tmp_path / "locked.sqlite")
    if not real_lock:
        monkeypatch.setattr(image_threads, "_connect", locked)
    first, next_msg = message("first"), message("social", direct=False)
    first.raw_message = SimpleNamespace(components=[type("ReplyComponent", (), {"target_message_id": "q"})()])
    rt.find_source_message_by_id = lambda mid: first if mid == "first" else None
    if real_lock:
        db = image_threads._connect()
        try:
            db.execute("BEGIN IMMEDIATE")
            asyncio.run(rt.register_message(first))
        finally:
            db.rollback()
            db.close()
    else:
        asyncio.run(rt.register_message(first))
    asyncio.run(rt.register_message(next_msg))
    assert not rt._force_next_timing_continue
    batch = rt._collect_pending_messages()
    assert batch == [first]
    owner = rt.requests.start(first, batch)
    assert owner.request_kind == "Direct" and owner.image_unavailable
    rt._reasoning_engine._sync_image_tasks(batch)
    reply = SimpleNamespace(tool_name="reply", arguments={"msg_id": "first"})
    assert rt._reasoning_engine._check_visible_target(reply, first)[2] == ""
    ctx = SimpleNamespace(runtime=rt, build_failure_result=lambda name, reason: reason)
    call = SimpleNamespace(tool_name="generate_image", arguments={"msg_id": "first", "prompt": "cat"})
    assert "不可用" in asyncio.run(generate_image.handle_tool(ctx, call))
    rt.requests.finish(owner)
    social = rt.requests.start(next_msg, rt._collect_pending_messages())
    assert social.request_kind == "Social" and not social.image_unavailable
    rt.requests.finish(social)


def test_verified_image_followup_before_another_mention(monkeypatch, tmp_path):
    from src.maisaka import image_threads as threads, reasoning_engine as engine
    from src.maisaka.reply_target_guard import evaluate_runtime_target

    monkeypatch.setattr(threads, "_DB", tmp_path / "threads.sqlite")
    monkeypatch.setattr(engine, "load_image_task", lambda *_: None)
    rt = runtime()
    rt._last_processed_index = 0
    router = Router(rt.requests, _IMAGE_REQUEST_PATTERN, rt, engine._IMAGE_NEW_REQUEST_PATTERN)
    root = message("root")
    root.message_info.additional_config = {"at_bot": True}
    tid = threads.create_thread("group", "uroot", "root")["id"]
    threads.record_question(tid, "group", "uroot", ["question"], "画猫", "背景？")
    reply = type("ReplyComponent", (), {"target_message_id": "question"})()
    follow = message("follow", direct=False)
    follow.raw_message = SimpleNamespace(components=[reply])
    follow.processed_plain_text = "蓝色背景"
    follow.message_info.user_info = root.message_info.user_info
    later = message("later")
    rt.find_source_message_by_id = {"root": root, "follow": follow, "later": later}.get
    wrong = message("wrong", direct=False)
    wrong.raw_message = follow.raw_message
    assert router.enqueue(wrong) and not rt.requests.pending
    fresh = message("fresh")
    fresh.raw_message = follow.raw_message
    fresh.message_info.user_info = root.message_info.user_info
    fresh.processed_plain_text = "画一张新图"
    assert router.enqueue(fresh)
    assert rt.requests.pending["fresh"].image_thread_id is None
    rt.requests.discard([fresh])
    rt.message_cache = [follow, later]
    assert router.enqueue(follow) and router.enqueue(later)
    assert threads.get_thread(tid)["deadline"] is None
    assert not threads.expire_due_threads(now=follow.timestamp.timestamp() + 600)
    assert threads.timeout_notice_status(tid) is None
    batch = rt._collect_pending_messages()
    assert batch == [follow]
    owner = rt.requests.start(follow, batch)
    assert owner.request_kind == "Image" and owner.image_thread_id == tid
    rt._reasoning_engine._sync_image_tasks(batch)
    assert threads.thread_context(tid)["supplements"] == ["蓝色背景"]
    assert evaluate_runtime_target(rt, follow, 180, later.timestamp.timestamp()).allowed
    assert evaluate_runtime_target(rt, follow, 180, later.timestamp.timestamp() + 600).allowed
    rt.requests.finish(owner)
    assert rt._collect_pending_messages() == [later]
    assert list(rt.requests.pending) == ["later"]


@pytest.mark.parametrize("failure,expected", [
    ("model", RequestState.FAILED), ("send", RequestState.FAILED),
    ("unknown", RequestState.DELIVERY_UNKNOWN), ("silent", RequestState.COMPLETED),
])
def test_poke_outcome_uses_session_registry(monkeypatch, failure, expected):
    from src.plugins import nonebot_plugin_codex_chat as plugin
    from src.common.database import affinity_store

    rt = runtime()
    router = Router(rt.requests, _IMAGE_REQUEST_PATTERN, rt)
    rt._running = True
    monkeypatch.setattr(plugin, "evaluate_affinity_event", AsyncMock())
    monkeypatch.setattr(plugin, "_poke_recent_replies", {})
    monkeypatch.setattr(affinity_store, "get_or_create_affinity", lambda _: None)
    monkeypatch.setattr(plugin, "get_mood_label", lambda: "ok")
    answer = '{"reply":"","poke":false}' if failure == "silent" else '{"reply":"你好","poke":false}'
    monkeypatch.setattr(plugin, "generate_text", AsyncMock(return_value=SimpleNamespace(ok=failure != "model", text=answer)))
    error = plugin.DeliveryUncertainError("unknown") if failure == "unknown" else RuntimeError("failed")
    send = AsyncMock(side_effect=error)
    monkeypatch.setattr(plugin, "send_onebot_message", send)
    bot = SimpleNamespace(get_group_member_info=AsyncMock(return_value={"nickname": "tester"}))
    seen = []

    async def handle(request):
        assert rt.current_request is request
        seen.append(request)
        return await plugin._run_poke(request, bot=bot, allow_poke=False)

    asyncio.run(router.poke(SimpleNamespace(group_id=1, user_id=2), handle))
    assert seen[0].state == expected and not rt.requests._active and not router._pokes
    assert send.await_count == int(failure in {"send", "unknown"})


def test_visible_target_cannot_borrow_another_mention():
    rt = runtime()
    first, second = message("a"), message("b")
    rt.message_cache = [first, second]
    owner = rt.requests.start(first, [first])
    invocation = SimpleNamespace(tool_name="reply", arguments={"msg_id": "b"})
    check = rt._reasoning_engine._check_visible_target
    assert check(invocation, first)[2] == "different_request"
    image = SimpleNamespace(tool_name="send_image", arguments={"media_index": "b"})
    assert check(image, first) == ("a", first, "")
    rt.requests.finish(owner)
