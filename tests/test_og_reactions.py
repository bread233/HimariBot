"""OG 链接解析的 QQ reaction 状态与 HTTP 回归测试。"""
import ast
import asyncio
import re
from pathlib import Path
import ipaddress
import socket
from urllib.parse import urljoin, urlsplit
from types import SimpleNamespace
from typing import Any, Dict, Optional

import pytest


OG = Path(__file__).resolve().parents[1] / "src/plugins/nonebot_plugin_og"


def _functions(path, *names):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    nodes = [node for node in tree.body if isinstance(node, ast.AsyncFunctionDef | ast.FunctionDef | ast.ClassDef)
             and node.name in names]
    for node in nodes:
        node.decorator_list = []
    return ast.fix_missing_locations(ast.Module(body=nodes, type_ignores=[]))


def _url_extractor():
    scope = {"re": re, "urlsplit": urlsplit, "Any": Any, "Optional": Optional}
    exec(compile(_functions(OG / "utils.py", "extract_og_url"), "<og_utils>", "exec"), scope)
    return scope["extract_og_url"]


def _handler(info=None, *, error=None, send_failures=0, reaction_failure=False, unsafe_image=False):
    events = []
    warnings = []
    extract = _url_extractor()

    async def get_info(_message):
        events.append("fetch")
        if error:
            raise error
        return info

    async def fetch_image(url):
        events.append(("fetch_image", url))
        if unsafe_image:
            raise ValueError("unsafe image")
        return b"IMG"

    async def react(emoji, *, message_id):
        events.append(("reaction", emoji, message_id))
        if reaction_failure:
            raise RuntimeError("reaction unsupported")

    class Logger:
        def opt(self, **_kwargs):
            return self

        def warning(self, *args):
            warnings.append(args)

    class Bot:
        async def send(self, _event, *, message):
            events.append(("send", message))
            if sum(1 for item in events if isinstance(item, tuple) and item[0] == "send") <= send_failures:
                raise RuntimeError("send failed")

    scope = {
        "MessageEvent": object, "Bot": object,
        "extract_og_url": extract, "get_og_info": get_info,
        "fetch_og_image": fetch_image,
        "uniseg": SimpleNamespace(message_reaction=react, get_message_id=lambda event: event.message_id),
        "logger": Logger(),
        "MessageSegment": SimpleNamespace(image=lambda url: f"[image:{url}]"),
    }
    exec(compile(_functions(OG / "__init__.py", "_react", "get_og"), "<og>", "exec"), scope)
    return scope["get_og"], Bot(), events, warnings


def _run(handler, bot, message="https://store.steampowered.com/app/570/"):
    return asyncio.run(handler(bot, SimpleNamespace(message=message, message_id="msg-1")))


def _reactions(events):
    return [entry[1] for entry in events if isinstance(entry, tuple) and entry[0] == "reaction"]


def test_og_only_reacts_to_supported_links():
    handler, bot, events, _ = _handler({"title": "Dota"})
    _run(handler, bot, "普通聊天，没有链接")
    _run(handler, bot, "https://www.youtube.com/watch?v=abc")
    _run(handler, bot, "https://www.bilibili.com/video/BV123")
    _run(handler, bot, "https://github.com.evil.com/repo")
    assert events == []


@pytest.mark.parametrize("url", [
    "https://www.bilibili.com/video/BV123", "https://b23.tv/abc",
    "https://www.youtube.com/watch?v=abc", "https://v.douyin.com/abc",
    "https://x.com/user/status/123", "https://www.xiaohongshu.com/explore/abc",
    "https://example.org/", "https://multimedia.nt.qq.com.cn/download",
    "https://store.steampowered.com.evil.com/app/570/",
    "https://github.com.evil.com/", "https://github.com@evil.com/",
    "https://store.steampowered.com@evil.com/",
])
def test_og_domain_whitelist_rejects_other_hosts(url):
    assert _url_extractor()(url) is None


@pytest.mark.parametrize("host", [
    "store.steampowered.com", "steamcommunity.com", "github.com", "gist.github.com",
    "reuters.com", "www.bbc.com", "www3.nhk.or.jp", "www.nikkei.com",
    "news.google.com", "medium.com", "note.com", "wordpress.com",
    "myblog.wordpress.com", "blogspot.com", "myblog.blogspot.com",
    "dev.to", "qiita.com", "zenn.dev",
])
def test_og_domain_whitelist_accepts_supported_hosts(host):
    url = f"https://{host}/article"
    assert _url_extractor()(url) == url


