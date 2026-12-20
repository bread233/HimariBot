"""Planner 提交后台生图任务。"""
from __future__ import annotations

from io import BytesIO
import re
import time
from typing import Optional

from PIL import Image
from src.common.data_models.message_component_data_model import ImageComponent, ReplyComponent
from src.config.config import global_config
from src.core.tooling import ToolExecutionContext, ToolExecutionResult, ToolInvocation, ToolSpec
from src.plugins.nonebot_plugin_codex_chat.image_generation import get_image_job_status, submit_image_job, load_sent_image_reference

from ..reply_target_guard import evaluate_runtime_target
from ..image_clarification import load_image_clarification, _user_id as clarification_user_id
from ..image_task_state import load_image_task, start_image_task, update_image_task
from ..image_threads import thread_for_message, TERMINAL as IMAGE_THREAD_TERMINAL
from ..image_authorization import validate_image_request_authorization
from .context import BuiltinToolRuntimeContext


async def _resolve_reference_image_bytes(runtime: object, target: object, reference_msg_id: str) -> bytes:
    """只读取同会话、当前请求明确关联的原始消息图片；不混用引用展开内容。"""
    session_id = str(getattr(runtime, "session_id", "") or "")
    if not session_id or str(getattr(target, "session_id", "") or "") != session_id:
        raise ValueError("无法确认生图请求所属会话。")
    source = target if reference_msg_id == str(target.message_id) else runtime.find_source_message_by_id(reference_msg_id)
    if source is not None and (str(getattr(source, "session_id", "") or "") != session_id
                               or str(getattr(source, "message_id", "")) != reference_msg_id):
        raise ValueError("参考图消息不属于当前会话或消息 ID 不匹配。")
    request_parts = getattr(getattr(target, "raw_message", None), "components", ()) or ()
    if reference_msg_id != str(getattr(target, "message_id", "") or "") and not any(
        isinstance(part, ReplyComponent) and str(part.target_message_id or "").strip() == reference_msg_id
        for part in request_parts
    ):
        raise ValueError("参考图必须来自当前消息，或当前请求明确引用的消息。")
    # OneBot may have fetched a quoted original even when it is no longer in the history.
    # Never take an arbitrary image from the expanded message or a different conversation.
    source_parts = getattr(getattr(source, "raw_message", None), "components", ()) or ()
    images = [part for part in source_parts if isinstance(part, ImageComponent)]
    if any(isinstance(part, ReplyComponent) for part in source_parts):
        if source is target:
            images = [part for part in images if getattr(part, "_onebot_direct_attachment", False)
                      and not getattr(part, "_onebot_quoted", False)]
        elif not any(
            getattr(entry, "original_message", None) is source and getattr(entry, "source_kind", "") == "generated_image"
            for entry in getattr(runtime, "_chat_history", ())
        ):
            raise ValueError("参考消息含引用展开内容，无法确认图片归属。")
    if source is not target and (not images or (len(images) == 1 and not images[0].binary_data)):
        expanded = [part for part in request_parts if isinstance(part, ImageComponent)
                    and getattr(part, "_onebot_quoted", False)
                    and getattr(part, "_onebot_reference_id", None) == reference_msg_id]
        if len(expanded) == 1:
            images = expanded
    if len(images) != 1:
        if not images and source is not target:
            data = load_sent_image_reference(session_id, clarification_user_id(target), reference_msg_id)
            if data is not None:
                return data
        if source is None and not images:
            raise ValueError("找不到可验证归属的已生成图片，请直接引用机器人发图或重新附图。")
        raise ValueError(
            f"参考消息必须恰好包含一张原始图片；消息 {reference_msg_id} 中可验证的数量为 {len(images)}。"
            "请核对 reference_msg_id：新消息直接附图时使用本轮 msg_id；"
            "引用旧图时使用明确引用的图片消息 ID。不要用同一错误参数重试。"
        )
    image = images[0]
    if not image.binary_data:
        try:
            await image.load_image_binary()
        except Exception as exc:
            raise ValueError("参考图片数据不可读取。") from exc
    data = image.binary_data
    if not isinstance(data, bytes) or not 32 <= len(data) <= 8 * 1024 * 1024:
        raise ValueError("参考图为空、过小或超过 8 MB。")
    try:
        with Image.open(BytesIO(data)) as opened:
            if opened.format not in {"PNG", "JPEG", "WEBP"} or not (1 <= opened.width <= 8192 and 1 <= opened.height <= 8192):
                raise ValueError("参考图格式或尺寸不受支持。")
            opened.verify()
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ValueError("参考图不是有效的 PNG/JPEG/WebP 图片。") from exc
    return data


