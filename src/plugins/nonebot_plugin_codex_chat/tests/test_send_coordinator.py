import asyncio
import importlib
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest


def run(scenario):
    return asyncio.run(asyncio.wait_for(scenario(), 3))


def test_actual_send_service_aliases_share_state():
    canonical = importlib.import_module("src.services.send_service")
    alias = importlib.import_module(
        "src.plugins.nonebot_plugin_codex_chat.maibot_core.services.send_service"
    )
    assert canonical.DeliveryUncertainError is alias.DeliveryUncertainError
    assert canonical._session_send_cooldown is alias._session_send_cooldown
    original = canonical.clear_host_send_interceptor()
    try:
        assert alias.set_host_send_interceptor(object()) is None
        assert canonical.clear_host_send_interceptor() is not None
    finally:
        canonical.set_host_send_interceptor(original)


def test_running_cancel_keeps_lock_and_returns_receipt():
    from src.services.send_cooldown import SessionSendCooldown

    async def scenario():
        cooldown = SessionSendCooldown()
        entered, release = asyncio.Event(), asyncio.Event()
        calls = []

        async def send(label):
            calls.append(label)
            if label == "first":
                entered.set()
                await release.wait()
            return label

        first = asyncio.create_task(cooldown.send("a", 3, lambda: send("first")))
        await entered.wait()
        first.cancel()
        second = asyncio.create_task(cooldown.send("a", 3, lambda: send("second")))
        queued = asyncio.create_task(cooldown.send("a", 3, lambda: send("queued")))
        await asyncio.sleep(0)
        queued.cancel()
        with pytest.raises(asyncio.CancelledError):
            await queued
        first.cancel()
        try:
            assert await cooldown.send("b", 3, lambda: send("other")) == ("other", 0)
            assert calls == ["first", "other"]
        finally:
            release.set()
        assert await first == ("first", 0)
        result, remaining = await second
        assert result is None and remaining > 0
        assert calls == ["first", "other"]
    run(scenario)


def test_captured_reply_rejects_missing_receipt():
    from src.plugins.nonebot_plugin_codex_chat.onebot_reply import send_captured_reply
    from src.services.send_service import DeliveryUncertainError

    async def scenario():
        calls = []

        async def api(*args, **kwargs):
            calls.append(args)
            return {}

        account = Mock()
        with pytest.raises(DeliveryUncertainError):
            await send_captured_reply(
                SimpleNamespace(call_api=api), SimpleNamespace(text="reply", raw=None),
                {}, is_group=True, target_id="100", bot_self_id="200", ttl_seconds=600,
                on_delivered=account,
            )
        assert calls == [("send_group_msg",)]
        account.assert_not_called()
    run(scenario)


