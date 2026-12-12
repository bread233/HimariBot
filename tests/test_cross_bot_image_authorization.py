"""2026-11-18 QQ cross-bot drawing incident: authorization regression contracts.

Authorization guard regression contracts; isolated from QQ, NAS and network.
No QQ/NAS/network access is needed.
"""
import ast
import runpy
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1] / "src/plugins/nonebot_plugin_codex_chat"
ENGINE = ROOT / "maibot_core/maisaka/reasoning_engine.py"
GEN = ROOT / "maibot_core/maisaka/builtin_tool/generate_image.py"


def _method(path, name):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return node
    raise AssertionError(f"missing method: {name}")


def _calls(node):
    return {
        call.func.id if isinstance(call.func, ast.Name) else call.func.attr
        for call in ast.walk(node)
        if isinstance(call, ast.Call)
        and isinstance(call.func, (ast.Name, ast.Attribute))
    }


def test_foreign_bot_quoted_drawing_cannot_submit_new_job():
    """Incident: quote @2052590935 (not self=3339668079), msg -1787034997.

    An active group message and an image reference are not authorization to draw.
    The tool must verify the request is addressed to this bot or is a valid
    continuation owned by this bot before calling submit_image_job.
    """
    calls = _calls(_method(GEN, "handle_tool"))
    assert "validate_image_request_authorization" in calls, (
        "RED: generate_image checks active message and image ownership but not "
        "whether the drawing request was addressed to this bot"
    )


def test_no_action_override_requires_authorized_image_task():
    """Incident: Timing Gate no_action overridden for foreign-bot drawing."""
    method = _method(ENGINE, "_run_timing_gate")
    assert "validate_image_request_authorization" in _calls(method), (
        "RED: pending-image override can turn no_action into continue without "
        "verifying the original drawing request belongs to this bot"
    )


def test_foreign_bot_image_failure_does_not_send_notice():
    """Incident: invalid reference caused unsolicited image_failure_reply."""
    calls = _calls(_method(ENGINE, "_notify_pending_image_failures"))
    assert "validate_image_request_authorization" in calls, (
        "RED: failure notices check reply eligibility, not drawing authorization"
    )


def _msg(mid, targets=(), *, uid="u1", at_bot=False):
    cfg = {"bot_self_id": "3339668079", "at_targets": list(targets), "at_bot": at_bot}
    return SimpleNamespace(
        message_id=mid, session_id="group", is_at=at_bot, is_mentioned=at_bot,
        message_info=SimpleNamespace(
            additional_config=cfg, user_info=SimpleNamespace(user_id=uid)),
    )


def test_real_authorization_cases():
    authorize = runpy.run_path(str(ROOT / "maibot_core/maisaka/image_authorization.py"))[
        "validate_image_request_authorization"
    ]
    root = _msg("root", ["3339668079"], at_bot=True)
    other = _msg("-1787034997", ["2052590935"])
    followup = _msg("luna-answer")
    messages = {"root": root}
    runtime = SimpleNamespace(
        session_id="group", chat_stream=SimpleNamespace(platform="onebot.v11"),
        find_source_message_by_id=messages.get,
    )
    thread = {"root": "root", "owner": "u1", "job_id": None}
    assert authorize(runtime, root)
    assert not authorize(runtime, other)
    assert not authorize(runtime, other, thread=thread)  # foreign @ always denied
    assert authorize(runtime, followup, thread=thread)
    assert not authorize(runtime, _msg("wrong-user", uid="u2"), thread=thread)
    assert not authorize(runtime, _msg("unaddressed"))
    assert not authorize(runtime, followup, thread={**thread, "job_id": "already-sent"})
    messages["root"] = _msg("root", ["2052590935"])
    assert not authorize(runtime, followup, thread=thread)

