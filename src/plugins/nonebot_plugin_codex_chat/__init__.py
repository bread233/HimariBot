from __future__ import annotations

import asyncio
import time
import traceback
from typing import Any, Awaitable, Callable, Optional

from nonebot import get_driver, logger, on_message, on_notice
from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent, MessageEvent, MessageSegment, PokeNotifyEvent
from nonebot.params import EventMessage

from .config import get_config
from .maibot_core.common.output_validation import invalid_output_reason
from .maibot_core.bridge import MaibotInboundMessage, handle_inbound_message
from .maibot_core.codex_llm_adapter import generate_text
from .maibot_core.config.config import global_config
from .maibot_core.time_utils import normalize_unix_timestamp
from .maibot_core.bootstrap import bootstrap_src_alias

bootstrap_src_alias()

from .onebot_reply import (
    build_onebot_message,
    receipt_message_id,
    resolve_reply_message_id,
    send_captured_reply,
    send_onebot_message,
    validate_reply_route,
)

from .affinity_query_helper import build_affinity_query_reply, is_affinity_query
from .mood_state import get_mood_label
from .mood_events import note_bot_spoke, note_group_activity, note_targeted_mood
from .affinity_evaluator import evaluate_affinity_event
from src.services.send_cooldown import DeliveryUncertainError
from src.emoji_system.emoji_manager import emoji_manager
from src.prompt.prompt_manager import prompt_manager

__plugin_meta__ = {
    "name": "codex_chat",
    "description": "最小化 Codex CLI 接入插件",
    "usage": "群聊中按触发条件调用 Codex CLI",
}

plugin_config = get_config()
_codex_chat = on_message(priority=plugin_config.codex_chat_command_priority, block=False)
_codex_poke = on_notice(
    rule=lambda event: isinstance(event, PokeNotifyEvent),
    priority=plugin_config.codex_chat_command_priority,
    block=False,
)
driver = get_driver()
_webui_server: Any | None = None


@driver.on_startup
async def _start_codex_chat_webui() -> None:
    global _webui_server
    if not global_config.webui.enabled:
        logger.info("codex_chat WebUI disabled by configuration")
        return
    try:
        from .maibot_core.webui.webui_server import get_threaded_webui_server

        _webui_server = get_threaded_webui_server()
        _webui_server.start()
        logger.info(f"codex_chat WebUI starting on {global_config.webui.host}:{global_config.webui.port}")
    except Exception:
        logger.exception("codex_chat WebUI startup failed")


@driver.on_shutdown
async def _stop_codex_chat_webui() -> None:
    global _webui_server
    if _webui_server is not None:
        try:
            await _webui_server.shutdown()
        except Exception:
            logger.exception("codex_chat WebUI shutdown failed")
        finally:
            _webui_server = None

_superusers = {str(x) for x in (getattr(driver.config, "superusers", set()) or set())}
_poke_cooldowns: dict[tuple[int, int], float] = {}  # 每个群内的每位用户独立冷却 30 秒
_affinity_tasks: set[asyncio.Task] = set()
_poke_recent_replies: dict[tuple[int, int], list[str]] = {}


def _ensure_maibot_prompts_loaded() -> None:
    if "emoji_selection" in prompt_manager.prompts:
        return
    prompt_manager.load_prompts()
    logger.info(
        f"codex_chat_prompt_manager_loaded count={len(prompt_manager.prompts)} "
        f"has_emoji_selection={'emoji_selection' in prompt_manager.prompts}"
    )


def _ensure_maibot_emojis_loaded() -> None:
    if emoji_manager.emojis:
        return
    emoji_manager.load_emojis_from_db()
    logger.info(
        f"codex_chat_emoji_manager_bootstrap_state id={id(emoji_manager)} "
        f"class={emoji_manager.__class__} "
        f"module={emoji_manager.__class__.__module__} "
        f"emoji_count={len(emoji_manager.emojis)}"
    )


_ensure_maibot_prompts_loaded()
_ensure_maibot_emojis_loaded()
logger.info("codex_chat minimal bootstrap loaded")


_HOST_TARGET_TTL_SECONDS = 600
_INBOUND_ROUTE_TTL_SECONDS = 7200  # 异步生图引用路由保留两小时。
_host_target_registry: dict[str, tuple[Bot, dict[str, Any]]] = {}
_onebot_bots_by_self_id: dict[str, Bot] = {}
_inbound_route_by_message_id: dict[str, dict[str, Any]] = {}


def _extract_onebot_at_targets(message: Any) -> set[str]:
    """提取 OneBot V11 消息里明确 @ 的用户目标。@all 不算定向他人。"""

    targets: set[str] = set()
    try:
        iterator = iter(message)
    except TypeError:
        return targets

    for segment in iterator:
        try:
            segment_type = str(getattr(segment, "type", "") or "").strip()
            data = getattr(segment, "data", None)
            if segment_type != "at" or not isinstance(data, dict):
                continue
            qq = str(data.get("qq") or "").strip()
            if qq and qq.lower() != "all":
                targets.add(qq)
        except Exception:
            continue
    return targets


