"""Learn only explicit group declarations. This observer never sends a message."""
from __future__ import annotations

import asyncio
import logging
import re
import unicodedata

from src.common.database import group_alias_store
from .onebot_reply import valid_onebot_id, verified_group_member

logger = logging.getLogger(__name__)
_NAME = r"([\w·-]{1,24}?)"
_SELF = re.compile(r"(?:(?:大家都|(?:大家)?(?:以后|今后)(?:可以)?|(?:大家)?可以)(?:叫我|喊我|称呼我)|我的?(?:外号|昵称|绰号)是)" + _NAME)
_TARGET = re.compile(_NAME + r"(?:就是|指的是|是)\s*@")
_AFTER = re.compile(r"@\s*(?:的)?(?:外号|昵称|绰号)(?:叫|是)" + _NAME)
_RESERVED = {"all", "全体", "全体成员", "所有人", "我", "你", "他", "她", "它", "机器人",
             "群主", "管理员", "主人", "什么", "谁", "这个", "那个"}


def declaration(segments, sender):
    pieces, mentions = [], []
    for segment in segments:
        if segment.type == "at":
            mentions.append(str(segment.data.get("qq", "")))
            pieces.append("@")
        elif segment.type == "text":
            pieces.append(segment.data.get("text", ""))
        else:
            return None
    text = unicodedata.normalize("NFKC", "".join(pieces)).strip().rstrip("。!").strip()
    if len(mentions) == 1:
        match = _TARGET.fullmatch(text) or _AFTER.fullmatch(text)
    elif not mentions:
        match = _SELF.fullmatch(text)
    else:
        return None
    if not match:
        return None
    alias = match[1]
    if (alias.casefold() in _RESERVED or alias.isdecimal() or alias.endswith(("吗", "么", "不", "并非", "也许"))
            or alias in {"起床", "吃饭", "出去", "回来", "上班", "下班", "开会"}
            or alias.startswith(("不是", "别叫", "不要", "如果", "可能", "难道", "听说"))):
        return None
    return (mentions[0] if mentions else sender), alias


async def observe(bot, event, segments):
    sender, group_id = str(event.user_id), str(event.group_id)
    bot_id, mid = str(event.self_id), str(event.message_id)
    if (str(bot.self_id) != bot_id or sender == bot_id or not mid
            or not all(valid_onebot_id(v) for v in (sender, group_id, bot_id))):
        return
    try:
        parsed = declaration(segments, sender)
        if not parsed or parsed[0] == bot_id:
            return
        target, alias = parsed
        async with asyncio.timeout(5):
            member = await verified_group_member(bot, group_id, target)
        if not member or str(bot.self_id) != bot_id:
            return
        await asyncio.to_thread(
            group_alias_store.confirm_member, "onebot.v11", bot_id, group_id, member, [alias],
            source="social_self" if target == sender else "social_explicit_at",
            confirmed_by=sender, source_message_id=mid,
        )
    except Exception as exc:
        logger.warning("social_alias_observe_failed error=%s", type(exc).__name__)


async def add_sender_aliases(runtime, message):
    """The inbound sender is known. Never infer other users from substrings in a chat."""
    from . import bound_group_bot

    info = message.message_info
    extra = getattr(info, "additional_config", None) or {}
    bot_id = str(extra.get("bot_self_id") or "")
    group_id = str(getattr(getattr(info, "group_info", None), "group_id", "") or "")
    if (not bot_id or not group_id or str(getattr(message, "bot_self_id", "")) != bot_id
            or str(getattr(runtime.chat_stream, "group_id", "")) != group_id
            or message.session_id != runtime.session_id or getattr(message, "platform", "") != "onebot.v11"
            or not bound_group_bot(str(message.message_id), bot_id, group_id)):
        return
    try:
        aliases = await asyncio.to_thread(group_alias_store.sender_aliases, "onebot.v11", bot_id,
                                          group_id, str(info.user_info.user_id))
        if aliases:
            extra["confirmed_sender_aliases"] = aliases
    except Exception as exc:
        logger.warning("social_alias_read_failed error=%s", type(exc).__name__)
