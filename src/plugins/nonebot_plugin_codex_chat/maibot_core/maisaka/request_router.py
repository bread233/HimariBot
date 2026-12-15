"""Route immutable source ownership before the shared history consumer runs."""
from __future__ import annotations

import asyncio
import logging
import sqlite3
from contextvars import Context
from uuid import uuid4

from .image_authorization import validate_image_request_authorization
from .image_threads import accept_quoted_reply, reply_target_ids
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

    def __init__(self, registry: RequestRegistry, image_pattern, runtime=None, new_image_pattern=None):
        self.new_image_pattern = new_image_pattern
        self.runtime = runtime
        self._pokes: set[asyncio.Task] = set()
        self._direct: dict[str, tuple[RequestContext, asyncio.Task]] = {}
        self._direct_slots = {"Direct": asyncio.Semaphore(2), "Image": asyncio.Semaphore(1)}
        self._intent_slots = asyncio.Semaphore(4)
        self.registry = registry
        self.image_pattern = image_pattern

    def enqueue(self, message, *, mention_required=True, classify_explicit=False):
        self.registry._check_session([message])
        mid = str(message.message_id)
        if self.registry.seen(mid):
            return False
        if self.runtime is not None and classify_explicit:
            from src.maisaka.member_turns import claim
            confirmation = claim(message)
            if confirmation:
                from .builtin_tool.group_member import MemberPlan
                question, qq = confirmation
                tid = question.image_thread_id
                if tid:
                    try:
                        thread = accept_quoted_reply(
                            question.session, question.sender, [question.receipt], mid, f"确认群友 QQ {qq}",
                            member_thread=tid, authorize=lambda t: t["root"] == str(question.root.message_id),
                        )
                    except (sqlite3.Error, OSError, ValueError):
                        logging.getLogger(__name__).exception("member_image_thread_claim_failed")
                        return False
                    if not thread:
                        return False
                if not self.registry.reserve(message, "Image" if tid else "Direct", thread_id=tid):
                    return False
                request = self.registry.pending[mid]
                request.member_plan = MemberPlan(question.alias, question.mention, question.bot_id,
                                                 question.group_id, selected=qq, confirmation=question, image=bool(tid))
                return True
        quotes = set(reply_target_ids(message))
        new_image = self.new_image_pattern and self.new_image_pattern.search(message.processed_plain_text or "")
        unavailable = False
        if self.runtime is not None and len(quotes) == 1 and not new_image:
            user = getattr(getattr(message, "message_info", None), "user_info", None)
            try:
                thread = accept_quoted_reply(
                    self.registry.session_id, str(getattr(user, "user_id", "")), quotes,
                    mid, message.processed_plain_text or "",
                    authorize=lambda t: validate_image_request_authorization(self.runtime, message, thread=t),
                )
            except (sqlite3.Error, OSError, ValueError) as exc:
                unavailable = True
                logging.getLogger(__name__).warning("image intake unavailable msg_id=%s: %s", mid, exc)
                if getattr(self.runtime, "_force_next_timing_message_id", None) == message.message_id:
                    self.runtime._clear_force_next_timing_continue_state()
            else:
                if thread:
                    return self.registry.reserve(message, "Image", thread_id=thread["id"])
        if not (getattr(message, "is_at", False) or
                (mention_required and is_direct_reply_target(message))):
            self.registry.remember(mid, image_unavailable=unavailable)
            return True
        kind = "Direct"
        if not classify_explicit and not unavailable and self.image_pattern.search(message.processed_plain_text or ""):
            kind = "Image"
        return self.registry.reserve(message, kind, image_unavailable=unavailable)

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
        if request.image_thread_id:
            for older, _ in self._direct.values():
                if older.image_thread_id == request.image_thread_id:
                    older.superseded = True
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
                slots=self._direct_slots, intent_slots=self._intent_slots,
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
