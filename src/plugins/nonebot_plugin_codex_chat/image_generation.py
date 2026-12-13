"""后台 Codex 生图任务；不阻塞 Planner/Replyer 的普通文字消息。"""
from __future__ import annotations

import asyncio
import hashlib
import struct
import json
import os
import tempfile
import re
import time
import uuid
from pathlib import Path

from src.common.data_models.message_component_data_model import ImageComponent, MessageSequence, TextComponent
from src.common.logger import get_logger
from src.plugins.nonebot_plugin_codex_chat.image_reference import download_reference_image
from src.plugins.nonebot_plugin_codex_chat.maibot_core.maisaka.image_task_state import (
    image_task_cancelled, load_image_job, update_image_task, user_id as image_task_user_id,
)
from src.plugins.nonebot_plugin_codex_chat.maibot_core.maisaka.image_threads import (
    advance_job as advance_image_thread_job, bind_job as bind_image_thread_job,
    thread_for_message as image_thread_for_message,
    thread_for_job as image_thread_for_job, job_can_run as image_thread_job_can_run,
)
from src.services import send_service
from .codex_process import run_codex_process

logger = get_logger("maisaka_image_generation")
_TASKS: set[asyncio.Task] = set()
_NOTICE_TASKS: set[asyncio.Task] = set()
_LIMIT = asyncio.Semaphore(1)
_MAX_PENDING = 8
_QUEUE_TAIL: asyncio.Task | None = None
_ROOT = Path("/app/data/nonebot_chat_agent/generated_images")
_IMAGE_PATH = re.compile(r"(?<![\w])(/(?:[\w.\-]+/)+[\w.\-]+\.png)\b", re.IGNORECASE)
_HIMARI_NAME = re.compile(r"上原绯玛丽|上原緋まり|上原ひまり|绯玛丽|肥玛丽|himari|hmr", re.IGNORECASE)
_HIMARI_NEGATED = re.compile(
    r"(?:不要|别|避免|禁止|不是|并非|而非|not|without).{0,20}"
    r"(?:上原绯玛丽|上原緋まり|上原ひまり|绯玛丽|肥玛丽|himari|hmr)", re.IGNORECASE
)
_HIMARI_SELF = re.compile(r"自画像|画(?:一[张幅个])?(?:我|自己)|画画(?:我|自己)|(?:我|自己)的(?:画像|肖像|照片)")
_HIMARI_VISUAL = (
    "Character identity constraint: depict Himari Uehara (上原ひまり) from BanG Dream!, "
    "Afterglow's bassist, with pink hair and distinctly GREEN eyes (not pink/red/purple eyes). "
    "The nickname 肥玛丽 is only a homophonic nickname for 绯玛丽 and does NOT imply a heavier body type. "
    "Preserve the user's requested scene, pose, outfit, and art style. "
    "Use official Himari Uehara character design as the visual identity reference."
)


def _image_request_prompt(prompt: str, *, subject: str | None = None) -> str:
    """Use the resolved subject for direct drawing, with compatibility for older callers."""
    if subject == "bot":
        from src.config.config import global_config

        return (
            f"{prompt}\n\n画面中代表机器人的人物是{global_config.bot.nickname}。"
            f"以下角色设定仅用来确定该人物的身份和默认外貌：\n{global_config.personality.personality.strip()}\n"
            "仅在用户明确改动时改变默认外貌。保留用户要求的服装、场景、姿势、画风、参考图和其他人物。"
        )
    if subject == "requester":
        return (
            f"{prompt}\n\n绘图描述中的「我」指原绘图请求的发言者。"
            "以该发言者明确提供的外貌描述或关联的参考图为准；"
            "外貌信息不足时，用符合场景的虚构形象表现。"
        )
    if subject is not None or _HIMARI_NEGATED.search(prompt):
        return prompt
    if _HIMARI_NAME.search(prompt) or _HIMARI_SELF.search(prompt):
        return f"{prompt}\n\n{_HIMARI_VISUAL}"
    return prompt


