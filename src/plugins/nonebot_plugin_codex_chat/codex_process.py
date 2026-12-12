"""Shared bounded execution for Codex CLI requests."""
import asyncio
import logging
import sys
import threading
import uuid
from contextvars import ContextVar
from types import ModuleType

logger = logging.getLogger(__name__)
_START_TIMEOUT = 15
_CLEANUP_TIMEOUT = 10


class CodexProcessError(RuntimeError):
    pass


class CodexProcessStartError(CodexProcessError):
    pass


class _Scheduler:
    def __init__(self):
        self.lock = threading.Lock()
        self.running = self.quarantined = 0
        self.drawing = self.drawing_quarantined = False
        self.social = self.social_quarantined = False
        self.waiters = set()

    async def acquire(self, drawing, social=False):
        loop = asyncio.get_running_loop()
        while True:
            with self.lock:
                if self.quarantined == 2 or (drawing and self.drawing_quarantined) or (social and self.social_quarantined):
                    raise CodexProcessError("Codex capacity quarantined after unconfirmed cleanup")
                if (self.running + self.quarantined < 2
                        and not (drawing and self.drawing) and not (social and self.social)):
                    self.running += 1
                    self.drawing |= drawing
                    self.social |= social
                    return
                waiter = (loop, loop.create_future())
                self.waiters.add(waiter)
            try:
                await waiter[1]
            finally:
                with self.lock:
                    self.waiters.discard(waiter)

    def release(self, drawing, reclaimed, social=False):
        with self.lock:
            self.running -= 1
            self.quarantined += not reclaimed
            if drawing:
                self.drawing = False
                self.drawing_quarantined = not reclaimed
            if social:
                self.social = False
                self.social_quarantined = not reclaimed
            for loop, future in self.waiters:
                try:
                    loop.call_soon_threadsafe(self._wake, future)
                except RuntimeError:
                    pass  # The waiting event loop has already closed.

    @staticmethod
    def _wake(future):
        if not future.done():
            future.set_result(None)


# src aliases can execute this file more than once. Publish the complete state atomically.
_state = ModuleType("_himaribot_codex_dispatch_state")
_state.scheduler = _Scheduler()
_state.social = ContextVar("himari_automatic_conversation", default=False)
_shared = sys.modules.setdefault(_state.__name__, _state)
_social = _shared.social


async def run_automatic_conversation(coroutine):
    """Automatic conversations may occupy at most one Codex process slot."""
    previous = _social.set(True)
    try:
        return await coroutine
    finally:
        _social.reset(previous)

# The lock belongs to the supervisor, not Docker or Codex. An early cancel
# leaves a tombstone; a lost supervisor leaves "started" without "done".
_CONTAINER_SCRIPT = r"""
import ctypes
import fcntl
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

mode, path, *args = sys.argv[1:]
root = Path(path)
root.mkdir(mode=0o700, exist_ok=True)
cancel, started, done = (root / name for name in ("cancel", "started", "done"))
with (root / "lock").open("ab") as lock:
    if mode == "cancel":
        cancel.touch()
        fcntl.flock(lock, fcntl.LOCK_EX)
        if started.exists() and not done.exists():
            sys.exit(70)
        if done.exists():
            for entry in root.iterdir():
                entry.unlink()
            root.rmdir()
        sys.exit(0)

    fcntl.flock(lock, fcntl.LOCK_EX)
    if cancel.exists():
        # Cleanup may still hold an open descriptor to this lock.
        done.touch()
        sys.exit(125)
    # Adopt orphaned grandchildren, including helpers that create a new session.
    if ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "PR_SET_CHILD_SUBREAPER")
    proc = Path("/proc")
    own_pid = str(os.getpid()).encode()
    (proc / "self" / "stat").read_bytes()

    def child_pids():
        # Synology kernels may omit /proc/<tid>/children. Read PPID instead.
        for entry in proc.iterdir():
            if not entry.name.isdecimal():
                continue
            try:
                fields = (entry / "stat").read_bytes().rsplit(b")", 1)[-1].split(None, 2)
            except (FileNotFoundError, ProcessLookupError, PermissionError):
                continue
            if len(fields) >= 2 and fields[1] == own_pid:
                yield int(entry.name)

    deadline = time.monotonic() + float(args.pop(0))
    started.touch()
    try:
        child = subprocess.Popen(args, start_new_session=True)
    except OSError:
        done.touch()
        raise
    status = 125
    try:
        while not cancel.exists() and time.monotonic() < deadline:
            result = os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            if result is not None:
                status = result.si_status if result.si_code == os.CLD_EXITED else 128 + result.si_status
                break
            time.sleep(0.05)
    finally:
        # The unreaped leader pins the PID/group number until after killpg.
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        reap_deadline = time.monotonic() + 5
        while True:
            try:
                while os.waitpid(-1, os.WNOHANG)[0]:
                    pass
            except ChildProcessError:
                break
            for pid in child_pids():
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            if time.monotonic() >= reap_deadline:
                raise RuntimeError("Codex descendants could not be reaped")
            time.sleep(0.05)
        done.touch()
    sys.exit(status)
"""


