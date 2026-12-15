"""Short-lived, single-use group member questions, keyed by actual OneBot receipts."""
from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass
from typing import Any

from src.plugins.nonebot_plugin_codex_chat.onebot_reply import valid_onebot_id

TTL = 300


@dataclass(frozen=True)
class Question:
    session: str
    bot_id: str
    group_id: str
    sender: str
    receipt: str
    root: Any
    alias: str
    mention: bool
    candidates: tuple[str, ...]
    image_thread_id: str | None
    expires: float


_pending: dict[tuple[str, str, str, str], Question] = {}


def _expire(key, question):
    if _pending.get(key) is question:
        _pending.pop(key)


def remember(request, thread_id=None):
    plan = request.member_plan
    if not plan.receipt or request.source_message_id not in request.confirmed_ids:
        return
    question = Question(request.session_id, plan.bot_id, plan.group_id, request.user_id,
                        plan.receipt, request.anchor_message, plan.query, plan.mention,
                        plan.candidates, thread_id, time.monotonic() + TTL)
    key = (plan.bot_id, plan.group_id, request.user_id, plan.receipt)
    if len(_pending) >= 256:
        _pending.pop(next(iter(_pending)))
    _pending[key] = question
    asyncio.get_running_loop().call_later(TTL, _expire, key, question)


def own_text(anchor):
    parts = getattr(getattr(anchor, "raw_message", None), "components", ()) or ()
    if not parts:
        return getattr(anchor, "processed_plain_text", "") or ""
    return " ".join(c.text for c in parts if getattr(c, "format_name", "") == "text"
                    and not getattr(c, "_onebot_quoted", False)).strip()


def match(bot_id, group_id, sender, quotes, targets, text):
    """Require a quote, or a single open question and explicit confirmation wording."""
    if len(quotes) > 1:
        return None
    matches = [(key, q) for key, q in _pending.items()
               if key[:3] == (bot_id, group_id, sender) and q.expires > time.monotonic()
               and (not quotes or q.receipt in quotes)]
    if len(matches) != 1:
        return None
    key, question = matches[0]
    others = set(targets) - {bot_id}
    body = text.strip(" 。！!，,")
    prefix = r"(?:就是|是|指的是|我说的是|我指的是|选)(?:他|她|这位|这个人|这个)?"
    if others:
        quoted_selection = bool(quotes and body in {"", "他", "她", "这位", "这个人", "这个"})
        if len(others) != 1 or not (quoted_selection or re.fullmatch(prefix, body)):
            return None
        qq = next(iter(others))
    else:
        number = re.fullmatch(rf"({prefix})?\s*(?:QQ\s*)?([0-9]{{1,19}})", body, re.I)
        if number and (quotes or number[1]):
            qq = number[2]
        elif quotes and len(question.candidates) == 1 and body in {"是", "对", "没错", "是的", "就是他", "就是她"}:
            qq = question.candidates[0]
        else:
            return None
    if not valid_onebot_id(qq) or qq == bot_id or (question.candidates and qq not in question.candidates):
        return None
    return key, question, qq


def claim(message):
    from .image_threads import reply_target_ids
    from src.plugins.nonebot_plugin_codex_chat import bound_group_bot

    info = message.message_info
    extra = getattr(info, "additional_config", None) or {}
    bot_id = str(extra.get("bot_self_id") or "")
    group_id = str(getattr(getattr(info, "group_info", None), "group_id", "") or "")
    sender = str(getattr(getattr(info, "user_info", None), "user_id", "") or "")
    if (not _pending or not bot_id or not group_id or getattr(message, "platform", "") != "onebot.v11"
            or bot_id != str(getattr(message, "bot_self_id", ""))):
        return None
    parts = getattr(getattr(message, "raw_message", None), "components", ()) or ()
    if any(not getattr(part, "_onebot_quoted", False)
           and (getattr(part, "format_name", "") in {"image", "emoji", "voice"}
                or getattr(part, "target_user_id", "") == "all") for part in parts):
        return None
    match_result = match(bot_id, group_id, sender, set(reply_target_ids(message)),
                         extra.get("at_targets") or (), own_text(message))
    if not match_result:
        return None
    key, question, qq = match_result
    if (question.session != message.session_id
            or not bound_group_bot(str(message.message_id), bot_id, group_id)):
        return None
    del _pending[key]
    return question, qq
