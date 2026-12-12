"""Persistent drawing lifecycle: no live QQ, network or Docker dependencies."""
import importlib.util

import pytest

from pathlib import Path
from types import SimpleNamespace

MODULE = Path(__file__).resolve().parents[1] / "src/plugins/nonebot_plugin_codex_chat/maibot_core/maisaka/image_task_state.py"


def _load():
    spec = importlib.util.spec_from_file_location("testable_image_task_state", MODULE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _message(msg_id, text, user="u1"):
    return SimpleNamespace(
        message_id=msg_id,
        message_info=SimpleNamespace(user_info=SimpleNamespace(user_id=user)),
        raw_message=SimpleNamespace(components=[SimpleNamespace(text=text)]),
    )


@pytest.mark.parametrize("old_status", ["failed", "send_failed"])
def test_explicit_new_request_replaces_unsubmitted_or_failed_task(tmp_path, monkeypatch, old_status):
    state = _load()
    monkeypatch.setattr(state, "_ROOT", tmp_path)
    state.start_image_task("group1", _message("m1", "画第一张"))
    state.update_image_task("group1", "u1", old_status)
    fresh = state.start_image_task("group1", _message("m2", "画第二张"), new_request=True)
    assert fresh["original_msg_id"] == "m2"
    assert fresh["status"] == "planning"


@pytest.mark.parametrize("old_status", ["planning", "searching", "awaiting_clarification"])
def test_explicit_new_request_replaces_unsubmitted_planning(tmp_path, monkeypatch, old_status):
    state = _load()
    monkeypatch.setattr(state, "_ROOT", tmp_path)
    state.start_image_task("group1", _message("m1", "画第一张"))
    state.update_image_task("group1", "u1", old_status)
    assert state.start_image_task("group1", _message("m2", "画第二张"), new_request=True)["original_msg_id"] == "m2"
    assert state.load_image_task("group1", "u1")["status"] == "planning"


@pytest.mark.parametrize("status", ["failed", "send_failed", "generating", "sending", "delivery_uncertain"])
def test_explicit_replacement_preserves_prior_job_and_rejects_same_message(tmp_path, monkeypatch, status):
    state = _load()
    monkeypatch.setattr(state, "_ROOT", tmp_path)
    old_job = "11111111111111111111111111111111"
    state.start_image_task("group1", _message("m1", "画第一张"))
    state.update_image_task("group1", "u1", status, job_id=old_job)
    assert state.start_image_task("group1", _message("m2", "画第二张"))["original_msg_id"] == "m1"
    fresh = state.start_image_task("group1", _message("m2", "画第二张"), new_request=True)
    assert fresh["original_msg_id"] == "m2" and fresh["job_id"] == ""
    assert state.load_image_job(old_job)["status"] == status
    assert state.start_image_task("group1", _message("m2", "重试第二张"), new_request=True) == fresh
    assert state.update_image_task("group1", "u1", "sent", expected_job_id=old_job)["original_msg_id"] == "m1"
    assert state.load_image_task("group1", "u1")["original_msg_id"] == "m2"


def test_delivery_uncertain_cannot_be_overwritten(tmp_path, monkeypatch):
    state = _load()
    monkeypatch.setattr(state, "_ROOT", tmp_path)
    state.start_image_task("group1", _message("m1", "画第一张"))
    state.update_image_task("group1", "u1", "delivery_uncertain", job_id="11111111111111111111111111111111")
    assert state.start_image_task("group1", _message("m2", "画第二张"), new_request=True)["original_msg_id"] == "m2"


def test_search_is_not_terminal_and_survives_reload(tmp_path, monkeypatch):
    state = _load()
    monkeypatch.setattr(state, "_ROOT", tmp_path)
    first = state.start_image_task("group1", _message("m1", "画一个角色"))
    assert first["status"] == "planning"
    state.update_image_task("group1", "u1", "searching", query="images:角色", evidence="官方资料未确认")
    reloaded = _load()
    monkeypatch.setattr(reloaded, "_ROOT", tmp_path)
    task = reloaded.load_image_task("group1", "u1")
    assert task["status"] == "searching"
    assert task["original_msg_id"] == "m1"
    assert task["search_queries"] == ["images:角色"]
    assert task["search_evidence"] == "官方资料未确认"
    assert reloaded.start_image_task("group1", _message("m2", "补充描述"))["original_msg_id"] == "m1"


def test_cancel_is_scoped_and_stops_pre_send_job(tmp_path, monkeypatch):
    state = _load()
    monkeypatch.setattr(state, "_ROOT", tmp_path)
    state.start_image_task("group1", _message("m1", "画图"))
    state.update_image_task("group1", "u1", "generating", job_id="11111111111111111111111111111111")
    assert not state.image_task_cancelled("group2", "u1", "11111111111111111111111111111111")
    assert not state.image_task_cancelled("group1", "u2", "11111111111111111111111111111111")
    state.start_image_task("group1", _message("other", "画一只猫", user="u2"))
    assert state.cancel_image_task("group1", "u1")
    assert state.load_image_task("group1", "u2")["status"] == "planning"
    assert state.image_task_cancelled("group1", "u1", "11111111111111111111111111111111")
    assert state.load_image_task("group1", "u1")["status"] == "cancelled"
    state.start_image_task("group1", _message("m2", "画新图"))
    assert state.load_image_task("group1", "u1")["status"] == "planning"
    assert state.image_task_cancelled("group1", "u1", "11111111111111111111111111111111")  # Old job remains cancelled after replacement.
    assert state.update_image_task("group1", "u1", "sent", expected_job_id="11111111111111111111111111111111") is None
    assert state.load_image_task("group1", "u1")["status"] == "planning"


def test_send_boundary_and_success_terminal(tmp_path, monkeypatch):
    state = _load()
    monkeypatch.setattr(state, "_ROOT", tmp_path)
    state.start_image_task("group1", _message("m1", "画图"))
    state.update_image_task("group1", "u1", "generating", job_id="11111111111111111111111111111111")
    state.update_image_task("group1", "u1", "sending", expected_job_id="11111111111111111111111111111111")
    assert not state.cancel_image_task("group1", "u1")
    assert state.update_image_task("group1", "u1", "sent", expected_job_id="wrong") is None
    assert state.update_image_task("group1", "u1", "sent", expected_job_id="11111111111111111111111111111111")
    assert state.load_image_task("group1", "u1")["status"] == "sent"
    assert state.update_image_task("group1", "u1", "searching") is None
    assert state.start_image_task("group1", _message("m2", "再画一张"))["original_msg_id"] == "m2"


def test_failure_remains_resumable_but_does_not_auto_submit(tmp_path, monkeypatch):
    state = _load()
    monkeypatch.setattr(state, "_ROOT", tmp_path)
    state.start_image_task("group1", _message("m1", "画图"))
    state.update_image_task("group1", "u1", "failed", job_id="11111111111111111111111111111111")
    assert state.start_image_task("group1", _message("m2", "重试"))["original_msg_id"] == "m1"
    assert state.update_image_task("group1", "u1", "generating", job_id="22222222222222222222222222222222")
    assert state.load_image_task("group1", "u1")["job_id"] == "22222222222222222222222222222222"
    old_result = state.update_image_task("group1", "u1", "sent", expected_job_id="11111111111111111111111111111111")
    assert old_result is not None and old_result["job_id"] == "11111111111111111111111111111111"
    assert state.load_image_task("group1", "u1")["job_id"] == "22222222222222222222222222222222"


def test_stale_request_cannot_bind_job_to_newer_request(tmp_path, monkeypatch):
    state = _load()
    monkeypatch.setattr(state, "_ROOT", tmp_path)
    state.start_image_task("group1", _message("m1", "第一张"))
    state.start_image_task("group1", _message("m2", "第二张"), new_request=True)
    old_id = "11111111111111111111111111111111"
    new_id = "22222222222222222222222222222222"
    assert state.update_image_task("group1", "u1", "queued", job_id=old_id,
                                   expected_original_msg_id="m1") is None
    assert state.load_image_task("group1", "u1")["job_id"] == ""
    assert state.update_image_task("group1", "u1", "queued", job_id=new_id,
                                   expected_original_msg_id="m2")
    assert state.load_image_job(new_id)["original_msg_id"] == "m2"
    assert state.load_image_job(old_id) is None
    assert state.load_image_task("group1", "u1")["job_id"] == new_id


def test_new_explicit_task_preserves_old_job_until_cancelled(tmp_path, monkeypatch):
    state = _load()
    monkeypatch.setattr(state, "_ROOT", tmp_path)
    state.start_image_task("group1", _message("m1", "画第一张"))
    state.update_image_task("group1", "u1", "generating", job_id="11111111111111111111111111111111")
    assert state.start_image_task("group1", _message("m2", "画第二张"), new_request=True)["original_msg_id"] == "m2"
    assert state.load_image_job("11111111111111111111111111111111")["original_msg_id"] == "m1"
    state.update_image_task("group1", "u1", "generating", job_id="22222222222222222222222222222222")
    assert state.update_image_task("group1", "u1", "sent", expected_job_id="11111111111111111111111111111111")["job_id"] == "11111111111111111111111111111111"
    assert state.load_image_task("group1", "u1")["job_id"] == "22222222222222222222222222222222"


def test_sending_task_cannot_be_overwritten_or_cancelled(tmp_path, monkeypatch):
    state = _load()
    monkeypatch.setattr(state, "_ROOT", tmp_path)
    state.start_image_task("group1", _message("m1", "画第一张"))
    state.update_image_task("group1", "u1", "sending", job_id="11111111111111111111111111111111")
    assert not state.cancel_image_task("group1", "u1")
    assert state.start_image_task("group1", _message("m2", "画第二张"), new_request=True)["original_msg_id"] == "m2"
    assert state.load_image_job("11111111111111111111111111111111")["status"] == "sending"
    assert state.load_image_task("group1", "u1")["original_msg_id"] == "m2"

def _sync_method(state, *, jobs=None):
    import ast
    import re

    engine_path = MODULE.with_name("reasoning_engine.py")
    tree = ast.parse(engine_path.read_text(encoding="utf-8"))
    cls = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "MaisakaReasoningEngine")
    method = next(node for node in cls.body if isinstance(node, ast.FunctionDef) and node.name == "_sync_image_tasks")
    scope = {
        "SessionMessage": object,
        "clarification_user_id": state.user_id,
        "load_image_task": state.load_image_task,
        "start_image_task": state.start_image_task,
        "update_image_task": state.update_image_task,
        "cancel_image_task": state.cancel_image_task,
        "get_image_job_status": lambda _session, _msg: (jobs or {}).get(_msg),
        "image_request_claimed": lambda *_: False,
        "_IMAGE_REQUEST_PATTERN": re.compile(r"画|绘制|生图"),
        "_IMAGE_NEW_REQUEST_PATTERN": re.compile(r"^(?:帮我)?画一[个张幅只条]"),
        "accept_image_thread_reply": lambda *_: None,
        "image_cancel_pattern": re.compile(r"^(?:算了|不用画了)$"),
        "clear_image_clarification": lambda *_: None,
        "image_reply_target_ids": lambda *_: [],
        "validate_image_request_authorization": lambda *_args, **_kwargs: True,
        "image_thread_for_message": lambda *_: None,
        "quoted_clarification_thread": lambda *_: None,
        "attach_image_thread_message": lambda *_: None,
        "create_image_thread": lambda *_: None,
        "sqlite3": __import__("sqlite3"),
        "logger": SimpleNamespace(info=lambda *_: None, warning=lambda *_: None),
        "time": __import__("time"),
        "re": re,
        "pending_clarification_for_message": lambda *_: None,
    }
    exec(compile(ast.Module(body=[method], type_ignores=[]), str(engine_path), "exec"), scope)
    return scope["_sync_image_tasks"]


