"""生图注册与 JSONL 路径解析的无外部依赖回归测试。"""
import ast
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "src/plugins/nonebot_plugin_codex_chat"


def test_image_generation_files_parse():
    for path in (
        PLUGIN / "image_generation.py",
        PLUGIN / "maibot_core/maisaka/builtin_tool/generate_image.py",
        PLUGIN / "maibot_core/maisaka/builtin_tool/__init__.py",
    ):
        ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def test_plain_animal_drawing_request_is_detected():
    source = (PLUGIN / "maibot_core/maisaka/reasoning_engine.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    pattern = next(node.value for node in tree.body if isinstance(node, ast.Assign)
                   and any(isinstance(t, ast.Name) and t.id == "_IMAGE_REQUEST_PATTERN" for t in node.targets))
    regex = re.compile(ast.literal_eval(pattern.args[0]))
    for text in ("帮我画一只白猫", "画一只猫", "画只狗", "画一条鱼"):
        assert regex.search(text)
    assert not regex.search("今天有什么好玩的？")


def test_generate_image_is_planner_action():
    text = (PLUGIN / "maibot_core/maisaka/builtin_tool/__init__.py").read_text(encoding="utf-8")
    assert 'BuiltinToolEntry("generate_image", get_generate_image_tool_spec, handle_generate_image_tool, stage="action")' in text


def test_codex_jsonl_image_path_is_scoped_to_thread():
    source = (PLUGIN / "image_generation.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    function = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_extract_image_path")
    scope = {"json": json, "re": re, "Path": Path, "_IMAGE_PATH": re.compile(r"/root/.+?[.]png", re.I)}
    exec(compile(ast.Module(body=[function], type_ignores=[]), "<image-parser>", "exec"), scope)
    thread = "01a1c9fa-cc1a-7230-b33a-92224c6918c0"
    valid = f"/root/.codex/generated_images/{thread}/exec-e838d435.png"
    lines = [
        {"type": "thread.started", "thread_id": thread},
        {"type": "item.completed", "item": {"type": "agent_message", "text": valid}},
        {"type": "turn.completed"},
    ]
    assert scope["_extract_image_path"](chr(10).join(json.dumps(x) for x in lines)) == valid
    lines[1]["item"]["text"] = "/root/.codex/generated_images/other/evil.png"
    try:
        scope["_extract_image_path"](chr(10).join(json.dumps(x) for x in lines))
    except ValueError:
        pass
    else:
        raise AssertionError("foreign thread image accepted")


def test_codex_image_event_recovers_wrong_final_path():
    source = (PLUGIN / "image_generation.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    function = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_extract_image_path")
    scope = {"json": json, "re": re, "Path": Path, "_IMAGE_PATH": re.compile(r"/root/.+?[.]png", re.I)}
    exec(compile(ast.Module(body=[function], type_ignores=[]), "<image-parser>", "exec"), scope)
    thread = "01a1da9b-2105-7393-99fd-5fe0fec843e4"
    image_id = "exec-9aa44a20-5f04-4e7f-a38b-ab8d35a9771e"
    lines = [
        {"type": "thread.started", "thread_id": thread},
        {"type": "item.completed", "item": {"type": "image_gen.generation", "id": image_id, "status": "completed"}},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "/root/.codex/generated_images/generated_image.png"}},
        {"type": "turn.completed"},
    ]
    assert scope["_extract_image_path"]("\n".join(json.dumps(x) for x in lines)) == (
        f"/root/.codex/generated_images/{thread}/{image_id}.png"
    )


