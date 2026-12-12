"""Regression checks for serialized image jobs and per-job state isolation."""
import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "src/plugins/nonebot_plugin_codex_chat"


def test_queue_chains_previous_job_before_generation():
    tree = ast.parse((ROOT / "image_generation.py").read_text(encoding="utf-8"))
    runner = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "_run_queued_image")
    calls = [n for n in ast.walk(runner) if isinstance(n, ast.Call)]
    assert any(isinstance(n.func, ast.Name) and n.func.id == "_generate_and_send" for n in calls)
    assert any(isinstance(n.func, ast.Attribute) and n.func.attr == "shield" for n in calls)
    submit = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "submit_image_job")
    assert any(isinstance(n, ast.Name) and n.id == "_QUEUE_TAIL" for n in ast.walk(submit))


def test_job_is_registered_before_worker_is_scheduled():
    source = (ROOT / "image_generation.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    submit = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "submit_image_job")
    calls = [n for n in ast.walk(submit) if isinstance(n, ast.Call)]
    registration = next(n for n in calls if isinstance(n.func, ast.Name) and n.func.id == "update_image_task")
    scheduling = next(n for n in calls if isinstance(n.func, ast.Attribute) and n.func.attr == "create_task")
    assert registration.lineno < scheduling.lineno
    assert any(k.arg == "expected_original_msg_id" for k in registration.keywords)
    tool = (ROOT / "maibot_core/maisaka/builtin_tool/generate_image.py").read_text(encoding="utf-8")
    handle = ast.parse(tool)
    assert not any(isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                   and n.func.id == "update_image_task" and any(k.arg == "job_id" for k in n.keywords)
                   for n in ast.walk(next(n for n in handle.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "handle_tool")))


def test_per_job_state_is_read_by_expected_job_id():
    tree = ast.parse((ROOT / "maibot_core/maisaka/image_task_state.py").read_text(encoding="utf-8"))
    updater = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "update_image_task")
    assert any(isinstance(n, ast.Name) and n.id == "load_image_job" for n in ast.walk(updater))
    assert any(isinstance(n, ast.Name) and n.id == "_save_job" for n in ast.walk(updater))


def test_generated_reference_requires_owner_and_sent_message():
    source = (ROOT / "image_generation.py").read_text(encoding="utf-8")
    assert 'meta.get("session_id") != session_id' in source
    assert 'meta.get("user_id") != uid' in source
    assert 'meta.get("sent_message_id") != sent_message_id' in source
    assert 'meta.get("status") != "sent"' in source
    tool = (ROOT / "maibot_core/maisaka/builtin_tool/generate_image.py").read_text(encoding="utf-8")
    assert "load_sent_image_reference(session_id, clarification_user_id(target), reference_msg_id)" in tool


def test_generated_image_metadata_has_owner_scope():
    source = (ROOT / "image_generation.py").read_text(encoding="utf-8")
    assert '"session_id": session_id, "user_id": uid' in source
    assert '"sent_message_id":' in source


def test_image_search_is_single_attempt_and_pending_image_skips_timing_gate():
    source = (ROOT / "maibot_core/maisaka/reasoning_engine.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    assert "if image_request and (seen_queries or (task and task.get(\"search_queries\")))" in source
    assert "image_search_pending_skip_timing_gate" in source
    assert "每个绘图请求最多搜索一次" in source
    assert tree is not None