def _remember_target(event: MessageEvent, bot: Bot) -> None:
    """记录最近一次入站事件对应的 NoneBot Bot 与目标。"""

    if isinstance(event, GroupMessageEvent):
        group_id = str(getattr(event, "group_id", "") or "").strip()
        if not group_id:
            return
        key = f"onebot.v11:group:{group_id}"
        info: dict[str, Any] = {
            "is_group": True,
            "target_id": group_id,
            "ts": time.time(),
        }
    else:
        user_id = str(getattr(event, "user_id", "") or "").strip()
        if not user_id:
            return
        key = f"onebot.v11:private:{user_id}"
        info = {
            "is_group": False,
            "target_id": user_id,
            "ts": time.time(),
        }
    _host_target_registry[key] = (bot, info)
    bot_self_id = str(getattr(bot, "self_id", "") or "").strip()
    if bot_self_id:
        _onebot_bots_by_self_id[bot_self_id] = bot
    now = time.time()
    expired_keys = [k for k, (_, v) in _host_target_registry.items() if now - float(v.get("ts", 0)) > _HOST_TARGET_TTL_SECONDS]
    for k in expired_keys:
        _host_target_registry.pop(k, None)


def _record_inbound_route(event: MessageEvent, bot: Bot) -> None:
    """记录入站 event.message_id -> (is_group, target_id, bot_self_id)。

    fix30: 这是 outbound host_send_interceptor 解析发送目标的主索引,
    通过 reply_message_id / message.reply_to / reply_message.message_id 查回。
    """

    event_message_id = str(getattr(event, "message_id", "") or "").strip()
    if not event_message_id:
        return
    bot_self_id = str(getattr(bot, "self_id", "") or "").strip()
    if isinstance(event, GroupMessageEvent):
        group_id = str(getattr(event, "group_id", "") or "").strip()
        if not group_id:
            return
        is_group = True
        target_id = group_id
    else:
        user_id = str(getattr(event, "user_id", "") or "").strip()
        if not user_id:
            return
        is_group = False
        target_id = user_id
    _inbound_route_by_message_id[event_message_id] = {
        "is_group": is_group,
        "target_id": target_id,
        "bot_self_id": bot_self_id,
        "ts": time.time(),
    }
    now = time.time()
    expired = [
        k for k, v in _inbound_route_by_message_id.items()
        if now - float(v.get("ts", 0)) > _INBOUND_ROUTE_TTL_SECONDS
    ]
    for k in expired:
        _inbound_route_by_message_id.pop(k, None)


def bound_group_bot(source_id: str, bot_id: str, group_id: str) -> Optional[Bot]:
    """人物工具只允许使用本条入站消息对应的机器人，不使用单机器人兜底。"""
    valid, _ = validate_reply_route(
        _inbound_route_by_message_id, source_id, is_group=True, target_id=group_id,
        bot_self_id=bot_id, ttl_seconds=_INBOUND_ROUTE_TTL_SECONDS,
    )
    bot = _onebot_bots_by_self_id.get(bot_id)
    if (valid and bot_id and _inbound_route_by_message_id[valid].get("bot_self_id") == bot_id
            and str(getattr(bot, "self_id", "")) == bot_id):
        return bot
    return None


def _lookup_inbound_route(
    message: Any,
    reply_message_id: str = "",
    reply_message: Any = None,
) -> Optional[dict[str, Any]]:
    """按优先级查 _inbound_route_by_message_id:
    1. reply_message_id (显式参数)
    2. message.reply_to (outbound SessionMessage 上的 reply_to 字段)
    3. reply_message.message_id (被引用消息对象的 message_id)
    """

    candidates: list[str] = []
    if reply_message_id:
        candidates.append(str(reply_message_id).strip())
    if message is not None:
        reply_to = str(getattr(message, "reply_to", "") or "").strip()
        if reply_to:
            candidates.append(reply_to)
    if reply_message is not None:
        rm_msg_id = str(getattr(reply_message, "message_id", "") or "").strip()
        if rm_msg_id:
            candidates.append(rm_msg_id)
    now = time.time()
    for mid in candidates:
        if not mid:
            continue
        record = _inbound_route_by_message_id.get(mid)
        if record is None:
            continue
        if now - float(record.get("ts", 0)) > _INBOUND_ROUTE_TTL_SECONDS:
            _inbound_route_by_message_id.pop(mid, None)
            continue
        return record
    return None