def test_og_domain_whitelist_matches_after_other_url():
    extract = _url_extractor()
    assert extract("https://example.org/ https://store.steampowered.com/app/570/") == "https://store.steampowered.com/app/570/"
    assert extract("https://steamcommunity.com/sharedfiles/filedetails/?id=42") == "https://steamcommunity.com/sharedfiles/filedetails/?id=42"


def test_og_ignores_media_segment_internal_urls():
    image = SimpleNamespace(type="image", data={"url": "https://multimedia.nt.qq.com.cn/download?fileid=abc"})
    text = SimpleNamespace(type="text", data={"text": "https://store.steampowered.com/app/570/"})
    extract = _url_extractor()
    assert extract([image]) is None
    assert extract([image, SimpleNamespace(type="at", data={"qq": "123"})]) is None
    assert extract([image, text]) == "https://store.steampowered.com/app/570/"
    handler, bot, events, _ = _handler({"title": "Dota"})
    _run(handler, bot, [image])
    assert events == []


def test_og_success_reacts_after_preview_is_sent():
    handler, bot, events, _ = _handler({"title": "Dota", "description": "Game"})
    _run(handler, bot)
    assert events == [
        ("reaction", "424", "msg-1"),
        "fetch",
        ("send", "Dota\nGame"),
        ("reaction", "144", "msg-1"),
    ]


@pytest.mark.parametrize("info,error", [
    ({}, None), ({"url": "https://example.com"}, None),
    (None, RuntimeError("Steam blocked")),
])
def test_og_empty_or_failed_parse_marks_x(info, error):
    handler, bot, events, warnings = _handler(info, error=error)
    _run(handler, bot)
    assert _reactions(events) == ["424", "10060"]
    assert not any(isinstance(item, tuple) and item[0] == "send" for item in events)
    assert warnings


def test_og_image_send_failure_falls_back_to_text_and_marks_success():
    handler, bot, events, warnings = _handler(
        {"title": "Dota", "description": "Game", "image": "https://img.test/a.png"},
        send_failures=1,
    )
    _run(handler, bot)
    assert _reactions(events) == ["424", "144"]
    sent = [item[1] for item in events if isinstance(item, tuple) and item[0] == "send"]
    assert sent == ["[image:b'IMG']\nDota\nGame", "Dota\nGame"]
    assert warnings


def test_og_send_failure_marks_x_not_success():
    handler, bot, events, _ = _handler({"title": "Dota", "image": "img"}, send_failures=2)
    _run(handler, bot)
    assert _reactions(events) == ["424", "10060"]


def test_og_reaction_failure_does_not_interrupt_preview():
    handler, bot, events, warnings = _handler({"title": "Dota"}, reaction_failure=True)
    _run(handler, bot)
    assert _reactions(events) == ["424", "144"]
    assert any(isinstance(item, tuple) and item[0] == "send" for item in events)
    assert len(warnings) == 2


async def _validate_stub(url, calls):
    calls.append(f"validate:{url}")


def _url_validator(records=None):
    async def getaddrinfo(host, port, *, type):
        return [(None, None, None, None, (address, port))
                for address in (records or {}).get(host, ["93.184.215.14"])]
    scope = {
        "urlsplit": urlsplit, "ipaddress": ipaddress, "socket": socket,
        "asyncio": SimpleNamespace(get_running_loop=lambda: SimpleNamespace(getaddrinfo=getaddrinfo)),
    }
    exec(compile(_functions(OG / "utils.py", "validate_public_url"), "<og_url>", "exec"), scope)
    return scope["validate_public_url"]


@pytest.mark.parametrize("url", [
    "http://127.0.0.1/", "http://[::1]/", "http://10.0.0.2/",
    "http://169.254.169.254/latest/meta-data/", "http://192.168.1.2/",
    "http://0.0.0.0/", "http://8.8.8.8:8080/", "file:///etc/passwd",
    "http://user:password@example.org/", "http://[::ffff:127.0.0.1]/",
])
def test_og_rejects_local_reserved_or_unsafe_urls(url):
    with pytest.raises(ValueError):
        asyncio.run(_url_validator()(url))


def test_og_rejects_dns_private_and_mixed_answers():
    for answers in (["127.0.0.1"], ["93.184.215.14", "10.0.0.3"], []):
        with pytest.raises(ValueError):
            asyncio.run(_url_validator({"example.org": answers})("https://example.org/"))
    asyncio.run(_url_validator()("https://store.steampowered.com/app/570/"))


