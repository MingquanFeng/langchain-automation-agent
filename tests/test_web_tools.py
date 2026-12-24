"""通用网络检索与网页抓取工具（web_search / fetch_web_page）专项测试。"""

from __future__ import annotations

from pathlib import Path
import socket
import sys

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agent.tools import web as web_mod
from agent.tools.risk import TOOL_RISK_LEVELS, decide_tool_permission


def test_web_tools_registered_as_external_read() -> None:
    assert TOOL_RISK_LEVELS["web_search"] == "external_read"
    assert TOOL_RISK_LEVELS["fetch_web_page"] == "external_read"
    assert decide_tool_permission("web_search", allow_write=True) == "require_approval"
    assert decide_tool_permission("fetch_web_page", allow_write=True) == "require_approval"


def test_web_search_parses_duckduckgo_html_results(monkeypatch) -> None:
    html_body = """
    <html><body>
      <div class="result">
        <a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Fdocs">Example Docs</a>
        <a class="result__snippet">Official documentation for Example.</a>
      </div>
      <div class="result">
        <a class="result__a" href="https://example.org/guide">Guide Page</a>
        <span class="result__snippet">Step by step guide.</span>
      </div>
    </body></html>
    """
    real_client = httpx.Client
    monkeypatch.setattr(
        web_mod.httpx,
        "Client",
        lambda **kwargs: real_client(
            transport=httpx.MockTransport(lambda _req: httpx.Response(200, text=html_body)),
            **kwargs,
        ),
    )

    out = web_mod.web_search.invoke({"query": "example docs", "max_results": 2})
    assert "Example Docs" in out
    assert "https://example.com/docs" in out
    assert "Official documentation for Example." in out
    assert "https://example.org/guide" in out


def test_fetch_web_page_blocks_ssrf_and_extracts_html_text(monkeypatch) -> None:
    # 1. 拦截本地与私有 IP
    assert "禁止访问" in web_mod.fetch_web_page.invoke({"url": "http://127.0.0.1:8080/secret"})
    assert "禁止访问" in web_mod.fetch_web_page.invoke({"url": "http://10.0.0.1/admin"})
    assert "禁止访问" in web_mod.fetch_web_page.invoke({"url": "http://localhost/health"})
    assert "仅支持 http://" in web_mod.fetch_web_page.invoke({"url": "file:///etc/passwd"})

    # 2. 拦截 DNS 解析到内网 IP 的域名
    monkeypatch.setattr(
        web_mod.socket,
        "getaddrinfo",
        lambda *_args, **_kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.1.10", 0))],
    )
    assert "已拦截" in web_mod.fetch_web_page.invoke({"url": "https://rebind.example.com/"})

    # 3. 公网 IP 解析放行并提取 HTML 正文，忽略 script/style
    monkeypatch.setattr(
        web_mod.socket,
        "getaddrinfo",
        lambda *_args, **_kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))],
    )
    page_html = (
        "<html><head><title>Axu Page</title><style>body{color:red}</style></head>"
        "<body><script>secret()</script><h1>Hello World</h1><p>Content line.</p></body></html>"
    )
    real_client = httpx.Client
    monkeypatch.setattr(
        web_mod.httpx,
        "Client",
        lambda **kwargs: real_client(
            transport=httpx.MockTransport(
                lambda _req: httpx.Response(200, text=page_html, headers={"content-type": "text/html; charset=utf-8"})
            ),
            **kwargs,
        ),
    )
    out = web_mod.fetch_web_page.invoke({"url": "https://example.com/article", "max_chars": 1000})
    assert "标题：Axu Page" in out
    assert "Hello World" in out
    assert "Content line." in out
    assert "secret()" not in out
    assert "color:red" not in out


