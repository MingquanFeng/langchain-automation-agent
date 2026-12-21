"""Phase 8.2：视觉模型图片附件注入与非视觉模型 OCR 引导测试。"""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

from langchain_core.messages import HumanMessage, SystemMessage

from agent.config import ModelConfig
from agent.context import AgentContext
from agent.middleware.custom import ContextInjectionMiddleware


def test_supports_vision_effective_override_and_heuristic():
    assert ModelConfig(model="gpt-4o", supports_vision=None).supports_vision_effective() is True
    assert ModelConfig(model="deepseek-chat", supports_vision=None).supports_vision_effective() is False
    assert ModelConfig(model="deepseek-chat", supports_vision=True).supports_vision_effective() is True
    assert ModelConfig(model="gpt-4o", supports_vision=False).supports_vision_effective() is False


def _make_request(ctx: AgentContext, user_text: str):
    orig = HumanMessage(content=user_text, id="h1")

    class _FakeRequest:
        def __init__(self, messages, system_message):
            self.messages = messages
            self.system_message = system_message
            self.tools = []
            self.runtime = SimpleNamespace(context=ctx, store=None)

        def override(self, **kwargs):
            return SimpleNamespace(**kwargs)

    return orig, _FakeRequest([orig], SystemMessage(content="sys"))


def test_vision_model_injects_temporary_image_url_without_mutating_state(tmp_path, monkeypatch):
    import agent.config as cfg_mod

    uploads = tmp_path / ".axu" / "uploads"
    uploads.mkdir(parents=True)
    img = uploads / "demo.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\nfake")

    monkeypatch.setattr(cfg_mod, "MODEL", replace(cfg_mod.MODEL, supports_vision=True))

    ctx = AgentContext(
        task_name="看图", trigger="api", workspace=str(tmp_path),
        attachments=[".axu/uploads/demo.png"],
    )
    orig, req = _make_request(ctx, "图里是什么")
    captured = {}

    def handler(new_req):
        captured["req"] = new_req
        return "ok"

    ContextInjectionMiddleware().wrap_model_call(req, handler)
    sent_msgs = captured["req"].messages
    # 原消息（持久化至 Checkpointer）保持纯文本，不含 base64
    assert isinstance(orig.content, str)
    assert "base64" not in orig.content
    # 发送给视觉模型的临时副本含 image_url
    sent_human = next(m for m in sent_msgs if isinstance(m, HumanMessage))
    assert isinstance(sent_human.content, list)
    assert any(
        isinstance(block, dict)
        and block.get("type") == "image_url"
        and block["image_url"]["url"].startswith("data:image/png;base64,")
        for block in sent_human.content
    )


def test_non_vision_model_prompts_ocr_document(tmp_path, monkeypatch):
    import agent.config as cfg_mod

    uploads = tmp_path / ".axu" / "uploads"
    uploads.mkdir(parents=True)
    (uploads / "scan.png").write_bytes(b"\x89PNG\r\n\x1a\nfake")

    monkeypatch.setattr(cfg_mod, "MODEL", replace(cfg_mod.MODEL, supports_vision=False))

    ctx = AgentContext(
        task_name="看图", trigger="api", workspace=str(tmp_path),
        attachments=[".axu/uploads/scan.png"],
    )
    orig, req = _make_request(ctx, "识别图中文字")
    captured = {}

    def handler(new_req):
        captured["req"] = new_req
        return "ok"

    ContextInjectionMiddleware().wrap_model_call(req, handler)
    hint_msg = next(m for m in captured["req"].messages if getattr(m, "name", None) == "context_hint")
    hint_text = str(hint_msg.content)
    assert "ocr_document" in hint_text
    assert ".axu/uploads/scan.png" in hint_text
    assert isinstance(orig.content, str)