def test_og_unsafe_preview_image_is_not_forwarded_to_qq():
    handler, bot, events, _ = _handler(
        {"title": "Game", "image": "http://127.0.0.1/secret"},
        unsafe_image=True,
    )
    _run(handler, bot)
    assert _reactions(events) == ["424", "144"]
    assert [entry[1] for entry in events if isinstance(entry, tuple) and entry[0] == "send"] == [
        "Game\n未提供描述信息"
    ]


def _pinned_fetch(responses, dns_answers=None):
    """Exercise the real pinning code against a fake transport, without network access."""
    calls = []
    dns_answers = dns_answers or {"example.org": ["93.184.215.14"]}
    validate = _url_validator(dns_answers)

    async def vetted(url):
        calls.append(("dns", url))
        return await validate(url)

    class Connector:
        def __init__(self, *, resolver, use_dns_cache, force_close):
            assert use_dns_cache is False and force_close is True
            self.resolver = resolver

    class Response:
        def __init__(self, url, connector, data):
            self.url = url
            self.connector = connector
            self.status = data.get("status", 200)
            self.headers = data.get("headers", {})
            self.chunks = data.get("chunks", [b"<html></html>"])
            self.content = self

        async def __aenter__(self):
            host = urlsplit(self.url).hostname
            pinned = await self.connector.resolver.resolve(host, 443)
            calls.append(("dial", host, pinned[0]["host"]))
            return self

        async def __aexit__(self, *_):
            return False

        def raise_for_status(self):
            if self.status >= 400:
                raise ValueError("http error")

        async def iter_chunked(self, _size):
            for chunk in self.chunks:
                yield chunk

    class Session:
        def __init__(self, *, connector, timeout, trust_env):
            assert trust_env is False and timeout.total == 15
            self.connector = connector

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        def get(self, url, *, allow_redirects):
            assert allow_redirects is False
            calls.append(("get", url))
            return Response(url, self.connector, responses.pop(0))

    class Timeout:
        def __init__(self, *, total):
            self.total = total

    scope = {
        "urlsplit": urlsplit, "urljoin": urljoin, "socket": socket, "ipaddress": ipaddress,
        "aiohttp": SimpleNamespace(
            abc=SimpleNamespace(AbstractResolver=object),
            TCPConnector=Connector, ClientSession=Session, ClientTimeout=Timeout,
        ),
        "validate_public_url": vetted,
    }
    exec(compile(_functions(OG / "utils.py", "_PinnedResolver", "_fetch_public"),
                 "<og_fetch>", "exec"), scope)
    return scope["_fetch_public"], calls, dns_answers


def test_og_pins_connected_ip_even_if_dns_changes():
    url = "https://example.org/game"
    fetch, calls, dns = _pinned_fetch([{"chunks": [b"OG"]}])

    async def run():
        # DNS is changed after the safety lookup but before the connection.
        # The connector must still dial the previously vetted IP.
        original = fetch.__globals__["aiohttp"].ClientSession

        class RebindingSession(original):
            def get(self, url, *, allow_redirects):
                dns["example.org"] = ["127.0.0.1"]
                return super().get(url, allow_redirects=allow_redirects)

        fetch.__globals__["aiohttp"].ClientSession = RebindingSession
        return await fetch(url, 1024)

    assert asyncio.run(run()) == (b"OG", url, "")
    assert calls == [
        ("dns", url), ("get", url), ("dial", "example.org", "93.184.215.14")
    ]


def test_og_public_redirect_revalidates_and_pins_each_hop():
    first = "https://example.org/game"
    second = "https://cdn.example.org/preview"
    fetch, calls, _ = _pinned_fetch([
        {"status": 302, "headers": {"Location": second}},
        {"chunks": [b"OG"]},
    ], {"example.org": ["93.184.215.14"], "cdn.example.org": ["93.184.215.15"]})
    assert asyncio.run(fetch(first, 1024)) == (b"OG", second, "")
    assert calls == [
        ("dns", first), ("get", first), ("dial", "example.org", "93.184.215.14"),
        ("dns", second), ("get", second), ("dial", "cdn.example.org", "93.184.215.15"),
    ]


def test_og_private_redirect_is_blocked_before_second_connection():
    first = "https://example.org/game"
    fetch, calls, _ = _pinned_fetch([
        {"status": 302, "headers": {"Location": "http://127.0.0.1/admin"}},
    ])
    with pytest.raises(ValueError):
        asyncio.run(fetch(first, 1024))
    assert [call for call in calls if call[0] == "get"] == [("get", first)]