async def _run(*args: str, timeout: float = 300, input_text: str | None = None) -> tuple[int, str, str]:
    if args[:3] == ("docker", "exec", "-i") and args[4:5] == ("codex",):
        code, stdout, stderr = await run_codex_process(
            *args, timeout=timeout, input_text=input_text, drawing=True,
        )
        return code, stdout.decode("utf-8", "replace"), stderr.decode("utf-8", "replace")
    proc = await asyncio.create_subprocess_exec(
        *args, stdin=asyncio.subprocess.PIPE if input_text is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(
            proc.communicate(input_text.encode("utf-8") if input_text is not None else None), timeout=timeout
        )
    except (asyncio.TimeoutError, asyncio.CancelledError):
        proc.kill()
        await proc.wait()
        raise
    return proc.returncode or 0, stdout.decode("utf-8", "replace"), stderr.decode("utf-8", "replace")


def _extract_image_path(output: str) -> str:
    """仅接受 Codex JSONL 中的图片路径，不从任意提示词中提取路径。"""
    texts = []
    image_ids = []
    thread_id = None
    completed = False
    for line in output.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            if event.get("type") == "thread.started":
                thread_id = str(event.get("thread_id") or "")
            if event.get("type") == "turn.completed":
                completed = True
            item = event.get("item")
            if isinstance(item, dict) and item.get("type") in {"agent_message", "tool_output", "error"}:
                texts.append(str(item.get("text") or item.get("output") or item.get("message") or ""))
            if isinstance(item, dict) and item.get("type") in {"image_generation", "image_gen.generation"}:
                image_id = str(item.get("id") or "")
                if item.get("status") == "completed" and re.fullmatch(r"exec-[a-f0-9-]{36}", image_id):
                    image_ids.append(image_id)
    if not completed or not thread_id or not re.fullmatch(r"[a-f0-9-]{36}", thread_id):
        raise ValueError("Codex 生图任务未正常完成或缺少 thread_id")
    expected_prefix = f"/root/.codex/generated_images/{thread_id}/"
    if len(image_ids) == 1:
        return f"{expected_prefix}{image_ids[0]}.png"
    for text in reversed(texts):
        for candidate in reversed(_IMAGE_PATH.findall(text)):
            if candidate.startswith(expected_prefix) and ".." not in Path(candidate).parts:
                return candidate
    if any("安全审核拦截" in text or "moderation_blocked" in text for text in texts):
        raise ValueError("moderation_blocked: 图像生成被安全审核拦截")
    raise ValueError("Codex 未返回可验证的 PNG 路径")


_CLEANUP_TASKS: set[asyncio.Task] = set()


async def _cleanup_reference(container: str, path: str, job_id: str, stage: str) -> None:
    try:
        code, _, stderr = await _run("docker", "exec", container, "rm", "-f", "--", path, timeout=15)
        if code:
            logger.warning(f"generate_image job={job_id} stage={stage} reference_cleanup_failed exit_code={code} stderr_chars={len(stderr)}")
    except Exception:
        logger.exception(f"generate_image job={job_id} stage={stage} reference_cleanup_exception")


async def _cleanup_reference_shielded(container: str, path: str, job_id: str, stage: str) -> None:
    task = asyncio.create_task(_cleanup_reference(container, path, job_id, stage))
    _CLEANUP_TASKS.add(task)
    task.add_done_callback(_CLEANUP_TASKS.discard)
    await asyncio.shield(task)


async def _prepare_reference(container: str, url: str, job_id: str, reference_image_bytes: bytes | None = None) -> str:
    if reference_image_bytes is None:
        image_bytes, suffix = await download_reference_image(url)
    else:
        image_bytes = reference_image_bytes
        if not isinstance(image_bytes, bytes) or not 32 <= len(image_bytes) <= 8 * 1024 * 1024:
            raise ValueError("QQ 参考图大小无效")
        if image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
            suffix = ".png"
        elif image_bytes.startswith(b"\xff\xd8\xff"):
            suffix = ".jpg"
        elif image_bytes.startswith(b"RIFF") and image_bytes[8:12] == b"WEBP":
            suffix = ".webp"
        else:
            raise ValueError("QQ 参考图格式无效")
    container_path = f"/tmp/himaribot-reference-{job_id}{suffix}"
    # 清理上次进程异常退出留下的宿主临时文件（仅匹配本功能专用前缀）。
    for stale in Path(tempfile.gettempdir()).glob("himaribot-reference-*"):
        try:
            if stale.is_file() and not stale.is_symlink() and time.time() - stale.stat().st_mtime > 7200:
                stale.unlink()
        except OSError:
            logger.warning("无法清理过期参考图临时文件")
    fd, local_path = tempfile.mkstemp(prefix="himaribot-reference-", suffix=suffix)
    try:
        with os.fdopen(fd, "wb") as output:
            output.write(image_bytes)
        try:
            code, _, stderr = await _run("docker", "cp", local_path, f"{container}:{container_path}", timeout=45)
            if code:
                raise RuntimeError(f"参考图传入 Codex 失败; stderr_chars={len(stderr)}")
        except (Exception, asyncio.CancelledError):
            await _cleanup_reference_shielded(container, container_path, job_id, "copy_failed")
            raise
    finally:
        try:
            os.unlink(local_path)
        except OSError:
            logger.exception(f"generate_image job={job_id} stage=local_reference_cleanup_failed")
    return container_path


async def _resolve_image_path(output: str, container: str) -> str:
    """Only recover a PNG from the completed Codex thread's own directory."""
    try:
        return _extract_image_path(output)
    except ValueError as error:
        if str(error) != "Codex 未返回可验证的 PNG 路径":
            raise
        events = []
        for line in output.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict):
                events.append(event)
        threads = [event.get("thread_id") for event in events if event.get("type") == "thread.started"]
        if len(threads) != 1 or not isinstance(threads[0], str) or not re.fullmatch(r"[a-f0-9-]{36}", threads[0]):
            raise error
        if not any(event.get("type") == "turn.completed" for event in events):
            raise error
        directory = f"/root/.codex/generated_images/{threads[0]}"
        code, found, _ = await _run(
            "docker", "exec", container, "find", directory, "-maxdepth", "1",
            "-type", "f", "-name", "*.png", "-print", timeout=15,
        )
        paths = found.splitlines()
        if code or len(paths) != 1 or not re.fullmatch(
            re.escape(directory) + r"/[\w.-]+\.png", paths[0]
        ):
            # Codex CLI stdout may omit tool errors retained in its session JSONL.
            session_glob = f"*{threads[0]}.jsonl"
            check_code, matches, _ = await _run(
                "docker", "exec", container, "find", "/root/.codex/sessions",
                "-type", "f", "-name", session_glob, "-exec",
                "grep", "-l", "-m", "1", "moderation_blocked", "{}", "+", timeout=15,
            )
            if (check_code == 0 and len(matches.splitlines()) == 1
                    and re.fullmatch(r"/root/\.codex/sessions/[\w./-]*" + re.escape(threads[0]) + r"\.jsonl", matches.strip())):
                raise ValueError("moderation_blocked: 图像生成被安全审核拦截")
            raise error
        return paths[0]


