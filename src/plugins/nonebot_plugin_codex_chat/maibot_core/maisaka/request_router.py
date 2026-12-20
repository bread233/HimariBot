"""Route immutable source ownership before the shared history consumer runs."""
from __future__ import annotations

import asyncio
import logging
import sqlite3
from contextlib import nullcontext
from contextvars import Context
from uuid import uuid4
from weakref import WeakValueDictionary

from .image_authorization import validate_image_request_authorization
from .image_threads import accept_quoted_reply, preview_quoted_reply, reply_target_ids, thread_for_message
from .reply_target_guard import is_direct_reply_target
from .request_context import RequestContext, RequestRegistry, RequestState


class SocialWorker:
    async def run(self, engine, **kwargs):
        return await engine._run_interruptible_planner(**kwargs)


class DirectWorker:
    async def run(self, engine, **kwargs):
        runtime = engine._runtime
        request = runtime.current_request
        return await runtime._chat_loop_service.chat_loop_step(
            runtime.request_history,
            direct_anchor_id=request.source_message_id,
            avoid_msg_ids=runtime._answered_msg_ids,
            **kwargs,
        )


class ImageWorker(DirectWorker):
    async def run(self, engine, **kwargs):
        # Recovery and follow-up must use the source id even without a fresh mention.
        request = engine._runtime.current_request
        if request.source_message_id not in request.active_reply_request_ids:
            raise RuntimeError("Image request no longer owns its source")
        return await super().run(engine, **kwargs)


class PokeWorker:
    async def run(self, registry, event, handler, **kwargs):
        request = registry.bind(RequestContext(
            registry.session_id, "poke-" + uuid4().hex, str(event.user_id), "Poke", event,
        ))
        outcome = RequestState.COMPLETED
        try:
            result = await handler(request, **kwargs)
            if isinstance(result, RequestState):
                outcome = result
            return result
        except asyncio.CancelledError:
            outcome = RequestState.CANCELLED
            raise
        except Exception:
            outcome = RequestState.FAILED
            raise
        finally:
            registry.finish(request, outcome)