def _extract_outbound_target(message: Any) -> Optional[tuple[bool, str, str, str]]:
    """从 outbound SessionMessage 自身 message_info 提取 (is_group, target_id, message_group_id, message_user_id)。

    严格禁止从 registry 取 target_id (fix29 修复串台 bug)。
    """

    if message is None:
        return None
    platform = str(getattr(message, "platform", "") or "").strip()
    if platform and platform != "onebot.v11":
        return None

    group_id = ""
    user_id = ""
    message_info = getattr(message, "message_info", None)
    if message_info is not None:
        group_info = getattr(message_info, "group_info", None)
        user_info = getattr(message_info, "user_info", None)
        if group_info is not None:
            group_id = str(getattr(group_info, "group_id", "") or "").strip()
        if user_info is not None:
            user_id = str(getattr(user_info, "user_id", "") or "").strip()

    if group_id:
        return True, group_id, group_id, user_id
    if user_id:
        return False, user_id, group_id, user_id
    return None


def _pick_onebot_bot(message: Any) -> Optional[Bot]:
    """为出站消息挑选 NoneBot Bot。

    严格只使用 _onebot_bots_by_self_id (按 self_id 索引), 不从 registry 群号里取 bot。
    多 bot 时按 message 自带 self_id (或 additional_config.bot_self_id) 匹配;
    无法消解时返回 None (不拦截, 不 fallback 到任意 bot)。
    """

    if not _onebot_bots_by_self_id:
        return None
    if len(_onebot_bots_by_self_id) == 1:
        return next(iter(_onebot_bots_by_self_id.values()))

    target_self_id = ""
    if message is not None:
        target_self_id = str(getattr(message, "self_id", "") or "").strip()
        if not target_self_id:
            message_info = getattr(message, "message_info", None)
            if message_info is not None:
                add_cfg = getattr(message_info, "additional_config", None) or {}
                target_self_id = str(
                    add_cfg.get("platform_io_target_self_id")
                    or add_cfg.get("bot_self_id")
                    or ""
                ).strip()
    if target_self_id and target_self_id in _onebot_bots_by_self_id:
        return _onebot_bots_by_self_id[target_self_id]
    return None


def _build_onebot_message_text(message: Any) -> tuple[Optional[str], list[str]]:
    """从 SessionMessage 提取纯文本及非文本组件类型列表。"""

    plain_text = str(getattr(message, "processed_plain_text", "") or "").strip()
    non_text_kinds: list[str] = []
    raw_message = getattr(message, "raw_message", None)
    components = getattr(raw_message, "components", None) if raw_message is not None else None
    if components:
        for component in components:
            format_name = getattr(component, "format_name", None)
            kind = format_name() if callable(format_name) else (format_name or type(component).__name__)
            if kind != "text":
                non_text_kinds.append(str(kind))
    if plain_text:
        return plain_text, non_text_kinds
    if non_text_kinds:
        return None, non_text_kinds
    return None, []


async def _build_onebot_message(
    message: Any,
    validated_reply_message_id: str = "",
    *, bot: Any = None, group_id: str = "",
) -> tuple[Optional[Any], list[str]]:
    """从 SessionMessage 构建 NoneBot Message，支持文本 + 图片 + 表情组件。

    返回 (Message | None, unsupported_kinds)。
    - 有可发送片段时返回 (Message, unsupported_kinds)
    - 全部不支持时返回 ([], unsupported_kinds)
    - 失败时返回 (None, unsupported_kinds)
    """

    try:
        return await build_onebot_message(message, validated_reply_message_id, bot=bot, group_id=group_id)
    except Exception as exc:
        logger.warning(f"codex_chat_host_send_message_build_failed error={type(exc).__name__}: {exc}")
        return None, []


