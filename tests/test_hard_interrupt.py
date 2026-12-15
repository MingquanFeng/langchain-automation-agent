"""同步模型与工具调用硬中断回归测试。"""

from __future__ import annotations

import asyncio
from pathlib import Path
import socket
import sys
import threading
import time

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langgraph.checkpoint.memory import InMemorySaver

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agent.context import AgentContext, TaskCancelledError, run_context_scope
from agent.graph import build_agent
from agent.http_abort import CancellableHTTPTransport, build_cancellable_http_client
from agent.tools import ocr as ocr_mod
from agent.tools.mcp_tool import _run_cancellable_coro
from runtime.runs import RunManager


def _start_stalled_http_server(*, send_headers: bool = False) -> tuple[socket.socket, int, list[socket.socket]]:
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    port = srv.getsockname()[1]
    conns: list[socket.socket] = []

    def serve() -> None:
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                break
            conns.append(conn)
            try:
                conn.recv(4096)
                if send_headers:
                    conn.sendall(
                        b"HTTP/1.1 200 OK\r\n"
                        b"Content-Type: text/plain\r\n"
                        b"Transfer-Encoding: chunked\r\n\r\n"
                        b"5\r\nhello\r\n"
                    )
                time.sleep(10)
            except OSError:
                pass
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

    threading.Thread(target=serve, daemon=True).start()
    return srv, port, conns


def test_cancellable_http_aborts_stalled_ttft() -> None:
    srv, port, _ = _start_stalled_http_server(send_headers=False)
    ctx = AgentContext(task_name="ttft-abort", cancel_event=threading.Event())
    threading.Timer(0.1, ctx.abort_active).start()
    started = time.perf_counter()
    try:
        with run_context_scope(ctx):
            with build_cancellable_http_client(timeout=10.0) as client:
                with pytest.raises(TaskCancelledError):
                    client.get(f"http://127.0.0.1:{port}/v1/chat/completions")
        assert time.perf_counter() - started < 1.5
    finally:
        ctx.close()
        srv.close()


def test_cancellable_http_aborts_stalled_stream_body() -> None:
    srv, port, _ = _start_stalled_http_server(send_headers=True)
    ctx = AgentContext(task_name="stream-abort", cancel_event=threading.Event())
    threading.Timer(0.15, ctx.abort_active).start()
    started = time.perf_counter()
    try:
        with run_context_scope(ctx):
            with build_cancellable_http_client(timeout=10.0) as client:
                with pytest.raises(TaskCancelledError):
                    with client.stream("GET", f"http://127.0.0.1:{port}/stream") as resp:
                        list(resp.iter_bytes())
        assert time.perf_counter() - started < 1.5
    finally:
        ctx.close()
        srv.close()


def test_cancellable_http_isolates_concurrent_runs() -> None:
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    port = srv.getsockname()[1]

    def serve() -> None:
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                break

            def handle(c: socket.socket) -> None:
                try:
                    req = c.recv(4096)
                    if b"/fast" in req:
                        time.sleep(0.25)
                        c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
                    else:
                        time.sleep(10)
                except OSError:
                    pass
                finally:
                    try:
                        c.close()
                    except OSError:
                        pass

            threading.Thread(target=handle, args=(conn,), daemon=True).start()

    threading.Thread(target=serve, daemon=True).start()

    transport = CancellableHTTPTransport()
    ctx_a = AgentContext(task_name="run-a", cancel_event=threading.Event())
    ctx_b = AgentContext(task_name="run-b", cancel_event=threading.Event())
    results: dict[str, object] = {}

    def run_a() -> None:
        try:
            with run_context_scope(ctx_a):
                import httpx

                with httpx.Client(transport=transport, timeout=10.0) as client:
                    client.get(f"http://127.0.0.1:{port}/slow")
        except Exception as exc:
            results["a"] = exc
        finally:
            ctx_a.close()

    def run_b() -> None:
        try:
            with run_context_scope(ctx_b):
                import httpx

                with httpx.Client(transport=transport, timeout=10.0) as client:
                    resp = client.get(f"http://127.0.0.1:{port}/fast")
                    results["b"] = resp.text
        except Exception as exc:
            results["b"] = exc
        finally:
            ctx_b.close()

    try:
        ta = threading.Thread(target=run_a)
        tb = threading.Thread(target=run_b)
        ta.start()
        tb.start()
        time.sleep(0.1)
        ctx_a.abort_active()
        ta.join(timeout=2)
        tb.join(timeout=2)
        assert isinstance(results.get("a"), TaskCancelledError)
        assert results.get("b") == "ok"
    finally:
        transport.close()
        srv.close()


