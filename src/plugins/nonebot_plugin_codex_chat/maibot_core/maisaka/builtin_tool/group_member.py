"""Direct 群成员查询。身份来自请求，工具只登记提及，由 reply 一次发送。"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import unicodedata
from dataclasses import dataclass
from difflib import SequenceMatcher

from src.common.database import group_alias_store
from src.core.tooling import ToolSpec
from src.plugins.nonebot_plugin_codex_chat.onebot_reply import valid_onebot_id, verified_group_member

from src.maisaka.member_turns import Question, own_text, trusted_reply_text
from ..reply_target_guard import is_active_direct_reply_target

logger = logging.getLogger(__name__)
SEARCH = "search_group_member"
PROFILE = "get_group_member_profile"
MENTION = "mention_group_member"
TOOLS = {
    SEARCH: ("query", "按本群别名、名片、昵称或可信角色查找成员。"),
    PROFILE: ("user_id", "按 QQ 核实当前群成员的昵称、群名片、群职位及与机器人的身份关系。"),
    MENTION: ("user_id", "在本次回复中登记已核实的群成员，不单独发送消息。"),
}
MAX_CANDIDATES = 5
GROUP_OWNER = "group_owner"
BOT_OWNER = "bot_owner"


@dataclass
class MemberPlan:
    query: str
    mention: bool
    bot_id: str
    group_id: str
    selected: str = ""
    profiled: bool = False
    alias_person_id: str = ""
    candidates: tuple[str, ...] = ()
    candidate_profiles: tuple[dict, ...] = ()
    confirmation: Question | None = None
    receipt: str = ""
    profile: dict | None = None
    image: bool = False
    member_role: str = ""


def get_tool_spec(name):
    key, description = TOOLS[name]
    return ToolSpec(
        name=name, description=description, provider_name="maisaka_builtin", provider_type="builtin",
        parameters_schema={"type": "object", "properties": {key: {"type": "string"}},
                           "required": [key], "additionalProperties": False},
    )


def _normalized(value):
    return unicodedata.normalize("NFKC", value).strip().casefold()


def parse_plan(request, data):
    """模型只能摘录原消息中的单个目标，不能提供路由或指定查询结果。"""
    anchor = request.anchor_message
    info = anchor.message_info
    extra = info.additional_config or {}
    bot_id = str(extra.get("bot_self_id") or "")
    group_id = str(getattr(getattr(info, "group_info", None), "group_id", "") or "")
    if (not isinstance(data, dict) or type(data.get("mention")) is not bool
            or not valid_onebot_id(bot_id) or not valid_onebot_id(group_id)):
        return None
    if set(data) == {"member_role", "mention"}:
        role = data["member_role"]
        if role in (GROUP_OWNER, BOT_OWNER):
            return MemberPlan(role, data["mention"], bot_id, group_id, member_role=role)
        return None
    if set(data) != {"member", "mention"} or not isinstance(data["member"], str):
        return None
    query = data["member"].strip()
    if not query and data["mention"]:
        return MemberPlan("", True, bot_id, group_id)
    key = _normalized(query)
    if not key or len(query) > 64 or key.lstrip("@") in {"all", "全体", "所有人", "全体成员"}:
        return None
    # 只从本轮正文与经核验的本群机器人回复提取查询词。
    body = own_text(anchor) + "\n" + trusted_reply_text(anchor)
    if key.isdecimal():
        if (not valid_onebot_id(query) or query == bot_id
                or (query not in extra.get("at_others", ())
                    and not re.search(rf"(?<!\d){query}(?!\d)", body))):
            return None
    elif key not in _normalized(body):
        return None
    return MemberPlan(query, data["mention"], bot_id, group_id)


def current_bot(runtime, request):
    from src.plugins.nonebot_plugin_codex_chat import bound_group_bot

    plan = request.member_plan
    anchor = request.anchor_message
    stream = runtime.chat_stream
    info = anchor.message_info
    extra = info.additional_config or {}
    if (not plan or runtime.current_request is not request
            or request.request_kind != ("Image" if plan.image else "Direct")
            or request.superseded or request.confirmed_ids or request.uncertain_ids
            or request.source_message_id not in request.active_reply_request_ids
            or request.source_message_id in runtime._answered_msg_ids
            or str(anchor.message_id) != request.source_message_id
            or request.session_id != runtime.session_id or anchor.session_id != runtime.session_id
            or stream.platform != "onebot.v11" or getattr(anchor, "platform", "") != stream.platform
            or not stream.is_group_session or str(getattr(stream, "group_id", "")) != plan.group_id
            or str(getattr(getattr(info, "group_info", None), "group_id", "")) != plan.group_id
            or str(extra.get("bot_self_id")) != plan.bot_id
            or str(getattr(anchor, "bot_self_id", "")) != plan.bot_id
            or str(getattr(info.user_info, "user_id", "")) != request.user_id):
        return None
    question = plan.confirmation
    if question:
        if ((question.session, question.sender, question.bot_id, question.group_id, question.image_thread_id)
                != (request.session_id, request.user_id, plan.bot_id, plan.group_id, request.image_thread_id)):
            return None
    elif not trusted_reply_text(anchor) and (
        request.direct_anchor is not anchor or not is_active_direct_reply_target(runtime, anchor)
        or extra.get("at_bot") is not True or plan.bot_id not in extra.get("at_targets", ())
    ):
        return None
    return bound_group_bot(request.source_message_id, plan.bot_id, plan.group_id)


def _profile(member, bot_id):
    from src.plugins.nonebot_plugin_codex_chat import plugin_config

    qq = str(member["user_id"])
    profile = dict(user_id=qq, card=str(member.get("card") or "")[:64],
                   nickname=str(member.get("nickname") or "")[:64], role=member["role"],
                   is_current_bot=qq == bot_id, is_bot_owner=qq == str(plugin_config.codex_chat_owner_qq))
    for field in ("title", "level"):
        value = member.get(field)
        if type(value) in (str, int) and str(value).strip():
            profile[field] = str(value).strip()[:64]
    return profile


def _rank(member, key):
    names = [_normalized(str(member.get(field) or "")) for field in ("card", "nickname")]
    if key in names:
        return names.index(key)
    if any(name and (key in name or name in key or
                     SequenceMatcher(None, key, name[:64]).ratio() >= 0.72) for name in names):
        return 2
    return None


async def _search_role(bot, plan):
    from src.plugins.nonebot_plugin_codex_chat import plugin_config

    from src.plugins.nonebot_plugin_codex_chat.group_identity import verified_group_owner

    if plan.member_role == BOT_OWNER:
        owner_qq = str(plugin_config.codex_chat_owner_qq or "")
        if not valid_onebot_id(owner_qq):
            return {"status": "not_configured", "candidates": []}
        member = await verified_group_member(bot, plan.group_id, owner_qq)
    else:
        member = await verified_group_owner(bot, plan.group_id)
    if not member or not _matches_role(member, plan.member_role):
        return {"status": "unverified", "candidates": []}
    plan.selected = str(member["user_id"])
    return {"status": "unique", "candidates": [_profile(member, plan.bot_id)]}


def _matches_role(member, role):
    if role == GROUP_OWNER:
        return member["role"] == "owner"
    if role == BOT_OWNER:
        from src.plugins.nonebot_plugin_codex_chat import plugin_config
        return str(member["user_id"]) == str(plugin_config.codex_chat_owner_qq)
    return True


async def _search(bot, plan):
    if plan.member_role:
        return await _search_role(bot, plan)
    alias = await asyncio.to_thread(
        group_alias_store.resolve_group_alias, "onebot.v11", plan.bot_id, plan.group_id, plan.query,
    )
    key = _normalized(plan.query)
    hits = {}
    if alias["candidates"]:
        for row in alias["candidates"]:
            hits[str(row["user_id"])] = (0, row["person_id"])
    else:
        members = await bot.call_api("get_group_member_list", group_id=int(plan.group_id), no_cache=True)
        for member in members:
            if not isinstance(member, dict) or str(member.get("group_id")) != plan.group_id:
                continue
            qq = str(member.get("user_id"))
            if not valid_onebot_id(qq) or qq == plan.bot_id:
                continue
            rank = _rank(member, key)
            if rank is not None:
                hits[qq] = (rank, "")
        exact = {qq: hit for qq, hit in hits.items() if hit[0] < 2}
        hits = exact or hits

    candidates = []
    for qq in sorted(hits, key=hits.get)[:MAX_CANDIDATES]:
        if qq == plan.bot_id:
            continue
        member = await verified_group_member(bot, plan.group_id, qq)
        rank, person_id = hits[qq]
        if not member or (not person_id and _rank(member, key) != rank):
            continue
        candidates.append(_profile(member, plan.bot_id))
        # 不能因为截断、退群或部分查询失败，把歧义变成唯一匹配。
        if len(hits) == 1 and alias["status"] != "ambiguous" and rank < 2:
            plan.selected = qq
            plan.alias_person_id = person_id
    plan.candidates = tuple(row["user_id"] for row in candidates)
    plan.candidate_profiles = tuple(candidates)
    status = "unique" if plan.selected else "ambiguous" if candidates else "not_found"
    return dict(status=status, candidates=candidates)


async def handle_tool(tool_ctx, invocation, context=None):
    runtime = tool_ctx.runtime
    request = runtime.current_request
    name, args = invocation.tool_name, invocation.arguments
    bot = current_bot(runtime, request) if request else None
    if (bot is None or name not in TOOLS or invocation.session_id != request.session_id
            or invocation.metadata.get("request_id") != request.request_id
            or context is None or context.session_id != request.session_id
            or context.platform != "onebot.v11" or context.is_group_chat is not True
            or context.group_id != request.member_plan.group_id
            or context.metadata.get("anchor_message") is not request.anchor_message
            or context.metadata.get("request_id") != request.request_id
            or set(args) != {TOOLS[name][0]}):
        return tool_ctx.build_failure_result(name, "无法核实本次群成员操作的来源或参数。")
    plan = request.member_plan
    try:
        async with asyncio.timeout(10):
            if name == SEARCH:
                if args["query"] != plan.query or plan.selected or valid_onebot_id(plan.query):
                    return tool_ctx.build_failure_result(name, "查询对象不匹配。")
                result = await _search(bot, plan)
            else:
                qq = args["user_id"]
                allow_self_profile = bool(plan.member_role and name == PROFILE)
                if (not valid_onebot_id(qq) or (qq == plan.bot_id and not allow_self_profile)
                        or qq != (plan.selected or plan.query)
                        or (name == MENTION and not (request.request_kind == "Direct" and plan.mention and plan.profiled))):
                    return tool_ctx.build_failure_result(name, "未唯一确认目标群成员。")
                member = await verified_group_member(bot, plan.group_id, qq)
                if not member or not _matches_role(member, plan.member_role):
                    return tool_ctx.build_failure_result(name, "无法核实当前群成员或职位。")
                result = _profile(member, plan.bot_id)
                if current_bot(runtime, request) is not bot:
                    return tool_ctx.build_failure_result(name, "群聊路由已失效。")
                if name == PROFILE:
                    plan.selected = qq
                    plan.profiled = True
                    plan.profile = result
                else:
                    request.group_mention_user_ids.add(qq)
                    result = {"pending_mention": qq}
        if current_bot(runtime, request) is not bot:
            return tool_ctx.build_failure_result(name, "群聊路由已失效。")
        return tool_ctx.build_success_result(name, json.dumps(result, ensure_ascii=False), result)
    except Exception as exc:
        logger.warning("group_member_tool_failed tool=%s error=%s", name, type(exc).__name__)
        return tool_ctx.build_failure_result(name, "本次群成员查询失败，不能确认对象。")