class _DockerCall:
    def __init__(self, args, payload=None):
        self.proc = None
        self.abandoned = False
        self.started = asyncio.Event()
        self.task = asyncio.create_task(self._run(args, payload))
        self.task.add_done_callback(self._observe)

    @staticmethod
    def _observe(task):
        if not task.cancelled():
            task.exception()

    async def _run(self, args, payload):
        try:
            self.proc = await asyncio.create_subprocess_exec(
                *args, stdin=asyncio.subprocess.PIPE if payload is not None else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError:
            raise
        except Exception as exc:
            raise CodexProcessStartError(str(exc)) from exc
        finally:
            self.started.set()
        if self.abandoned:
            self.kill()
        out, err = await self.proc.communicate(payload)
        return self.proc.returncode, out, err

    def kill(self):
        self.abandoned = True
        if self.proc is not None and self.proc.returncode is None:
            try:
                self.proc.kill()
            except ProcessLookupError:
                pass

    async def reap(self):
        self.kill()
        try:
            await asyncio.wait_for(asyncio.shield(self.task), _CLEANUP_TIMEOUT)
        except asyncio.TimeoutError:
            return False
        except Exception:
            if self.proc is not None:
                try:
                    await asyncio.wait_for(self.proc.wait(), _CLEANUP_TIMEOUT)
                except asyncio.TimeoutError:
                    return False
        return True


async def _cleanup(container, marker, call):
    cleanup = _DockerCall(("docker", "exec", container, "python3", "-I", "-c",
                           _CONTAINER_SCRIPT, "cancel", marker))
    confirmed = False
    try:
        code, _, err = await asyncio.wait_for(asyncio.shield(cleanup.task), _CLEANUP_TIMEOUT)
        confirmed = code == 0
        if not confirmed:
            logger.error("codex_cleanup_failed request=%s returncode=%s stderr_len=%s", marker, code, len(err))
    except Exception as exc:
        logger.error("codex_cleanup_failed request=%s error=%s", marker, type(exc).__name__)
    finally:
        cleanup_reaped = await cleanup.reap()
        request_reaped = await call.reap()
    return confirmed and cleanup_reaped and request_reaped


async def run_codex_process(*args, timeout, input_text, drawing=False):
    if len(args) < 6 or tuple(args[:3]) != ("docker", "exec", "-i") or args[4] != "codex":
        raise ValueError("Expected docker exec -i CONTAINER codex ...")
    payload = input_text.encode("utf-8") if input_text is not None else None
    container = args[3]
    marker = "/tmp/himaribot-codex-" + uuid.uuid4().hex
    scheduler = _shared.scheduler
    social = _social.get()
    await scheduler.acquire(drawing, social)
    reclaimed = False
    try:
        call = _DockerCall((*args[:4], "python3", "-I", "-c", _CONTAINER_SCRIPT, "run",
                            marker, str(max(0, timeout) + _START_TIMEOUT), *args[4:]), payload)
        try:
            try:
                await asyncio.wait_for(call.started.wait(), _START_TIMEOUT)
            except asyncio.TimeoutError as exc:
                raise CodexProcessStartError("Docker process creation timed out") from exc
            result = await asyncio.wait_for(asyncio.shield(call.task), timeout)
        except FileNotFoundError:
            reclaimed = call.proc is None
            raise
        finally:
            if not reclaimed:
                cleanup = asyncio.create_task(_cleanup(container, marker, call))
                cancelled = False
                while not cleanup.done():
                    try:
                        await asyncio.shield(cleanup)
                    except asyncio.CancelledError:
                        cancelled = True
                reclaimed = cleanup.result()
                if cancelled:
                    raise asyncio.CancelledError
        if not reclaimed and result[0] == 0:
            raise CodexProcessError("Codex process cleanup was not confirmed")
        return result
    finally:
        if not reclaimed:
            logger.error("codex_capacity_quarantined request=%s drawing=%s", marker, drawing)
        scheduler.release(drawing, reclaimed, social)
