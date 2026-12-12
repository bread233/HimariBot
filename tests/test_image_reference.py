"""参考图安全与重复生图保护的轻量回归测试。"""
import ast
import asyncio
import ipaddress
import os
import runpy
import tempfile
import time
from datetime import datetime
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from PIL import Image

ROOT = Path(__file__).resolve().parents[1] / "src/plugins/nonebot_plugin_codex_chat"


def _validate_url():
    tree = ast.parse((ROOT / "image_reference.py").read_text(encoding="utf-8"))
    func = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "_validate_url")
    scope = {"ipaddress": ipaddress, "urlsplit": urlsplit}
    exec(compile(ast.Module(body=[func], type_ignores=[]), "<validate_url>", "exec"), scope)
    return scope["_validate_url"]


@pytest.mark.parametrize("url", [
    "http://example.org/ref.png",
    "https://localhost/ref.png",
    "https://127.0.0.1/ref.png",
    "https://192.168.0.112/ref.png",
    "https://169.254.169.254/latest/meta-data",
    "https://user:pass@example.org/ref.png",
    "https://example.org:8080/ref.png",
])
def test_reject_unsafe_reference_urls(url):
    with pytest.raises(ValueError):
        _validate_url()(url)


def test_accept_public_https_reference_url():
    _validate_url()("https://girls-band-cry.com/assets/character.png")


def test_reference_pipeline_has_cleanup_and_deduplication():
    text = (ROOT / "image_generation.py").read_text(encoding="utf-8")
    ast.parse(text)
    assert 'cmd.extend(["--image", reference_path])' in text
    assert '"himaribot-reference-"' in text
    assert 'if reference_path:' in text
    assert '"rm", "-f", "--", path' in text
    assert 'await _cleanup_reference_shielded(container, reference_path, job_id, "job_finished")' in text
    assert 'claim.mkdir()' in text
    assert '"send_started.json"' in text


