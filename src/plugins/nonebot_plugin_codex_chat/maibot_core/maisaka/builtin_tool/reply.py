"""reply 内置工具。"""

import re
import time
from typing import Any, Optional

import traceback

from src.chat.replyer.replyer_manager import replyer_manager
from src.cli.maisaka_cli_sender import CLI_PLATFORM_NAME
from src.common.data_models.message_component_data_model import (
    AtComponent,
    MessageSequence,
    TextComponent,
)
from src.common.data_models.reply_generation_data_models import ReplyGenerationResult
from src.common.logger import get_logger
from src.core.tooling import ToolExecutionContext, ToolExecutionResult, ToolInvocation, ToolSpec
from src.config import config as config_module
from src.maisaka.message_adapter import build_visible_text_from_sequence
from src.maisaka.reply_transaction import flatten_message_components
from src.maisaka.reply_target_guard import evaluate_runtime_target, is_direct_reply_target
from src.services import send_service

from .context import BuiltinToolRuntimeContext

logger = get_logger("maisaka_builtin_reply")

HOST_PLATFORM_ONEBOT_V11 = "onebot.v11"


def _is_plain_text_sequence(sequence: MessageSequence) -> bool:
    """判断 message_sequence 是否只包含 TextComponent。"""

    components = getattr(sequence, "components", None) or []
    if not components:
        return False
    return all(isinstance(component, TextComponent) for component in components)


def _is_all_plain_text_sequences(sequences: list[MessageSequence]) -> bool:
    """判断所有 sequence 是否都只包含 TextComponent。"""

    if not sequences:
        return False
    return all(_is_plain_text_sequence(sequence) for sequence in sequences)


def _should_force_quote(target_message: Any) -> bool:
    return is_direct_reply_target(target_message)


async def _run_expression_selector(tool_ctx: BuiltinToolRuntimeContext, system_prompt: str) -> str:
    """运行 replyer 侧表达方式选择子代理，并返回文本结果。"""
    response = await tool_ctx.runtime.run_sub_agent(
        context_message_limit=10,
        system_prompt=system_prompt,
        request_kind="expression_selector",
    )
    return (response.content or "").strip()


def get_tool_spec() -> ToolSpec:
    """获取 reply 工具声明。"""

    return ToolSpec(
        name="reply",
        description="根据当前思考生成并发送一条可见回复。",
        parameters_schema={
            "type": "object",
            "properties": {
                "msg_id": {
                    "type": "string",
                    "description": "要回复的目标用户消息编号。",
                },
                "set_quote": {
                    "type": "boolean",
                    "description": "以引用回复的方式发送这条回复，不用每句都引用。",
                    "default": False,
                },
                "reference_info": {
                    "type": "string",
                    "description": "有助于回复的信息，之前搜集得到的事实性信息，记忆等，使用平文本格式。",
                    "default": True,
                },
                "image_clarification": {
                    "type": "boolean",
                    "description": "仅当用户明确请求绘图，但关键身份/必要信息确实无法确认，且本次回复要向用户询问补充信息时为 true；用于保存待续绘图任务。",
                    "default": False,
                },
                "image_clarification_new_request": {
                    "type": "boolean",
                    "description": "仅当本轮是独立的新绘图请求且需要澄清时设为 true；防止继承旧绘图任务。",
                    "default": False,
                },
                "mood_expression": {
                    "type": "boolean",
                    "description": "仅脱离当前聊天内容、主要为了宣泄自身心情或索取关注时为true；正常接话、吐槽、情绪反馈和回应@均为false，与情绪强弱无关。",
                    "default": False,
                },
            },
            "required": ["msg_id"],
        },
        provider_name="maisaka_builtin",
        provider_type="builtin",
    )


def _build_monitor_metadata(reply_result: ReplyGenerationResult) -> dict[str, object]:
    """从 reply 结果中提取统一监控详情。"""

    monitor_detail = reply_result.monitor_detail
    if isinstance(monitor_detail, dict):
        return {"monitor_detail": monitor_detail}
    return {}


def _build_send_result(
    *,
    index: int,
    segment: str,
    set_quote: bool,
    success: bool,
    message_id: str = "",
) -> dict[str, Any]:
    """构建分段回复的轻量发送结果。"""

    return {
        "index": index,
        "segment": segment,
        "set_quote": set_quote,
        "success": success,
        "message_id": message_id,
    }


