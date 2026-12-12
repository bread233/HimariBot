"""Render factual failure notices through the configured reply model."""
import asyncio
import logging


async def render_failure_notice(session_id: str, fallback: str) -> str:
    try:
        from src.common.data_models.llm_service_data_models import LLMGenerationOptions
        from src.services.llm_service import LLMServiceClient
        from src.maisaka.chat_loop_service import MaisakaChatLoopService

        personality = MaisakaChatLoopService(session_id=session_id).personality_prompt
        client = LLMServiceClient(task_name="replyer", request_type="maisaka_direct_failure", session_id=session_id)
        prompt = (
            f"{personality}\n"
            "按上面人格将下列已确认的失败事实改写成一句简短中文。只输出给用户看的通知。"
            "保持事实原意，别添加原因，别声称已成功或承诺自动重试。\n"
            f"{fallback}"
        )
        result = await asyncio.wait_for(
            client.generate_response(prompt, LLMGenerationOptions(max_tokens=100)), timeout=15,
        )
        text = (result.response or "").strip()
        if text and len(text) <= 180 and not text.startswith(("{", "[", "```")):
            return text
    except Exception:
        logging.getLogger(__name__).warning("direct_failure_notice_model_unavailable session=%s", session_id)
    return fallback