def test_web_search_falls_back_to_bing_on_http_202(monkeypatch) -> None:
    from agent.tools import web as web_mod

    bing_html = (
        '<html><body><ol id="b_results">'
        '<li class="b_algo"><h2><a href="https://weather.example.com/beijing">北京今日天气预报</a></h2>'
        '<div class="b_caption"><p class="b_lineclamp2">北京今天晴，最高气温 8 度。</p></div></li>'
        '</ol></body></html>'
    )
    real_client = httpx.Client

    def handler(req: httpx.Request) -> httpx.Response:
        if "duckduckgo.com" in str(req.url):
            return httpx.Response(202, text="<html>challenge</html>")
        return httpx.Response(200, text=bing_html, headers={"content-type": "text/html; charset=utf-8"})

    monkeypatch.delenv("AXU_WEB_SEARCH_URL", raising=False)
    monkeypatch.setattr(
        web_mod.httpx,
        "Client",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )
    out = web_mod.web_search.invoke({"query": "北京天气", "max_results": 3})
    assert "北京今日天气预报" in out
    assert "https://weather.example.com/beijing" in out
    assert "北京今天晴" in out


def test_validate_public_url_allows_fake_ip_for_domains_only(monkeypatch) -> None:
    from agent.tools import web as web_mod

    # 直接传入 198.18.0.1 IP 字面量仍拦截
    ok_url, err = web_mod._validate_public_url("https://198.18.0.1/test")
    assert ok_url is None and "禁止访问" in err

    # 公网域名解析到 Fake-IP（198.18.0.42）应放行，解析到内网 10.0.0.1 仍拦截
    monkeypatch.setattr(
        web_mod.socket,
        "getaddrinfo",
        lambda host, *args, **kwargs: [(2, 1, 6, "", ("198.18.0.42", 0))]
        if host == "proxy-domain.example.com"
        else [(2, 1, 6, "", ("10.0.0.1", 0))],
    )
    ok_url, err = web_mod._validate_public_url("https://proxy-domain.example.com/today")
    assert ok_url == "https://proxy-domain.example.com/today" and err == ""

    bad_url, err = web_mod._validate_public_url("https://internal.example.com/admin")
    assert bad_url is None and "已拦截" in err


def test_p6_web_tools_keep_loopback_block_and_acceptance_tool_requires_approval() -> None:
    """P6：新增受控本地验收工具不得放开 fetch_web_page 的回环拦截，且自身必须逐次审批。"""
    from agent.tools.risk import ALWAYS_PER_CALL_APPROVAL_TOOLS, supports_session_approval

    for local_url in (
        "http://127.0.0.1:8000/runs",
        "http://localhost:8000/events",
        "http://[::1]:8000/health",
    ):
        assert "禁止访问" in web_mod.fetch_web_page.invoke({"url": local_url})

    assert TOOL_RISK_LEVELS["run_local_acceptance"] == "workspace_command"
    assert "run_local_acceptance" in ALWAYS_PER_CALL_APPROVAL_TOOLS
    assert supports_session_approval("run_local_acceptance") is False
    assert decide_tool_permission("run_local_acceptance", allow_write=True) == "require_approval"
    assert decide_tool_permission("run_local_acceptance", allow_write=True, has_plan_authorization=True) == "require_approval"


def test_fetch_web_page_distinguishes_timeout_and_connect_errors(monkeypatch) -> None:
    monkeypatch.setattr(
        web_mod.socket,
        "getaddrinfo",
        lambda *_args, **_kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))],
    )
    real_client = httpx.Client

    def timeout_handler(_req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out")

    monkeypatch.setattr(
        web_mod.httpx,
        "Client",
        lambda **kwargs: real_client(transport=httpx.MockTransport(timeout_handler), **kwargs),
    )
    assert "超时" in web_mod.fetch_web_page.invoke({"url": "https://example.com/slow"})

    def connect_handler(_req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr(
        web_mod.httpx,
        "Client",
        lambda **kwargs: real_client(transport=httpx.MockTransport(connect_handler), **kwargs),
    )
    out = web_mod.fetch_web_page.invoke({"url": "https://example.com/down"})
    assert "无法建立连接" in out and "请勿反复重试" in out


def test_fetch_web_page_safe_redirects_and_blocks_ssrf_redirect(monkeypatch) -> None:
    monkeypatch.setattr(
        web_mod.socket,
        "getaddrinfo",
        lambda host, *_args, **_kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))],
    )
    real_client = httpx.Client

    def ok_redirect(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/old":
            return httpx.Response(302, headers={"location": "/new"})
        return httpx.Response(200, text="<html><title>New</title><body><p>Final body</p></body></html>", headers={"content-type": "text/html"})

    monkeypatch.setattr(
        web_mod.httpx,
        "Client",
        lambda **kwargs: real_client(transport=httpx.MockTransport(ok_redirect), **kwargs),
    )
    out = web_mod.fetch_web_page.invoke({"url": "https://example.com/old"})
    assert "来源：https://example.com/new" in out and "Final body" in out

    def ssrf_redirect(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "http://127.0.0.1:8080/secret"})

    monkeypatch.setattr(
        web_mod.httpx,
        "Client",
        lambda **kwargs: real_client(transport=httpx.MockTransport(ssrf_redirect), **kwargs),
    )
    assert "禁止访问" in web_mod.fetch_web_page.invoke({"url": "https://example.com/bounce"})

    def loop_redirect(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "https://example.com/loop"})

    monkeypatch.setattr(
        web_mod.httpx,
        "Client",
        lambda **kwargs: real_client(transport=httpx.MockTransport(loop_redirect), **kwargs),
    )
    assert "超过上限" in web_mod.fetch_web_page.invoke({"url": "https://example.com/loop"})