def test_actual_engine_sync_keeps_search_across_new_messages_and_cancels_own_task(tmp_path, monkeypatch):
    state = _load()
    monkeypatch.setattr(state, "_ROOT", tmp_path)
    sync = _sync_method(state)
    runtime = SimpleNamespace(
        session_id="group1", chat_stream=SimpleNamespace(platform="onebot.v11"),
        _active_reply_request_ids={"m1", "m2"}, log_prefix="[test]",
    )
    engine = SimpleNamespace(_runtime=runtime)
    sync(engine, [_message("m1", "帮我画一个角色"), _message("m2", "画一只猫", user="u2")])
    assert state.load_image_task("group1", "u1")["original_msg_id"] == "m1"
    assert state.load_image_task("group1", "u2")["original_msg_id"] == "m2"
    state.update_image_task("group1", "u1", "searching", query="images:角色")
    runtime._active_reply_request_ids = {"m3"}
    sync(engine, [_message("m3", "我补充一下，红色头发")])
    assert state.load_image_task("group1", "u1")["status"] == "searching"
    assert state.load_image_task("group1", "u1")["search_queries"] == ["images:角色"]
    runtime._active_reply_request_ids = {"m4"}
    sync(engine, [_message("m4", "算了")])
    assert state.load_image_task("group1", "u1")["status"] == "cancelled"
    assert state.load_image_task("group1", "u2")["status"] == "planning"