@pytest.mark.parametrize("outcome", ["success", "timeout", "malformed"])
def test_host_send_transaction_and_no_fallback(monkeypatch, outcome):
    from src.plugins import nonebot_plugin_codex_chat as plugin
    from src.services import send_service
    from src.services.send_cooldown import SessionSendCooldown, _shared

    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()
        async def api(name, **params):
            assert name == "send_group_msg"
            assert params["message"][0].data["id"] == "-18"
            entered.set()
            await release.wait()
            if outcome == "timeout":
                raise TimeoutError
            return {"message_id": -90 if outcome == "success" else True}

        bot = SimpleNamespace(self_id="200", call_api=AsyncMock(side_effect=api))
        monkeypatch.setattr(plugin, "_onebot_bots_by_self_id", {"200": bot})
        monkeypatch.setattr(plugin, "_inbound_route_by_message_id", {
            "-18": {"is_group": True, "target_id": "100", "bot_self_id": "200", "ts": time.time()},
        })
        monkeypatch.setattr(_shared, "interceptor", plugin._codex_chat_host_send_interceptor)
        monkeypatch.setattr(_shared, "uncertain_targets", {})
        monkeypatch.setattr(send_service, "_session_send_cooldown", SessionSendCooldown())
        monkeypatch.setattr(send_service, "_visible_send_cooldown_seconds", lambda: 3)
        monkeypatch.setattr(send_service, "_invoke_send_hook", AsyncMock(side_effect=lambda *a, **kw: (
            SimpleNamespace(aborted=False, kwargs={}), a[1],
        )))
        storage = AsyncMock(side_effect=OSError("storage unavailable"))
        history = Mock()
        spoken = Mock()
        fallback = Mock(side_effect=AssertionError("must not use fallback"))
        monkeypatch.setattr(plugin, "note_bot_spoke", spoken)
        monkeypatch.setattr(send_service, "_store_sent_message", storage)
        monkeypatch.setattr(send_service, "_sync_sent_message_to_maisaka_history", history)
        monkeypatch.setattr(send_service, "get_platform_io_manager", fallback)
        outbound = SimpleNamespace(
            message_id="local", session_id="coordinator-test", platform="onebot.v11",
            message_info=SimpleNamespace(group_info=SimpleNamespace(group_id="100"), user_info=None),
            processed_plain_text="confirmed", raw_message=None, reply_to="-18",
        )

        def send():
            return send_service.send_session_message_with_message(
                outbound, reply_message_id="-18", sync_to_maisaka_history=True,
            )

        task = asyncio.create_task(send())
        await entered.wait()
        task.cancel()
        waiting = asyncio.create_task(send())
        await asyncio.sleep(0)
        task.cancel()
        assert not waiting.done()
        release.set()
        if outcome == "success":
            assert (await task).message_id == "-90"
            assert await waiting is None
            storage.assert_awaited_once()
            history.assert_called_once()
            spoken.assert_called_once_with("100", "-90")
        else:
            for attempt in (task, waiting):
                with pytest.raises(send_service.DeliveryUncertainError):
                    await attempt
            storage.assert_not_awaited()
            history.assert_not_called()
            spoken.assert_not_called()
            assert not send_service._session_send_cooldown.remaining("coordinator-test", 3)
        fallback.assert_not_called()
        bot.call_api.assert_awaited_once()
    run(scenario)


def test_target_lock_shared_with_direct_send_and_recall_before_transport(monkeypatch):
    from src.plugins.nonebot_plugin_codex_chat import onebot_reply
    from src.services.send_cooldown import SessionSendCooldown

    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()
        recalled = set()
        calls = []

        async def api(name, group_id, message):
            calls.append((group_id, message))
            if message == "first":
                entered.set()
                await release.wait()
            return {"message_id": -7}

        monkeypatch.setattr(onebot_reply._shared, "targets", SessionSendCooldown())
        monkeypatch.setattr(onebot_reply, "was_recalled", lambda _, group, origin: (group, origin) in recalled)
        bot = SimpleNamespace(self_id="2", call_api=api)
        send = onebot_reply.send_onebot_message
        first = asyncio.create_task(send(bot, is_group=True, target_id="100", message="first"))
        await entered.wait()
        queued = asyncio.create_task(send(bot, is_group=True, target_id="100", message="second", origin_id="-8"))
        assert await send(bot, is_group=True, target_id="101", message="other") == {"message_id": -7}
        recalled.add(("100", "-8"))
        release.set()
        assert await queued is None
        assert await first == {"message_id": -7}
        assert calls == [(100, "first"), (101, "other")]
    run(scenario)


def test_registry_preserves_delivery_unknown():
    from src.core.tooling import ToolInvocation, ToolRegistry, ToolSpec
    from src.services.send_cooldown import DeliveryUncertainError

    registry = ToolRegistry()
    provider = SimpleNamespace(
        list_tools=AsyncMock(return_value=[ToolSpec(name="send_image", description="test")]),
        invoke=AsyncMock(side_effect=DeliveryUncertainError("lost receipt")),
    )
    registry.register_provider(provider)
    result = asyncio.run(registry.invoke(ToolInvocation(tool_name="send_image", arguments={}, call_id="one")))
    assert not result.success
    assert result.metadata == {"pause_execution": True, "delivery_uncertain": True}


