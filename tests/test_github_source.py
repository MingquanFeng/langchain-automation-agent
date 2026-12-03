"""公开源码读取的输入边界、版本链接和响应大小限制。"""

import httpx

from agent.tools import github_source as source_module


def test_invalid_source_reference_never_connects(monkeypatch):
    def fail(*_args, **_kwargs):
        raise AssertionError("无效参数不应联网")

    monkeypatch.setattr(source_module.httpx, "Client", fail)
    tool = source_module.github_source
    assert "owner/repo" in tool.invoke({"repo_name": "https://github.com/a/b", "ref": "v1", "path": "a.py"})
    assert "tag" in tool.invoke({"repo_name": "a/b", "ref": "../main", "path": "a.py"})
    assert "path" in tool.invoke({"repo_name": "a/b", "ref": "v1", "path": "../secret"})
    assert "max_lines" in tool.invoke({"repo_name": "a/b", "ref": "v1", "path": "a.py", "max_lines": 121})


def test_source_reader_returns_numbered_lines_and_exact_tag_link(monkeypatch):
    requested = []
    real_client = httpx.Client

    def handle(request):
        requested.append(str(request.url))
        return httpx.Response(200, text="first\nsecond\nthird\n")

    monkeypatch.setattr(source_module.httpx, "Client", lambda **kwargs: real_client(
        transport=httpx.MockTransport(handle), **kwargs,
    ))
    result = source_module.github_source.invoke({
        "repo_name": "modelcontextprotocol/python-sdk", "ref": "v1.30.0",
        "path": "src/mcp/client/session.py", "start_line": 2, "max_lines": 2,
    })
    assert requested == ["https://raw.githubusercontent.com/modelcontextprotocol/python-sdk/v1.30.0/src/mcp/client/session.py"]
    assert "blob/v1.30.0/src/mcp/client/session.py#L2" in result
    assert "2: second\n3: third" in result
    assert "1: first" not in result


def test_large_source_is_rejected_without_returning_content(monkeypatch):
    real_client = httpx.Client
    marker = "PRIVATE_MARKER"

    monkeypatch.setattr(source_module.httpx, "Client", lambda **kwargs: real_client(
        transport=httpx.MockTransport(lambda _request: httpx.Response(200, text="a" * 256_001 + marker)),
        **kwargs,
    ))
    result = source_module.github_source.invoke({"repo_name": "a/b", "ref": "v1", "path": "large.py"})
    assert "超过 256000" in result
    assert marker not in result
