"""群聊戳一戳工具。"""
from nonebot import get_bots
from src.core.tooling import ToolSpec
from src.plugins.nonebot_plugin_codex_chat.poke_service import poke_member


def get_tool_spec():
    return ToolSpec(
        name="poke", description="适合当前互动时戳一下当前群成员，不要连续戳或骚扰。",
        parameters_schema={"type": "object", "properties": {
            "user_id": {"type": "string", "description": "目标群成员QQ号"}
        }, "required": ["user_id"]},
        provider_name="maisaka_builtin", provider_type="builtin",
    )


async def handle_tool(tool_ctx, invocation, context=None):
    stream = tool_ctx.runtime.chat_stream
    bots = get_bots()
    if stream.platform != "onebot.v11" or not stream.group_id or len(bots) != 1:
        return tool_ctx.build_failure_result(invocation.tool_name, "无法唯一确认当前群聊机器人")
    try:
        user_id = int(invocation.arguments["user_id"])
        sent = await poke_member(next(iter(bots.values())), int(stream.group_id), user_id)
        if sent:
            return tool_ctx.build_success_result(invocation.tool_name, "戳一戳成功")
        return tool_ctx.build_failure_result(invocation.tool_name, "戳一戳被冷却或权限限制")
    except Exception as exc:
        return tool_ctx.build_failure_result(invocation.tool_name, f"戳一戳失败：{type(exc).__name__}")