async def _codex_chat_host_send_interceptor(
    message: Any,
    reply_message_id: str = "",
    reply_message: Any = None,
) -> Optional[Any]:
    """宿主层接管 Maibot 出站消息并通过 NoneBot Bot 真实发送。

    fix30: 目标完全由 inbound route (event.message_id) 决定 (查 reply_message_id
    / message.reply_to / reply_message.message_id), 禁止:
    1. 用 outbound message_info.user_info.user_id 判定私聊目标 (那通常是 bot 自身 ID)
    2. fallback 到 bot self_id
    3. registry 中其他 group 的 stale 记录污染当前 message
    """

    # 解析 outbound 自带的 group_id (仅用于无 route 时的兜底, 不允许用 user_id 兜底)
    message_group_id = ""
    message_user_id_outbound = ""
    message_info = getattr(message, "message_info", None)
    if message_info is not None:
        group_info = getattr(message_info, "group_info", None)
        user_info = getattr(message_info, "user_info", None)
        if group_info is not None:
            message_group_id = str(getattr(group_info, "group_id", "") or "").strip()
        if user_info is not None:
            message_user_id_outbound = str(getattr(user_info, "user_id", "") or "").strip()

    # 1. 查 inbound route
    member_route = (getattr(message_info, "additional_config", None) or {}).get("direct_member_route")
    if member_route:
        source_id, expected_bot, expected_group, expected_mentions = member_route
        quote_id = resolve_reply_message_id(reply_message_id, message, reply_message)
        if (message_group_id != expected_group or (quote_id and quote_id != source_id)
                or bound_group_bot(source_id, expected_bot, expected_group) is None):
            return False
        route = _inbound_route_by_message_id[source_id]
    else:
        route = _lookup_inbound_route(message, reply_message_id, reply_message)
    if route is not None and message_group_id and (
        not route.get("is_group") or str(route.get("target_id")) != message_group_id
    ):
        logger.warning(f"codex_chat_host_send_route_mismatch target_group={message_group_id}")
        return False
    if route is not None:
        is_group = bool(route.get("is_group"))
        target_id = str(route.get("target_id", "") or "").strip()
        route_bot_self_id = str(route.get("bot_self_id", "") or "").strip()
        resolved_via = "route"
    else:
        # 2. 无 route: 兜底只允许 outbound 自带 group_id
        if not message_group_id:
            logger.warning(
                f"codex_chat_host_send_no_route platform={getattr(message, 'platform', '')} "
                f"reply_message_id={reply_message_id} "
                f"message_group_id={message_group_id} "
                f"message_user_id={message_user_id_outbound} "
                f"message_id={getattr(message, 'message_id', '')}"
            )
            return False
        is_group = True
        target_id = message_group_id
        route_bot_self_id = ""
        resolved_via = "outbound_group_fallback"

    if not target_id:
        logger.warning(
            f"codex_chat_host_send_no_target_id is_group={is_group} "
            f"reply_message_id={reply_message_id} resolved_via={resolved_via} "
            f"message_id={getattr(message, 'message_id', '')}"
        )
        return False

    # 3. 选 bot: 优先 route 自带的 bot_self_id
    if route_bot_self_id and route_bot_self_id in _onebot_bots_by_self_id:
        bot = _onebot_bots_by_self_id[route_bot_self_id]
    else:
        bot = _pick_onebot_bot(message)
    bot_self_id = str(getattr(bot, "self_id", "") or "").strip() if bot is not None else ""
    if bot is None:
        logger.warning(
            f"codex_chat_host_send_no_bot is_group={is_group} target_id={target_id} "
            f"message_group_id={message_group_id} "
            f"route_bot_self_id={route_bot_self_id} "
            f"reply_message_id={reply_message_id} "
            f"message_id={getattr(message, 'message_id', '')}"
        )
        return None

    # 4. 私聊: target_id == bot.self_id 拒绝
    if (not is_group) and target_id == bot_self_id:
        logger.warning(
            f"codex_chat_host_send_self_target_rejected is_group={is_group} "
            f"target_id={target_id} bot_self_id={bot_self_id} "
            f"reply_message_id={reply_message_id} resolved_via={resolved_via} "
            f"message_id={getattr(message, 'message_id', '')}"
        )
        return False

    requested_reply_message_id = resolve_reply_message_id(reply_message_id, message, reply_message)
    validated_reply_message_id, quote_downgrade_reason = validate_reply_route(
        _inbound_route_by_message_id,
        requested_reply_message_id,
        is_group=is_group,
        target_id=target_id,
        bot_self_id=bot_self_id,
        ttl_seconds=_INBOUND_ROUTE_TTL_SECONDS,
    )
    if requested_reply_message_id and quote_downgrade_reason:
        logger.warning(
            f"codex_chat_reply_quote_downgraded requested_reply_message_id={requested_reply_message_id} "
            f"target_id={target_id} is_group={is_group} reason={quote_downgrade_reason}"
        )

    # 5. 构建 OneBot Message（支持文本 + 图片 + 表情及已验证的引用组件）
    onebot_msg, unsupported_kinds = await _build_onebot_message(
        message,
        validated_reply_message_id=validated_reply_message_id,
        bot=bot,
        group_id=target_id if is_group and route_bot_self_id and route_bot_self_id == bot_self_id else "",
    )
    if member_route:
        # 成员可能在生成回复期间退群，不能降级为仅文字或改由其他机器人发送。
        if (not onebot_msg or bound_group_bot(source_id, expected_bot, expected_group) is not bot
                or tuple(part.data["qq"] for part in onebot_msg if part.type == "at") != expected_mentions
                or not any(part.type == "text" for part in onebot_msg)):
            return False
    if onebot_msg is None:
        if unsupported_kinds:
            logger.info(
                f"codex_chat_host_send_skip message_id={getattr(message, 'message_id', '')} "
                f"reason=unsupported_only kinds={','.join(unsupported_kinds)}"
            )
        return None

    message_id = str(getattr(message, "message_id", "") or "").strip()
    logger.info(
        f"codex_chat_host_send_intercept platform=onebot.v11 "
        f"is_group={is_group} target_id={target_id} "
        f"resolved_via={resolved_via} "
        f"message_group_id={message_group_id} "
        f"reply_message_id={reply_message_id} "
        f"requested_reply_message_id={requested_reply_message_id or '-'} "
        f"validated_reply_message_id={validated_reply_message_id or '-'} "
        f"native_reply_segment={int(bool(validated_reply_message_id))} "
        f"bot_self_id={bot_self_id} "
        f"parts={len(onebot_msg)} "
        f"non_text_kinds={','.join(unsupported_kinds) if unsupported_kinds else '-'}"
    )

    try:
        api_response = await send_onebot_message(
            bot,
            is_group=is_group,
            target_id=target_id,
            message=onebot_msg,
            origin_id=source_id if member_route else validated_reply_message_id or (
                requested_reply_message_id if resolved_via == "route" else ""
            ),
            on_delivered=lambda mid: _account_group_delivery(target_id, mid) if is_group else None,
        )
    except DeliveryUncertainError as exc:
        logger.error(
            f"codex_chat_host_send_failed message_id={message_id} "
            f"target_id={target_id} is_group={is_group} "
            f"error={type(exc).__name__}: {exc}\n{traceback.format_exc()}"
        )
        raise DeliveryUncertainError("OneBot send result unknown after API exception") from exc
    if api_response is None:
        return False
    onebot_message_id = receipt_message_id(api_response)
    if is_group:
        from src.maisaka.member_turns import remember_group_reply
        text = "".join(segment.data["text"] for segment in onebot_msg if segment.type == "text")
        remember_group_reply(bot_self_id, target_id, onebot_message_id, text)

    synthetic_message: Any
    try:
        from copy import deepcopy
        synthetic_message = deepcopy(message)
    except Exception:
        synthetic_message = message
    try:
        synthetic_message.message_id = onebot_message_id
    except Exception:
        pass

    logger.info(
        f"codex_chat_host_send_success message_id={onebot_message_id} "
        f"target_id={target_id} is_group={is_group} parts={len(onebot_msg)}"
    )
    return synthetic_message