def reference_source(runtime, owner, target, thread):
    """A new attachment takes precedence. Recover only the root of this verified continuation."""
    plan = getattr(owner, "member_plan", None)
    if plan and plan.confirmation:
        return plan.confirmation.root
    if not thread or getattr(owner, "intent", None) != "continue_image":
        return target
    if any(not getattr(p, "_onebot_quoted", False) and (
            isinstance(p, ImageComponent) or getattr(p, "verified_image", False)
            or (isinstance(getattr(p, "data", None), dict) and p.data.get("type") == "image"))
            for p in target.raw_message.components):
        return target
    root = runtime.find_source_message_by_id(thread["root"])
    if (thread["id"] != owner.image_thread_id or thread["session"] != runtime.session_id
            or thread.get("latest_reply") != str(target.message_id)
            or thread["owner"] != owner.user_id or not root
            or str(root.message_id) != thread["root"] or root.session_id != runtime.session_id
            or clarification_user_id(root) != owner.user_id
            or getattr(root, "bot_self_id", None) != getattr(target, "bot_self_id", None)):
        raise ValueError("无法核实原绘图请求，请重新附上原图。")
    return root


def get_tool_spec() -> ToolSpec:
    return ToolSpec(
        name="generate_image",
        description=(
            "仅在用户明确要求画新图或修改、重画已有图片时调用。"
            "单独发送图片、仅说“这是参考图”或补充旧任务资料，不代表要求立即生图；不得把后续图片自动关联到已提交任务。"
            "修改旧图时，若用户在新消息中明确提出修改要求，必须使用该新消息的 msg_id 提交新任务，不能复用旧请求 msg_id；可参考引用消息理解需求。"
            "QQ 参考图使用 reference_msg_id（当前消息或明确引用的同会话消息）；修改上一张机器人生成图时必须引用该机器人图片消息并把其 ID 作为 reference_msg_id；验证后作为本次新任务的参考图传入 Codex。"
            "参考图校验失败时必须解释原因或请用户重新提供图片，不得移除参考图参数改为纯文字生图；同一消息和 reference_msg_id 校验失败后不得原样重复调用。"
            "reference_image_url 仅接受已核实的公开 HTTPS 图片直链；未实际传入参考图不得声称已使用。"
            "指定作品角色先核实身份，优先 web_search 的 images 模式找可信官方角色立绘；身份已确认后不要反复搜索。必须将搜索中可靠核实的发型、发色、瞳色、服饰等视觉特征明确写入 prompt；未核实的特征不得猜测或称为官方设定。没有可信参考图或可核实的外貌资料时，不得假装已核实；可请用户提供参考图。若同一用户普通发言经 Planner 判断是旧绘图澄清的补充，合并原请求并使用当前消息有效 msg_id 提交，new_image_request=false；独立新绘图设 true。"
            "后台自动引用请求消息发图；同一 msg_id 只能提交一次，成功提交后不得额外 reply 或重复提交。"
        ),
        parameters_schema={
            "type": "object",
            "properties": {
                "msg_id": {"type": "string", "description": "本轮有效用户消息 ID；旧图澄清补充也使用当前消息 ID，不得复用原请求 ID"},
                "prompt": {"type": "string", "description": "详细生图提示词：准确角色名、作品、经可靠资料核实的关键外观及用户要求的场景；禁止把未核实的发型、发色、瞳色等写成官方特征"},
                "caption": {"type": "string", "description": "随图片一起发送的简短文字，可为空", "default": ""},
                "reference_image_url": {"type": "string", "description": "可选：已核实角色身份的公开 HTTPS 图片直链；优先官方角色立绘，不能使用未经核实的搜索缩略图"},
                "reference_msg_id": {"type": "string", "description": "可选：当前消息或当前请求明确引用的同会话 QQ 图片消息 ID；验证后将图片传给 Codex"},
                "new_image_request": {"type": "boolean", "description": "仅当 LLM 确认本轮是独立的新绘图请求、而非此前澄清的补充时设为 true", "default": False},
            },
            "required": ["msg_id", "prompt"],
        },
        provider_name="maisaka_builtin",
        provider_type="builtin",
    )