async def _notify_failed_image(job_id, session_id, uid, target_message, quote, fallback):
    from src.maisaka.direct_reply_notice import render_failure_notice
    from src.services.send_cooldown import delivery_is_uncertain

    def can_notify():
        return (load_image_job(job_id) is not None
                and not image_task_cancelled(session_id, uid, job_id)
                and not delivery_is_uncertain(session_id, str(target_message.message_id)))

    if not can_notify():
        return
    notice = await render_failure_notice(session_id, fallback)
    if not can_notify():
        return
    try:
        await send_service._send_to_target_with_message(
            message_sequence=MessageSequence([TextComponent(notice)]),
            stream_id=session_id,
            processed_plain_text=notice,
            set_reply=quote,
            reply_message=target_message if quote else None,
            typing=False,
            sync_to_maisaka_history=True,
            maisaka_source_kind="generated_image_error",
        )
    except Exception:
        logger.exception(f"generate_image job={job_id} failed to notify user")


async def _generate_and_send(
    job_id: str, prompt: str, caption: str, session_id: str, target_message: object, quote: bool,
    reference_image_url: str = "", reference_image_bytes: bytes | None = None,
    *, resolved_prompt: str | None = None,
) -> None:
    job_dir = _ROOT / job_id
    container = os.getenv("CODEX_CHAT_DOCKER_CONTAINER", "codexcli")
    reference_path = ""
    uid = image_task_user_id(target_message)
    delivery_confirmed = False
    try:
        async with _LIMIT:
            if (image_task_cancelled(session_id, uid, job_id)
                    or (image_thread_for_job(job_id) is not None and not image_thread_job_can_run(job_id))):
                logger.info(f"generate_image job={job_id} cancelled_before_generation")
                return
            update_image_task(session_id, uid, "generating", expected_job_id=job_id)
            advance_image_thread_job(job_id, "generating")
            await asyncio.to_thread(job_dir.mkdir, parents=True, exist_ok=False)
            # 下次任务顺便清理强制退出遗留的旧参考图；当前任务最多运行约 5 分钟。
            code, _, stderr = await _run("docker", "exec", container, "find", "/tmp", "-maxdepth", "1",
                                         "-type", "f", "-name", "himaribot-reference-*", "-mmin", "+120", "-delete", timeout=15)
            if code:
                logger.warning(f"generate_image job={job_id} stage=stale_reference_cleanup_failed exit_code={code} stderr_chars={len(stderr)}")
            if reference_image_url or reference_image_bytes is not None:
                reference_path = await _prepare_reference(container, reference_image_url, job_id, reference_image_bytes)
            image_prompt = _image_request_prompt(prompt) if resolved_prompt is None else resolved_prompt
            instruction = (
                "Use your built-in image generation capability to create exactly one PNG image. "
                "Call the image generation tool only once; do not regenerate to inspect its output or recover a path. "
                "Report the generated PNG absolute path under /root/.codex/generated_images/ in the final response. "
                "Do not merely describe an image. Keep the explicitly requested character identity; "
                "do not substitute another character or invent missing official appearance traits. "
                "For named fictional characters, only describe canonical visual traits explicitly supplied "
                "in the image request or visible in an attached reference. Do not guess hair, eyes, clothing "
                "or accessories from memory and label them official. If no verified visual details are supplied, "
                "retain the character name and franchise without inventing identifying features. " +
                ("Use the attached image as the visual identity reference; preserve its recognizable "
                 "character design while changing only the requested scene. " if reference_path else "")
                + "Image request: " + image_prompt
            )
            cmd = ["docker", "exec", "-i", container, "codex", "exec", "--json",
                "-s", "read-only", "-C", "/opt/codex", "--skip-git-repo-check"]
            if reference_path:
                cmd.extend(["--image", reference_path])
            cmd.append("-")
            code, output, stderr = await _run(*cmd,
                timeout=300, input_text=instruction,
            )
            if code:
                raise RuntimeError(f"Codex exited {code}; stderr_chars={len(stderr)}")
            image_path = await _resolve_image_path(output, container)
            local_path = job_dir / "original.png"
            code, _, stderr = await _run(
                "docker", "cp", f"{container}:{image_path}", str(local_path), timeout=45,
            )
            if code:
                raise RuntimeError(f"PNG copy failed; stderr_chars={len(stderr)}")
            await asyncio.to_thread(local_path.chmod, 0o600)
            image_bytes = await asyncio.to_thread(local_path.read_bytes)
            if not image_bytes.startswith(b"\x89PNG\r\n\x1a\n") or not 45 <= len(image_bytes) <= 25 * 1024 * 1024:
                raise ValueError("生成文件不是有效大小的 PNG")
            width, height = struct.unpack(">II", image_bytes[16:24])
            if not 1 <= width <= 8192 or not 1 <= height <= 8192:
                raise ValueError("PNG 尺寸不合法")
            if (image_task_cancelled(session_id, uid, job_id)
                    or (image_thread_for_job(job_id) is not None and not image_thread_job_can_run(job_id))):
                logger.info(f"generate_image job={job_id} cancelled_before_send")
                return
            components = ([TextComponent(caption)] if caption else []) + [
                ImageComponent(binary_hash=hashlib.sha256(image_bytes).hexdigest(), binary_data=image_bytes)
            ]
            # Mark transport entry before sending; cancellation cannot recall an in-flight send.
            bound_thread = image_thread_for_job(job_id)
            transitioned = (advance_image_thread_job(job_id, "sending") if bound_thread else
                            update_image_task(session_id, uid, "sending", expected_job_id=job_id))
            if transitioned is None:
                logger.warning(f"generate_image job={job_id} stale_or_cancelled_at_send_boundary")
                return
            # 先持久化发送占位，防止重启或重复 Planner 调用再次发送。
            await asyncio.to_thread(
                (job_dir / "send_started.json").write_text,
                json.dumps({"job_id": job_id, "started_at": time.time()}), "utf-8",
            )
            sent = await send_service._send_to_target_with_message(
                message_sequence=MessageSequence(components),
                stream_id=session_id,
                processed_plain_text=caption,
                set_reply=quote,
                reply_message=target_message if quote else None,
                typing=False,
                sync_to_maisaka_history=True,
                maisaka_source_kind="generated_image",
            )
            delivery_confirmed = sent is not None
            metadata = {
                "job_id": job_id, "prompt": image_prompt, "caption": caption,
                "reference_used": bool(reference_path),
                "source_message_id": str(getattr(target_message, "message_id", "")),
                "session_id": session_id, "user_id": uid,
                "sent_message_id": str(getattr(sent, "message_id", "")) if sent else "",
                "status": "sent" if sent else "send_failed", "created_at": time.time(),
            }
            update_image_task(session_id, uid, "sent" if sent else "send_failed", expected_job_id=job_id)
            advance_image_thread_job(job_id, "sent" if sent else "send_failed")
            await asyncio.to_thread(
                (job_dir / "metadata.json").write_text,
                json.dumps(metadata, ensure_ascii=False, indent=2), "utf-8",
            )
        if not delivery_confirmed:
            await _notify_failed_image(job_id, session_id, uid, target_message, quote,
                                       "图已生成，但这次没能发到 QQ，请稍后再试。")
    except Exception as exc:
        if delivery_confirmed:
            logger.exception(f"generate_image job={job_id} delivery_confirmed_accounting_failed")
            return
        advance_image_thread_job(job_id, "delivery_uncertain" if (job_dir / "send_started.json").exists() else "failed")
        update_image_task(
            session_id, uid, "delivery_uncertain" if (job_dir / "send_started.json").exists() else "failed",
            expected_job_id=job_id,
        )
        logger.exception(f"generate_image job={job_id} failed: {type(exc).__name__}: {exc}")
        try:
            await asyncio.to_thread(job_dir.mkdir, parents=True, exist_ok=True)
            await asyncio.to_thread(
                (job_dir / "error.json").write_text,
                json.dumps({"job_id": job_id, "error_type": type(exc).__name__,
                            "reason": "moderation_blocked" if "moderation_blocked" in str(exc) else "generation_failed",
                            "created_at": time.time()}), "utf-8",
            )
        except Exception:
            logger.exception(f"generate_image job={job_id} failed to persist error")
        try:
            # 发送阶段可能已经成功但回执/元数据失败，不再补发失败消息。
            if (job_dir / "send_started.json").exists():
                return
            fallback = ("这次画图被图像生成服务的安全审核拦截了。" if "moderation_blocked" in str(exc)
                        else "这次画图没成功，稍后再试试吧。")
            await _notify_failed_image(job_id, session_id, uid, target_message, quote, fallback)
        except Exception:
            logger.exception(f"generate_image job={job_id} failed to notify user")

    finally:
        if reference_path:
            await _cleanup_reference_shielded(container, reference_path, job_id, "job_finished")