def _register_host_send_interceptor() -> None:
    """向共享发送状态注册宿主层拦截器。"""

    try:
        from .maibot_core.services import send_service as _pkg_send_service
    except Exception as exc:
        logger.warning(
            f"codex_chat_host_send_interceptor_pkg_import_failed error={type(exc).__name__}: {exc}"
        )
        return

    previous = _pkg_send_service.set_host_send_interceptor(_codex_chat_host_send_interceptor)
    logger.info(f"codex_chat_host_send_interceptor_registered shared=True previous={previous is not None}")


_register_host_send_interceptor()


def _account_group_delivery(group_id, message_id, reservation=None):
    note_bot_spoke(str(group_id), message_id)
    from .maibot_core.outbound import get_mood_reservation
    from .proactive_mood import confirm_delivered

    reservation = reservation or get_mood_reservation()
    if reservation and confirm_delivered(str(group_id), reservation):
        logger.info(f"proactive_mood_delivered group_id={group_id}")


async def _account_captured_delivery(reply, is_group, target_id, message_id):
    if is_group:
        _account_group_delivery(target_id, message_id, reply.mood_reservation)
    raw = reply.raw
    if raw is not None and getattr(raw, "session_id", None):
        from src.services.send_service import _store_sent_message, _sync_sent_message_to_maisaka_history

        raw.message_id = message_id
        _sync_sent_message_to_maisaka_history(raw, source_kind="outbound_send")
        await _store_sent_message(raw)


@_codex_poke.handle()
async def _handle_poke(event: PokeNotifyEvent, bot: Bot):
    if not isinstance(event, PokeNotifyEvent) or not event.group_id or not event.is_tome():
        return
    if not plugin_config.codex_chat_enable:
        return
    if plugin_config.allowed_groups_list and int(event.group_id) not in plugin_config.allowed_groups_list:
        return
    group_id, user_id = int(event.group_id), int(event.user_id)
    from .poke_service import recently_poked
    from src.chat.heart_flow.heartflow_manager import heartflow_manager
    from src.chat.message_receive.chat_manager import chat_manager
    import random
    if str(user_id) == str(bot.self_id) or recently_poked(group_id, user_id):
        return
    allow_poke = random.random() < plugin_config.codex_chat_poke_probability
    cooldown_key = (group_id, user_id)
    now = time.monotonic()
    if now < _poke_cooldowns.get(cooldown_key, 0):
        return
    _poke_cooldowns[cooldown_key] = now + 30  # 在首次 await 前占位，避免并发重复触发
    try:
        session = await chat_manager.get_or_create_session("onebot.v11", str(user_id), str(group_id))
        runtime = await heartflow_manager.get_or_create_heartflow_chat(session.session_id)
        await runtime.router.poke(event, _run_poke, bot=bot, allow_poke=allow_poke)
    except Exception:
        logger.exception(f"codex_chat_poke_failed group_id={group_id} user_id={user_id}")


