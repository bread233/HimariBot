"""Regression contract for shared Codex execution."""
import ast
import asyncio
import importlib
import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

ROOT = Path(__file__).resolve().parents[1]


def load_executor(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "codex_process.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def executor():
    module = load_executor("test_executor_primary")
    with patch.object(module, "_shared", ModuleType("test_dispatch_state")):
        module._shared.scheduler = module._Scheduler()
        yield module


class Process:
    def __init__(self, code=None):
        self.returncode = code
        self.done = asyncio.Event()
        if code is not None:
            self.done.set()

    def finish(self, code=0):
        self.returncode = code
        self.done.set()

    def kill(self):
        self.finish(-9)

    async def wait(self):
        await self.done.wait()
        return self.returncode

    async def communicate(self, input=None):
        self.input = input
        await self.wait()
        return b"model output", b"stderr"


class Docker:
    def __init__(self, module):
        self.module = module
        self.started = asyncio.Queue()
        self.cleaning = asyncio.Queue()
        self.cleanup_gate = asyncio.Event()
        self.cleanup_gate.set()
        self.spawn_gate = asyncio.Event()
        self.spawn_gate.set()
        self.cleanup_code = 0
        self.calls = {}
        self.cleanup_processes = []

    async def spawn(self, *args, **kwargs):
        if args[2] == "-i":
            marker = args[9]
            proc = self.calls[marker] = Process()
            await self.started.put(marker)
            await self.spawn_gate.wait()
            return proc
        marker = args[-1]
        await self.cleaning.put(marker)
        proc = Process()
        self.cleanup_processes.append(proc)
        if self.cleanup_gate.is_set():
            proc.finish(self.cleanup_code)
        else:
            async def finish_cleanup():
                await self.cleanup_gate.wait()
                if proc.returncode is None:
                    proc.finish(self.cleanup_code)
            asyncio.create_task(finish_cleanup())
        return proc

    def request(self, *, drawing=False, timeout=5):
        return asyncio.create_task(self.module.run_codex_process(
            "docker", "exec", "-i", "test-container", "codex", "exec", "-",
            timeout=timeout, input_text="prompt", drawing=drawing,
        ))

    async def next_start(self):
        return await asyncio.wait_for(self.started.get(), 1)

    async def next_cleanup(self):
        return await asyncio.wait_for(self.cleaning.get(), 1)


def run(scenario):
    asyncio.run(asyncio.wait_for(scenario(), 4))


def test_shared_limit_drawing_and_queued_cancel(executor, monkeypatch):
    async def scenario():
        docker = Docker(executor)
        monkeypatch.setattr(asyncio, "create_subprocess_exec", docker.spawn)
        drawing = docker.request(drawing=True)
        first = await docker.next_start()
        waiting_draw = docker.request(drawing=True)
        chat = docker.request()
        second = await docker.next_start()
        queued = docker.request()
        await asyncio.sleep(0)
        assert docker.started.empty()
        queued.cancel()
        with pytest.raises(asyncio.CancelledError):
            await queued
        docker.calls[second].finish()
        assert await chat == (0, b"model output", b"stderr")
        assert docker.calls[second].input == b"prompt"
        assert docker.started.empty()
        docker.calls[first].finish()
        await drawing
        third = await docker.next_start()
        docker.calls[third].finish()
        await waiting_draw
        assert len(docker.calls) == 3
    run(scenario)


def test_cancel_while_spawn_is_pending_and_cleanup_retains_slot(executor, monkeypatch):
    async def scenario():
        docker = Docker(executor)
        monkeypatch.setattr(asyncio, "create_subprocess_exec", docker.spawn)
        other = docker.request()
        other_id = await docker.next_start()
        docker.spawn_gate.clear()
        docker.cleanup_gate.clear()
        request = docker.request()
        request_id = await docker.next_start()
        request.cancel()
        assert await docker.next_cleanup() == request_id
        request.cancel()
        queued = docker.request()
        await asyncio.sleep(0)
        assert docker.started.empty()
        assert not request.done()
        assert docker.calls[other_id].returncode is None
        docker.spawn_gate.set()
        docker.cleanup_gate.set()
        with pytest.raises(asyncio.CancelledError):
            await request
        assert docker.calls[request_id].returncode == -9
        queued_id = await docker.next_start()
        for key in (queued_id, other_id):
            docker.calls[key].finish()
        await asyncio.gather(other, queued)
    run(scenario)


@pytest.mark.parametrize("abnormal", ["cancel", "timeout", "docker_exit"])
def test_abnormal_completion_cleans_only_this_request(executor, monkeypatch, abnormal):
    async def scenario():
        docker = Docker(executor)
        monkeypatch.setattr(asyncio, "create_subprocess_exec", docker.spawn)
        other = docker.request()
        other_id = await docker.next_start()
        request = docker.request(timeout=0.02 if abnormal == "timeout" else 5)
        request_id = await docker.next_start()
        if abnormal == "cancel":
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request
        elif abnormal == "timeout":
            with pytest.raises(asyncio.TimeoutError):
                await request
        else:
            docker.calls[request_id].finish(125)
            assert (await request)[0] == 125
        assert await docker.next_cleanup() == request_id
        assert docker.calls[other_id].returncode is None
        docker.calls[other_id].finish()
        await other
    run(scenario)


def test_aliases_use_same_scheduler(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT.parent))
    first = importlib.import_module("src.plugins.nonebot_plugin_codex_chat.codex_process")
    second = importlib.import_module("nonebot_plugin_codex_chat.codex_process")
    assert first._shared.scheduler is second._shared.scheduler
    assert first._shared.scheduler is load_executor("test_executor_alias")._shared.scheduler