def test_sync_replaces_stale_unsubmitted_explicit_request_only(tmp_path, monkeypatch):
    state = _load()
    monkeypatch.setattr(state, "_ROOT", tmp_path)
    sync = _sync_method(state)
    runtime = SimpleNamespace(session_id="group1", chat_stream=SimpleNamespace(platform="onebot.v11"),
                              _active_reply_request_ids={"m2"}, log_prefix="[test]")
    engine = SimpleNamespace(_runtime=runtime)
    state.start_image_task("group1", _message("m1", "画一个旧角色"))
    state.update_image_task("group1", "u1", "awaiting_clarification")
    task = state.load_image_task("group1", "u1")
    task["updated_at"] -= 1000
    state._save(task)
    sync(engine, [_message("m2", "画一个冰神")])
    assert state.load_image_task("group1", "u1")["original_msg_id"] == "m2"


def test_actual_engine_sync_reconciles_job_status(tmp_path, monkeypatch):
    state = _load()
    monkeypatch.setattr(state, "_ROOT", tmp_path)
    state.start_image_task("group1", _message("m1", "画一个角色"))
    state.update_image_task("group1", "u1", "generating", job_id="11111111111111111111111111111111", submitted_msg_id="m1")
    sync = _sync_method(state, jobs={"m1": {"job_id": "11111111111111111111111111111111", "status": "sent"}})
    runtime = SimpleNamespace(
        session_id="group1", chat_stream=SimpleNamespace(platform="onebot.v11"),
        _active_reply_request_ids={"m2"}, log_prefix="[test]",
    )
    sync(SimpleNamespace(_runtime=runtime), [_message("m2", "谢谢")])
    assert state.load_image_task("group1", "u1")["status"] == "sent"