async def handle_tool(
    tool_ctx: BuiltinToolRuntimeContext,
    invocation: ToolInvocation,
    context: Optional[ToolExecutionContext] = None,
) -> ToolExecutionResult:
    del context
    args = invocation.arguments or {}
    message_id = str(args.get("msg_id") or "").strip()
    prompt = str(args.get("prompt") or "").strip()
    caption = str(args.get("caption") or "").strip()
    reference_url = str(args.get("reference_image_url") or "").strip()
    reference_msg_id = str(args.get("reference_msg_id") or "").strip()
    new_image_request = args.get("new_image_request") is True
    failure_key = (message_id, reference_msg_id, reference_url, new_image_request)
    rejected = getattr(tool_ctx.runtime, "_image_validation_failures", None)
    if rejected is None:
        rejected = set()
        tool_ctx.runtime._image_validation_failures = rejected
    validation_key = (failure_key, prompt, caption)
    if failure_key in rejected or validation_key in rejected:
        return tool_ctx.build_failure_result(invocation.tool_name, "本轮相同生图参数已校验失败，请纠正参考图或任务类型，不要重复调用。")
    def validation_failure(reason: str) -> ToolExecutionResult:
        rejected.add(validation_key)
        return tool_ctx.build_failure_result(invocation.tool_name, reason)
    if "reference_msg_id" in args and not reference_msg_id:
        return validation_failure("参考图消息 ID 不能为空。")
    if reference_msg_id and (len(reference_msg_id) > 128 or reference_url):
        return validation_failure("参考图消息 ID 过长，或同时指定了两种参考图来源。")
    if len(reference_url) > 2048:
        return validation_failure("参考图 URL 过长。")
    if not prompt or len(prompt) > 6000:
        return validation_failure("生图提示词不能为空或超过 6000 字符。")
    target = tool_ctx.runtime.find_source_message_by_id(message_id)
    if target is None:
        return validation_failure("找不到生图请求的原始消息。")
    if tool_ctx.runtime.chat_stream.platform != "onebot.v11":
        return validation_failure("当前仅支持 QQ 生图。")
    original_msg_id = message_id
    import sqlite3
    owner = getattr(tool_ctx.runtime, "current_request", None)
    if getattr(owner, "image_unavailable", False):
        return validation_failure("绘图记录暂不可用，本次仅支持文字回复。")
    try:
        image_thread = thread_for_message(tool_ctx.runtime.session_id, message_id)
    except (OSError, sqlite3.Error):
        return validation_failure("无法核实绘图归属，任务未提交。")
    if image_thread and image_thread.get("latest_reply") not in (None, message_id):
        return validation_failure("请使用同一绘图请求的最新补充消息。")
    if not validate_image_request_authorization(tool_ctx.runtime, target, thread=image_thread):
        return validation_failure("绘图请求未明确发给当前机器人，拒绝提交任务。")
    if image_thread and (image_thread["status"] in IMAGE_THREAD_TERMINAL or image_thread["job_id"]):
        result = validation_failure("绘图 Thread 已结束或已提交，不能重复生成。")
        result.metadata["pause_execution"] = True
        return result
    if image_thread and image_thread["owner"] != clarification_user_id(target):
        return validation_failure("绘图 Thread 所属用户不匹配。")
    active_ids = getattr(tool_ctx.runtime, "_active_reply_request_ids", set())
    if message_id not in active_ids:
        if image_thread:
            return validation_failure("请使用本轮属于该 Thread 的用户回复 msg_id，不能提交历史消息。")
        task = load_image_task(tool_ctx.runtime.session_id, clarification_user_id(target))
        candidates = []
        for msg in getattr(tool_ctx.runtime, "message_cache", ()):
            if (str(getattr(msg, "message_id", "")) not in active_ids
                    or str(getattr(msg, "session_id", "")) != tool_ctx.runtime.session_id
                    or clarification_user_id(msg) != clarification_user_id(target)
                    or str(msg.message_id) in getattr(tool_ctx.runtime, "_answered_msg_ids", set())):
                continue
            content = " ".join(str(getattr(p, "text", "") or "") for p in (getattr(msg.raw_message, "components", ()) or ()))
            if (re.search(r"继续(?:画|绘制|生图)|接着(?:画|绘制|生图)|把刚才的图继续画", content)
                    and not re.search(r"别(?:再|继续)?画|不(?:要|用|想)?(?:再|继续)?画|取消|算了", content)):
                candidates.append(msg)
        if (new_image_request or str(getattr(target, "session_id", "")) != tool_ctx.runtime.session_id
                or not task or task.get("original_msg_id") != message_id
                or task.get("status") not in {"planning", "searching", "awaiting_clarification"}
                or task.get("job_id") or (task.get("reference_required") and not (reference_msg_id or reference_url))
                or len(candidates) != 1):
            return validation_failure("生图请求不属于当前有效消息批次。")
        target = candidates[0]
        message_id = str(target.message_id)
    guard = evaluate_runtime_target(
        tool_ctx.runtime, target, float(global_config.chat.reply_target_max_age_seconds), time.time(),
    )
    if not guard.allowed:
        return validation_failure(f"生图请求目标已失效：{guard.reason}")
    current_task = load_image_task(tool_ctx.runtime.session_id, clarification_user_id(target))
    if (not image_thread and current_task and not new_image_request and current_task.get("status") not in {"sent", "cancelled"}
            and current_task.get("original_msg_id") != original_msg_id
            and not ((clarification := load_image_clarification(tool_ctx.runtime.session_id, clarification_user_id(target)))
                     and clarification.get("original_msg_id") == current_task.get("original_msg_id")
                     and current_task.get("status") in {"planning", "searching", "awaiting_clarification"}
                     and not current_task.get("job_id"))):
        rejected.add(validation_key)
        status = str(current_task.get("status") or "unknown")
        return tool_ctx.build_failure_result(
            invocation.tool_name,
            f"已有另一条绘图任务（状态：{status}）；若本轮是独立的新绘图请求，"
            "请使用本轮 msg_id 并设置 new_image_request=true；"
            "若是旧任务补充，请先确认仍处于待澄清状态。不要原样重试。",
        )
    if (not image_thread and current_task and current_task.get("original_msg_id") == message_id
            and current_task.get("status") == "cancelled"):
        return validation_failure("绘图任务已取消，不能重新提交原请求。")
    clarification = load_image_clarification(tool_ctx.runtime.session_id, clarification_user_id(target))
    if (not image_thread and clarification and not new_image_request and clarification.get("reference_required")
            and str(clarification.get("original_msg_id")) != message_id
            and not reference_msg_id and not reference_url):
        rejected.add(validation_key)
        return tool_ctx.build_failure_result(
            invocation.tool_name,
            "之前的绘图请求包含参考图。请用户在新消息里重新附图或明确引用原图，并传入 reference_msg_id；不得忽略参考图直接生图。",
        )
    reference_target = target
    if image_thread:
        try:
            reference_target = reference_source(tool_ctx.runtime, owner, target, image_thread)
        except ValueError as exc:
            return validation_failure(str(exc))
    if not reference_msg_id and not reference_url:
        parts = getattr(reference_target.raw_message, "components", ()) or ()
        sources = [reference_target]
        for part in parts:
            if isinstance(part, ReplyComponent):
                source = tool_ctx.runtime.find_source_message_by_id(str(part.target_message_id or ""))
                if source is not None and str(getattr(source, "session_id", "")) == tool_ctx.runtime.session_id:
                    sources.append(source)
        if any(isinstance(part, ImageComponent) for source in sources for part in source.raw_message.components):
            rejected.add(validation_key)
            return tool_ctx.build_failure_result(
                invocation.tool_name, "请求包含图片参考，请指定 reference_msg_id 或 reference_image_url，避免误作纯文字生图。",
            )
    reference_bytes = None
    if reference_msg_id:
        try:
            reference_bytes = await _resolve_reference_image_bytes(tool_ctx.runtime, reference_target, reference_msg_id)
        except ValueError as exc:
            rejected.add(failure_key)
            return tool_ctx.build_failure_result(invocation.tool_name, str(exc))
    try:
        if not image_thread:
            start_image_task(tool_ctx.runtime.session_id, target, new_request=new_image_request)
        job_options = {}
        if (getattr(owner, "request_kind", None) == "Image"
                and owner.source_message_id == message_id and getattr(owner, "image_subject", None)):
            job_options["subject"] = owner.image_subject
        job_id, created = submit_image_job(
            prompt, caption[:500], tool_ctx.runtime.session_id, target, True, reference_url,
            reference_image_bytes=reference_bytes, **job_options,
        )
    except RuntimeError as exc:
        return tool_ctx.build_failure_result(invocation.tool_name, str(exc))
    status = "pending" if created else (get_image_job_status(tool_ctx.runtime.session_id, message_id) or {}).get("status", "unknown")
    return tool_ctx.build_success_result(
        invocation.tool_name,
        (f"已提交后台生图任务 {job_id}，无需等待。" if created else
         f"该原消息已有生图任务 {job_id}，当前状态：{status}，不再重复生成或发送。"),
        structured_content={"job_id": job_id, "status": status, "msg_id": message_id},
        metadata={"pause_execution": True},
    )