@pytest.mark.parametrize("receipt,count", [({}, 0), ({"message_id": "-15"}, 1)])
def test_capture_handler_counts_and_confirms_only_real_receipts(monkeypatch, receipt, count):
    from src.plugins import nonebot_plugin_codex_chat as plugin
    from src.plugins.nonebot_plugin_codex_chat import proactive_mood
    from src.services import send_service

    monkeypatch.setattr(plugin, "GroupMessageEvent", SimpleNamespace)
    event = SimpleNamespace(group_id=10)
    bot = SimpleNamespace(self_id="1", call_api=AsyncMock(return_value=receipt))
    reply = SimpleNamespace(
        text="hello", raw=SimpleNamespace(session_id="capture-test", message_id="local", processed_plain_text="hello"),
        reply_to_message_id="", mood_reservation="reservation",
    )
    confirm, note, sync, store = Mock(return_value=True), Mock(), Mock(), AsyncMock()
    monkeypatch.setattr(proactive_mood, "confirm_delivered", confirm)
    monkeypatch.setattr(plugin, "note_bot_spoke", note)
    monkeypatch.setattr(send_service, "_sync_sent_message_to_maisaka_history", sync)
    monkeypatch.setattr(send_service, "_store_sent_message", store)
    assert asyncio.run(plugin._deliver_captured_replies(event, bot, [reply])) == count
    assert confirm.call_count == note.call_count == sync.call_count == store.await_count == count
    assert reply.raw.message_id == ("-15" if count else "local")
    bot.call_api.assert_awaited_once()


def test_poke_text_reply_uses_coordinator(monkeypatch):
    from src.plugins import nonebot_plugin_codex_chat as plugin
    from src.plugins.nonebot_plugin_codex_chat import poke_service
    from src.common.database import affinity_store

    event = SimpleNamespace(group_id=10, user_id=2, is_tome=lambda: True)
    bot = SimpleNamespace(self_id="1", get_group_member_info=AsyncMock(return_value={"card": "friend"}))
    monkeypatch.setattr(plugin, "PokeNotifyEvent", SimpleNamespace)
    monkeypatch.setattr(plugin, "plugin_config", SimpleNamespace(
        codex_chat_enable=True, allowed_groups_list=[], codex_chat_poke_probability=0,
    ))
    monkeypatch.setattr(plugin, "_poke_cooldowns", {})
    monkeypatch.setattr(plugin, "_poke_recent_replies", {})
    monkeypatch.setattr(poke_service, "recently_poked", lambda *a: False)
    monkeypatch.setattr(affinity_store, "get_or_create_affinity", lambda *a: None)
    monkeypatch.setattr(plugin, "evaluate_affinity_event", AsyncMock())
    monkeypatch.setattr(plugin, "generate_text", AsyncMock(return_value=SimpleNamespace(
        ok=True, text='{"reply":"hello","poke":false}',
    )))
    send = AsyncMock()
    monkeypatch.setattr(plugin, "send_onebot_message", send)
    monkeypatch.setattr(plugin, "_account_group_delivery", Mock())
    asyncio.run(plugin._handle_poke(event, bot))
    send.assert_awaited_once()
    assert send.await_args.kwargs["target_id"] == "10"
    assert plugin._poke_recent_replies[(10, 2)] == []
    send.await_args.kwargs["on_delivered"]("-8")
    assert plugin._poke_recent_replies[(10, 2)] == ["hello"]


