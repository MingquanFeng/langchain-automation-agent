"""DeepWiki MCP 的输入限制、固定工具选择和真实返回格式。"""

import asyncio
from types import SimpleNamespace

from agent.tools import deepwiki as deepwiki_module


def test_invalid_repo_does_not_connect(monkeypatch):
    def fail(*_args, **_kwargs):
        raise AssertionError("无效输入不应建立网络连接")

    monkeypatch.setattr(deepwiki_module, "streamable_http_client", fail)
    assert "owner/repo" in deepwiki_module.deepwiki_structure.invoke({"repo_name": "https://github.com/a/b"})
    assert "owner/repo" in deepwiki_module.deepwiki_structure.invoke({"repo_name": "a/../b"})
    assert "500" in deepwiki_module.deepwiki_question.invoke({"repo_name": "a/b", "question": "x" * 501})


def test_fixed_remote_tool_and_text_limit(monkeypatch):
    calls = []

    class FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def initialize(self):
            return None

        async def call_tool(self, name, args):
            calls.append((name, args))
            return SimpleNamespace(isError=False, content=[SimpleNamespace(text="a" * 17_000)])

    class FakeStream:
        async def __aenter__(self):
            return None, None, None

        async def __aexit__(self, *_args):
            return None

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

    monkeypatch.setattr(deepwiki_module.httpx, "AsyncClient", lambda **_kwargs: FakeClient())
    monkeypatch.setattr(deepwiki_module, "streamable_http_client", lambda *_args, **_kwargs: FakeStream())
    monkeypatch.setattr(deepwiki_module, "ClientSession", lambda *_args: FakeSession())
    output = asyncio.run(deepwiki_module._call_deepwiki("ask_wiki_question", "a/b", "架构？"))
    assert calls == [("ask_wiki_question", {"repoName": "a/b", "question": "架构？"})]
    assert len(output) < 16_100
    assert output.endswith("[后续内容已截断]")
