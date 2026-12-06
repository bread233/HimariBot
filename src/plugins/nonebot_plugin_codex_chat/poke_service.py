"""Shared OneBot poke execution and reciprocal-loop protection."""
import time
from nonebot import get_bots
from .config import get_config

_outbound: dict[tuple[int, int], float] = {}
_group_outbound: dict[int, float] = {}


def recently_poked(group_id: int, user_id: int) -> bool:
    return time.monotonic() < _outbound.get((group_id, user_id), 0)


async def poke_member(bot, group_id: int, user_id: int) -> bool:
    config = get_config()
    if not config.codex_chat_enable or (config.allowed_groups_list and group_id not in config.allowed_groups_list):
        return False
    if str(user_id) in get_bots() or str(user_id) == str(bot.self_id):
        return False
    now = time.monotonic()
    if recently_poked(group_id, user_id) or now < _group_outbound.get(group_id, 0):
        return False
    _outbound[(group_id, user_id)] = now + 60
    _group_outbound[group_id] = now + 10
    await bot.get_group_member_info(group_id=group_id, user_id=user_id)
    await bot.call_api("group_poke", group_id=group_id, user_id=user_id)
    return True
