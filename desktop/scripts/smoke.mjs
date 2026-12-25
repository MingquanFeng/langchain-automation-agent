/**
 * 前端工作台端到端冒烟测试。
 *
 * 复用仓库 `.venv/bin/python` 中已安装的 Playwright Chromium 与本地静态服务器，
 * 通过模拟 HTTP/WS 后端验证“加载工作台 -> 发消息 -> 工具卡 -> 审批 -> 完成”
 * 及 Phase 12 交付报告/里程碑/任务笔记面板可正常打开且无控制台 JS 错误。
 */

import { spawnSync } from "node:child_process";
import path from "node:path";
import { fileURLToPath } from "node:url";

const desktopDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const repoRoot = path.resolve(desktopDir, "..");
const venvPython = path.join(repoRoot, ".venv", "bin", "python");

const pyScript = `
import functools, http.server, json, socketserver, threading, urllib.parse
from pathlib import Path
from playwright.sync_api import sync_playwright

web_dir = Path(${JSON.stringify(path.join(desktopDir, "web"))})
handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(web_dir))

class QuietTCP(socketserver.TCPServer):
    allow_reuse_address = True

class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(web_dir), **kwargs)
    def log_message(self, format, *args):
        pass

httpd = QuietTCP(("127.0.0.1", 0), QuietHandler)
port = httpd.server_address[1]
t = threading.Thread(target=httpd.serve_forever, daemon=True)
t.start()

base_url = f"http://127.0.0.1:{port}"
errors = []

FAKE_WS_JS = r"""
class MockWS {
  constructor(url) {
    this.url = url;
    this.readyState = 1;
    this._listeners = {};
    window.__mockWS = this;
    setTimeout(() => { this._emit("open", {}); }, 10);
  }
  addEventListener(type, fn, opts) {
    if (!this._listeners[type]) this._listeners[type] = [];
    const entry = { fn, once: Boolean(opts && opts.once) };
    this._listeners[type].push(entry);
  }
  removeEventListener(type, fn) {
    if (!this._listeners[type]) return;
    this._listeners[type] = this._listeners[type].filter((e) => e.fn !== fn);
  }
  _emit(type, ev) {
    const handler = this["on" + type];
    if (typeof handler === "function") handler(ev);
    const list = (this._listeners[type] || []).slice();
    this._listeners[type] = (this._listeners[type] || []).filter((e) => !e.once);
    for (const entry of list) entry.fn(ev);
  }
  send(raw) {
    const msg = JSON.parse(raw);
    if (msg.type === "run.start") {
      const emit = (ev, delay) => setTimeout(() => {
        this._emit("message", { data: JSON.stringify(ev) });
      }, delay);
      const rid = "run-smoke-1";
      emit({ version: 1, type: "run.start", run_id: rid, thread_id: msg.thread_id || "thread-smoke", sequence: 1 }, 20);
      emit({ version: 1, type: "tool.start", run_id: rid, call_id: "call-1", name: "write_file", args: { path: "smoke.txt" }, sequence: 2 }, 40);
      emit({ version: 1, type: "approval.request", run_id: rid, call_id: "call-1", name: "write_file", risk_level: "workspace_write", allow_session: true, args: { path: "smoke.txt", content: "ok" }, sequence: 3 }, 60);
    } else if (msg.type === "approval.respond") {
      const emit = (ev, delay) => setTimeout(() => {
        this._emit("message", { data: JSON.stringify(ev) });
      }, delay);
      const rid = "run-smoke-1";
      emit({ version: 1, type: "tool.end", run_id: rid, call_id: "call-1", name: "write_file", ok: true, result_preview: "ok", sequence: 4 }, 20);
      emit({ version: 1, type: "model.text", run_id: rid, text: "冒烟任务已完成。\\n\\n[未验证提醒] 测试提醒渲染。", sequence: 5 }, 40);
      emit({ version: 1, type: "run.end", run_id: rid, output: "冒烟任务已完成。\\n\\n[未验证提醒] 测试提醒渲染。", duration_ms: 120, messages: 2, sequence: 6 }, 60);
    }
  }
  close() { this.readyState = 3; this._emit("close", {}); }
}
MockWS.OPEN = 1;
MockWS.CONNECTING = 0;
MockWS.CLOSING = 2;
MockWS.CLOSED = 3;
window.WebSocket = MockWS;
"""

def handle_route(route):
    url = urllib.parse.urlparse(route.request.url)
    p = url.path
    if p.startswith(("/threads", "/artifacts", "/previews", "/runs/active", "/dev-tasks", "/repair/recover", "/metrics")):
        if p == "/dev-tasks":
            body = {"items": [{"task_id": "task-smoke", "title": "冒烟任务", "status": "verified", "plan_version": 1, "scope_version": 1}]}
        elif p == "/dev-tasks/task-smoke/report":
            body = {"sync_state": "ready", "plan_version": 1, "scope_version": 1, "report": {"acceptance_items": [], "screenshots": [], "diffs": []}}
        elif p == "/dev-tasks/task-smoke/milestones":
            body = {"items": [{"id": "m1", "title": "首期里程碑", "status": "verified", "summary": "已完成"}]}
        elif p == "/dev-tasks/task-smoke/notes":
            if route.request.method == "PUT":
                payload = json.loads(route.request.post_data or "{}")
                assert isinstance(payload, dict), f"PUT /notes body must be JSON object, got {type(payload)}"
                body = {"task_id": "task-smoke", "notes": {k: payload.get(k) or [] for k in ("decisions", "contracts", "pitfalls")}}
            else:
                body = {"notes": {"decisions": ["保留现有 API"], "contracts": ["返回 JSON"], "pitfalls": []}}
        elif p == "/dev-tasks/task-smoke/sync":
            payload = json.loads(route.request.post_data or "{}")
            assert isinstance(payload, dict), f"POST /sync body must be JSON object, got {type(payload)}"
            assert payload.get("delivery_mode") == "branch"
            body = {"ok": True, "delivery_mode": "branch", "branch_name": payload.get("branch_name"), "commit_sha": "abc1234", "changelog": "mock changelog"}
        else:
            if p == "/threads":
                qs = urllib.parse.parse_qs(url.query)
                lim = int(qs.get("limit", ["6"])[0])
                all_threads = [
                    {"thread_id": f"th-smoke-{i}", "title": f"示例会话 {i}", "message_count": i}
                    for i in range(1, 11)
                ]
                body = {"items": [], "threads": all_threads[:lim], "ok": True}
            else:
                body = {"items": [], "threads": [], "ok": True}
        route.fulfill(status=200, content_type="application/json", body=json.dumps(body, ensure_ascii=False))
    else:
        route.continue_()

def _launch_browser(pw):
    try:
        return pw.chromium.launch(headless=True)
    except Exception:
        cache_dir = Path.home() / "Library/Caches/ms-playwright"
        if cache_dir.is_dir():
            for cand in sorted(cache_dir.glob("chromium_headless_shell-*/chrome-headless-shell-*/chrome-headless-shell"), reverse=True):
                if cand.is_file():
                    return pw.chromium.launch(headless=True, executable_path=str(cand))
        return pw.chromium.launch(headless=True, channel="chrome")

try:
    with sync_playwright() as pw:
        browser = _launch_browser(pw)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        page.on("pageerror", lambda err: errors.append(f"pageerror: {err}"))
        page.add_init_script(FAKE_WS_JS)
        page.route("**/*", handle_route)
        page.goto(f"{base_url}/workbench.html?service={urllib.parse.quote(base_url)}&token=smoke", wait_until="domcontentloaded")
        page.wait_for_selector("#messageInput", timeout=5000)

        # 验证项目区标题
        assert page.locator("#sidebarThreadTitle").inner_text().strip() == "项目"

        # 验证新会话空态快捷任务胶囊可见、点击可填入输入框，发消息后自动隐藏
        assert page.locator("#welcomePrompts").is_visible(), "welcomePrompts should be visible in empty state"
        page.locator(".welcome-prompt-chip").first.click()
        assert len(page.locator("#messageInput").input_value().strip()) > 0, "clicking welcome chip should fill input"

        # 发送任务并走通 工具卡 -> 审批 -> 完成
        composer = page.locator("#messageInput")
        composer.fill("执行前端冒烟测试")
        composer.press("Enter")
        page.wait_for_selector("#approvalPanel:not([hidden])", timeout=3000)
        assert not page.locator("#welcomePrompts").is_visible(), "welcomePrompts should hide after leaving empty state"
        page.locator("#approvalApproveButton, button:has-text('仅允许本次'), button:has-text('允许')").first.click()
        page.wait_for_function("() => document.body.innerText.includes('[未验证提醒]')", timeout=3000)

        # 验证项目下默认显示 6 条会话、点击显示更多可展开剩余会话
        page.wait_for_function("() => document.querySelectorAll('#sidebarThreadList .thread-item').length === 6", timeout=3000)
        assert page.locator("#sidebarThreadExpandButton").is_visible(), "expand button should be visible"
        page.locator("#sidebarThreadExpandButton").click()
        page.wait_for_function("() => document.querySelectorAll('#sidebarThreadList .thread-item').length === 10", timeout=3000)

        # 额外冒烟：fetch_web_page 域名级会话放行文案
        page.evaluate("""() => {
          const ws = window.__mockWS;
          if (ws && ws._emit) {
            ws._emit("message", { data: JSON.stringify({ version: 1, type: 'run.start', run_id: 'run-smoke-2', thread_id: 'thread-smoke', sequence: 1 }) });
            ws._emit("message", { data: JSON.stringify({ version: 1, type: 'approval.request', run_id: 'run-smoke-2', call_id: 'call-web-1', name: 'fetch_web_page', risk_level: 'external_read', allow_session: true, args: { url: 'https://docs.python.org/3/' }, sequence: 2 }) });
          }
        }""")
        page.wait_for_selector("#approvalPanel:not([hidden])", timeout=3000)
        btn_text = page.locator("#approvalSessionButton").inner_text().strip()
        assert btn_text == "本会话允许同域名", f"unexpected session button text: {btn_text}"
        page.evaluate("""() => {
          const ws = window.__mockWS;
          if (ws && ws._emit) {
            ws._emit("message", { data: JSON.stringify({ version: 1, type: 'run.cancelled', run_id: 'run-smoke-2', reason: 'smoke cleanup', sequence: 3 }) });
          }
        }""")
        page.wait_for_timeout(80)

        # 打开 Phase 12 交付报告面板并验证模式选择 + 里程碑/笔记
        open_btn = page.locator("#openTaskReportButton")
        if not open_btn.is_enabled():
            raise RuntimeError("openTaskReportButton disabled")
        page.evaluate("document.getElementById('openTaskReportButton').click()")
        page.wait_for_selector("#taskDeliveryModeSelect", state="visible", timeout=5000)
        assert not page.locator("#taskBranchOptions").is_visible(), "branch options should be hidden in worktree mode"
        page.select_option("#taskDeliveryModeSelect", "branch")
        assert page.locator("#taskBranchOptions").is_visible(), "branch options should be visible"
        page.wait_for_timeout(150)
        body_text = page.locator("#taskReportBody").inner_text()
        assert "里程碑进度" in body_text, "milestones section missing"
        assert "结构化任务笔记" in body_text, "notes section missing"
        page.locator("button:has-text('保存任务笔记')").click()
        page.wait_for_timeout(120)
        page.fill("#taskBranchNameInput", "feat/smoke-branch")
        page.fill("#taskCommitMessageInput", "feat: smoke test")
        page.locator("#syncTaskReportButton").click()
        page.wait_for_timeout(150)
        status_text = page.locator("#taskReportStatus").inner_text()
        assert "feat/smoke-branch" in status_text and "abc1234" in status_text, f"unexpected status: {status_text}"
        browser.close()
finally:
    httpd.shutdown()

if errors:
    raise SystemExit("\\n".join(errors))
print("前端冒烟测试通过：工作台加载、事件流/审批与 Phase 12 交付面板正常。")
`;

const result = spawnSync(venvPython, ["-c", pyScript], { stdio: "inherit" });
process.exit(result.status ?? 1);