async def _run_poke(request, *, bot, allow_poke):
    import json
    from .poke_service import poke_member
    from src.maisaka.request_context import RequestState

    group_id, user_id = int(request.anchor_message.group_id), int(request.user_id)
    cooldown_key = (group_id, user_id)
    # 只对戳当前机器人且通过冷却的事件，复用既有情绪与好感度系统。
    task = asyncio.create_task(
        evaluate_affinity_event(str(user_id), str(group_id), "QQ戳一戳", addressed=True)
    )
    _affinity_tasks.add(task)
    task.add_done_callback(_affinity_tasks.discard)
    try:
        member = await bot.get_group_member_info(group_id=group_id, user_id=user_id)
        nickname = str(member.get("card") or member.get("nickname") or "").strip()
        if not nickname:
            logger.info(f"codex_chat_poke_skip reason=no_nickname group_id={group_id} user_id={user_id}")
            # 保留入站冷却，避免连续触发 LLM。
            return RequestState.FAILED
    except Exception as exc:
        logger.warning(f"codex_chat_poke_skip reason=member_lookup_failed error={type(exc).__name__}: {exc}")
        # 保留入站冷却，避免连续触发 LLM。
        return RequestState.FAILED

    identity = f"你的名字是{global_config.bot.nickname}。\n{global_config.personality.personality}"
    aliases = global_config.bot.alias_names
    if aliases:
        identity += f"\n你也被称为{','.join(aliases)}。"
    system_prompt = (
        f"{identity}\n你的回复风格：{global_config.personality.reply_style}\n"
        "你正在QQ群聊天。只输出JSON对象，reply为自然聊天正文字符串（可为空），poke为布尔值。自主选择文字、戳回、两者或沉默。只有允许戳回时才能选择poke=true。"
    )
    from src.common.database.affinity_store import get_or_create_affinity
    from .affinity_query_helper import affinity_level
    recent = _poke_recent_replies.setdefault(cooldown_key, [])
    affinity = get_or_create_affinity(str(user_id))
    relationship = affinity_level(affinity.affinity_score) if affinity else "未知"
    prompt = (
        f"群友「{nickname}」刚刚戳了你一下。当前心情：{get_mood_label()}。"
        f"关系：{relationship}。近期互动回复（仅供参考）：{recent}。允许戳回：{allow_poke}。"
        "结合关系与心情即兴回应，长度自然，不必每次都惊讶或反问。"
        "避免重复近期回复的措辞和句式，不要为了变化而偏离角色。"
    )
    try:
        result = await generate_text(prompt, system_prompt=system_prompt, request_type="poke_reply")
        if not result.ok:
            return RequestState.FAILED
        decision = json.loads(result.text)
        if not isinstance(decision, dict) or not isinstance(decision.get("reply"), str) or type(decision.get("poke")) is not bool:
            return RequestState.FAILED
        poke_failed = False
        if allow_poke and decision["poke"]:
            try:
                sent_poke = await poke_member(bot, group_id, user_id)
                poke_failed = not sent_poke
                logger.info(f"codex_chat_poke_back group_id={group_id} user_id={user_id} sent={sent_poke}")
            except Exception as exc:
                poke_failed = True
                logger.warning(f"codex_chat_poke_back_failed error={type(exc).__name__}: {exc}")
        if not (reply := decision["reply"].strip()):
            logger.info(f"codex_chat_poke_skip reason=empty_generation group_id={group_id} user_id={user_id}")
            # 保留入站冷却，避免连续触发 LLM。
            return RequestState.FAILED if poke_failed else RequestState.COMPLETED
        if invalid_output_reason(reply):
            logger.warning(f"codex_chat_poke_skip reason=invalid_model_output group_id={group_id} user_id={user_id}")
            return RequestState.FAILED
        reply = reply.strip(' \n\r\t\"“”').strip()
        if not reply:
            # 保留入站冷却，避免连续触发 LLM。
            return RequestState.FAILED
        def delivered(message_id):
            request.confirmed_ids.add(request.source_message_id)
            recent.append(reply)
            del recent[:-5]
            _account_group_delivery(group_id, message_id)
            logger.info(f"codex_chat_poke_sent group_id={group_id} user_id={user_id} chars={len(reply)}")

        receipt = await send_onebot_message(
            bot, is_group=True, target_id=str(group_id),
            message=MessageSegment.at(user_id) + MessageSegment.text(f" {reply}"),
            on_delivered=delivered,
        )
        return RequestState.COMPLETED if receipt else RequestState.FAILED
    except DeliveryUncertainError:
        request.uncertain_ids.add(request.source_message_id)
        logger.warning(f"codex_chat_poke_delivery_unknown group_id={group_id} user_id={user_id}")
        return RequestState.DELIVERY_UNKNOWN
    except Exception as exc:
        logger.warning(f"codex_chat_poke_skip reason=generate_or_send_failed error={type(exc).__name__}: {exc}")
        return RequestState.FAILED


