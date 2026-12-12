import asyncio
import sys
import threading
import time
from contextvars import ContextVar
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Optional, TypeVar


T = TypeVar("T")


class DeliveryUncertainError(RuntimeError):
    """Transport was entered, but successful delivery could not be established."""


class _SendGate:
    """A per-key gate shared by the bot loop and threaded WebUI."""

    def __init__(self):
        self._mutex = threading.Lock()
        self._busy = False
        self._waiters = set()

    async def __aenter__(self):
        loop = asyncio.get_running_loop()
        while True:
            with self._mutex:
                if not self._busy:
                    self._busy = True
                    return
                item = (loop, loop.create_future())
                self._waiters.add(item)
            try:
                await item[1]
            finally:
                with self._mutex:
                    self._waiters.discard(item)

    async def __aexit__(self, *_):
        with self._mutex:
            self._busy = False
            for loop, waiter in self._waiters:
                try:
                    loop.call_soon_threadsafe(self._wake, waiter)
                except RuntimeError:
                    pass

    @staticmethod
    def _wake(waiter):
        if not waiter.done():
            waiter.set_result(None)


async def protect_send(sender, *, entered=False):
    """Join the send after transport entry; before entry cancellation remains effective."""
    current = asyncio.current_task()
    existing = _shared.transaction.get()
    if existing is not None and existing.owner is current:
        return await sender()
    state = SimpleNamespace(entered=entered, owner=None)

    async def execute():
        state.owner = asyncio.current_task()
        token = _shared.transaction.set(state)
        try:
            return await sender()
        finally:
            _shared.transaction.reset(token)

    task = asyncio.create_task(execute())
    cancelled = False
    try:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                if not state.entered:
                    cancelled = True
                    task.cancel()
    except Exception:
        if not cancelled:
            raise
    if cancelled:
        raise asyncio.CancelledError
    return task.result()


def enter_transport():
    state = _shared.transaction.get()
    if state is not None and state.owner is asyncio.current_task():
        state.entered = True


class SessionSendCooldown:
    def __init__(self) -> None:
        self._locks: dict[object, _SendGate] = {}
        self._last_successful_send_at: dict[object, float] = {}

    def clear(self) -> None:
        self._locks.clear()
        self._last_successful_send_at.clear()

    def remaining(self, session_id: object, cooldown_seconds: float, now: Optional[float] = None) -> float:
        last_sent_at = self._last_successful_send_at.get(session_id)
        if cooldown_seconds <= 0 or last_sent_at is None:
            return 0.0
        current = time.monotonic() if now is None else now
        return max(0.0, cooldown_seconds - (current - last_sent_at))

    async def send(
        self,
        session_id: object,
        cooldown_seconds: float,
        sender: Callable[[], Awaitable[Optional[T]]],
        *,
        entered: bool = True,
        wait_for_cooldown: bool = False,
    ) -> tuple[Optional[T], float]:
        send_lock = self._locks.get(session_id)
        if send_lock is None:
            send_lock = self._locks.setdefault(session_id, _SendGate())
        while True:
            async with send_lock:
                remaining = self.remaining(session_id, cooldown_seconds)
                if remaining <= 0:
                    result = await protect_send(sender, entered=entered)
                    if result is not None:
                        self._last_successful_send_at[session_id] = time.monotonic()
                    return result, 0.0
                if not wait_for_cooldown:
                    return None, remaining

            await asyncio.sleep(remaining)


# Source aliases can execute this module independently.
_shared = sys.modules.setdefault("_himaribot_send_state", SimpleNamespace(
    cooldown=SessionSendCooldown(), targets=SessionSendCooldown(),
    interceptor=None, transaction=ContextVar("himaribot_send_transaction", default=None),
    mood_reservation=ContextVar("maibot_mood_reservation", default=None),
    outbound_buffer=ContextVar("maibot_outbound_buffer", default=None),
    uncertain_targets={}, error=DeliveryUncertainError,
))
DeliveryUncertainError = _shared.error


def mark_uncertain(session_id, message_id):
    if session_id and message_id:
        _shared.uncertain_targets.setdefault(session_id, set()).add(str(message_id))


def delivery_is_uncertain(session_id, message_id):
    return str(message_id) in _shared.uncertain_targets.get(session_id, ())