def test_image_directory_fallback_with_mock_docker():
    import asyncio
    import pytest

    source = (PLUGIN / "image_generation.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    functions = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                 and n.name in {"_extract_image_path", "_resolve_image_path"}]
    scope = {"json": json, "re": re, "Path": Path,
             "_IMAGE_PATH": re.compile(r"(?<![\\w])(/(?:[\\w.\\-]+/)+[\\w.\\-]+\\.png)\\b", re.I)}
    exec(compile(ast.Module(body=functions, type_ignores=[]), "<image-fallback>", "exec"), scope)
    thread = "01a1da9b-2105-7393-99fd-5fe0fec843e4"
    directory = f"/root/.codex/generated_images/{thread}"
    png = f"{directory}/exec-9aa44a20-5f04-4e7f-a38b-ab8d35a9771e.png"
    output = "\n".join(json.dumps(e) for e in [
        {"type": "thread.started", "thread_id": thread},
        {"type": "item.completed", "item": {"type": "agent_message",
         "text": "/root/.codex/generated_images/generated_image.png"}},
        {"type": "turn.completed"},
    ])
    for code, listing, expected in [
        (0, png + "\n", png),
        (0, "", None),
        (0, png + "\n" + f"{directory}/another.png\n", None),
        (1, "", None),
        (0, "/root/.codex/generated_images/other/evil.png\n", None),
    ]:
        calls = []
        async def fake_run(*args, **kwargs):
            calls.append((args, kwargs))
            return code, listing, "error" if code else ""
        scope["_run"] = fake_run
        if expected:
            assert asyncio.run(scope["_resolve_image_path"](output, "codexcli")) == expected
        else:
            with pytest.raises(ValueError, match="Codex 未返回可验证的 PNG 路径"):
                asyncio.run(scope["_resolve_image_path"](output, "codexcli"))
        assert len(calls) == (1 if expected else 2)
        assert calls[0][0][:5] == ("docker", "exec", "codexcli", "find", directory)


def test_moderation_recovery_uses_thread_scoped_session():
    import asyncio
    import pytest
    source = (PLUGIN / "image_generation.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    functions = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                 and n.name in {"_extract_image_path", "_resolve_image_path"}]
    scope = {"json": json, "re": re, "Path": Path,
             "_IMAGE_PATH": re.compile(r"/root/.+?[.]png", re.I)}
    exec(compile(ast.Module(body=functions, type_ignores=[]), "<moderation>", "exec"), scope)
    thread = "01a1e298-0a62-7402-baa7-e6b4d7732cd6"
    output = "\n".join(json.dumps(e) for e in (
        {"type": "thread.started", "thread_id": thread},
        {"type": "turn.completed"},
    ))
    calls = []
    async def fake_run(*args, **kwargs):
        calls.append(args)
        return (1, "", "") if len(calls) == 1 else (0, f"/root/.codex/sessions/2026/11/16/rollout-{thread}.jsonl\n", "")
    scope["_run"] = fake_run
    with pytest.raises(ValueError, match="moderation_blocked"):
        asyncio.run(scope["_resolve_image_path"](output, "codexcli"))
    assert calls[1][4] == "/root/.codex/sessions"
    assert f"*{thread}.jsonl" in calls[1]


def test_generation_is_background_and_bounded():
    text = (PLUGIN / "image_generation.py").read_text(encoding="utf-8")
    assert "asyncio.create_task(" in text
    assert "asyncio.Semaphore(1)" in text
    assert "asyncio.wait_for(" in text
    assert "sent_message_id" in text
    assert 'claim.mkdir()' in text
    assert 'except FileExistsError:' in text
    assert 'return str(existing["job_id"]), False' in text
    assert '"send_started.json"' in text


def test_submit_returns_existing_job_without_creating_task(tmp_path):
    import hashlib
    import types
    import time
    source = (PLUGIN / "image_generation.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    function = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "submit_image_job")
    root = tmp_path / "images"
    scope = {
        "_ROOT": root, "_TASKS": set(), "_MAX_PENDING": 8,
        "hashlib": hashlib, "json": json, "uuid": __import__("uuid"),
        "time": time, "asyncio": __import__("asyncio"),
        "_generate_and_send": lambda *a: None,
        "logger": types.SimpleNamespace(info=lambda *a: None),
    }
    exec(compile(ast.Module(body=[function], type_ignores=[]), "<submit>", "exec"), scope)
    message = types.SimpleNamespace(message_id="1533684995")
    key = hashlib.sha256(json.dumps(["onebot.v11", "group_861300681", "1533684995"], ensure_ascii=False).encode()).hexdigest()
    claim = root / "requests" / key
    claim.mkdir(parents=True)
    (claim / "job.json").write_text(json.dumps({"job_id": "existing-123"}), encoding="utf-8")
    assert scope["submit_image_job"]("different prompt", "", "group_861300681", message, True, reference_image_bytes=b"verified") == ("existing-123", False)

def test_submit_new_qq_reference_job_forwards_bytes_and_keeps_claim(tmp_path):
    import hashlib
    import types
    import time
    source = (PLUGIN / "image_generation.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    function = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "submit_image_job")
    calls = []
    class Task:
        def add_done_callback(self, callback):
            pass
    def create_task(arguments, name=None):
        calls.append((arguments, name))
        return Task()
    scope = {
        "_ROOT": tmp_path / "images", "_TASKS": set(), "_MAX_PENDING": 8,
        "hashlib": hashlib, "json": json, "uuid": __import__("uuid"),
        "time": time, "asyncio": types.SimpleNamespace(create_task=create_task),
        "_run_queued_image": lambda *args: args, "_QUEUE_TAIL": None,
        "_NOTICE_TASKS": set(), "_notify_image_accepted": lambda *args: args,
        "update_image_task": lambda session, uid, status, **kwargs: {"job_id": kwargs["job_id"]},
        "image_thread_for_message": lambda *_: None,
        "bind_image_thread_job": lambda *_: None,
        "image_task_user_id": lambda message: "u1",
        "logger": types.SimpleNamespace(info=lambda *args: None),
    }
    exec(compile(ast.Module(body=[function], type_ignores=[]), "<submit>", "exec"), scope)
    message = types.SimpleNamespace(message_id="new123")
    image = b"verified-reference-bytes"
    job_id, created = scope["submit_image_job"]("modify", "", "group_123", message, True,
                                                 reference_image_bytes=image)
    assert created and len(calls) == 2
    assert calls[1][0] == (job_id, "modify", "group_123", message)
    assert scope["submit_image_job"]("modify", "", "group_123", message, True, reference_image_bytes=image) == (job_id, False)
    assert len(calls) == 2
    assert calls[0][0][-2:] == ("", image)
    assert calls[0][0][0] is None  # previous queue tail
    assert calls[0][1] == f"generate_image_{job_id}"
    key = hashlib.sha256(json.dumps(["onebot.v11", "group_123", "new123"], ensure_ascii=False).encode()).hexdigest()
    record = scope["_ROOT"] / "requests" / key / "job.json"
    assert json.loads(record.read_text(encoding="utf-8"))["job_id"] == job_id


def test_planner_image_job_gate():
    import types
    source = (PLUGIN / "maibot_core/maisaka/reasoning_engine.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    func = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_only_existing_image_jobs")
    scope = {"Any": object, "SessionMessage": object}
    exec(compile(ast.Module(body=[func], type_ignores=[]), "<image-gate>", "exec"), scope)
    gate = scope["_only_existing_image_jobs"]
    old, new = (types.SimpleNamespace(message_id=x) for x in ("old", "new"))
    for status in ("pending", "sent", "failed", "send_failed", "interrupted"):
        assert gate("group", [old], lambda _s, _m: {"status": status})
    lookup = lambda _s, msg: {"status": "sent"} if msg == "old" else None
    assert all(not gate("group", batch, lookup) for batch in ([], [new], [old, new]))
    assert not gate("group", [old], lambda _s, _m: {"status": "unknown"})
    assert "_only_existing_image_jobs(self._runtime.session_id, cached_messages, get_image_job_status)" in source


def test_generate_image_tool_description_separates_followups_from_new_requests():
    path = PLUGIN / "maibot_core/maisaka/builtin_tool/generate_image.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    function = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "get_tool_spec")
    call = next(node.value for node in function.body if isinstance(node, ast.Return))
    keywords = {item.arg: ast.literal_eval(item.value) for item in call.keywords}
    description = keywords["description"]
    for phrase in ("明确要求", "单独发送图片", "这是参考图", "不得把后续图片自动关联",
                   "新消息的 msg_id", "不能复用旧请求 msg_id", "QQ 参考图使用 reference_msg_id",
                   "验证后作为本次新任务的参考图传入 Codex", "未实际传入参考图不得声称已使用", "同一 msg_id 只能提交一次"):
        assert phrase in description
    schema = keywords["parameters_schema"]
    assert set(schema["properties"]) == {"msg_id", "prompt", "caption", "reference_image_url", "reference_msg_id", "new_image_request"}
    assert schema["required"] == ["msg_id", "prompt"]
    assert "旧图澄清补充也使用当前消息 ID" in schema["properties"]["msg_id"]["description"]
    assert schema["properties"]["new_image_request"]["type"] == "boolean"
    assert schema["properties"]["new_image_request"]["default"] is False


def test_send_started_without_receipt_is_delivery_uncertain_not_retryable(tmp_path):
    import hashlib
    source = (PLUGIN / "image_generation.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    function = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "get_image_job_status")
    root = tmp_path / "images"
    session, msg_id, job_id = "group", "m1", "a" * 32
    key = hashlib.sha256(json.dumps(["onebot.v11", session, msg_id], ensure_ascii=False).encode()).hexdigest()
    record = root / "requests" / key / "job.json"
    record.parent.mkdir(parents=True)
    record.write_text(json.dumps({"job_id": job_id}), encoding="utf-8")
    job_dir = root / job_id
    job_dir.mkdir()
    (job_dir / "send_started.json").write_text("{}", encoding="utf-8")
    (job_dir / "error.json").write_text("{}", encoding="utf-8")
    scope = {"_ROOT": root, "_TASKS": set(), "hashlib": hashlib, "json": json, "re": re,
             "load_image_job": lambda _job_id: None}
    exec(compile(ast.Module(body=[function], type_ignores=[]), "<job-status>", "exec"), scope)
    assert scope["get_image_job_status"](session, msg_id) == {"job_id": job_id, "status": "delivery_uncertain"}
    (job_dir / "metadata.json").write_text(json.dumps({"status": "sent"}), encoding="utf-8")
    assert scope["get_image_job_status"](session, msg_id) == {"job_id": job_id, "status": "sent"}

