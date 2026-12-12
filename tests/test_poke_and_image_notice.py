import ast
import asyncio
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock
import pytest

PLUGIN = Path(__file__).resolve().parents[1] / "src/plugins/nonebot_plugin_codex_chat"


def load_functions(path, names, scope):
    tree = ast.parse((PLUGIN / path).read_text(encoding="utf-8"))
    nodes = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in names]
    for node in nodes:
        node.decorator_list = []
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(path), "exec"), scope)
    return scope


def test_poke_cooldown_and_group_limit():
    clock = NS(monotonic=lambda: 100)
    bot = NS(self_id="1", get_group_member_info=AsyncMock(), call_api=AsyncMock())
    scope = load_functions("poke_service.py", {"poke_member", "recently_poked"}, {
        "time": clock, "_outbound": {}, "_group_outbound": {},
        "get_bots": lambda: {"1": bot},
        "get_config": lambda: NS(codex_chat_enable=True, allowed_groups_list=[10]),
    })
    async def run():
        poke = scope["poke_member"]
        assert not await poke(bot, 11, 2)
        assert not await poke(bot, 10, 1)
        assert await poke(bot, 10, 2)
        assert scope["recently_poked"](10, 2)
        assert not await poke(bot, 10, 2)
        assert not await poke(bot, 10, 3)
        clock.monotonic = lambda: 111
        assert await poke(bot, 10, 3)
        assert not await poke(bot, 10, 2)
        clock.monotonic = lambda: 161
        assert await poke(bot, 10, 2)
        assert bot.call_api.await_count == 3
        bot.call_api.assert_awaited_with("group_poke", group_id=10, user_id=2)
    asyncio.run(run())


@pytest.mark.parametrize("sent,expected", [(True, "success"), (False, "failure")])
def test_poke_tool_result(sent, expected):
    poke = AsyncMock(return_value=sent)
    scope = load_functions("maibot_core/maisaka/builtin_tool/poke.py", {"handle_tool"}, {
        "get_bots": lambda: {"1": object()}, "poke_member": poke,
    })
    ctx = NS(runtime=NS(chat_stream=NS(platform="onebot.v11", group_id="10")),
             build_success_result=lambda *args: "success", build_failure_result=lambda *args: "failure")
    invocation = NS(tool_name="poke", arguments={"user_id": "2"})
    assert asyncio.run(scope["handle_tool"](ctx, invocation)) == expected
    assert poke.await_count == 1


@pytest.mark.parametrize("status,cancelled,started,valid,expected", [
    ("pending", False, False, True, 1),
    ("sent", False, False, True, 0),
    ("pending", True, False, True, 0),
    ("pending", False, True, True, 0),
    ("pending", False, False, False, 0),
])
def test_image_notice(tmp_path, status, cancelled, started, valid, expected):
    # Replace local imports with injected doubles; no provider or QQ network.
    tree = ast.parse((PLUGIN / "image_generation.py").read_text(encoding="utf-8"))
    node = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "_notify_image_accepted")
    node.body = [n for n in node.body if not isinstance(n, ast.ImportFrom)]
    sender = AsyncMock()
    generate = AsyncMock(return_value=NS(ok=valid, text="已经开始准备啦"))
    scope = dict(asyncio=asyncio, generate_text=generate,
                 global_config=NS(personality=NS(personality="角色", reply_style="自然")),
                 get_mood_prompt=lambda: "开心", invalid_output_reason=lambda _: None,
                 image_task_cancelled=lambda *a: cancelled, image_task_user_id=lambda _: "2",
                 get_image_job_status=lambda *a: {"status": status}, _ROOT=tmp_path,
                 send_service=NS(_send_to_target_with_message=sender),
                 MessageSequence=lambda x: x, TextComponent=lambda x: x, logger=Mock())
    if started:
        (tmp_path / "job").mkdir()
        (tmp_path / "job" / "send_started.json").touch()
    exec(compile(ast.Module(body=[node], type_ignores=[]), "<notice>", "exec"), scope)
    message = NS(message_id="original")
    asyncio.run(scope["_notify_image_accepted"]("job", "draw", "group", message))
    assert sender.await_count == expected
    if expected:
        assert sender.call_args.kwargs["reply_message"] is message
        assert sender.call_args.kwargs["set_reply"] is True
        assert sender.call_args.kwargs["processed_plain_text"] == "已经开始准备啦"