class _StallingHttpChatModel(BaseChatModel):
    url: str

    @property
    def _llm_type(self) -> str:
        return "stalling-http"

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        with build_cancellable_http_client(timeout=10.0) as client:
            client.get(self.url)
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content="unreachable"))])


def test_run_manager_cancel_hard_interrupts_sync_model_call() -> None:
    srv, port, _ = _start_stalled_http_server(send_headers=False)

    async def scenario() -> None:
        mgr = RunManager()
        queue = asyncio.Queue(maxsize=32)
        loop = asyncio.get_running_loop()
        agent = build_agent(
            model=_StallingHttpChatModel(url=f"http://127.0.0.1:{port}/chat"),
            checkpointer=InMemorySaver(),
        )
        ctx = AgentContext(task_name="hard-cancel", trigger="api", allow_write=False)
        handle = mgr.start(
            owner="conn-1",
            instruction="hello",
            task_name="hard-cancel",
            thread_id="hard-cancel-thread",
            agent=agent,
            queue=queue,
            loop=loop,
            ctx=ctx,
        )
        await asyncio.sleep(0.12)
        started = time.perf_counter()
        assert mgr.cancel(handle.run_id) is True

        events = []
        while True:
            event = await asyncio.wait_for(queue.get(), timeout=2.0)
            events.append(event)
            if event.type in ("run.end", "run.cancelled", "run.error"):
                break
        assert events[-1].type == "run.cancelled"
        assert time.perf_counter() - started < 1.5
        await asyncio.wait_for(handle.task, timeout=2.0)

    try:
        asyncio.run(scenario())
    finally:
        srv.close()


def test_mcp_coro_aborts_immediately_on_cancel() -> None:
    ctx = AgentContext(task_name="mcp-abort", cancel_event=threading.Event())
    threading.Timer(0.1, ctx.abort_active).start()
    started = time.perf_counter()
    try:
        with run_context_scope(ctx):
            with pytest.raises(TaskCancelledError):
                _run_cancellable_coro(asyncio.sleep(10))
        assert time.perf_counter() - started < 1.0
    finally:
        ctx.close()


def test_ocr_subprocess_aborts_immediately_on_cancel(monkeypatch, tmp_path: Path) -> None:
    target = tmp_path / "sample.png"
    target.write_bytes(b"png")
    monkeypatch.setattr(ocr_mod, "is_ocr_supported", lambda: True)
    monkeypatch.setattr(ocr_mod, "is_os_sandbox_supported", lambda: False)
    monkeypatch.setattr(ocr_mod, "_SWIFT_BIN", sys.executable)
    monkeypatch.setattr(ocr_mod, "_SWIFT_OCR_SCRIPT", "import time\ntime.sleep(10)\n")

    ctx = AgentContext(task_name="ocr-abort", cancel_event=threading.Event())
    threading.Timer(0.12, ctx.abort_active).start()
    started = time.perf_counter()
    try:
        with run_context_scope(ctx):
            with pytest.raises(TaskCancelledError):
                ocr_mod.run_local_ocr(target)
        assert time.perf_counter() - started < 1.5
    finally:
        ctx.close()


def test_p64_acceptance_local_service_aborts_immediately_on_cancel(tmp_path: Path) -> None:
    """P6.4：取消信号触发时立即终止受控本地验收服务并释放回环端口。"""
    from agent.acceptance_runner import AcceptanceCleanupStatus, AcceptanceInstanceSpec, managed_local_service

    project = tmp_path / "svc"
    project.mkdir()
    (project / "main.py").write_text(
        "from fastapi import FastAPI\napp = FastAPI()\n@app.get('/ping')\ndef ping():\n    return {'ok': True}\n",
        encoding="utf-8",
    )
    ctx = AgentContext(task_name="p64-abort", cancel_event=threading.Event())
    cleanup = AcceptanceCleanupStatus()
    spec = AcceptanceInstanceSpec(project_root=project, mode="python_api", startup_timeout_seconds=10.0)
    started = time.perf_counter()
    try:
        with pytest.raises(TaskCancelledError):
            with managed_local_service(spec, seed_rows=None, context=ctx, cleanup_out=cleanup) as (_client, _url, _id):
                threading.Timer(0.1, ctx.abort_active).start()
                for _ in range(50):
                    from agent.context import check_cancelled

                    check_cancelled(ctx)
                    time.sleep(0.05)
        assert time.perf_counter() - started < 3.0
        assert cleanup.process_exited is True
        assert cleanup.port_released is True
        assert cleanup.cleanup_complete is True
    finally:
        ctx.close()


def test_p8_4_desktop_cleanup_incomplete_blocks_pass():
    from agent.desktop_acceptance import DesktopCleanupStatus

    c = DesktopCleanupStatus(host_exited=True, sidecar_exited=False, port_released=True, production_untouched=True)
    assert c.cleanup_complete is False