def test_og_limits_response_body_size():
    fetch, _, _ = _pinned_fetch([{"chunks": [b"x" * 1025]}])
    with pytest.raises(ValueError, match="过大"):
        asyncio.run(fetch("https://example.org/", 1024))


def test_og_resolver_rejects_different_hostname():
    fetch, _, _ = _pinned_fetch([{"chunks": [b"OK"]}])
    resolver = fetch.__globals__["_PinnedResolver"]("example.org", ipaddress.ip_address("93.184.215.14"))
    with pytest.raises(ValueError, match="不一致"):
        asyncio.run(resolver.resolve("internal.example.org", 443))


def test_og_pinned_resolver_is_accepted_by_real_aiohttp_connector():
    aiohttp = pytest.importorskip("aiohttp")
    scope = {"aiohttp": aiohttp, "socket": socket, "ipaddress": ipaddress}
    exec(compile(_functions(OG / "utils.py", "_PinnedResolver"), "<real_resolver>", "exec"), scope)

    async def verify():
        resolver = scope["_PinnedResolver"]("example.org", ipaddress.ip_address("93.184.215.14"))
        connector = aiohttp.TCPConnector(resolver=resolver, use_dns_cache=False, force_close=True)
        try:
            records = await connector._resolver.resolve("example.org", 443)
            assert records[0]["host"] == "93.184.215.14"
            assert connector._resolver is resolver
        finally:
            await connector.close()

    asyncio.run(verify())


def test_og_extracts_metadata_and_resolves_relative_image_after_redirect():
    extract = _url_extractor()
    assert extract("https://youtu.be/abc") is None
    assert extract("https://store.steampowered.com/app/570/") == "https://store.steampowered.com/app/570/"
    calls = []

    async def fetch(url, limit):
        calls.append((url, limit))
        return b"<html></html>", "https://cdn.example.org/game/page", "text/html"

    class Meta:
        def items(self):
            values = [("og:title", "Dota"), ("og:image", "../header.jpg")]
            return [SimpleNamespace(attr=lambda key, p=p, v=v: {
                "property": p, "content": v,
            }.get(key)) for p, v in values]

    scope = {
        "Any": Any, "Optional": Optional, "Dict": Dict,
        "pq": lambda _: lambda name: Meta(),
        "extract_og_url": extract, "_fetch_public": fetch, "urljoin": urljoin,
    }
    exec(compile(_functions(OG / "utils.py", "get_og_info"), "<og_utils>", "exec"), scope)
    url = "https://store.steampowered.com/app/570/"
    assert asyncio.run(scope["get_og_info"](url)) == {
        "title": "Dota", "image": "https://cdn.example.org/header.jpg",
    }
    assert calls == [(url, 1024 * 1024)]


@pytest.mark.parametrize("mime,content,valid", [
    ("image/png", b"\x89PNG\r\n\x1a\n" + b"0" * 32, True),
    ("image/jpeg", b"\xff\xd8\xff" + b"0" * 32, True),
    ("image/gif", b"GIF89a" + b"0" * 32, True),
    ("image/webp", b"RIFF\x10\x00\x00\x00WEBP" + b"0" * 32, True),
    ("text/html", b"<html>not an image</html>", False),
    ("image/png", b"<html>not a png</html>", False),
])
def test_og_preview_image_requires_real_image_bytes(mime, content, valid):
    calls = []

    async def fetch(url, limit):
        calls.append((url, limit))
        return content, url, mime

    scope = {"_fetch_public": fetch}
    exec(compile(_functions(OG / "utils.py", "fetch_og_image"), "<og_image>", "exec"), scope)
    url = "https://cdn.example.org/header.png"
    if valid:
        assert asyncio.run(scope["fetch_og_image"](url)) == content
    else:
        with pytest.raises(ValueError):
            asyncio.run(scope["fetch_og_image"](url))
    assert calls == [(url, 5 * 1024 * 1024)]


def test_og_sends_downloaded_image_bytes_not_remote_url():
    handler, bot, events, _ = _handler({"title": "Dota", "image": "https://cdn.example.org/header.png"})
    _run(handler, bot)
    sent = [item[1] for item in events if isinstance(item, tuple) and item[0] == "send"]
    assert sent == ["[image:b'IMG']\nDota\n未提供描述信息"]
    assert ("fetch_image", "https://cdn.example.org/header.png") in events
    assert _reactions(events) == ["424", "144"]