@pytest.mark.parametrize("cleanup_times_out", [False, True])
def test_unconfirmed_cleanup_quarantines_capacity(executor, monkeypatch, cleanup_times_out):
    async def scenario():
        docker = Docker(executor)
        monkeypatch.setattr(asyncio, "create_subprocess_exec", docker.spawn)
        monkeypatch.setattr(executor, "_CLEANUP_TIMEOUT", 0.02)
        if cleanup_times_out:
            docker.cleanup_gate.clear()
        else:
            docker.cleanup_code = 70
        drawing = docker.request(drawing=True)
        await docker.next_start()
        drawing.cancel()
        await docker.next_cleanup()
        drawing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await drawing
        assert docker.cleanup_processes[0].returncode == (-9 if cleanup_times_out else 70)
        with pytest.raises(executor.CodexProcessError, match="quarantined"):
            await docker.request(drawing=True)
        docker.cleanup_code = 0
        docker.cleanup_gate.set()
        chat = docker.request()
        chat_id = await docker.next_start()
        waiting = docker.request()
        await asyncio.sleep(0)
        assert docker.started.empty()
        docker.calls[chat_id].finish()
        await chat
        waiting_id = await docker.next_start()
        docker.calls[waiting_id].finish()
        await waiting
    run(scenario)


def test_non_model_docker_command_bypasses_saturated_dispatcher(executor, monkeypatch):
    from src.plugins.nonebot_plugin_codex_chat import image_generation

    async def scenario():
        docker = Docker(executor)
        calls = []

        async def spawn(*args, **kwargs):
            if args[1] == "cp":
                calls.append(args)
                return Process(0)
            return await docker.spawn(*args, **kwargs)

        monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
        monkeypatch.setattr(image_generation, "run_codex_process", executor.run_codex_process)
        first, second = docker.request(), docker.request()
        ids = [await docker.next_start(), await docker.next_start()]
        assert await image_generation._run("docker", "cp", "container:/image", "local") == (
            0, "model output", "stderr",
        )
        assert len(calls) == 1
        for marker in ids:
            docker.calls[marker].finish()
        await asyncio.gather(first, second)
    run(scenario)