def test_late_recall_and_accounting_finish_before_unlock(monkeypatch):
    from src.plugins.nonebot_plugin_codex_chat import onebot_reply
    from src.services.send_cooldown import SessionSendCooldown

    async def scenario():
        entered, receipt, bookkeeping = (asyncio.Event() for _ in range(3))
        recalled = False
        calls = []

        async def api(name, **params):
            calls.append(params["message"])
            if params["message"] == "first":
                entered.set()
                await receipt.wait()
            return {"message_id": -7}

        async def account(mid):
            assert mid == "-7"
            await bookkeeping.wait()

        monkeypatch.setattr(onebot_reply._shared, "targets", SessionSendCooldown())
        monkeypatch.setattr(onebot_reply, "was_recalled", lambda *a: recalled)
        bot = SimpleNamespace(self_id="2", call_api=api, delete_msg=AsyncMock())
        send = onebot_reply.send_onebot_message
        first = asyncio.create_task(send(
            bot, is_group=True, target_id="100", message="first", origin_id="-8", on_delivered=account,
        ))
        await entered.wait()
        first.cancel()
        second = asyncio.create_task(send(bot, is_group=True, target_id="100", message="second"))
        recalled = True
        receipt.set()
        try:
            await asyncio.sleep(0)
            first.cancel()
            await asyncio.sleep(0)
            assert calls == ["first"]
        finally:
            bookkeeping.set()
        assert await first == await second == {"message_id": -7}
        bot.delete_msg.assert_awaited_once_with(message_id=-7)
    run(scenario)


def test_planner_rejects_uncertain_target_without_claiming_answer(monkeypatch):
    from src.maisaka.reasoning_engine import MaisakaReasoningEngine, _requires_direct_reply
    from src.services.send_cooldown import _shared, mark_uncertain

    monkeypatch.setattr(_shared, "uncertain_targets", {})
    runtime = SimpleNamespace(session_id="uncertain-session", _answered_msg_ids=set())
    anchor = SimpleNamespace(message_id="-9")
    mark_uncertain(runtime.session_id, anchor.message_id)
    engine = SimpleNamespace(_runtime=runtime)
    invocation = SimpleNamespace(arguments={"msg_id": "-9"})
    assert MaisakaReasoningEngine._check_visible_target(engine, invocation, anchor) == (
        "-9", None, "delivery_uncertain",
    )
    assert not _requires_direct_reply(runtime, anchor)
    assert not runtime._answered_msg_ids


def test_cancel_after_preparation_but_before_target_lock_never_sends(monkeypatch):
    from src.plugins.nonebot_plugin_codex_chat import onebot_reply
    from src.services.send_cooldown import SessionSendCooldown

    async def scenario():
        started, release, queued = (asyncio.Event() for _ in range(3))
        async def api(name, **kwargs):
            started.set()
            await release.wait()
            return {"message_id": -1}
        bot = SimpleNamespace(self_id="2", call_api=AsyncMock(side_effect=api))
        monkeypatch.setattr(onebot_reply._shared, "targets", SessionSendCooldown())
        outer = SessionSendCooldown()
        send = lambda: onebot_reply.send_onebot_message(bot, is_group=True, target_id="100", message="text")

        async def nested():
            queued.set()
            return await send()

        first = asyncio.create_task(send())
        await started.wait()
        second = asyncio.create_task(outer.send("session", 3, nested, entered=False))
        await queued.wait()
        second.cancel()
        try:
            with pytest.raises(asyncio.CancelledError):
                await second
        finally:
            release.set()
        await first
        bot.call_api.assert_awaited_once()
        assert not outer.remaining("session", 3)
    run(scenario)


def test_broker_does_not_try_next_driver_on_uncertain_delivery():
    from src.platform_io.manager import PlatformIOManager
    from src.platform_io.types import RouteKey
    from src.services.send_cooldown import DeliveryUncertainError

    def driver(name, send):
        return SimpleNamespace(driver_id=name, descriptor=SimpleNamespace(kind=None), send_message=send)

    first = AsyncMock(side_effect=DeliveryUncertainError("timeout"))
    second = AsyncMock()
    manager = PlatformIOManager()
    manager.resolve_drivers = lambda _: [driver("first", first), driver("second", second)]
    message = SimpleNamespace(message_id="broker-test", message_info=SimpleNamespace(
        additional_config={}, group_info=SimpleNamespace(group_id="10"), user_info=None,
    ))
    with pytest.raises(DeliveryUncertainError):
        asyncio.run(manager.send_message(message, RouteKey("onebot.v11", account_id="1")))
    first.assert_awaited_once()
    second.assert_not_awaited()