@_codex_chat.handle()
async def _handle(event: MessageEvent, bot: Bot, message=EventMessage()):
    if not plugin_config.codex_chat_enable:
        return
    if isinstance(event, GroupMessageEvent):
        group_id = getattr(event, "group_id", None)
        if plugin_config.allowed_groups_list and int(group_id or 0) not in plugin_config.allowed_groups_list:
            return

    raw_message_for_addressing = getattr(event, "original_message", None) or getattr(event, "message", None) or message
    at_targets = _extract_onebot_at_targets(raw_message_for_addressing)
    bot_self_id = str(getattr(event, "self_id", None) or getattr(bot, "self_id", "") or "").strip()
    at_bot = bool(bot_self_id and bot_self_id in at_targets)
    at_others = sorted(target for target in at_targets if target != bot_self_id)
    if isinstance(event, GroupMessageEvent):
        note_group_activity(str(event.group_id), at_bot)
        if not at_bot:
            from .social_aliases import observe
            await observe(bot, event, raw_message_for_addressing)

    if isinstance(event, GroupMessageEvent) and at_others and not at_bot:
        from src.maisaka.member_turns import find_question, group_reply_text
        quotes = {str(s.data.get("id")) for s in raw_message_for_addressing if s.type == "reply"}
        group_id = str(event.group_id)
        quoted_bot = len(quotes) == 1 and group_reply_text(bot_self_id, group_id, next(iter(quotes)))
        if not quoted_bot and not find_question(bot_self_id, group_id, str(event.user_id), quotes):
            logger.info(
                f"codex_chat_trigger_skip reason=addressed_to_other "
                f"at_targets={sorted(at_targets)} bot_self_id={bot_self_id} "
                f"message_id={getattr(event, 'message_id', '')}"
            )
            return

    if at_bot:
        logger.info(
            f"codex_chat_trigger_allow reason=mentioned_bot "
            f"at_targets={sorted(at_targets)} bot_self_id={bot_self_id} "
            f"message_id={getattr(event, 'message_id', '')}"
        )

    if isinstance(event, GroupMessageEvent) and at_bot:
        raw_plain = str(raw_message_for_addressing.extract_plain_text()).strip()
        if is_affinity_query(raw_plain):
            sender = getattr(event, "sender", None)
            nickname = str(
                getattr(sender, "card", "") or getattr(sender, "nickname", "") or "你"
            )
            try:
                reply = build_affinity_query_reply(
                    str(event.user_id), nickname, get_mood_label
                )
            except Exception as exc:
                logger.exception(f"codex_chat_affinity_query_failed error={exc}")
                reply = "好感度暂时无法查询，请稍后再试。"
            try:
                await send_onebot_message(
                    bot, is_group=True, target_id=str(event.group_id), message=reply,
                    origin_id=str(event.message_id),
                    transport=lambda: bot.send(event=event, message=reply),
                    on_delivered=lambda mid: _account_group_delivery(event.group_id, mid),
                )
            except DeliveryUncertainError:
                logger.exception("codex_chat_affinity_delivery_uncertain")
            return

    _remember_target(event, bot)
    _record_inbound_route(event, bot)

    fallback_plain_text = str(message).strip()
    converted = None
    try:
        from .onebot_media import convert_onebot_segments_to_maibot_components

        raw_message = (
            getattr(event, "original_message", None)
            or getattr(event, "message", None)
            or getattr(message, "message", None)
            or message
        )
        converted = await convert_onebot_segments_to_maibot_components(
            raw_message,
            group_id=str(getattr(event, "group_id", "") or "").strip() or None,
            user_id=str(getattr(event, "user_id", "") or "").strip() or None,
            message_id=str(getattr(event, "message_id", "") or "").strip() or f"codex_chat_{getattr(event, 'message_id', '')}",
            self_id=str(getattr(bot, "self_id", "") or "").strip() or None,
            bot=bot,
            download_media=True,
        )
    except Exception as exc:
        logger.exception(f"codex_chat_convert_segments_failed error={exc}")

    plain_text = fallback_plain_text
    components = None
    raw_segments = None
    if converted is not None:
        plain_text = str(converted.plain_text or "").strip() or fallback_plain_text
        components = converted.components
        raw_segments = converted.raw_segments

    if not plain_text and not components:
        return
    if isinstance(event, GroupMessageEvent) and plain_text:
        task = asyncio.create_task(
            evaluate_affinity_event(
                str(event.user_id), str(event.group_id), plain_text, addressed=at_bot
            )
        )
        _affinity_tasks.add(task)
        task.add_done_callback(_affinity_tasks.discard)

    sender = getattr(event, "sender", None)
    sender_role = bot_role = None
    if isinstance(event, GroupMessageEvent):
        sender_role = str(getattr(sender, 'role', '') or '') or None
        try:
            bot_member = await bot.get_group_member_info(group_id=int(event.group_id), user_id=int(bot.self_id))
            bot_role = str(bot_member.get('role') or '') or None
        except Exception as exc:
            logger.warning(f'codex_chat_bot_role_unavailable group_id={event.group_id} error={exc}')
    received_at = time.time()
    event_timestamp_epoch, event_timestamp_source, timestamp_fallback_reason = normalize_unix_timestamp(
        getattr(event, "time", None),
        received_at=received_at,
    )
    if timestamp_fallback_reason:
        logger.warning(
            f"codex_chat_event_timestamp_fallback message_id={getattr(event, 'message_id', '')} "
            f"reason={timestamp_fallback_reason} received_at={received_at:.3f}"
        )
    inbound = MaibotInboundMessage(
        platform="onebot.v11",
        message_id=str(getattr(event, "message_id", "") or "").strip() or f"codex_chat_{getattr(event, 'message_id', '')}",
        user_id=str(getattr(event, "user_id", "") or "").strip(),
        user_nickname=str(getattr(sender, "nickname", "") or "").strip() or str(getattr(sender, "card", "") or "").strip() or "用户",
        user_cardname=str(getattr(sender, "card", "") or "").strip() or None,
        group_id=str(getattr(event, "group_id", "") or "").strip() or None,
        group_name=str(getattr(event, "group_name", "") or "").strip() or None,
        plain_text=plain_text,
        components=components,
        raw_segments=raw_segments,
        raw_event=event,
        bot_self_id=bot_self_id,
        sender_role=sender_role,
        bot_role=bot_role,
        sender_is_owner=plugin_config.codex_chat_owner_qq is not None and str(event.user_id) == str(plugin_config.codex_chat_owner_qq),
        at_targets=sorted(at_targets),
        at_bot=at_bot,
        at_others=at_others,
        event_timestamp_epoch=event_timestamp_epoch,
        event_timestamp_source=event_timestamp_source,
    )
    result = await handle_inbound_message(inbound)
    if not result.should_reply or not result.replies:
        return

    await _deliver_captured_replies(event, bot, result.replies)