def test_resume_claim_is_once_per_request_and_survives_restart(tmp_path, monkeypatch):
    state = _load()
    monkeypatch.setattr(state, "_ROOT", tmp_path)
    state.start_image_task("group1", _message("m1", "画一张图"))
    assert not state.claim_image_resume("group1", "u1", "wrong")
    assert not state.claim_image_resume("group2", "u1", "m1")
    assert state.claim_image_resume("group1", "u1", "m1")
    restored = _load()
    monkeypatch.setattr(restored, "_ROOT", tmp_path)
    assert restored.image_resume_claimed("group1", "u1", "m1")
    assert not restored.claim_image_resume("group1", "u1", "m1")
    assert not restored.image_resume_claimed("group1", "u2", "m1")


def test_resume_never_replays_cancelled_or_submitted_jobs(tmp_path, monkeypatch):
    state = _load()
    monkeypatch.setattr(state, "_ROOT", tmp_path)
    state.start_image_task("group1", _message("m1", "画一张图"))
    assert state.cancel_image_task("group1", "u1")
    assert not state.claim_image_resume("group1", "u1", "m1")
    state.start_image_task("group1", _message("m2", "画新图"))
    state.update_image_task("group1", "u1", "generating", job_id="11111111111111111111111111111111", submitted_msg_id="m2")
    assert not state.claim_image_resume("group1", "u1", "m2")
    assert state.start_image_task("group1", _message("m3", "画第三张"), new_request=True)["original_msg_id"] == "m3"
    assert not state.claim_image_resume("group1", "u1", "m2")
    state.update_image_task("group1", "u1", "awaiting_clarification")
    assert not state.claim_image_resume("group1", "u1", "m3")


