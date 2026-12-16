"""OneBot group identity facts shared by the conversation planner and replyer."""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any

from .onebot_reply import valid_onebot_id, verified_group_member

logger = logging.getLogger(__name__)
_CACHE_SECONDS = 30
_RETRY_SECONDS = 5
_MAX_GROUPS = 256


@dataclass(frozen=True)
class GroupIdentity:
    bot_member: dict | None
    group_owner: dict | None
    bot_owner: dict | None


GroupKey = tuple[str, str, str]
_cache: dict[GroupKey, tuple[float, GroupIdentity]] = {}
_pending: dict[GroupKey, asyncio.Task] = {}


async def verified_group_owner(bot: Any, group_id: str) -> dict | None:
    if not valid_onebot_id(group_id):
        return None
    members = await bot.call_api("get_group_member_list", group_id=int(group_id), no_cache=True)
    if not isinstance(members, list):
        return None
    owners = {
        str(row.get("user_id")) for row in members
        if isinstance(row, dict) and str(row.get("group_id")) == group_id and row.get("role") == "owner"
    }
    if len(owners) == 1:
        member = await verified_group_member(bot, group_id, owners.pop())
        if member and member["role"] == "owner":
            return member
    return None


def cached_group_identity(bot_id: str, group_id: str, owner_qq: str) -> GroupIdentity | None:
    cached = _cache.get((bot_id, group_id, owner_qq))
    if cached and time.monotonic() < cached[0]:
        return cached[1]
    return None


async def _load_group_identity(bot: Any, key: GroupKey) -> None:
    bot_id, group_id, owner_qq = key
    bot_member = group_owner = bot_owner = None
    try:
        async with asyncio.timeout(2):
            bot_member, bot_owner = await asyncio.gather(
                verified_group_member(bot, group_id, bot_id),
                verified_group_member(bot, group_id, owner_qq),
            )
            owners = {
                str(member["user_id"]): member for member in (bot_member, bot_owner)
                if member and member["role"] == "owner"
            }
            if len(owners) == 1:
                group_owner = next(iter(owners.values()))
            elif not owners:
                group_owner = await verified_group_owner(bot, group_id)
    except Exception as exc:
        logger.warning("codex_chat_group_identity_unavailable error=%s", type(exc).__name__)
    finally:
        _pending.pop(key, None)

    if str(bot.self_id) != bot_id:
        return
    # Prefer verified owner data when multiple lookups describe the same account.
    if group_owner:
        if str(group_owner["user_id"]) == bot_id:
            bot_member = group_owner
        if str(group_owner["user_id"]) == owner_qq:
            bot_owner = group_owner
    identity = GroupIdentity(bot_member, group_owner, bot_owner)
    lifetime = _CACHE_SECONDS if group_owner else _RETRY_SECONDS
    _cache.pop(key, None)
    _cache[key] = (time.monotonic() + lifetime, identity)
    if len(_cache) > _MAX_GROUPS:
        _cache.pop(next(iter(_cache)))


async def refresh_group_identity(bot: Any, bot_id: str, group_id: str, owner_qq: str) -> None:
    if str(bot.self_id) != bot_id or not valid_onebot_id(bot_id) or not valid_onebot_id(group_id):
        return
    if cached_group_identity(bot_id, group_id, owner_qq) is not None:
        return
    key = (bot_id, group_id, owner_qq)
    task = _pending.get(key)
    if task is None:
        task = _pending[key] = asyncio.create_task(_load_group_identity(bot, key))
    await asyncio.shield(task)


def _bound_group_context(message):
    from . import bound_group_bot, plugin_config

    if getattr(message, "platform", None) != "onebot.v11":
        return None
    info = getattr(message, "message_info", None)
    group_id = str(getattr(getattr(info, "group_info", None), "group_id", "") or "")
    bot_id = str((getattr(info, "additional_config", None) or {}).get("bot_self_id") or "")
    if not group_id or not bot_id:
        return None
    if getattr(message, "bot_self_id", None) != bot_id:
        return None
    bot = bound_group_bot(str(message.message_id), bot_id, group_id)
    if bot is not None:
        return bot, (bot_id, group_id, str(plugin_config.codex_chat_owner_qq or ""))
    return None


def group_identity_for_message(message) -> GroupIdentity | None:
    context = _bound_group_context(message)
    return cached_group_identity(*context[1]) if context else None


async def refresh_message_group_identity(message) -> None:
    context = _bound_group_context(message)
    if context:
        bot, key = context
        await refresh_group_identity(bot, *key)

