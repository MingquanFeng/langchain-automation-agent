"""可硬中断的同步 HTTP 传输层。

在 `AgentContext` 激活期间，将同步 `httpx.Client` 请求桥接到绑定在当前
运行上下文的可取消异步传输（`httpx.AsyncHTTPTransport`），使取消信号能够
立即打断阻塞中的首包等待（TTFT）与流式读取，而不影响其他并发运行。
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
import threading

import httpx

from agent.context import (
    AgentContext,
    TaskCancelledError,
    TaskPausedError,
    check_cancelled,
    check_paused,
    get_current_context,
)


class _RunHttpState:
    """单次运行复用的异步 HTTP 传输与事件循环。"""

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        self.async_transport = httpx.AsyncHTTPTransport()
        self._closed = False
        self._lock = threading.Lock()

    def run_coro(self, ctx: AgentContext, coro):
        check_cancelled(ctx)
        check_paused(ctx)
        with self._lock:
            if self._closed or self.loop.is_closed():
                if ctx.pause_event is not None and ctx.pause_event.is_set() and not (
                    ctx.cancel_event is not None and ctx.cancel_event.is_set()
                ):
                    raise TaskPausedError(getattr(ctx, "pause_reason", "") or "任务已暂停")
                raise TaskCancelledError("任务已请求取消")
            task = self.loop.create_task(coro)

        def abort() -> None:
            if not self.loop.is_closed():
                try:
                    self.loop.call_soon_threadsafe(task.cancel)
                except RuntimeError:
                    pass

        unregister = ctx.register_abort(abort)
        try:
            return self.loop.run_until_complete(task)
        except asyncio.CancelledError as exc:
            if ctx.pause_event is not None and ctx.pause_event.is_set() and not (
                ctx.cancel_event is not None and ctx.cancel_event.is_set()
            ):
                raise TaskPausedError(getattr(ctx, "pause_reason", "") or "任务已暂停") from exc
            raise TaskCancelledError("任务已请求取消") from exc
        finally:
            unregister()

    def close_stream(self, stream: httpx.AsyncByteStream) -> None:
        if self._closed or self.loop.is_closed():
            return
        try:
            self.loop.run_until_complete(stream.aclose())
        except Exception:
            pass

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
        if not self.loop.is_closed():
            try:
                self.loop.run_until_complete(self.async_transport.aclose())
            except Exception:
                pass
            try:
                self.loop.close()
            except Exception:
                pass


class _CancellableSyncStream(httpx.SyncByteStream):
    """将异步响应流包装为可随时硬中断的同步字节流。"""

    def __init__(
        self,
        ctx: AgentContext,
        state: _RunHttpState,
        async_stream: httpx.AsyncByteStream,
    ) -> None:
        self._ctx = ctx
        self._state = state
        self._async_stream = async_stream
        self._aiter = async_stream.__aiter__()

    def __iter__(self) -> Iterator[bytes]:
        while True:
            try:
                yield self._state.run_coro(self._ctx, self._aiter.__anext__())
            except StopAsyncIteration:
                break

    def close(self) -> None:
        self._state.close_stream(self._async_stream)


class CancellableHTTPTransport(httpx.BaseTransport):
    """支持按 AgentContext 立即中止在途请求的同步 httpx Transport。"""

    def __init__(self) -> None:
        self._fallback = httpx.HTTPTransport()
        self._states: dict[int, _RunHttpState] = {}
        self._lock = threading.Lock()

    def _state_for(self, ctx: AgentContext) -> _RunHttpState:
        key = id(ctx)
        with self._lock:
            state = self._states.get(key)
            if state is None:
                state = _RunHttpState()
                self._states[key] = state

                def cleanup() -> None:
                    with self._lock:
                        self._states.pop(key, None)
                    state.close()

                ctx.register_cleanup(cleanup)
            return state

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        ctx = get_current_context()
        if ctx is None:
            return self._fallback.handle_request(request)
        check_cancelled(ctx)
        state = self._state_for(ctx)
        response = state.run_coro(ctx, state.async_transport.handle_async_request(request))
        wrapped = _CancellableSyncStream(ctx, state, response.stream)
        return httpx.Response(
            status_code=response.status_code,
            headers=response.headers,
            stream=wrapped,
            extensions=response.extensions,
        )

    def close(self) -> None:
        self._fallback.close()


_REAL_HTTPX_CLIENT = httpx.Client


def build_cancellable_http_client(*, timeout: float, client_cls=None, **kwargs) -> httpx.Client:
    """构造接入当前运行上下文硬中断的同步 httpx.Client。"""
    target_cls = client_cls or _REAL_HTTPX_CLIENT
    if target_cls is _REAL_HTTPX_CLIENT and "transport" not in kwargs:
        kwargs["transport"] = CancellableHTTPTransport()
    return target_cls(timeout=timeout, **kwargs)