def _runtime_resume_methods(state):
    import ast
    import asyncio
    import re
    import time
    from datetime import datetime
    from typing import Optional

    path = MODULE.with_name("runtime.py")
    tree = ast.parse(path.read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "MaisakaHeartFlowChatting")
    methods = [n for n in cls.body if isinstance(n, ast.FunctionDef)
               and n.name in {"_image_resume_candidate", "_schedule_image_resume"}]

    def guard(message, *, current_session_id, now_epoch, max_age_seconds, candidate_messages):
        age = now_epoch - message.timestamp.timestamp()
        superseded = not message.is_at and any(m.timestamp > message.timestamp for m in candidate_messages)
        return SimpleNamespace(allowed=message.session_id == current_session_id and age <= max_age_seconds and not superseded)

    scope = {
        "Optional": Optional, "SessionMessage": object, "time": time,
        "image_task_user_id": state.user_id, "load_image_task": state.load_image_task,
        "image_resume_claimed": state.image_resume_claimed, "evaluate_reply_target": guard,
        "_IMAGE_REQUEST_PATTERN": re.compile(r"画|绘制|生图"),
        "_IMAGE_CANCEL_PATTERN": re.compile(r"不要画|别画|算了|取消"),
    }
    exec(compile(ast.Module(body=methods, type_ignores=[]), str(path), "exec"), scope)
    return type("ResumeRuntime", (), {
        **{n.name: scope[n.name] for n in methods},
        "_has_pending_messages": lambda self: self.pending,
        "_reconcile_image_jobs": lambda self: None,
        "_is_reply_frequency_silent": lambda self: False,
    })


def test_runtime_recovery_uses_only_verified_original_request(tmp_path, monkeypatch):
    from datetime import datetime, timedelta

    state = _load()
    monkeypatch.setattr(state, "_ROOT", tmp_path)
    original = _message("m1", "帮我画一个角色")
    original.session_id = "group1"
    original.timestamp = datetime.now()
    original.is_at = True
    state.start_image_task("group1", original)
    cls = _runtime_resume_methods(state)
    runtime = cls()
    runtime.session_id = "group1"
    runtime.chat_stream = SimpleNamespace(platform="onebot.v11")
    runtime.message_cache = [original]
    runtime.pending = False
    runtime._answered_msg_ids = set()
    assert runtime._image_resume_candidate() is original
    original.is_at = False
    assert runtime._image_resume_candidate() is None
    original.is_at = True

    unrelated = _message("m2", "羽毛笔 嘿嘿")
    unrelated.session_id = "group1"
    unrelated.timestamp = datetime.now()
    unrelated.is_at = False
    runtime.message_cache = [unrelated]
    assert runtime._image_resume_candidate() is None
    runtime.message_cache = [original, unrelated]
    assert runtime._image_resume_candidate() is original
    runtime.pending = True
    assert runtime._image_resume_candidate() is None
    runtime.pending = False
    runtime._answered_msg_ids.add("m1")
    assert runtime._image_resume_candidate() is None
    runtime._answered_msg_ids.clear()
    original.session_id = "another-group"
    assert runtime._image_resume_candidate() is None
    original.session_id = "group1"
    original.timestamp = datetime.now() - timedelta(minutes=11)
    assert runtime._image_resume_candidate() is None
    original.timestamp = datetime.now()
    assert state.claim_image_resume("group1", "u1", "m1")
    assert runtime._image_resume_candidate() is None


def test_runtime_recovery_scheduler_deduplicates_wakeup(tmp_path, monkeypatch):
    import asyncio
    from datetime import datetime

    state = _load()
    monkeypatch.setattr(state, "_ROOT", tmp_path)
    original = _message("m1", "画一张图")
    original.session_id = "group1"
    original.timestamp = datetime.now()
    original.is_at = True
    state.start_image_task("group1", original)
    runtime = _runtime_resume_methods(state)()
    runtime.session_id = "group1"
    runtime.chat_stream = SimpleNamespace(platform="onebot.v11")
    runtime.message_cache = [original]
    runtime.pending = False
    runtime._answered_msg_ids = set()
    runtime._running = True
    runtime._image_resume_queued = False
    runtime._agent_state = "stop"
    runtime._STATE_WAIT = "wait"
    runtime._internal_turn_queue = asyncio.Queue()
    runtime._schedule_image_resume()
    runtime._schedule_image_resume()
    assert runtime._internal_turn_queue.get_nowait() == "image_resume"
    assert runtime._internal_turn_queue.empty()
    assert runtime._image_resume_queued

