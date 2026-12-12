"""Isolated persistence tests for the new image-thread store."""
import importlib.util
from pathlib import Path
import pytest

MODULE = Path(__file__).resolve().parents[1] / "src/plugins/nonebot_plugin_codex_chat/maibot_core/maisaka/image_threads.py"

def store(tmp_path):
    spec = importlib.util.spec_from_file_location("image_threads_isolated", MODULE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module._DB = tmp_path / "threads.sqlite3"
    return module


def test_parallel_quote_routing_and_context_isolation(tmp_path):
    s = store(tmp_path)
    a = s.create_thread("group", "u", "a")
    b = s.create_thread("group", "u", "b")
    assert s.record_question(a["id"], "group", "u", ["qa"], "画一只猫", "什么颜色？", now=100)
    assert s.record_question(b["id"], "group", "u", ["qb"], "画一只狗", "什么品种？", now=100)
    assert s.accept_quoted_reply("group", "u", ["qa"], "answer-a", "黑色", now=110)["id"] == a["id"]
    assert s.thread_for_message("group", "answer-a")["id"] == a["id"]
    assert s.thread_context(a["id"])["supplements"] == ["黑色"]
    assert s.thread_context(b["id"])["supplements"] == []
    assert s.thread_context(a["id"])["question"] == "什么颜色？"
    assert s.thread_context(b["id"])["request"] == "画一只狗"
    assert s.accept_quoted_reply("group", "u", ["qa", "qb"], "ambiguous", "嗯", now=120) is None
    assert s.thread_for_message("group", "ambiguous") is None
    assert s.accept_quoted_reply("group", "other", ["qa"], "intruder", "黑色", now=120) is None


def test_deadline_reply_vs_scanner_and_no_resurrection(tmp_path):
    s = store(tmp_path)
    a = s.create_thread("group", "u", "a")
    s.record_question(a["id"], "group", "u", ["qa"], "画一只猫", "什么颜色？", now=100)
    assert s.accept_quoted_reply("group", "u", ["qa"], "answer", "黑色", now=399.99)
    assert s.expire_due_threads(now=400) == []
    assert s.get_thread(a["id"])["status"] == "planning"
    assert s.get_thread(a["id"])["deadline"] is None
    assert s.expire_due_threads(now=700) == []
    assert s.accept_quoted_reply("group", "u", ["qa"], "late", "白色", now=700) is None
    queued = s.bind_job(a["id"], "job-a")
    assert queued["status"] == "queued"
    assert s.thread_for_message("group", "answer")["job_id"] == "job-a"


def test_join_supplements_and_reject_stale_job(tmp_path):
    s = store(tmp_path)
    tid = s.create_thread("group", "u", "root")["id"]
    s.record_question(tid, "group", "u", ["question"], "画猫", "背景？", now=100)
    def accept(mid, text, now=150, owner="u"):
        return s.accept_quoted_reply("group", owner, ["question"], mid, text, now=now)
    assert accept("one", "蓝色")
    assert not accept("one", "重复")
    assert not accept("wrong", "越权", owner="other")
    assert accept("two", "横构图", now=399.999)
    assert not accept("late", "已过期", now=400)
    assert s.thread_context(tid)["supplements"] == ["蓝色", "横构图"]
    assert not s.expire_due_threads(now=500)
    assert not s.bind_job(tid, "stale", "one")
    assert s.bind_job(tid, "only", "two")
    assert not s.bind_job(tid, "duplicate", "two")
    assert not accept("after", "已提交")
    assert s.get_thread(tid)["job_id"] == "only"


def test_question_receipt_requires_original_version_and_source(tmp_path):
    s = store(tmp_path)
    tid = s.create_thread("group", "u", "root")["id"]

    def save(mid, version, source):
        return s.record_question(tid, "group", "u", [mid], "画猫", "尺寸？", now=100,
                                 expected_version=version, source_id=source)

    assert save("q", 0, "root")
    first = s.accept_quoted_reply("group", "u", ["q"], "one", "蓝色", now=101)
    latest = s.accept_quoted_reply("group", "u", ["q"], "two", "横向", now=102)
    assert not save("late", first["version"], "two")
    assert not save("wrong", latest["version"], "one")
    assert s.thread_for_message("group", "two")["latest_reply"] == "two"
    assert save("valid", latest["version"], "two")
    assert not save("duplicate", latest["version"], "two")
    assert s.thread_context(tid)["supplements"] == ["蓝色", "横向"]


def test_previous_question_cannot_answer_new_turn(tmp_path):
    s = store(tmp_path)
    tid = s.create_thread("group", "u", "root")["id"]
    for i in (1, 2):
        s.record_question(tid, "group", "u", [str(i)], "画猫", "颜色", now=100+i)
    assert not s.accept_quoted_reply("group", "u", ["1"], "old", "red", now=105)
    assert s.accept_quoted_reply("group", "u", ["2"], "new", "blue", now=106)
    assert s.thread_context(tid)["supplements"] == ["blue"]


def test_answered_thread_survives_old_timeout_and_other_thread_expires(tmp_path):
    s = store(tmp_path)
    a = s.create_thread("group", "u", "luna")
    b = s.create_thread("group", "u", "arthur")
    s.record_question(a["id"], "group", "u", ["qa"], "画露娜", "哪个作品？", now=100)
    s.record_question(b["id"], "group", "u", ["qb"], "画亚瑟", "哪个作品？", now=100)
    resumed = s.accept_quoted_reply("group", "u", ["qa"], "luna-answer", "王者荣耀", now=110)
    assert resumed["status"] == "planning"
    assert s.thread_context(a["id"])["supplements"] == ["王者荣耀"]
    assert [t["id"] for t in s.expire_due_threads(now=401)] == [b["id"]]
    assert s.thread_for_message("group", "luna-answer")["status"] == "planning"
    assert s.bind_job(a["id"], "luna-job")["status"] == "queued"


def test_timeout_notice_persists_across_restart_without_duplicate(tmp_path):
    s = store(tmp_path)
    a = s.create_thread("group", "user", "a")
    s.transition(a["id"], a["version"], "awaiting_clarification", deadline=100)
    assert len(s.expire_due_threads(now=101)) == 1
    restarted = store(tmp_path)
    assert restarted.expire_due_threads(now=102) == []
    notice = restarted.claim_timeout_notice("group")
    assert notice["thread_id"] == a["id"]
    assert restarted.claim_timeout_notice("group") is None
    restarted.complete_timeout_notice(a["id"], True)
    assert store(tmp_path).timeout_notice_status(a["id"]) == "sent"
    assert restarted.claim_timeout_notice("group") is None


def test_timeout_notice_interrupted_send_is_not_retried(tmp_path):
    s = store(tmp_path)
    a = s.create_thread("group", "user", "a")
    s.transition(a["id"], a["version"], "awaiting_clarification", deadline=100)
    s.expire_due_threads(now=101)
    assert s.claim_timeout_notice("other") is None
    assert s.claim_timeout_notice("group")["thread_id"] == a["id"]
    assert store(tmp_path).claim_timeout_notice("group") is None
    assert s.timeout_notice_status(a["id"]) == "sending"


def test_expiration_claim_is_idempotent_and_thread_scoped(tmp_path):
    s = store(tmp_path)
    a = s.create_thread("group", "user", "a")
    b = s.create_thread("group", "user", "b")
    s.transition(a["id"], a["version"], "awaiting_clarification", deadline=100)
    s.transition(b["id"], b["version"], "awaiting_clarification", deadline=200)
    assert [t["id"] for t in s.expire_due_threads(now=100)] == [a["id"]]
    assert s.get_thread(a["id"])["status"] == "timed_out"
    assert s.get_thread(b["id"])["status"] == "awaiting_clarification"
    assert s.expire_due_threads(now=100) == []
    assert [t["id"] for t in s.expire_due_threads(now=201)] == [b["id"]]

def test_parallel_threads_and_multiround_messages(tmp_path):
    s = store(tmp_path)
    a = s.create_thread("group", "user", "msg1")
    b = s.create_thread("group", "user", "msg3")
    assert a["id"] != b["id"]
    assert s.create_thread("group", "user", "msg1")["id"] == a["id"]
    for mid, role in [("msg2", "bot"), ("msg4", "user"), ("msg5", "bot"), ("msg8", "user")]:
        assert s.attach_message(a["id"], "group", "user", mid, role)
        assert s.thread_for_message("group", mid)["id"] == a["id"]
    assert s.thread_for_message("group", "msg3")["id"] == b["id"]
    assert not s.attach_message(a["id"], "group", "user", "msg4", "user")
    with pytest.raises(ValueError):
        s.attach_message(b["id"], "group", "user", "msg2", "bot")
    with pytest.raises(ValueError):
        s.attach_message(a["id"], "group", "other", "msg9", "user")

def test_timeout_terminal_and_version_isolation(tmp_path):
    s = store(tmp_path)
    a = s.create_thread("group", "user", "msg1")
    b = s.create_thread("group", "user", "msg3")
    waiting = s.transition(a["id"], 0, "awaiting_clarification", deadline=300.0)
    assert waiting["deadline"] == 300.0
    assert s.transition(a["id"], 0, "queued") is None
    ended = s.transition(a["id"], waiting["version"], "timed_out")
    assert ended["status"] == "timed_out"
    assert s.transition(a["id"], ended["version"], "planning") is None
    assert s.get_thread(b["id"])["status"] == "planning"
    with pytest.raises(ValueError):
        s.attach_message(a["id"], "group", "user", "late", "user")

def test_persistence_and_job_guard(tmp_path):
    s = store(tmp_path)
    a = s.create_thread("group", "user", "msg1")
    s.attach_message(a["id"], "group", "user", "bot-question", "bot")
    queued = s.transition(a["id"], 0, "queued", job_id="job1")
    again = store(tmp_path)
    assert again.thread_for_message("group", "bot-question")["id"] == a["id"]
    with pytest.raises(ValueError):
        again.transition(a["id"], queued["version"], "generating", job_id="job2")
    assert again.transition(a["id"], queued["version"], "generating")["job_id"] == "job1"

def test_quoted_question_routes_only_its_owner_and_active_thread(tmp_path):
    s = store(tmp_path)
    a = s.create_thread("group", "user", "msg1")
    b = s.create_thread("group", "user", "msg3")
    s.attach_message(a["id"], "group", "user", "question-a", "bot")
    s.attach_message(b["id"], "group", "user", "question-b", "bot")
    assert s.quoted_clarification_thread("group", "user", "question-a") is None
    a = s.transition(a["id"], 0, "awaiting_clarification", deadline=__import__("time").time() + 300)
    b = s.transition(b["id"], 0, "awaiting_clarification", deadline=__import__("time").time() + 300)
    assert s.quoted_clarification_thread("group", "user", "question-a")["id"] == a["id"]
    assert s.quoted_clarification_thread("group", "user", "question-b")["id"] == b["id"]
    assert s.quoted_clarification_thread("group", "other", "question-a") is None
    assert s.quoted_clarification_thread("other-group", "user", "question-a") is None
    assert s.quoted_clarification_thread("group", "user", "msg1") is None
    s.transition(a["id"], a["version"], "timed_out")
    assert s.quoted_clarification_thread("group", "user", "question-a") is None
    assert s.quoted_clarification_thread("group", "user", "question-b")["id"] == b["id"]

def test_independent_job_bindings(tmp_path):
    s = store(tmp_path)
    a = s.create_thread("group", "user", "a")
    b = s.create_thread("group", "user", "b")
    assert s.bind_job(a["id"], "job-a")["status"] == "queued"
    assert s.bind_job(b["id"], "job-b")["status"] == "queued"
    assert s.advance_job("job-a", "generating")["status"] == "generating"
    assert s.advance_job("job-a", "sent")["status"] == "sent"
    assert s.get_thread(b["id"])["status"] == "queued"
    assert s.advance_job("job-a", "generating") is None
    assert s.advance_job("unknown", "sent") is None
    assert not s.job_can_run("job-a")
    assert s.job_can_run("job-b")
    assert s.bind_job(b["id"], "another-job") is None
    with pytest.raises(__import__("sqlite3").IntegrityError):
        s.bind_job(s.create_thread("group", "user", "c")["id"], "job-b")




def test_two_jobs_submit_without_legacy_user_slot(tmp_path):
    import ast
    import hashlib
    import json
    import time
    import types
    import uuid

    s = store(tmp_path)
    a = s.create_thread("group", "user", "a")
    b = s.create_thread("group", "user", "b")
    path = MODULE.parents[2] / "image_generation.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    func = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "submit_image_job")
    scheduled = []
    class Task:
        def add_done_callback(self, callback):
            pass
    def create_task(args, name=None):
        scheduled.append(name)
        return Task()
    def forbid_legacy(*args, **kwargs):
        raise AssertionError("thread job must not use per-user state")
    scope = {
        "_ROOT": tmp_path / "images", "_TASKS": set(), "_MAX_PENDING": 8,
        "_QUEUE_TAIL": None, "hashlib": hashlib, "json": json,
        "time": time, "uuid": uuid,
        "asyncio": types.SimpleNamespace(create_task=create_task),
        "_run_queued_image": lambda *args: args,
        "_NOTICE_TASKS": set(), "_notify_image_accepted": lambda *args: args,
        "image_thread_for_message": s.thread_for_message,
        "bind_image_thread_job": s.bind_job,
        "update_image_task": forbid_legacy,
        "logger": types.SimpleNamespace(info=lambda *_: None),
    }
    exec(compile(ast.Module(body=[func], type_ignores=[]), "<submit>", "exec"), scope)
    for root in ("a", "b"):
        job, created = scope["submit_image_job"](
            "draw", "", "group", types.SimpleNamespace(message_id=root), True)
        assert created and s.thread_for_job(job)["root"] == root
    assert len(scheduled) == 4
    assert sum(name is None for name in scheduled) == 2
    assert s.get_thread(a["id"])["status"] == "queued"
    assert s.get_thread(b["id"])["status"] == "queued"

def test_extract_reply_component_ids(tmp_path):
    from types import SimpleNamespace
    s = store(tmp_path)
    reply = type("ReplyComponent", (), {"target_message_id": "question-a"})()
    message = SimpleNamespace(raw_message=SimpleNamespace(components=[reply, SimpleNamespace(text="鸣潮")]))
    assert s.reply_target_ids(message) == ["question-a"]