async def _deliver_captured_replies(event, bot, replies):
    sent_count = 0
    for index, reply in enumerate(replies):
        if not reply.text or not str(reply.text).strip():
            logger.debug(f"codex_chat_send_from_maibot skip_empty index={index}")
            continue
        try:
            is_group = isinstance(event, GroupMessageEvent)
            target_id = str(
                getattr(event, "group_id" if is_group else "user_id", "") or ""
            ).strip()
            requested_reply_message_id = str(reply.reply_to_message_id or "").strip()
            response, validated_reply_message_id, downgrade_reason, onebot_message = await send_captured_reply(
                bot,
                reply,
                _inbound_route_by_message_id,
                is_group=is_group,
                target_id=target_id,
                bot_self_id=str(getattr(bot, "self_id", "") or "").strip(),
                ttl_seconds=_INBOUND_ROUTE_TTL_SECONDS,
                on_delivered=lambda mid: _account_captured_delivery(reply, is_group, target_id, mid),
            )
            if requested_reply_message_id and downgrade_reason:
                logger.warning(
                    f"codex_chat_capture_reply_quote_downgraded "
                    f"requested_reply_message_id={requested_reply_message_id} "
                    f"reason={downgrade_reason}"
                )
            if onebot_message is None:
                if reply.mood_reservation:
                    from .proactive_mood import release_expression
                    release_expression(reply.mood_reservation)
                continue
            if not receipt_message_id(response):
                raise DeliveryUncertainError("Captured reply missing confirmed receipt")
            sent_count += 1
            logger.info(
                f"codex_chat_send_from_maibot sent index={index} "
                f"requested_reply_message_id={requested_reply_message_id or '-'} "
                f"validated_reply_message_id={validated_reply_message_id or '-'} "
                f"native_reply_segment={int(bool(validated_reply_message_id))}"
            )
        except DeliveryUncertainError as exc:
            logger.warning(f"codex_chat_capture_delivery_uncertain index={index} error={exc}")
            break
        except Exception as exc:
            if getattr(reply, "mood_reservation", None):
                logger.warning(f"proactive_mood_delivery_uncertain index={index}")
            logger.exception(f"codex_chat_send_from_maibot failed index={index} error={exc}")
    logger.info(
        f"codex_chat_send_from_maibot done sent_count={sent_count} replies={len(replies)}"
    )
    return sent_count
