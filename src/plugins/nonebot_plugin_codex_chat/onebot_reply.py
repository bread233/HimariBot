from __future__ import annotations

import asyncio
import inspect
import time
from typing import Any, Optional

from nonebot.adapters.onebot.v11 import Message, MessageSegment
from nonebot import logger
from src.services.send_cooldown import DeliveryUncertainError, _shared, enter_transport
from src.utils.recall_state import send_origin_id, was_recalled


def validate_reply_route(
    routes: dict[str, dict[str, Any]],
    requested_message_id: Any,
    *,
    is_group: bool,
    target_id: str,
    bot_self_id: str,
    ttl_seconds: float,
    now: Optional[float] = None,
) -> tuple[str, str]:
    message_id = "" if requested_message_id is None else str(requested_message_id).strip()
    if not message_id:
        return "", "missing_reply_message_id"
    route = routes.get(message_id)
    if route is None:
        return "", "route_not_found"
    current = time.time() if now is None else now
    if current - float(route.get("ts", 0)) > ttl_seconds:
        return "", "route_expired"
    if bool(route.get("is_group")) != is_group:
        return "", "chat_type_mismatch"
    if str(route.get("target_id", "") or "").strip() != target_id:
        return "", "target_mismatch"
    route_bot_id = str(route.get("bot_self_id", "") or "").strip()
    if route_bot_id and route_bot_id != bot_self_id:
        return "", "bot_mismatch"
    return message_id, ""


def resolve_reply_message_id(explicit_id: Any, message: Any = None, reply_message: Any = None) -> str:
    candidates = (
        explicit_id,
        getattr(message, "reply_to", None),
        getattr(reply_message, "message_id", None),
    )
    for candidate in candidates:
        if candidate is None:
            continue
        normalized = str(candidate).strip()
        if normalized:
            return normalized
    return ""


def _component_kind(component: Any) -> str:
    format_name = getattr(component, "format_name", None)
    return format_name() if callable(format_name) else (format_name or type(component).__name__)


def valid_onebot_id(value: str) -> bool:
    return (isinstance(value, str) and 0 < len(value) <= 19 and value.isascii()
            and value.isdecimal() and value[0] != "0" and int(value) < 2**63)


async def verified_group_member(bot: Any, group_id: str, qq: str) -> Optional[dict]:
    if bot is None or not valid_onebot_id(group_id) or not valid_onebot_id(qq):
        return None
    try:
        member = await bot.call_api(
            "get_group_member_info", group_id=int(group_id), user_id=int(qq), no_cache=True,
        )
        if (isinstance(member, dict) and str(member.get("user_id")) == qq
                and str(member.get("group_id")) == group_id
                and member.get("role") in {"owner", "admin", "member"}):
            return member
    except Exception:
        logger.warning("codex_chat_group_member_verification_failed")
    return None


async def build_onebot_message(
    message: Any, validated_reply_message_id: str = "", *,
    bot: Any = None, group_id: str = "",
) -> tuple[Optional[Message], list[str]]:
    parts: list[MessageSegment] = []
    if validated_reply_message_id:
        parts.append(MessageSegment.reply(validated_reply_message_id))

    raw_message = getattr(message, "raw_message", None)
    components = getattr(raw_message, "components", None) if raw_message is not None else None
    if not components:
        plain_text = str(getattr(message, "processed_plain_text", "") or "").strip()
        if plain_text:
            parts.append(MessageSegment.text(plain_text))
        return (Message(parts), []) if parts else (None, [])

    unsupported: list[str] = []
    for component in components:
        kind = _component_kind(component)
        if kind == "reply":
            continue
        if kind == "text":
            text = str(getattr(component, "text", "") or "").strip()
            if text:
                parts.append(MessageSegment.text(text))
            continue
        if kind == "at":
            qq = str(getattr(component, "target_user_id", "") or "")
            if await verified_group_member(bot, group_id, qq):
                parts.append(MessageSegment.at(int(qq)))
                continue
            unsupported.append("at")
            continue
        if kind in {"image", "emoji"}:
            binary_data = getattr(component, "binary_data", None) or b""
            if not binary_data:
                try:
                    loader = getattr(component, "load_image_binary" if kind == "image" else "load_emoji_binary")
                    await loader()
                    binary_data = getattr(component, "binary_data", None) or b""
                except Exception:
                    continue
            if binary_data:
                parts.append(MessageSegment.image(binary_data))
            continue
        unsupported.append(str(kind))
    return (Message(parts), unsupported) if parts else (None, unsupported)