def test_fetch_web_page_render_js_route_ssrf_and_challenge(monkeypatch) -> None:
    import types

    monkeypatch.setattr(
        web_mod.socket,
        "getaddrinfo",
        lambda *_args, **_kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))],
    )

    route_actions: list[tuple[str, str]] = []
    state = {"title": "SPA App", "body": "Rendered dynamic content", "html": "<div>Rendered dynamic content</div>"}

    class FakeRoute:
        def __init__(self, url: str, resource_type: str = "xhr") -> None:
            self.request = types.SimpleNamespace(url=url, resource_type=resource_type)

        def abort(self) -> None:
            route_actions.append(("abort", self.request.url))

        def continue_(self) -> None:
            route_actions.append(("continue", self.request.url))

    class FakePage:
        url = "https://example.com/spa"

        def set_default_timeout(self, _ms: int) -> None:
            return None

        def route(self, _pattern: str, handler) -> None:
            handler(FakeRoute("https://example.com/api/data", "xhr"))
            handler(FakeRoute("https://example.com/logo.png", "image"))
            handler(FakeRoute("http://127.0.0.1:8080/internal", "xhr"))

        def goto(self, _url: str, **_kwargs):
            return types.SimpleNamespace(status=200)

        def wait_for_load_state(self, _state: str, **_kwargs) -> None:
            return None

        def title(self) -> str:
            return state["title"]

        def inner_text(self, _sel: str) -> str:
            return state["body"]

        def content(self) -> str:
            return state["html"]

    class FakeContext:
        def new_page(self) -> FakePage:
            return FakePage()

        def close(self) -> None:
            return None

    class FakeBrowser:
        def new_context(self, **_kwargs) -> FakeContext:
            return FakeContext()

        def close(self) -> None:
            return None

    class FakePlaywrightCM:
        def __enter__(self):
            return types.SimpleNamespace(chromium=types.SimpleNamespace(launch=lambda **_kw: FakeBrowser()))

        def __exit__(self, *_args):
            return False

    import playwright.sync_api as pw_sync

    monkeypatch.setattr(pw_sync, "sync_playwright", lambda: FakePlaywrightCM())

    out = web_mod.fetch_web_page.invoke({"url": "https://example.com/spa", "render_js": True})
    assert "来源：https://example.com/spa（JS 渲染）" in out
    assert "标题：SPA App" in out
    assert "Rendered dynamic content" in out
    assert ("continue", "https://example.com/api/data") in route_actions
    assert ("abort", "https://example.com/logo.png") in route_actions
    assert ("abort", "http://127.0.0.1:8080/internal") in route_actions

    state["title"] = "Just a moment..."
    state["body"] = "Verify you are human"
    state["html"] = '<div class="cf-turnstile">Verify you are human</div>'
    blocked = web_mod.fetch_web_page.invoke({"url": "https://example.com/spa", "render_js": True})
    assert "人机验证或反爬挑战拦截" in blocked