def _get_selected_expression_habits(reply_result: ReplyGenerationResult) -> str:
    """读取 replyer 本轮实际使用的表达方式说明。"""

    extra = reply_result.metrics.extra
    if not isinstance(extra, dict):
        return ""
    return str(extra.get("selected_expression_habits") or "").strip()


async def handle_tool(
    tool_ctx: BuiltinToolRuntimeContext,
    invocation: ToolInvocation,
    context: Optional[ToolExecutionContext] = None,
) -> ToolExecutionResult:
    """执行 reply 内置工具。"""

    latest_thought = context.reasoning if context is not None else invocation.reasoning
    reference_info = str(invocation.arguments.get("reference_info") or "").strip()
    target_message_id = str(invocation.arguments.get("msg_id") or "").strip()
    set_quote = bool(invocation.arguments.get("set_quote", False))
    reply_tool_args = {
        key: value
        for key, value in dict(invocation.arguments or {}).items()
        if key not in {"msg_id", "set_quote", "reference_info", "mood_expression", "image_clarification", "image_clarification_new_request"}
    }
    enable_reply_quote = bool(config_module.global_config.chat.enable_reply_quote)

    if not target_message_id:
        return tool_ctx.build_failure_result(
            invocation.tool_name,
            "reply 工具需要提供有效的 `msg_id` 参数。",
        )

    target_message = tool_ctx.runtime.find_source_message_by_id(target_message_id)
    if target_message is None:
        return tool_ctx.build_failure_result(
            invocation.tool_name,
            f"未找到要回复的目标消息，msg_id={target_message_id}",
        )
    if tool_ctx.runtime.chat_stream.platform == HOST_PLATFORM_ONEBOT_V11:
        from src.plugins.nonebot_plugin_codex_chat.image_generation import image_request_claimed
        if image_request_claimed(tool_ctx.runtime.session_id, target_message_id):
            return tool_ctx.build_success_result(
                invocation.tool_name, "该原消息已有后台生图任务，不再额外发送文字回复。",
                structured_content={"suppressed": True, "reason": "image_job_claimed"},
            )
    mood_expression = (
        invocation.arguments.get("mood_expression") is True
        and not is_direct_reply_target(target_message)
    )
    group_info = getattr(target_message.message_info, "group_info", None)
    mood_group_id = str(getattr(group_info, "group_id", "") or "")
    if mood_expression:
        from src.plugins.nonebot_plugin_codex_chat.proactive_mood import can_express
        if not mood_group_id or not can_express(mood_group_id):
            return tool_ctx.build_failure_result(
                invocation.tool_name, "脱离聊天语境的主动宣泄受限；若实际是正常接话或情绪反馈，请使用mood_expression=false重新回复。"
            )
    force_quote = _should_force_quote(target_message)
    effective_set_quote = enable_reply_quote and (set_quote or force_quote)
    logger.info(
        f"{tool_ctx.runtime.log_prefix} reply_quote_decision "
        f"requested_reply_message_id={target_message_id} set_quote={set_quote} "
        f"force_quote={force_quote} enable_reply_quote={enable_reply_quote} "
        f"effective_set_quote={effective_set_quote}"
    )

    try:
        replyer = replyer_manager.get_replyer(
            chat_stream=tool_ctx.runtime.chat_stream,
            request_type="maisaka_replyer",
            replyer_type="maisaka",
        )
    except Exception:
        logger.exception(
            f"{tool_ctx.runtime.log_prefix} 获取回复生成器时发生异常: 目标消息编号={target_message_id}"
        )
        logger.info(traceback.format_exc())
        return tool_ctx.build_failure_result(
            invocation.tool_name,
            "获取 Himari 回复生成器时发生异常。",
        )

    if replyer is None:
        logger.error(f"{tool_ctx.runtime.log_prefix} 获取 Himari 回复生成器失败")
        return tool_ctx.build_failure_result(
            invocation.tool_name,
            "Himari 回复生成器当前不可用。",
        )

    replyer_chat_history = list(tool_ctx.runtime.request_history)

    try:
        success, reply_result = await replyer.generate_reply_with_context(
            reply_reason=latest_thought,
            reference_info=reference_info,
            stream_id=tool_ctx.runtime.session_id,
            reply_message=target_message,
            chat_history=replyer_chat_history,
            reply_tool_args=reply_tool_args,
            sub_agent_runner=lambda system_prompt: _run_expression_selector(
                tool_ctx,
                system_prompt,
            ),
            log_reply=False,
        )
    except Exception as exc:
        logger.exception(
            f"{tool_ctx.runtime.log_prefix} 回复生成器执行异常: 目标消息编号={target_message_id} 异常={exc}"
        )
        return tool_ctx.build_failure_result(
            invocation.tool_name,
            "生成可见回复时发生异常。",
        )

    reply_metadata = _build_monitor_metadata(reply_result)
    reply_text = reply_result.completion.response_text.strip() if success else ""
    if not reply_text:
        logger.warning(
            f"{tool_ctx.runtime.log_prefix} 回复生成器返回空文本: "
            f"目标消息编号={target_message_id} 错误信息={reply_result.error_message!r}"
        )
        return tool_ctx.build_failure_result(
            invocation.tool_name,
            "生成可见回复失败。",
            metadata=reply_metadata,
        )

    owner = getattr(tool_ctx.runtime, "current_request", None)
    plan = getattr(owner, "member_plan", None)
    if (getattr(owner, "request_kind", None) == "Direct" and not plan
            and target_message_id == getattr(owner, "source_message_id", None)
            and (not reference_info or getattr(owner, "direct_search_query", ""))):
        from ..direct_requests import DirectRequestFailed, search_draft_pending

        try:
            owner.search_draft_pending = await search_draft_pending(owner, reply_text)
        except DirectRequestFailed as exc:
            return tool_ctx.build_failure_result(invocation.tool_name, str(exc))
        if owner.search_draft_pending:
            logger.info(f"direct_search_draft_held msg_id={target_message_id}")
            return tool_ctx.build_failure_result(invocation.tool_name, "草稿仅承诺查询，等待检索结果后再答复。")

    reply_sequences = await tool_ctx.post_process_reply_message_sequences_async(reply_text)
    sanitized = False
    if ((plan or getattr(owner, "request_kind", None) == "Direct")
            and tool_ctx.runtime.chat_stream.platform == HOST_PLATFORM_ONEBOT_V11):
        # Direct 的模型格式化输出不能自行授权 user_id、历史消息或同名群友。
        components = flatten_message_components(reply_sequences)
        clean = [part for part in components if getattr(part, "format_name", "") != "at"]
        formatted_search = getattr(owner, "direct_search_query", "") and "<text>" in reply_text.lower()
        if plan or formatted_search or len(clean) != len(components):
            # 群成员账号只用于核验和真实 @，不随回复正文发送。
            if plan:
                member_ids = set(plan.candidates)
                if plan.profiled and plan.selected:
                    member_ids.add(plan.selected)
                if member_ids:
                    accounts = "|".join(re.escape(qq) for qq in sorted(member_ids))
                    pattern = re.compile(
                        rf"(?<!\d)(?:[@＠]\s*|QQ(?:号码|号)?\s*[:：]?\s*)?(?:{accounts})(?!\d)", re.I,
                    )
                    for part in clean:
                        if isinstance(part, TextComponent):
                            part.text = pattern.sub("这位群友", part.text)
            if not any(isinstance(part, TextComponent) and part.text.strip() for part in clean):
                return tool_ctx.build_failure_result(invocation.tool_name, "缺少回复正文。")
            mentions = owner.group_mention_user_ids
            if mentions:
                if not plan or not plan.profiled or not plan.mention or mentions != {plan.selected}:
                    return tool_ctx.build_failure_result(invocation.tool_name, "未核实本次提及对象。")
                profile = plan.profile or {}
                display_name = profile.get("card") or profile.get("nickname") or "群友"
                clean.insert(0, AtComponent(
                    plan.selected, target_user_nickname="群友" if plan.selected in display_name else display_name,
                ))
            sanitized = True
            reply_sequences = [MessageSequence(clean)]
    reply_segments = [build_visible_text_from_sequence(sequence) for sequence in reply_sequences]
    combined_reply_text = "".join(reply_segments)
    target_max_age = float(config_module.global_config.chat.reply_target_max_age_seconds)
    target_guard = evaluate_runtime_target(
        tool_ctx.runtime, target_message, target_max_age, time.time(),
    )
    if not target_guard.allowed:
        return tool_ctx.build_failure_result(
            invocation.tool_name,
            f"发送目标已失效：{target_guard.reason}",
            metadata={**reply_metadata, "pause_execution": True},
        )
    queue_options = {}
    if plan:
        from .group_member import current_bot
        if target_message is not owner.anchor_message or not current_bot(tool_ctx.runtime, owner):
            return tool_ctx.build_failure_result(invocation.tool_name, "本次群聊来源已失效。")
        queue_options["direct_member_route"] = (
            owner.source_message_id, plan.bot_id, plan.group_id, tuple(owner.group_mention_user_ids),
        )
    if (
        tool_ctx.runtime.chat_stream.platform == HOST_PLATFORM_ONEBOT_V11
        and getattr(owner, "request_kind", None) in {"Direct", "Image"}
    ):
        queue_options["queue_guard"] = lambda: evaluate_runtime_target(
            tool_ctx.runtime, target_message, target_max_age, time.time(),
        ).allowed
    mood_reservation = None
    reservation_scope = None
    if mood_expression and tool_ctx.runtime.chat_stream.platform == HOST_PLATFORM_ONEBOT_V11:
        from src.plugins.nonebot_plugin_codex_chat.proactive_mood import reserve_expression
        from src.plugins.nonebot_plugin_codex_chat.maibot_core.outbound import set_mood_reservation
        mood_reservation = reserve_expression(mood_group_id)
        if mood_reservation is None:
            return tool_ctx.build_failure_result(invocation.tool_name, "主动情绪表达额度已被占用；正常回复不受影响。")
        reservation_scope = set_mood_reservation(mood_reservation)
    sent_message_ids: list[str] = []
    send_results: list[dict[str, Any]] = []
    try:
        sent = False
        is_onebot_v11_platform = (
            tool_ctx.runtime.chat_stream.platform == HOST_PLATFORM_ONEBOT_V11
        )
        use_host_full_text_fast_path = (
            is_onebot_v11_platform
            and bool(reply_text)
            and not sanitized
            and _is_all_plain_text_sequences(reply_sequences)
        )
        if tool_ctx.runtime.chat_stream.platform == CLI_PLATFORM_NAME:
            for index, segment in enumerate(reply_segments):
                render_cli_message(segment)
                send_results.append(
                    _build_send_result(
                        index=index,
                        segment=segment,
                        set_quote=effective_set_quote if index == 0 else False,
                        success=True,
                    )
                )
            sent = True
        elif use_host_full_text_fast_path:
            snippet = reply_text[:80]
            logger.info(
                f"maisaka_reply_host_full_text_send platform={HOST_PLATFORM_ONEBOT_V11} "
                f"text_chars={len(reply_text)} original_segments={len(reply_sequences)} "
                f"snippet={snippet!r}"
            )
            full_text_sequence = MessageSequence([TextComponent(text=reply_text)])
            sent_message = await send_service._send_to_target_with_message(
                message_sequence=full_text_sequence,
                stream_id=tool_ctx.runtime.session_id,
                processed_plain_text=reply_text,
                set_reply=effective_set_quote,
                reply_message=target_message if effective_set_quote else None,
                selected_expressions=reply_result.selected_expression_ids or None,
                typing=False,
                sync_to_maisaka_history=True,
                maisaka_source_kind="guided_reply",
                **queue_options,
            )
            sent = sent_message is not None
            if not sent:
                send_results.append(
                    _build_send_result(
                        index=0,
                        segment=reply_text,
                        set_quote=effective_set_quote,
                        success=False,
                    )
                )
            else:
                combined_reply_text = reply_text
                sent_message_id = str(getattr(sent_message, "message_id", "") or "").strip()
                if sent_message_id:
                    sent_message_ids.append(sent_message_id)
                send_results.append(
                    _build_send_result(
                        index=0,
                        segment=reply_text,
                        set_quote=effective_set_quote,
                        success=True,
                        message_id=sent_message_id,
                    )
                )
        else:
            merged_sequence = MessageSequence(flatten_message_components(reply_sequences))
            sent_message = await send_service._send_to_target_with_message(
                message_sequence=merged_sequence,
                stream_id=tool_ctx.runtime.session_id,
                processed_plain_text=combined_reply_text,
                set_reply=effective_set_quote,
                reply_message=target_message if effective_set_quote else None,
                selected_expressions=reply_result.selected_expression_ids or None,
                typing=False,
                sync_to_maisaka_history=True,
                maisaka_source_kind="guided_reply",
                **queue_options,
            )
            sent = sent_message is not None
            sent_message_id = str(getattr(sent_message, "message_id", "") or "").strip() if sent else ""
            if sent_message_id:
                sent_message_ids.append(sent_message_id)
            send_results.append(
                _build_send_result(
                    index=0,
                    segment=combined_reply_text,
                    set_quote=effective_set_quote,
                    success=sent,
                    message_id=sent_message_id,
                )
            )
    except send_service.DeliveryUncertainError as exc:
        logger.warning(
            f"{tool_ctx.runtime.log_prefix} 可见回复发送结果不确定，停止自动重试: "
            f"目标消息编号={target_message_id} error={exc}"
        )
        reply_metadata["delivery_uncertain"] = True
        reply_metadata["pause_execution"] = True
        return tool_ctx.build_failure_result(
            invocation.tool_name,
            "平台可能已收到回复，但未返回可靠回执；本轮停止自动重试。",
            structured_content={
                "msg_id": target_message_id,
                "set_quote": set_quote,
                "effective_set_quote": effective_set_quote,
                "reply_segments": reply_segments,
                "send_results": send_results,
                "delivery_uncertain": True,
            },
            metadata=reply_metadata,
        )
    except Exception as exc:
        logger.error(
            f"{tool_ctx.runtime.log_prefix} 发送文字消息时发生异常，目标消息编号={target_message_id}: "
            f"{type(exc).__name__}: {exc}\n{traceback.format_exc()}"
        )
        return tool_ctx.build_failure_result(
            invocation.tool_name,
            "发送可见回复时发生异常。",
            metadata=reply_metadata,
        )
    finally:
        if reservation_scope is not None:
            from src.plugins.nonebot_plugin_codex_chat.maibot_core.outbound import reset_mood_reservation
            reset_mood_reservation(reservation_scope)

    if not sent:
        if mood_reservation:
            from src.plugins.nonebot_plugin_codex_chat.proactive_mood import release_expression
            release_expression(mood_reservation)
        return tool_ctx.build_failure_result(
            invocation.tool_name,
            "可见回复生成成功，但发送失败。",
            structured_content={
                "msg_id": target_message_id,
                "set_quote": set_quote,
                "effective_set_quote": effective_set_quote,
                "reply_segments": reply_segments,
                "send_results": send_results,
            },
            metadata=reply_metadata,
        )

    if plan and len(sent_message_ids) == 1:
        plan.receipt = sent_message_ids[0]
    target_user_info = target_message.message_info.user_info
    target_user_name = target_user_info.user_cardname or target_user_info.user_nickname or target_user_info.user_id
    bot_name = config_module.global_config.bot.nickname.strip() or "Himari"

    if tool_ctx.runtime.chat_stream.platform == CLI_PLATFORM_NAME:
        tool_ctx.append_guided_reply_to_chat_history(combined_reply_text)
    try:
        tool_ctx.append_replyer_expression_annotation(
            selected_expression_ids=reply_result.selected_expression_ids,
            expression_habits=_get_selected_expression_habits(reply_result),
        )
    except Exception:
        logger.exception("Himari 回复已发送，但表达记录写入失败")
    reply_metadata["sent_message_ids"] = sent_message_ids
    reply_metadata["send_results"] = send_results
    track_reply_effect = getattr(tool_ctx.runtime, "track_reply_effect", None)
    if track_reply_effect is not None:
        try:
            await track_reply_effect(
                tool_call_id=invocation.call_id,
                target_message=target_message,
                set_quote=effective_set_quote,
                reply_text=combined_reply_text,
                reply_segments=reply_segments,
                planner_reasoning=latest_thought,
                reference_info=reference_info,
                tool_context={
                    "tool_name": invocation.tool_name,
                    "call_id": invocation.call_id,
                    "arguments": dict(invocation.arguments or {}),
                    "reasoning": latest_thought,
                },
                send_results=send_results,
                reply_metadata=reply_metadata,
                replyer_context_messages=replyer_chat_history,
            )
        except Exception:
            logger.exception("Himari 回复已发送，但效果记录写入失败")
    return tool_ctx.build_success_result(
        invocation.tool_name,
        f'"{bot_name}"已生成并向"{target_user_name}"发送了回复"{combined_reply_text}"',
        structured_content={
            "msg_id": target_message_id,
            "set_quote": set_quote,
            "effective_set_quote": effective_set_quote,
            "reply_text": combined_reply_text,
            "reply_segments": reply_segments,
            "send_results": send_results,
            "target_user_name": target_user_name,
        },
        metadata=reply_metadata,
    )