@pytest.mark.parametrize(("outcome", "reason"), [
    ((0, b" answer ", b""), ""), ((0, b"", b""), "empty_output"),
    ((125, b"", b"error"), "process_error"), (FileNotFoundError(), "docker_not_found"),
    (asyncio.TimeoutError(), "timeout"),
])
def test_provider_keeps_request_options_and_result_contract(monkeypatch, outcome, reason):
    from src.plugins.nonebot_plugin_codex_chat import codex_provider

    execute = AsyncMock(side_effect=outcome) if isinstance(outcome, Exception) else AsyncMock(return_value=outcome)
    monkeypatch.setattr(codex_provider, "run_codex_process", execute)
    config = SimpleNamespace(codex_chat_model="custom-model", codex_chat_timeout=42,
                             codex_chat_docker_container="custom-container", codex_chat_workdir="/work")
    result = asyncio.run(codex_provider.ask_codex(config, "payload", image_paths=["/ref.png"]))
    assert (result.ok, result.text, result.reason) == (not reason, "" if reason else "answer", reason)
    assert execute.await_args.args == (
        "docker", "exec", "-i", "custom-container", "codex", "--search", "exec", "-m", "custom-model",
        "-s", "read-only", "-C", "/work", "--skip-git-repo-check", "--image", "/ref.png", "-",
    )
    assert execute.await_args.kwargs == {"timeout": 42, "input_text": "payload"}


def test_search_and_drawing_forward_options_to_executor(monkeypatch):
    from src.maisaka.builtin_tool import web_search
    from src.plugins.nonebot_plugin_codex_chat import codex_process, image_generation

    execute = AsyncMock(return_value=(0, b'{"type":"thread.started","thread_id":"id"}\n', b""))
    monkeypatch.setattr(codex_process, "run_codex_process", execute)
    monkeypatch.setattr(image_generation, "run_codex_process", execute)
    config = SimpleNamespace(codex_chat_model="search-model", codex_chat_timeout=42,
                             codex_chat_docker_container="custom-container", codex_chat_workdir="/work")
    result = asyncio.run(web_search._search_codexcli("my query", config))
    assert result.success and json.loads(result.content)["query"] == "my query"
    assert execute.await_args.args[3:9] == ("custom-container", "codex", "--search", "exec", "-m", "search-model")
    assert execute.await_args.kwargs["timeout"] == 42
    assert "my query" in execute.await_args.kwargs["input_text"]
    command = ("docker", "exec", "-i", "image-container", "codex", "exec", "--json", "--image", "/ref.png", "-")
    code, out, err = asyncio.run(image_generation._run(*command, timeout=300, input_text="draw"))
    assert (code, json.loads(out)["thread_id"], err) == (0, "id", "")
    assert execute.await_args.args == command
    assert execute.await_args.kwargs == {"timeout": 300, "input_text": "draw", "drawing": True}


@pytest.mark.skipif(sys.platform != "linux", reason="requires Linux /proc and child subreaper support")
@pytest.mark.parametrize("early", [True, False])
def test_linux_supervisor_prevents_late_start_and_reaps_detached_child(executor, tmp_path, early):
    marker = tmp_path / "request"
    # Use a PID file to observe the detached child without waiting on a pipe.
    pidfile = tmp_path / "worker-pid"
    script = ("import os,subprocess,sys,time; "
              "p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(30)'],start_new_session=True); "
              "open(sys.argv[1],'w').write(str(p.pid)); time.sleep(30)")
    base = [sys.executable, "-I", "-c", executor._CONTAINER_SCRIPT]
    cancel = [*base, "cancel", str(marker)]
    if early:
        subprocess.run(cancel, check=True, timeout=5)
    with subprocess.Popen([*base, "run", str(marker), "5", sys.executable, "-c", script, str(pidfile)]) as proc:
        try:
            if not early:
                import time
                for _ in range(100):
                    if pidfile.exists() and pidfile.read_text():
                        break
                    time.sleep(0.02)
                pid = int(pidfile.read_text())
        finally:
            subprocess.run(cancel, check=True, timeout=8)
        assert proc.wait(timeout=8) == 125
    if early:
        assert not pidfile.exists()
    else:
        assert not Path(f"/proc/{pid}").exists()
def test_all_codex_entries_use_shared_executor():
    for name in ("codex_provider.py", "image_generation.py",
                 "maibot_core/maisaka/builtin_tool/web_search.py"):
        tree = ast.parse((ROOT / name).read_text(encoding="utf-8"))
        assert any(isinstance(node, ast.Call) and
                   isinstance(node.func, ast.Name) and
                   node.func.id == "run_codex_process"
                   for node in ast.walk(tree)), name
