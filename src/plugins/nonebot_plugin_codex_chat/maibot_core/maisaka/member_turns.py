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
    profiles: tuple[dict, ...] = ()


_pending: dict[tuple[str, str, str, str], Question] = {}
_group_replies: dict[tuple[str, str, str], tuple[float, str]] = {}


def remember_group_reply(bot_id, group_id, receipt, text):
    if receipt and text:
        if len(_group_replies) >= 1024:
            _group_replies.pop(next(iter(_group_replies)))
        _group_replies[(bot_id, group_id, receipt)] = (time.monotonic() + TTL, text[:2000])


def group_reply_text(bot_id, group_id, receipt):
    expires, text = _group_replies.get((bot_id, group_id, receipt), (0, ""))
    return text if expires > time.monotonic() else ""


def _expire(key, question):
    if _pending.get(key) is question:
        _pending.pop(key)


def remember(request, thread_id=None):
    plan = request.member_plan
    if not plan.receipt or request.source_message_id not in request.confirmed_ids:
        return
    question = Question(request.session_id, plan.bot_id, plan.group_id, request.user_id,
                        plan.receipt, request.anchor_message, plan.query, plan.mention,
                        plan.candidates, thread_id, time.monotonic() + TTL, plan.candidate_profiles)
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


def find_question(bot_id, group_id, sender, quotes):
    """Locate a unique active question using trusted IDs and expiry."""
    if len(quotes) > 1:
        return None
    matches = [q for q in _pending.values() if
               (q.bot_id, q.group_id, q.sender) == (bot_id, group_id, sender)
               and q.expires > time.monotonic() and (not quotes or q.receipt in quotes)]
    return matches[0] if len(matches) == 1 else None


def trusted_reply_text(message):
    parts = getattr(getattr(message, "raw_message", None), "components", ()) or ()
    replies = [part for part in parts if getattr(part, "format_name", "") == "reply"
               and not getattr(part, "_onebot_quoted", False)]
    if len(replies) != 1:
        return ""
    return getattr(replies[0], "verified_bot_text", "")


def address(message):
    info = message.message_info
    extra = getattr(info, "additional_config", None) or {}
    bot_id = str(extra.get("bot_self_id") or "")
    group_id = str(getattr(getattr(info, "group_info", None), "group_id", "") or "")
    sender = str(getattr(getattr(info, "user_info", None), "user_id", "") or "")
    return bot_id, group_id, sender, extra


def question_for(message):
    from .image_threads import reply_target_ids
    from src.plugins.nonebot_plugin_codex_chat import bound_group_bot

    bot_id, group_id, sender, extra = address(message)
    if (not _pending or not bot_id or not group_id or getattr(message, "platform", "") != "onebot.v11"
            or bot_id != str(getattr(message, "bot_self_id", ""))):
        return None
    parts = getattr(getattr(message, "raw_message", None), "components", ()) or ()
    if any(not getattr(part, "_onebot_quoted", False)
           and (getattr(part, "format_name", "") in {"image", "emoji", "voice"}
                or getattr(part, "target_user_id", "") == "all") for part in parts):
        return None
    quotes = set(reply_target_ids(message))
    if not (quotes or extra.get("at_targets")):
        return None
    question = find_question(bot_id, group_id, sender, quotes)
    if (question and question.session == message.session_id
            and bound_group_bot(str(message.message_id), bot_id, group_id)):
        return question
    return None


def selection_ids(message, question):
    from .image_threads import reply_target_ids

    bot_id, _, _, extra = address(message)
    mentions = set(extra.get("at_targets", ())) - {bot_id}
    if len(mentions) > 1:
        return set()
    supplied = mentions or set(re.findall(r"(?<!\d)[0-9]{1,19}(?!\d)", own_text(message)))
    if not supplied and question.receipt in reply_target_ids(message):
        supplied = set(question.candidates)
    return {qq for qq in supplied if valid_onebot_id(qq) and qq != bot_id
            and (not question.candidates or qq in question.candidates)}


def claim(message, question, qq):
    """Consume a live question only after the model selects a grounded member."""
    if question_for(message) is not question or qq not in selection_ids(message, question):
        return False
    del _pending[(question.bot_id, question.group_id, question.sender, question.receipt)]
    return True