async def call_onebot_send(bot: Any, *, is_group: bool, target_id: str, message: Message) -> Any:
    if is_group:
        return await bot.call_api("send_group_msg", group_id=int(target_id), message=message)
    return await bot.call_api("send_private_msg", user_id=int(target_id), message=message)


def receipt_message_id(response: Any) -> str:
    value = response.get("message_id") if isinstance(response, dict) else None
    if type(value) is int:
        return str(value) if value else ""
    if isinstance(value, str):
        value = value.strip()
        digits = value.removeprefix("-")
        if digits.isascii() and digits.isdecimal() and digits.strip("0"):
            return value
    return ""


async def send_onebot_message(
    bot: Any, *, is_group: bool, target_id: str, message: Message,
    origin_id: str = "", on_delivered=None, transport=None,
) -> Any:
    bot_id = str(getattr(bot, "self_id", "") or "")
    target_id = str(int(target_id))

    async def deliver():
        if is_group and origin_id and was_recalled(bot_id, target_id, origin_id):
            logger.info(f"codex_chat_send_skipped_recalled target={target_id} origin={origin_id}")
            return None
        token = send_origin_id.set(origin_id or None)
        enter_transport()
        try:
            response = (await transport() if transport is not None else await call_onebot_send(
                bot, is_group=is_group, target_id=target_id, message=message,
            ))
            message_id = receipt_message_id(response)
            if not message_id:
                raise DeliveryUncertainError("OneBot response has no valid message_id")
        except (Exception, asyncio.CancelledError) as exc:
            raise DeliveryUncertainError(
                f"OneBot delivery unknown bot={bot_id} group={is_group} target={target_id} origin={origin_id}"
            ) from exc
        finally:
            send_origin_id.reset(token)

        if is_group and origin_id and was_recalled(bot_id, target_id, origin_id):
            try:
                await bot.delete_msg(message_id=int(message_id))
                logger.info(f"codex_chat_late_reply_recalled message_id={message_id} origin={origin_id}")
            except Exception:
                logger.exception(f"codex_chat_late_reply_recall_failed message_id={message_id}")
        if on_delivered is not None:
            try:
                accounting = on_delivered(message_id)
                if inspect.isawaitable(accounting):
                    await accounting
            except Exception:
                logger.exception(f"codex_chat_send_accounting_failed message_id={message_id} target={target_id}")
        return response

    response, _ = await _shared.targets.send((bot_id, is_group, target_id), 0, deliver, entered=False)
    return response


async def send_captured_reply(
    bot: Any,
    reply: Any,
    routes: dict[str, dict[str, Any]],
    *,
    is_group: bool,
    target_id: str,
    bot_self_id: str,
    ttl_seconds: float,
    on_delivered=None,
) -> tuple[Any, str, str, Optional[Message]]:
    requested_id = str(getattr(reply, "reply_to_message_id", "") or "").strip()
    validated_id, reason = validate_reply_route(
        routes,
        requested_id,
        is_group=is_group,
        target_id=target_id,
        bot_self_id=bot_self_id,
        ttl_seconds=ttl_seconds,
    )
    raw = getattr(reply, "raw", None)
    if raw is None:
        raw = type("CapturedText", (), {"raw_message": None, "processed_plain_text": reply.text})()
    message, _ = await build_onebot_message(
        raw, validated_id, bot=bot,
        group_id=target_id if is_group and validated_id and bot_self_id
        and str(getattr(bot, "self_id", "")) == bot_self_id
        and str(routes[validated_id].get("bot_self_id", "")) == bot_self_id else "",
    )
    if message is None:
        return None, validated_id, reason, None
    response = await send_onebot_message(
        bot, is_group=is_group, target_id=target_id, message=message,
        origin_id=validated_id, on_delivered=on_delivered,
    )
    return response, validated_id, reason, message if response is not None else None