def test_claim_blocks_additional_reply(tmp_path):
    import hashlib
    import json
    source = (ROOT / "image_generation.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    function = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "image_request_claimed")
    scope = {"hashlib": hashlib, "json": json, "_ROOT": tmp_path}
    exec(compile(ast.Module(body=[function], type_ignores=[]), "<claim>", "exec"), scope)
    session, msg_id = "group_test", "message_123"
    assert not scope["image_request_claimed"](session, msg_id)
    key = hashlib.sha256(json.dumps(["onebot.v11", session, msg_id], ensure_ascii=False).encode()).hexdigest()
    (tmp_path / "requests" / key).mkdir(parents=True)
    assert scope["image_request_claimed"](session, msg_id)
    reply = (ROOT / "maibot_core/maisaka/builtin_tool/reply.py").read_text(encoding="utf-8")
    assert "image_request_claimed(tool_ctx.runtime.session_id, target_message_id)" in reply


def test_tool_exposes_optional_reference_url_and_image_search():
    tool = (ROOT / "maibot_core/maisaka/builtin_tool/generate_image.py").read_text(encoding="utf-8")
    search = (ROOT / "maibot_core/maisaka/builtin_tool/web_search.py").read_text(encoding="utf-8")
    ast.parse(tool)
    ast.parse(search)
    assert '"reference_image_url"' in tool
    assert '"category"' in search
    assert 'params["categories"] = "images"' in search
    assert 'item.get("img_src")' in search


class _ImagePart:
    def __init__(self, data=b"", restored=None):
        self.binary_data = data
        self.restored = restored

    async def load_image_binary(self):
        if self.restored is None:
            raise ValueError("missing")
        self.binary_data = self.restored


class _ReplyPart:
    def __init__(self, message_id):
        self.target_message_id = message_id


def _reference_resolver():
    source = (ROOT / "maibot_core/maisaka/builtin_tool/generate_image.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    func = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "_resolve_reference_image_bytes")
    scope = {"ImageComponent": _ImagePart, "ReplyComponent": _ReplyPart, "Image": Image, "BytesIO": BytesIO,
             "load_sent_image_reference": lambda *_: None,
             "clarification_user_id": lambda *_: "u1"}
    exec(compile(ast.Module(body=[func], type_ignores=[]), "<reference_resolver>", "exec"), scope)
    return scope["_resolve_reference_image_bytes"]


def _message(message_id, parts, session_id="session_a", age_seconds=0, is_at=False):
    return SimpleNamespace(
        message_id=message_id, session_id=session_id, raw_message=SimpleNamespace(components=parts),
        timestamp=datetime.fromtimestamp(time.time() - age_seconds),
        message_info=SimpleNamespace(additional_config={}), is_at=is_at, is_mentioned=False,
    )


def _runtime(*messages):
    lookup = {message.message_id: message for message in messages}
    return SimpleNamespace(
        session_id="session_a", find_source_message_by_id=lookup.get,
        message_cache=list(messages), _active_reply_request_ids={m.message_id for m in messages},
        _answered_msg_ids=set(),
    )


def _png():
    stream = BytesIO()
    Image.new("RGB", (2, 2)).save(stream, format="PNG")
    return stream.getvalue()


def test_qq_reference_from_current_message():
    target = _message("new", [_ImagePart(_png())])
    assert asyncio.run(_reference_resolver()(_runtime(target), target, "new")) == _png()


def test_qq_reference_from_explicit_quote_and_lazy_cache():
    target = _message("new", [_ReplyPart("ref")])
    reference = _message("ref", [_ImagePart(restored=_png())])
    assert asyncio.run(_reference_resolver()(_runtime(target, reference), target, "ref")) == _png()


@pytest.mark.parametrize("source_kind,same_source,allowed", [
    ("generated_image", True, True),
    ("user", True, False),
    ("generated_image", False, False),
])
def test_qq_quoted_bot_image_requires_verified_outbound_history(source_kind, same_source, allowed):
    target = _message("new", [_ReplyPart("ref")])
    reference = _message("ref", [_ReplyPart("original_request"), _ImagePart(_png())])
    runtime = _runtime(target, reference)
    history_source = reference if same_source else _message("ref", reference.raw_message.components)
    runtime._chat_history = [SimpleNamespace(original_message=history_source, source_kind=source_kind)]
    if allowed:
        assert asyncio.run(_reference_resolver()(runtime, target, "ref")) == _png()
    else:
        with pytest.raises(ValueError, match="引用展开内容"):
            asyncio.run(_reference_resolver()(runtime, target, "ref"))


def test_onebot_image_origin_is_marked_only_for_top_level_segments():
    source = (ROOT / "onebot_media.py").read_text(encoding="utf-8")
    assert "image._onebot_direct_attachment = bot is not None" in source
    assert "bot=None," in source


@pytest.mark.parametrize("quoted_count,direct_count", [(1, 1), (2, 1), (1, 0), (1, 2), (0, 1)])
@pytest.mark.parametrize("direct_first", [True, False])
def test_qq_reply_with_new_image_uses_only_direct_attachment(quoted_count, direct_count, direct_first):
    new_image = BytesIO()
    Image.new("RGB", (2, 2), "red").save(new_image, format="PNG")
    direct = [_ImagePart(new_image.getvalue()) for _ in range(direct_count)]
    for part in direct:
        part._onebot_direct_attachment = True
    quoted = [_ImagePart(_png()) for _ in range(quoted_count)]
    images = direct + quoted if direct_first else quoted + direct
    target = _message("new", [_ReplyPart("old"), *images])
    if direct_count == 1:
        assert asyncio.run(_reference_resolver()(_runtime(target), target, "new")) == new_image.getvalue()
    else:
        with pytest.raises(ValueError, match="恰好包含一张"):
            asyncio.run(_reference_resolver()(_runtime(target), target, "new"))


@pytest.mark.parametrize("reason,request_parts,reference_parts,session_id", [
    ("cross_session", [_ReplyPart("ref")], [_ImagePart(_png())], "other_session"),
    ("not_quoted", [], [_ImagePart(_png())], "session_a"),
    ("quoted_expansion", [_ReplyPart("ref")], [_ReplyPart("old"), _ImagePart(_png())], "session_a"),
    ("multiple_images", [_ReplyPart("ref")], [_ImagePart(_png()), _ImagePart(_png())], "session_a"),
    ("no_image", [_ReplyPart("ref")], [], "session_a"),
    ("missing_binary", [_ReplyPart("ref")], [_ImagePart()], "session_a"),
    ("invalid_png", [_ReplyPart("ref")], [_ImagePart(b"\x89PNG\r\n\x1a\n" + b"x" * 64)], "session_a"),
    ("oversized", [_ReplyPart("ref")], [_ImagePart(b"x" * (8 * 1024 * 1024 + 1))], "session_a"),
])
def test_qq_reference_rejects_unsafe_sources(reason, request_parts, reference_parts, session_id):
    target = _message("new", request_parts)
    reference = _message("ref", reference_parts, session_id=session_id)
    with pytest.raises(ValueError):
        asyncio.run(_reference_resolver()(_runtime(target, reference), target, "ref"))


def _tool_handler(submit, resolver, pending=None):
    source = (ROOT / "maibot_core/maisaka/builtin_tool/generate_image.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    func = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "handle_tool")
    guard = runpy.run_path(str(ROOT / "maibot_core/maisaka/reply_target_guard.py"))["evaluate_runtime_target"]
    scope = {"Optional": __import__("typing").Optional, "BuiltinToolRuntimeContext": object,
             "ToolInvocation": object, "ToolExecutionContext": object, "ToolExecutionResult": object,
             "_resolve_reference_image_bytes": resolver, "submit_image_job": submit,
             "get_image_job_status": lambda *_: {"status": "sent"},
             "evaluate_runtime_target": guard, "time": time, "re": __import__("re"),
             "load_image_task": lambda *_: None,
             "validate_image_request_authorization": lambda *_args, **_kwargs: True,
             "image_thread_for_message": lambda *_: None,
              "thread_for_message": lambda *_: None,
              "IMAGE_THREAD_TERMINAL": frozenset({"sent", "cancelled", "timed_out"}),
             "global_config": SimpleNamespace(chat=SimpleNamespace(reply_target_max_age_seconds=180)),
             "ImageComponent": _ImagePart, "ReplyComponent": _ReplyPart,
             "load_image_clarification": lambda *_: pending,
             "start_image_task": lambda *_args, **_kwargs: None,
             "update_image_task": lambda *_args, **_kwargs: None,
             "clarification_user_id": lambda *_: "u1"}
    exec(compile(ast.Module(body=[func], type_ignores=[]), "<handle_tool>", "exec"), scope)
    return scope["handle_tool"]


def _tool_context():
    target = _message("new", [])
    runtime = _runtime(target)
    runtime.chat_stream = SimpleNamespace(platform="onebot.v11")
    return SimpleNamespace(
        runtime=runtime,
        build_failure_result=lambda _, reason, metadata=None: ("failure", reason, metadata),
        build_success_result=lambda _, reason, structured_content=None, metadata=None:
            ("success", reason, structured_content, metadata),
    )


@pytest.mark.parametrize("parts,quoted,url,blocked", [
    ([], None, "", False), ([_ImagePart(_png())], None, "", True),
    ([_ReplyPart("ref")], [_ImagePart(_png())], "", True), ([_ReplyPart("ref")], [], "", False),
    ([_ReplyPart("missing"), _ImagePart(_png())], None, "", True), ([_ImagePart(_png())], None, "https://example.org/ref.png", False),
])
def test_missing_reference_guard_before_submission(parts, quoted, url, blocked):
    calls = []
    def submit(*_args, **_kwargs): calls.append(1); return "job", True
    ctx = _tool_context()
    target = ctx.runtime.find_source_message_by_id("new")
    target.raw_message.components = parts
    ctx.runtime.find_source_message_by_id = {"new": target, "ref": _message("ref", quoted or [])}.get
    invocation = SimpleNamespace(tool_name="generate_image", arguments={"msg_id": "new", "prompt": "draw", "reference_image_url": url})
    result = asyncio.run(_tool_handler(submit, None)(ctx, invocation))
    assert (result[0] == "failure") == blocked and len(calls) == (0 if blocked else 1)
    if blocked: assert "reference_msg_id" in result[1] and not (result[2] or {}).get("pause_execution")


def test_new_independent_request_does_not_inherit_old_reference_requirement():
    calls = []
    def submit(*_args, **_kwargs):
        calls.append(1)
        return "job", True
    pending = {"reference_required": True, "original_msg_id": "old"}
    handle = _tool_handler(submit, None, pending=pending)
    ctx = _tool_context()
    invocation = SimpleNamespace(tool_name="generate_image", arguments={"msg_id": "new", "prompt": "画猫"})
    assert "之前的绘图请求包含参考图" in asyncio.run(handle(ctx, invocation))[1]
    assert not calls
    invocation.arguments["new_image_request"] = True
    assert asyncio.run(handle(ctx, invocation))[0] == "success"
    assert len(calls) == 1


def test_active_image_tool_cannot_take_over_another_pending_request():
    submitted = []
    handle = _tool_handler(lambda *_args, **_kwargs: (submitted.append(1) or "job", True), None)
    handle.__globals__["load_image_task"] = lambda *_: {
        "original_msg_id": "old", "status": "searching", "job_id": "",
    }
    ctx = _tool_context()
    invocation = SimpleNamespace(tool_name="generate_image", arguments={"msg_id": "new", "prompt": "draw"})
    result = asyncio.run(handle(ctx, invocation))
    assert result[0] == "failure" and "绘图任务" in result[1]
    assert not submitted
    invocation.arguments["new_image_request"] = True
    assert asyncio.run(handle(ctx, invocation))[0] == "success"
    assert len(submitted) == 1
    handle.__globals__["load_image_task"] = lambda *_: {"original_msg_id": "old", "status": "cancelled"}
    assert asyncio.run(handle(ctx, invocation))[0] == "success"
    assert len(submitted) == 2


def test_failed_prior_task_requires_explicit_new_request():
    submitted = []
    handle = _tool_handler(lambda *_args, **_kwargs: (submitted.append(1) or "job", True), None)
    handle.__globals__["load_image_task"] = lambda *_: {
        "original_msg_id": "old", "status": "failed", "job_id": "oldjob",
    }
    ctx = _tool_context()
    invocation = SimpleNamespace(tool_name="generate_image", arguments={"msg_id": "new", "prompt": "画个莉莉"})
    result = asyncio.run(handle(ctx, invocation))
    assert result[0] == "failure" and "new_image_request=true" in result[1]
    assert not submitted
    invocation.arguments["new_image_request"] = True
    assert asyncio.run(handle(ctx, invocation))[0] == "success"
    assert len(submitted) == 1


def test_invalid_reference_explains_message_id_and_does_not_retry():
    target = _message("new", [])
    with pytest.raises(ValueError, match="不要用同一错误参数重试") as error:
        asyncio.run(_reference_resolver()(_runtime(target), target, "new"))
    assert "消息 new" in str(error.value)


def test_repeated_invalid_prompt_is_blocked_but_corrected_prompt_can_proceed():
    submitted = []
    handle = _tool_handler(lambda *_args, **_kwargs: (submitted.append(1) or "job", True), None)
    ctx = _tool_context()
    invocation = SimpleNamespace(tool_name="generate_image", arguments={"msg_id": "new", "prompt": ""})
    assert "提示词不能为空" in asyncio.run(handle(ctx, invocation))[1]
    assert "相同生图参数已校验失败" in asyncio.run(handle(ctx, invocation))[1]
    invocation.arguments["prompt"] = "画个莉莉"
    assert asyncio.run(handle(ctx, invocation))[0] == "success"
    assert len(submitted) == 1


def test_repeated_invalid_reference_is_blocked_without_second_resolution():
    attempts = []
    async def invalid_reference(*_args):
        attempts.append(1)
        raise ValueError("invalid reference")
    handle = _tool_handler(lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("submitted")), invalid_reference)
    ctx = _tool_context()
    invocation = SimpleNamespace(tool_name="generate_image", arguments={
        "msg_id": "new", "prompt": "modify", "reference_msg_id": "new",
    })
    first = asyncio.run(handle(ctx, invocation))
    second = asyncio.run(handle(ctx, invocation))
    assert first[0] == second[0] == "failure"
    assert "相同生图参数已校验失败" in second[1]
    assert len(attempts) == 1


def test_new_image_request_rejects_ongoing_generation_before_submission():
    submitted = []
    handle = _tool_handler(lambda *_args, **_kwargs: (submitted.append(1) or "job", True), None)
    handle.__globals__["load_image_task"] = lambda *_: {
        "original_msg_id": "old", "status": "generating", "job_id": "job1",
    }
    ctx = _tool_context()
    invocation = SimpleNamespace(
        tool_name="generate_image",
        arguments={"msg_id": "new", "prompt": "第二张图", "new_image_request": True},
    )
    result = asyncio.run(handle(ctx, invocation))
    assert result[0] == "success" and len(submitted) == 1


def test_qq_reference_tool_submits_verified_bytes():
    calls = []
    async def valid_reference(*args):
        return _png()
    def submit(*args, **kwargs):
        calls.append((args, kwargs))
        return "job123", True
    handle = _tool_handler(submit, valid_reference)
    invocation = SimpleNamespace(tool_name="generate_image", arguments={
        "msg_id": "new", "prompt": "modify", "reference_msg_id": "new"})
    result = asyncio.run(handle(_tool_context(), invocation))
    assert result[0] == "success" and result[2]["status"] == "pending"
    assert result[3] == {"pause_execution": True}
    assert len(calls) == 1 and calls[0][0][4] is True
    assert calls[0][0][5] == "" and calls[0][1]["reference_image_bytes"] == _png()


def test_qq_reference_tool_rejects_invalid_sources_without_submission():
    calls = []
    async def invalid_reference(*args):
        raise ValueError("图片无效")
    def submit(*args, **kwargs):
        calls.append(1)
        return "job123", True
    handle = _tool_handler(submit, invalid_reference)
    invocation = SimpleNamespace(tool_name="generate_image", arguments={
        "msg_id": "new", "prompt": "modify", "reference_msg_id": "new"})
    ctx = _tool_context()
    assert "图片无效" in asyncio.run(handle(ctx, invocation))[1]
    invocation.arguments["reference_image_url"] = "https://example.org/ref.png"
    assert "同时指定" in asyncio.run(handle(ctx, invocation))[1]
    invocation.arguments["reference_msg_id"] = " "
    assert "不能为空" in asyncio.run(handle(ctx, invocation))[1]
    assert not calls


def test_qq_reference_tool_reports_existing_job_without_recreating():
    async def valid_reference(*args):
        return _png()
    calls = []
    def submit(*args, **kwargs):
        calls.append(1)
        return "existing", False
    handle = _tool_handler(submit, valid_reference)
    invocation = SimpleNamespace(tool_name="generate_image", arguments={
        "msg_id": "new", "prompt": "modify", "reference_msg_id": "new"})
    result = asyncio.run(handle(_tool_context(), invocation))
    assert result[0] == "success" and result[2]["status"] == "sent"
    assert "不再重复生成" in result[1] and len(calls) == 1


@pytest.mark.parametrize("scenario,allowed,reason", [
    ("active", True, ""),
    ("inactive", False, "当前有效消息批次"),
    ("cross_session", False, "cross_session"),
    ("expired", False, "expired"),
    ("superseded", False, "superseded"),
    ("expired_direct", True, ""),
    ("missing", False, "找不到"),
])
def test_generate_image_target_guard_before_submission(scenario, allowed, reason):
    calls = []

    def submit(*args, **kwargs):
        calls.append(1)
        return "job", True

    ctx = _tool_context()
    target = ctx.runtime.find_source_message_by_id("new")
    if scenario == "inactive":
        ctx.runtime._active_reply_request_ids.clear()
    elif scenario == "cross_session":
        target.session_id = "session_b"
    elif scenario in ("expired", "expired_direct"):
        target.timestamp = datetime.fromtimestamp(time.time() - 240)
        target.is_at = scenario == "expired_direct"
    elif scenario == "superseded":
        later = _message("later", [])
        later.timestamp = datetime.fromtimestamp(target.timestamp.timestamp() + 1)
        ctx.runtime.message_cache.append(later)
    elif scenario == "missing":
        ctx.runtime.find_source_message_by_id = lambda *_: None
    invocation = SimpleNamespace(tool_name="generate_image", arguments={"msg_id": "new", "prompt": "draw"})
    result = asyncio.run(_tool_handler(submit, None)(ctx, invocation))
    assert (result[0] == "success") == allowed
    assert len(calls) == int(allowed)
    if allowed:
        assert result[3] == {"pause_execution": True}
    else:
        assert reason in result[1] and not (result[2] or {}).get("pause_execution")


@pytest.mark.parametrize("text,status,uid,reference_required,allowed", [
    ("继续画", "searching", "u1", False, True),
    ("羽毛笔 嘿嘿", "searching", "u1", False, False),
    ("画一张猫", "searching", "u1", False, False),
    ("不要继续画", "searching", "u1", False, False),
    ("继续画", "cancelled", "u1", False, False),
    ("继续画", "generating", "u1", False, False),
    ("继续画", "searching", "u2", False, False),
    ("继续画", "searching", "u1", True, False),
])
def test_cross_batch_image_resume_requires_same_user_and_explicit_continuation(text, status, uid, reference_required, allowed):
    ctx = _tool_context()
    old, current = _message("old", [], age_seconds=30), ctx.runtime.find_source_message_by_id("new")
    current.test_uid, current.raw_message.components = uid, [SimpleNamespace(text=text)]
    ctx.runtime.message_cache = [old, current]
    ctx.runtime.find_source_message_by_id = {"old": old, "new": current}.get
    submitted = []
    handle = _tool_handler(lambda *args, **_: (submitted.append(args[3].message_id) or "job", True), None)
    handle.__globals__["clarification_user_id"] = lambda msg: getattr(msg, "test_uid", "u1")
    handle.__globals__["load_image_task"] = lambda *_: {"original_msg_id": "old", "status": status, "job_id": "", "reference_required": reference_required}
    result = asyncio.run(handle(ctx, SimpleNamespace(tool_name="generate_image", arguments={"msg_id": "old", "prompt": "draw"})))
    assert (result[0] == "success") is allowed and submitted == (["new"] if allowed else [])


@pytest.mark.parametrize("scenario", [
    "empty_reference_id", "conflicting_references", "missing_reference", "invalid_reference",
    "missing_prompt", "long_reference_url",
])
def test_generate_image_validation_failures_allow_planner_to_continue(scenario):
    calls = []

    def submit(*args, **kwargs):
        calls.append(1)
        return "job", True

    async def invalid_reference(*_args):
        raise ValueError("图片无效")

    ctx = _tool_context()
    args = {"msg_id": "new", "prompt": "draw"}
    if scenario == "empty_reference_id":
        args["reference_msg_id"] = " "
    elif scenario == "conflicting_references":
        args.update(reference_msg_id="new", reference_image_url="https://example.org/ref.png")
    elif scenario == "missing_reference":
        ctx.runtime.find_source_message_by_id("new").raw_message.components = [_ImagePart(_png())]
    elif scenario == "invalid_reference":
        args["reference_msg_id"] = "new"
    elif scenario == "missing_prompt":
        args["prompt"] = ""
    elif scenario == "long_reference_url":
        args["reference_image_url"] = "x" * 2049
    result = asyncio.run(_tool_handler(submit, invalid_reference)(
        ctx, SimpleNamespace(tool_name="generate_image", arguments=args),
    ))
    assert result[0] == "failure" and not (result[2] or {}).get("pause_execution")
    assert not calls


def test_generate_image_reference_failure_prohibits_text_only_fallback():
    source = (ROOT / "maibot_core/maisaka/builtin_tool/generate_image.py").read_text(encoding="utf-8")
    assert "不得移除参考图参数改为纯文字生图" in source
    planner = (ROOT / "maibot_core/maisaka/reasoning_engine.py").read_text(encoding="utf-8")
    assert 'if bool(result.metadata.get("pause_execution", False)):' in planner


def _reference_preparer(tmp_path, runner, downloader=None, logger=None):
    source = (ROOT / "image_generation.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    names = ("_cleanup_reference", "_cleanup_reference_shielded", "_prepare_reference")
    funcs = [next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == name)
             for name in names]
    temp = SimpleNamespace(
        gettempdir=lambda: str(tmp_path),
        mkstemp=lambda **kwargs: tempfile.mkstemp(dir=tmp_path, **kwargs),
    )
    scope = {"Path": Path, "tempfile": temp, "time": time, "os": os, "asyncio": asyncio,
             "_run": runner, "download_reference_image": downloader, "_CLEANUP_TASKS": set(),
             "logger": logger or SimpleNamespace(warning=lambda *_: None, exception=lambda *_: None)}
    exec(compile(ast.Module(body=funcs, type_ignores=[]), "<prepare-reference>", "exec"), scope)
    return scope["_prepare_reference"]


@pytest.mark.parametrize("fmt,suffix", [("PNG", ".png"), ("JPEG", ".jpg"), ("WEBP", ".webp")])
def test_qq_reference_bytes_are_copied_to_codex_without_download(tmp_path, fmt, suffix):
    image = BytesIO()
    Image.new("RGB", (2, 2)).save(image, format=fmt)
    content = image.getvalue()
    commands = []
    async def run(*args, **kwargs):
        commands.append(args)
        if args[:2] == ("docker", "cp"):
            assert Path(args[2]).read_bytes() == content
        return 0, "", ""
    async def forbidden_download(*args):
        raise AssertionError("QQ bytes must not trigger URL download")
    prepare = _reference_preparer(tmp_path, run, forbidden_download)
    path = asyncio.run(prepare("codexcli", "", "job123", content))
    assert path == "/tmp/himaribot-reference-job123" + suffix
    assert commands[0][:2] == ("docker", "cp")
    assert not list(tmp_path.glob("himaribot-reference-*"))


def test_existing_https_reference_path_still_downloads(tmp_path):
    calls = []
    async def download(url):
        calls.append(("download", url))
        return _png(), ".png"
    async def run(*args, **kwargs):
        if args[:2] == ("docker", "cp"):
            assert Path(args[2]).read_bytes() == _png()
        calls.append(args[:2])
        return 0, "", ""
    prepare = _reference_preparer(tmp_path, run, download)
    path = asyncio.run(prepare("codexcli", "https://example.org/character.png", "job123"))
    assert path.endswith("job123.png")
    assert calls[0] == ("download", "https://example.org/character.png")
    assert calls[1] == ("docker", "cp")
    assert not list(tmp_path.glob("himaribot-reference-*"))


def test_qq_reference_copy_failure_cleans_local_and_remote(tmp_path):
    commands = []
    async def run(*args, **kwargs):
        commands.append(args)
        if args[:2] == ("docker", "cp"):
            return 1, "", "copy failed"
        return 0, "", ""
    prepare = _reference_preparer(tmp_path, run)
    with pytest.raises(RuntimeError, match="参考图传入 Codex 失败"):
        asyncio.run(prepare("codexcli", "", "job123", _png()))
    assert commands[-1] == ("docker", "exec", "codexcli", "rm", "-f", "--",
                            "/tmp/himaribot-reference-job123.png")
    assert not list(tmp_path.glob("himaribot-reference-*"))


def test_qq_reference_copy_exception_still_attempts_cleanup(tmp_path):
    commands = []
    async def run(*args, **kwargs):
        commands.append(args)
        if args[:2] == ("docker", "cp"):
            raise OSError("docker unavailable")
        return 0, "", ""
    prepare = _reference_preparer(tmp_path, run)
    with pytest.raises(OSError, match="docker unavailable"):
        asyncio.run(prepare("codexcli", "", "job123", _png()))
    assert commands[-1][-4:] == ("rm", "-f", "--", "/tmp/himaribot-reference-job123.png")
    assert not list(tmp_path.glob("himaribot-reference-*"))


def test_qq_reference_rejects_invalid_bytes_before_copy(tmp_path):
    calls = []
    async def run(*args, **kwargs):
        calls.append(args)
        return 0, "", ""
    prepare = _reference_preparer(tmp_path, run)
    for invalid in (b"", b"x" * 64, b"x" * (8 * 1024 * 1024 + 1)):
        with pytest.raises(ValueError):
            asyncio.run(prepare("codexcli", "", "job123", invalid))
    assert not calls


@pytest.mark.parametrize("failure", ["cancel", "timeout"])
def test_reference_copy_interruption_cleans_remote_and_local(tmp_path, failure):
    calls = []

    async def run(*args, **kwargs):
        calls.append(args)
        if args[:2] == ("docker", "cp"):
            if failure == "cancel":
                raise asyncio.CancelledError()
            raise asyncio.TimeoutError()
        return 0, "", ""

    prepare = _reference_preparer(tmp_path, run)
    error = asyncio.CancelledError if failure == "cancel" else asyncio.TimeoutError
    with pytest.raises(error):
        asyncio.run(prepare("codexcli", "", "job123", _png()))
    assert calls[-1][-4:] == ("rm", "-f", "--", "/tmp/himaribot-reference-job123.png")
    assert not list(tmp_path.glob("himaribot-reference-*"))


@pytest.mark.parametrize("failure", ["nonzero", "timeout", "exception"])
def test_reference_cleanup_failure_preserves_copy_error(tmp_path, failure):
    warnings, exceptions = [], []

    async def run(*args, **kwargs):
        if args[:2] == ("docker", "cp"):
            raise OSError("original copy error")
        if failure == "nonzero":
            return 7, "", "permission denied"
        if failure == "timeout":
            raise asyncio.TimeoutError()
        raise OSError("docker rm unavailable")

    logger = SimpleNamespace(warning=warnings.append, exception=exceptions.append)
    prepare = _reference_preparer(tmp_path, run, logger=logger)
    with pytest.raises(OSError, match="original copy error"):
        asyncio.run(prepare("codexcli", "", "job123", _png()))
    logs = warnings + exceptions
    assert len(logs) == 1 and "job=job123" in logs[0] and "stage=copy_failed" in logs[0]
    if failure == "nonzero":
        assert "exit_code=7" in logs[0]
    assert not list(tmp_path.glob("himaribot-reference-*"))


def test_reference_cleanup_continues_after_waiter_cancellation(tmp_path):
    entered, release = asyncio.Event(), asyncio.Event()
    completed = []

    async def run(*args, **kwargs):
        entered.set()
        await release.wait()
        completed.append(args)
        return 0, "", ""

    prepare = _reference_preparer(tmp_path, run)
    scope = prepare.__globals__

    async def scenario():
        task = asyncio.create_task(scope["_cleanup_reference_shielded"](
            "codexcli", "/tmp/himaribot-reference-job123.png", "job123", "job_finished"))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not completed and len(scope["_CLEANUP_TASKS"]) == 1
        release.set()
        await asyncio.gather(*scope["_CLEANUP_TASKS"])
        await asyncio.sleep(0)
        assert completed and not scope["_CLEANUP_TASKS"]

    asyncio.run(scenario())


def _generation_worker(tmp_path, runner, preparer, logger):
    source = (ROOT / "image_generation.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    func = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "_generate_and_send")

    async def send(**kwargs):
        return SimpleNamespace(message_id="sent")

    scope = {
        "asyncio": asyncio, "_ROOT": tmp_path, "_LIMIT": asyncio.Semaphore(1),
        "os": os, "json": __import__("json"), "time": time,
        "_run": runner, "_prepare_reference": preparer,
        "_cleanup_reference_shielded": preparer.__globals__["_cleanup_reference_shielded"],
        "_image_request_prompt": lambda prompt: prompt,
        "image_task_user_id": lambda *_: "u1",
        "image_task_cancelled": lambda *_: False,
        "load_image_task": lambda *_: {"job_id": "job123"},
        "update_image_task": lambda *_args, **_kwargs: None,
        "advance_image_thread_job": lambda *_args: None,
        "image_thread_for_job": lambda *_args: None,
        "image_thread_job_can_run": lambda *_args: True,
        "send_service": SimpleNamespace(_send_to_target_with_message=send),
        "MessageSequence": lambda components: components, "TextComponent": lambda text: text,
        "logger": logger,
    }
    exec(compile(ast.Module(body=[func], type_ignores=[]), "<generate-and-send>", "exec"), scope)
    return scope["_generate_and_send"]


@pytest.mark.parametrize("failure", ["timeout", "cancel"])
def test_generation_interruption_cleans_reference_and_logs_stale_scan(tmp_path, failure):
    commands, warnings = [], []

    async def run(*args, **kwargs):
        commands.append(args)
        if len(args) > 3 and args[3] == "find":
            return 5, "", "find failed"
        if args[:2] == ("docker", "cp"):
            return 0, "", ""
        if len(args) > 2 and args[2] == "-i":
            if failure == "cancel":
                raise asyncio.CancelledError()
            raise asyncio.TimeoutError()
        return 0, "", ""

    logger = SimpleNamespace(warning=warnings.append, exception=lambda *_: None)
    prepare = _reference_preparer(tmp_path, run, logger=logger)
    worker = _generation_worker(tmp_path / "jobs", run, prepare, logger)

    async def scenario():
        await worker("job123", "prompt", "", "session", SimpleNamespace(message_id="new"),
                     True, reference_image_bytes=_png())

    if failure == "cancel":
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(scenario())
    else:
        asyncio.run(scenario())
        assert (tmp_path / "jobs" / "job123" / "error.json").is_file()
    assert any("stage=stale_reference_cleanup_failed" in line and "exit_code=5" in line for line in warnings)
    assert any(args[-4:] == ("rm", "-f", "--", "/tmp/himaribot-reference-job123.png") for args in commands)
    assert not list(tmp_path.glob("himaribot-reference-*"))


@pytest.mark.parametrize("cleanup_failure", ["nonzero", "timeout"])
def test_generation_final_cleanup_failure_is_logged_without_masking_generation_error(tmp_path, cleanup_failure):
    warnings, exceptions = [], []

    async def run(*args, **kwargs):
        if len(args) > 3 and args[3] == "find":
            return 0, "", ""
        if args[:2] == ("docker", "cp"):
            return 0, "", ""
        if len(args) > 2 and args[2] == "-i":
            raise asyncio.TimeoutError()
        if cleanup_failure == "nonzero":
            return 11, "", "rm denied"
        raise asyncio.TimeoutError()

    logger = SimpleNamespace(warning=warnings.append, exception=exceptions.append)
    prepare = _reference_preparer(tmp_path, run, logger=logger)
    worker = _generation_worker(tmp_path / "jobs", run, prepare, logger)
    asyncio.run(worker("job123", "prompt", "", "session", SimpleNamespace(message_id="new"),
                       True, reference_image_bytes=_png()))
    error = __import__("json").loads((tmp_path / "jobs" / "job123" / "error.json").read_text())
    assert error["error_type"] == "TimeoutError"
    logs = warnings + exceptions
    assert any("stage=job_finished" in line and
               ("exit_code=11" in line if cleanup_failure == "nonzero" else "reference_cleanup_exception" in line)
               for line in logs)


def test_qq_reference_uses_existing_codex_image_flag_and_cleanup():
    source = (ROOT / "image_generation.py").read_text(encoding="utf-8")
    assert "_prepare_reference(container, reference_image_url, job_id, reference_image_bytes)" in source
    assert 'cmd.extend(["--image", reference_path])' in source
    assert '"reference_used": bool(reference_path)' in source
    assert 'await _cleanup_reference_shielded(container, reference_path, job_id, "job_finished")' in source
    assert '"rm", "-f", "--", path' in source
    assert "_run_queued_image(_QUEUE_TAIL, job_id, prompt, caption, session_id," in source

def test_stale_generated_job_never_enters_send_transport(tmp_path):
    import hashlib
    import struct

    sent = []
    async def run(*args, **kwargs):
        if args[:2] == ("docker", "cp") and str(args[-1]).endswith("original.png"):
            Path(args[-1]).write_bytes(_png())
        return 0, "", ""

    logger = SimpleNamespace(warning=lambda *_: None, exception=lambda *_: None, info=lambda *_: None)
    async def send(**kwargs):
        sent.append(kwargs)

    worker = _generation_worker(tmp_path / "jobs", run, _reference_preparer(tmp_path, run, logger=logger), logger)
    scope = worker.__globals__
    async def resolve_image_path(*_args):
        return "/root/.codex/generated_images/thread/image.png"
    scope.update({
        "hashlib": hashlib, "struct": struct,
        "_resolve_image_path": resolve_image_path,
        "ImageComponent": lambda **kwargs: kwargs,
        "update_image_task": lambda *_args, **_kwargs: None,
        "send_service": SimpleNamespace(_send_to_target_with_message=send),
    })
    asyncio.run(worker("job123", "draw", "", "session", SimpleNamespace(message_id="m1"), True))
    assert not sent
    assert not (tmp_path / "jobs" / "job123" / "send_started.json").exists()


def test_old_failed_job_does_not_notify_after_new_task(tmp_path):
    sent = []
    async def run(*args, **kwargs):
        if len(args) > 2 and args[2] == "-i":
            raise asyncio.TimeoutError()
        return 0, "", ""

    logger = SimpleNamespace(warning=lambda *_: None, exception=lambda *_: None, info=lambda *_: None)
    async def send(**kwargs):
        sent.append(kwargs)

    worker = _generation_worker(tmp_path / "jobs", run, _reference_preparer(tmp_path, run, logger=logger), logger)
    worker.__globals__["load_image_task"] = lambda *_: {"job_id": "newer-job"}
    worker.__globals__["send_service"] = SimpleNamespace(_send_to_target_with_message=send)
    asyncio.run(worker("job123", "draw", "", "session", SimpleNamespace(message_id="m1"), True))
    assert not sent
    assert (tmp_path / "jobs" / "job123" / "error.json").exists()


def test_cancelled_original_request_cannot_be_resubmitted():
    ctx = _tool_context()
    submitted = []
    handle = _tool_handler(lambda *args, **kwargs: submitted.append(args) or ("job", True), None)
    handle.__globals__["load_image_task"] = lambda *_: {"original_msg_id": "new", "status": "cancelled"}
    result = asyncio.run(handle(ctx, SimpleNamespace(tool_name="generate_image", arguments={"msg_id": "new", "prompt": "draw"})))
    assert result[0] == "failure"
    assert not submitted