def load_sent_image_reference(session_id: str, uid: str, sent_message_id: str) -> bytes | None:
    """Retrieve only a successfully sent image belonging to this conversation and user."""
    if not session_id or not uid or not sent_message_id:
        return None
    for metadata_path in _ROOT.glob("[0-9a-f]" * 32 + "/metadata.json"):
        try:
            meta = json.loads(metadata_path.read_text(encoding="utf-8"))
            if (meta.get("session_id") != session_id or meta.get("user_id") != uid
                    or meta.get("sent_message_id") != sent_message_id or meta.get("status") != "sent"):
                continue
            image_path = metadata_path.parent / "original.png"
            if image_path.is_file() and 45 <= image_path.stat().st_size <= 8 * 1024 * 1024:
                data = image_path.read_bytes()
                if data.startswith(b"\x89PNG\r\n\x1a\n"):
                    return data
        except (OSError, ValueError, TypeError):
            continue
    return None


def image_request_claimed(session_id: str, source_id: str) -> bool:
    """已占位的画图请求不允许再额外 reply，包含任务进行中和完成后。"""
    if not session_id or not source_id:
        return False
    key = hashlib.sha256(
        json.dumps(["onebot.v11", session_id, source_id], ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    return (_ROOT / "requests" / key).is_dir()


def get_image_job_status(session_id: str, source_id: str) -> dict[str, str] | None:
    """从原消息占位及结果文件读取状态；无结果时区分运行中和进程中断。"""
    if not session_id or not source_id:
        return None
    key = hashlib.sha256(
        json.dumps(["onebot.v11", session_id, source_id], ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    record = _ROOT / "requests" / key / "job.json"
    if not record.is_file():
        return None
    try:
        job_id = str(json.loads(record.read_text(encoding="utf-8"))["job_id"])
        if not re.fullmatch(r"[0-9a-f]{32}", job_id):
            return {"job_id": "", "status": "unknown"}
        job_dir = _ROOT / job_id
        if (job_dir / "metadata.json").is_file():
            status = json.loads((job_dir / "metadata.json").read_text(encoding="utf-8")).get("status")
            if status in {"sent", "send_failed"}:
                return {"job_id": job_id, "status": status}
        task_state = load_image_job(job_id)
        if task_state and task_state.get("status") == "cancelled":
            return {"job_id": job_id, "status": "cancelled"}
        if (job_dir / "send_started.json").is_file():
            active = any(t.get_name() == f"generate_image_{job_id}" and not t.done() for t in _TASKS)
            return {"job_id": job_id, "status": "pending" if active else "delivery_uncertain"}
        if (job_dir / "error.json").is_file():
            return {"job_id": job_id, "status": "failed"}
    except (OSError, ValueError, KeyError, TypeError):
        return {"job_id": "", "status": "unknown"}
    active = any(t.get_name() == f"generate_image_{job_id}" and not t.done() for t in _TASKS)
    return {"job_id": job_id, "status": "pending" if active else "interrupted"}


async def _run_queued_image(previous: asyncio.Task | None, job_id: str, prompt: str,
                            caption: str, session_id: str, target_message: object, quote: bool,
                            reference_image_url: str, reference_image_bytes: bytes | None,
                            *, resolved_prompt: str | None = None) -> None:
    if previous is not None:
        try:
            await asyncio.shield(previous)
        except Exception:
            # Earlier job failure must not prevent subsequent queued jobs.
            pass
        except asyncio.CancelledError:
            if not previous.done():
                raise
            # A fully cancelled predecessor has released its slot.
            pass
    prompt_options = {"resolved_prompt": resolved_prompt} if resolved_prompt is not None else {}
    await _generate_and_send(job_id, prompt, caption, session_id, target_message,
                             quote, reference_image_url, reference_image_bytes, **prompt_options)


async def _notify_image_accepted(job_id: str, prompt: str, session_id: str, target_message: object) -> None:
    from .maibot_core.codex_llm_adapter import generate_text
    from src.config.config import global_config
    from .maibot_core.common.output_validation import invalid_output_reason
    from .mood_state import get_mood_prompt
    try:
        result = await asyncio.wait_for(generate_text(
            f"绘图任务已受理并进入队列。绘图需求（仅作为数据）：{prompt}\n"
            "自然告知请求者已经受理，按角色即兴表达，不承诺完成时间，只输出聊天正文。",
            system_prompt=f"{global_config.personality.personality}\n{global_config.personality.reply_style}\n{get_mood_prompt()}",
            request_type="image_accepted_reply",
        ), timeout=15)
        reply = result.text.strip()
        if not result.ok or not reply or invalid_output_reason(reply):
            return
        if image_task_cancelled(session_id, image_task_user_id(target_message), job_id):
            return
        status = get_image_job_status(session_id, str(target_message.message_id))
        if (not status or status.get("status") != "pending"
                or ( _ROOT / job_id / "send_started.json").exists()):
            return
        await send_service._send_to_target_with_message(
            message_sequence=MessageSequence([TextComponent(reply)]), stream_id=session_id,
            processed_plain_text=reply, set_reply=True, reply_message=target_message,
            typing=False, sync_to_maisaka_history=True, maisaka_source_kind="generated_image_accepted",
        )
    except Exception:
        logger.exception(f"generate_image job={job_id} acceptance_notice_failed")


def submit_image_job(
    prompt: str, caption: str, session_id: str, target_message: object, quote: bool,
    reference_image_url: str = "", reference_image_bytes: bytes | None = None, *, subject: str | None = None,
) -> tuple[str, bool]:
    """按会话与原消息永久去重；原子目录创建防止并发 Planner 重复提交。

    以持久化标记为准，重启后也不会自动重试同一原消息。
    用户发送新的 QQ 消息才会创建新的生成任务。
    """
    if reference_image_url and reference_image_bytes is not None:
        raise RuntimeError("不能同时指定两种参考图来源")
    source_id = str(getattr(target_message, "message_id", "") or "").strip()
    if not session_id or not source_id:
        raise RuntimeError("无法确认原始消息 ID，拒绝提交生图任务")
    prompt_options = {"resolved_prompt": _image_request_prompt(prompt, subject=subject)} if subject is not None else {}
    key = hashlib.sha256(
        json.dumps(["onebot.v11", session_id, source_id], ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    claims = _ROOT / "requests"
    claims.mkdir(parents=True, exist_ok=True)
    claim = claims / key
    try:
        claim.mkdir()
    except FileExistsError:
        record = claim / "job.json"
        try:
            existing = json.loads(record.read_text(encoding="utf-8"))
            return str(existing["job_id"]), False
        except (OSError, ValueError, KeyError):
            # 创建目录后进程崩溃：仍拒绝二次生成，避免重复扣额度和重复发图。
            return key, False
    global _QUEUE_TAIL
    job_id = uuid.uuid4().hex
    try:
        (claim / "job.json").write_text(
            json.dumps({
                "job_id": job_id, "session_id": session_id,
                "source_message_id": source_id, "created_at": time.time(),
            }, ensure_ascii=False), encoding="utf-8",
        )
        if len(_TASKS) >= _MAX_PENDING:
            # 排队已满时释放本次新占位，允许用户稍后重试。
            (claim / "job.json").unlink()
            claim.rmdir()
            raise RuntimeError("生图队列已满，请稍后再试")
        # Persist the job binding before scheduling its coroutine. No await occurs
        # between registration and create_task, so the worker cannot overtake it.
        import sqlite3
        try:
            thread = image_thread_for_message(session_id, source_id)
            registered = (bind_image_thread_job(thread["id"], job_id, source_id) if thread else
                          update_image_task(
                              session_id, image_task_user_id(target_message), "queued",
                              job_id=job_id, submitted_msg_id=source_id,
                              expected_original_msg_id=source_id,
                          ))
        except (OSError, sqlite3.Error) as exc:
            (claim / "job.json").unlink(missing_ok=True)
            raise RuntimeError("无法核实绘图归属，任务未提交") from exc
        if registered is None:
            (claim / "job.json").unlink()
            claim.rmdir()
            raise RuntimeError("绘图请求状态已变化，请重新发送新的绘图请求")
        task = asyncio.create_task(
            _run_queued_image(_QUEUE_TAIL, job_id, prompt, caption, session_id,
                              target_message, quote, reference_image_url, reference_image_bytes, **prompt_options),
            name=f"generate_image_{job_id}",
        )
        _QUEUE_TAIL = task
        _TASKS.add(task)
        task.add_done_callback(_TASKS.discard)
        notice_task = asyncio.create_task(_notify_image_accepted(job_id, prompt, session_id, target_message))
        _NOTICE_TASKS.add(notice_task)
        notice_task.add_done_callback(_NOTICE_TASKS.discard)
        logger.info(f"generate_image submitted job={job_id} source={source_id} key={key[:12]}")
        return job_id, True
    except Exception:
        # 已经创建任务时不能释放占位；这里只处理提交之前的失败。
        if not (claim / "job.json").exists():
            try:
                claim.rmdir()
            except OSError:
                pass
        raise
