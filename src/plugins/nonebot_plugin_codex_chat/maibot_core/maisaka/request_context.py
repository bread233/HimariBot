"""Request-local state for the existing, session-owned reasoning loop."""

from __future__ import annotations

import time
import uuid
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any, Literal

from .reply_target_guard import collect_active_reply_request_ids, is_direct_reply_target

if TYPE_CHECKING:
    from .builtin_tool.group_member import MemberPlan
    from .context_messages import ToolResultMessage
    from .member_turns import Question


class RequestState(str, Enum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    DELIVERY_UNKNOWN = "DELIVERY_UNKNOWN"


@dataclass(slots=True)
class RequestContext:
    session_id: str
    source_message_id: str
    user_id: str
    request_kind: Literal["Social", "Direct", "Image", "Poke"] | None  # No worker until the live routing decision.
    anchor_message: Any
    direct_anchor: Any = None
    image_thread_id: str | None = None
    image_unavailable: bool = False
    superseded: bool = False
    failure_notified: bool = False
    image_snapshot: tuple[dict, dict | None] | None = field(default=None, repr=False)
    request_id: str = field(default_factory=lambda: uuid.uuid4().hex, init=False)
    created_at: float = field(default_factory=time.time, init=False)
    _state: RequestState = field(default=RequestState.PENDING, init=False)
    _token: Token | None = field(default=None, init=False, repr=False)
    planner_round: int = 0
    continuation_anchor_id: str | None = None
    direct_retries: int = 0
    parse_retries: int = 0
    last_reasoning_content: str = ""
    active_reply_request_ids: set[str] = field(default_factory=set)
    web_search_queries: set[str] = field(default_factory=set)
    intent: str = ""
    image_question: tuple[str, str, str] | None = field(default=None, repr=False)
    direct_search_query: str = ""
    search_draft_pending: bool = False
    pending_image_failure_ids: set[str] = field(default_factory=set)
    image_validation_failures: set[tuple] = field(default_factory=set)
    image_gate_override_count: int = 0
    tool_history: list[ToolResultMessage] = field(default_factory=list)
    confirmed_ids: set[str] = field(default_factory=set)
    uncertain_ids: set[str] = field(default_factory=set)
    image_subject: Literal["bot", "requester", "other"] | None = None
    group_mention_user_ids: set[str] = field(default_factory=set)
    member_plan: MemberPlan | None = None
    member_question: Question | None = None

    @property
    def state(self) -> RequestState:
        return self._state

    def transition(self, state: RequestState) -> None:
        if self.state == RequestState.PENDING:
            allowed = {RequestState.RUNNING, RequestState.CANCELLED}
        elif self.state == RequestState.RUNNING:
            allowed = {RequestState.COMPLETED, RequestState.CANCELLED,
                       RequestState.FAILED, RequestState.DELIVERY_UNKNOWN}
        else:
            allowed = set()
        if state not in allowed:
            raise ValueError(f"Invalid request transition: {self.state} -> {state}")
        if self.uncertain_ids:
            state = RequestState.DELIVERY_UNKNOWN
        elif self.confirmed_ids and not (
            state == RequestState.FAILED and (self.failure_notified or (self.image_unavailable and self.image_thread_id))
        ):
            # A confirmed outage notice does not mean the drawing was processed.
            state = RequestState.COMPLETED
        self._state = state

    def release(self) -> None:
        self.image_snapshot = None
        self.active_reply_request_ids.clear()
        self.pending_image_failure_ids.clear()
        self.image_validation_failures.clear()
        self.web_search_queries.clear()
        self.image_question = None
        self.direct_search_query = ""
        self.search_draft_pending = False
        self.group_mention_user_ids.clear()
        self.member_plan = None
        self.member_question = None
        self.continuation_anchor_id = None
        self.last_reasoning_content = ""
        # Evidence stays on the detached context; the scope keeps no completed requests.


class RequestRegistry:
    """Only the id is inherited by tasks; detached tasks cannot retain a closed request."""

    def __init__(self, session_id: str):
        self.session_id = session_id
        self._bound = ContextVar[str | None]("himari_request_id", default=None)
        self._active: dict[str, RequestContext] = {}
        self.pending: dict[str, RequestContext] = {}
        # Bound memory per session. Active/pending ids remain protected even after eviction.
        self._recent: dict[str, bool] = {}
        self._dispatched: set[str] = set()

    def seen(self, mid: str) -> bool:
        return (mid in self._recent or mid in self.pending
                or any(r.source_message_id == mid for r in self._active.values()))

    def remember(self, mid: str, *, image_unavailable=False) -> None:
        self._recent[mid] = image_unavailable
        if len(self._recent) > 4096:
            oldest = next(iter(self._recent))
            del self._recent[oldest]
            self._dispatched.discard(oldest)

    def claim_for_direct_worker(self, message) -> RequestContext | None:
        return self.pending.pop(str(message.message_id), None)

    def mark_dispatched(self, request: RequestContext) -> None:
        self.remember(request.source_message_id, image_unavailable=request.image_unavailable)
        self._dispatched.add(request.source_message_id)

    def dispatched_directly(self, message_id: str) -> bool:
        return str(message_id) in self._dispatched

    def reserve(self, message, kind: Literal["Direct", "Image"] | None, *, thread_id=None, image_unavailable=False) -> bool:
        self._check_session([message])
        mid = str(message.message_id)
        if self.seen(mid):
            return False
        user = getattr(getattr(message, "message_info", None), "user_info", None)
        self.pending[mid] = RequestContext(
            self.session_id, mid, str(getattr(user, "user_id", "") or ""),
            kind, message, message if is_direct_reply_target(message) else None,
            image_thread_id=thread_id, active_reply_request_ids={mid},
            image_unavailable=image_unavailable,
        )
        self.remember(mid, image_unavailable=image_unavailable)
        return True

    def discard(self, messages):
        for message in messages:
            request = self.pending.pop(str(message.message_id), None)
            if request:
                request.transition(RequestState.CANCELLED)
                request.release()

    @property
    def current(self) -> RequestContext | None:
        return self._active.get(self._bound.get())

    def _check_session(self, messages: list) -> None:
        if any(getattr(msg, "session_id", None) != self.session_id for msg in messages):
            raise ValueError("Cross-session request")

    def start(self, anchor: Any, messages: list, *, resume: bool = False) -> RequestContext:
        self._check_session([anchor, *messages])
        if messages and not resume:
            reserved = self.pending.pop(str(messages[-1].message_id), None)
            if reserved is not None:
                return self.bind(reserved)
        # Unrouted callers can still open a scope directly. Routed mentions without
        # a reservation are ordinary context, even if their metadata says "mentioned".
        direct = next((msg for msg in reversed(messages)
                       if str(msg.message_id) not in self._recent and is_direct_reply_target(msg)), None)
        anchor = direct or anchor
        user = getattr(getattr(anchor, "message_info", None), "user_info", None)
        request = RequestContext(
            self.session_id, str(anchor.message_id), str(getattr(user, "user_id", "") or ""),
            "Image" if resume else "Direct" if direct else "Social", anchor, direct,
            active_reply_request_ids=({str(anchor.message_id)} if resume else collect_active_reply_request_ids(messages)),
            image_unavailable=any(self._recent.get(str(m.message_id), False) for m in messages),
        )
        return self.bind(request)

    def bind(self, request: RequestContext) -> RequestContext:
        if request.session_id != self.session_id or request.state != RequestState.PENDING:
            raise ValueError("Invalid request owner or state")
        request.transition(RequestState.RUNNING)
        self._active[request.request_id] = request
        request._token = self._bound.set(request.request_id)
        return request

    def merge(self, messages: list, *, keep_direct: bool) -> RequestContext:
        request = self.current
        if request is None or not messages:
            raise RuntimeError("No active request")
        self._check_session(messages)
        if request.request_kind != "Social" and not (request.confirmed_ids or request.uncertain_ids):
            raise RuntimeError("Cannot replace an unfinished protected request")
        if keep_direct and not any(is_direct_reply_target(msg) for msg in messages):
            request.active_reply_request_ids.update(collect_active_reply_request_ids(messages))
            request.continuation_anchor_id = None
            return request
        self.finish(request, RequestState.CANCELLED)
        return self.start(messages[-1], messages)

    def finish(self, request: RequestContext, state: RequestState = RequestState.COMPLETED) -> None:
        if self.current is not request or request._token is None:
            raise RuntimeError("Request is not bound to this scope")
        if (request.state != RequestState.RUNNING or not isinstance(state, RequestState)
                or state in {RequestState.PENDING, RequestState.RUNNING}):
            raise ValueError("Expected a running request and a terminal state")
        self._bound.reset(request._token)
        request._token = None
        request.transition(state)
        if request.request_kind in {"Direct", "Image"}:
            self.remember(request.source_message_id)
        del self._active[request.request_id]
        request.release()


class RequestScope(RequestRegistry):
    """Compatibility entry point for callers using scoped bindings."""