class Router:
    workers = {"Social": SocialWorker(), "Direct": DirectWorker(),
               "Image": ImageWorker(), "Poke": PokeWorker()}

    def __init__(self, registry: RequestRegistry, image_pattern=None, runtime=None, new_image_pattern=None):
        self.runtime = runtime
        self._pokes: set[asyncio.Task] = set()
        self._direct: dict[str, tuple[RequestContext, asyncio.Task]] = {}
        self._direct_slots = {"Direct": asyncio.Semaphore(2), "Image": asyncio.Semaphore(1)}
        self._intent_slots = asyncio.Semaphore(4)
        self._turn_locks = WeakValueDictionary()
        self.registry = registry

    def enqueue(self, message, *, mention_required=True, classify_explicit=False):
        self.registry._check_session([message])
        mid = str(message.message_id)
        if self.registry.seen(mid):
            return False
        # The live OneBot intake only selects independent vs batched inference.
        # Do not reserve an Image worker or change the quoted thread at this point.
        question = None
        quoted_bot_reply = False
        if self.runtime is not None and classify_explicit:
            from src.maisaka.member_turns import question_for, trusted_reply_text
            question = question_for(message)
            quoted_bot_reply = bool(trusted_reply_text(message))
        quotes = set(reply_target_ids(message))
        preview = None
        unavailable = False
        if self.runtime is not None and len(quotes) == 1 and not question:
            user = getattr(getattr(message, "message_info", None), "user_info", None)
            sender = str(getattr(user, "user_id", ""))
            try:
                preview = preview_quoted_reply(
                    self.registry.session_id, sender, next(iter(quotes)),
                    authorize=lambda t: validate_image_request_authorization(self.runtime, message, thread=t),
                )
            except (sqlite3.Error, OSError, ValueError) as exc:
                unavailable = True
                logging.getLogger(__name__).warning("image intake unavailable msg_id=%s: %s", mid, exc)
                if getattr(self.runtime, "_force_next_timing_message_id", None) == message.message_id:
                    self.runtime._clear_force_next_timing_continue_state()
        if quoted_bot_reply:
            message.is_mentioned = True
        if not (question or preview or quoted_bot_reply or getattr(message, "is_at", False)
                or (mention_required and is_direct_reply_target(message))):
            self.registry.remember(mid, image_unavailable=unavailable)
            return True
        if not self.registry.reserve(message, None if classify_explicit else "Direct", image_unavailable=unavailable):
            return False
        request = self.registry.pending[mid]
        request.member_question = question
        request.image_question = preview
        return True

    def can_resume_image(self, mid, uid):
        """Recover only a previously accepted original, never infer a new job from text."""
        try:
            thread = thread_for_message(self.registry.session_id, mid)
        except (sqlite3.Error, OSError, ValueError):
            logging.getLogger(__name__).exception("image_resume_check_failed msg_id=%s", mid)
            return False
        return bool(thread and thread["owner"] == uid and thread["root"] == mid
                    and not thread.get("latest_reply") and not thread.get("job_id")
                    and thread["status"] in {"planning", "searching"})

    async def resolve(self, engine, request):
        """Route before acquiring a worker slot. Only competing replies to one question wait."""
        from .direct_requests import _classify_intent

        preview = request.image_question
        gate = self._turn_locks.setdefault(preview[0], asyncio.Lock()) if preview else nullcontext()
        async with gate:
            await engine._ingest_messages([request.anchor_message])
            if request.request_kind == "Image" or request.member_plan:
                return  # Already accepted work, e.g. crash recovery.
            async with self._intent_slots:
                request.request_kind = await _classify_intent(request, self.runtime)
            if request.intent == "continue_image" and preview:
                self.accept_continuation(request)
            if request.image_thread_id:
                for older, _ in self._direct.values():
                    if older is not request and older.image_thread_id == request.image_thread_id:
                        older.superseded = True

    def accept_continuation(self, request):
        from .direct_requests import DirectRequestFailed

        preview = request.image_question
        if not preview or request.intent != "continue_image" or request.request_kind != "Image":
            raise DirectRequestFailed("尚未确认要继续的绘图任务。")
        anchor = request.anchor_message
        try:
            thread = accept_quoted_reply(
                request.session_id, request.user_id, reply_target_ids(anchor),
                request.source_message_id, anchor.processed_plain_text or "",
                authorize=lambda t: t["id"] == preview[0] and validate_image_request_authorization(
                    self.runtime, anchor, thread=t),
            )
        except (sqlite3.Error, OSError, ValueError) as exc:
            raise DirectRequestFailed("绘图记录暂时无法读取，这次没有提交绘图。") from exc
        if not thread:
            raise DirectRequestFailed("这条绘图追问已失效，未继续绘图。")
        request.image_thread_id = thread["id"]

    def dispatch_direct(self, message) -> bool:
        request = self.registry.claim_for_direct_worker(message)
        if request is None:
            return False
        self.submit_direct(request)
        return True

    def direct_sources(self) -> set[str]:
        return {request.source_message_id for request, _ in self._direct.values()}

    def direct_request_ids(self) -> set[str]:
        return set(self._direct)

    def submit_direct(self, request: RequestContext) -> None:
        self.registry.mark_dispatched(request)
        # The ingress event captures synchronous sends. A background reply must use
        # the real outbound path and bind its request within its own task.
        task = Context().run(asyncio.create_task, self._run_direct(request))
        self._direct[request.request_id] = (request, task)
        task.add_done_callback(lambda done: self._direct_done(request, done))

    def _direct_done(self, request, task):
        self._direct.pop(request.request_id, None)
        if request.state == RequestState.PENDING:
            request.transition(RequestState.CANCELLED)
            request.release()
        if not task.cancelled() and task.exception() is not None:
            logging.getLogger(__name__).error("direct_request_crashed id=%s", request.request_id,
                                              exc_info=task.exception())

    async def _run_direct(self, request):
        from .direct_requests import run_direct_request

        if not request.superseded and self.runtime._running:
            await run_direct_request(
                self.runtime._reasoning_engine, request,
                slots=self._direct_slots,
            )

    async def stop_direct(self):
        tasks = [task for _, task in self._direct.values()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    @staticmethod
    def batch_size(messages, pending):
        # A verified clarification can be a protected request without an @.
        return next((i for i, msg in enumerate(messages, 1)
                     if str(msg.message_id) in pending), len(messages))

    async def poke(self, event, handler, **kwargs):
        if self.runtime is not None and not self.runtime._running:
            return RequestState.CANCELLED
        task = asyncio.create_task(self.workers["Poke"].run(self.registry, event, handler, **kwargs))
        self._pokes.add(task)
        try:
            return await task
        finally:
            self._pokes.discard(task)

    async def stop_pokes(self):
        tasks = tuple(self._pokes)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
