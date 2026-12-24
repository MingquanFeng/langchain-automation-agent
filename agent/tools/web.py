"""受控通用网络检索与网页正文读取工具。

两个工具均在 TOOL_RISK_LEVELS 中登记为 external_read，必须经用户逐次审批；
内置 SSRF 防护（拒绝内网/回环/保留地址与非 HTTP(S) 协议）、字节上限与运行取消硬中断。
"""

from __future__ import annotations

from html.parser import HTMLParser
import ipaddress
import os
import re
import socket
from urllib.parse import parse_qs, unquote, urljoin, urlparse

import httpx
from langchain_core.tools import tool

from ..context import check_current_cancelled, get_current_context
from ..http_abort import build_cancellable_http_client


_MAX_QUERY_LEN = 300
_MAX_RESULTS_LIMIT = 10
_MAX_FETCH_BYTES = 512_000
_MAX_REDIRECTS = 3
_MIN_CHARS = 500
_MAX_CHARS_LIMIT = 20_000
_CHALLENGE_MARKERS = (
    "verify you are human",
    "checking your browser before accessing",
    "attention required! | cloudflare",
    "cf-turnstile",
    "g-recaptcha",
    "h-captcha",
)
_DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_TEXT_CONTENT_TYPES = ("text/", "application/json", "application/xml", "application/xhtml+xml")
_DEFAULT_SEARCH_URL = "https://html.duckduckgo.com/html/"
_FALLBACK_BING_SEARCH_URL = "https://cn.bing.com/search"


_FAKE_IP_NETWORK = ipaddress.ip_network("198.18.0.0/15")


def _is_disallowed_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address, *, allow_fake_ip: bool = False) -> bool:
    if allow_fake_ip and isinstance(ip, ipaddress.IPv4Address) and ip in _FAKE_IP_NETWORK:
        return False
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def _validate_public_url(raw_url: str) -> tuple[str | None, str]:
    url = raw_url.strip()
    if not url:
        return None, "url 不能为空。"
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        return None, "仅支持 http:// 或 https:// 协议。"
    hostname = (parsed.hostname or "").strip().lower()
    if not hostname:
        return None, "URL 缺少有效主机名。"
    if hostname in {"localhost", "localhost.localdomain"} or hostname.endswith((".local", ".internal")):
        return None, "出于安全原因，禁止访问本地或内网主机。"

    try:
        ip_obj = ipaddress.ip_address(hostname)
    except ValueError:
        ip_obj = None

    if ip_obj is not None:
        if _is_disallowed_ip(ip_obj):
            return None, "出于安全原因，禁止访问内网、回环或保留 IP 地址。"
        return url, ""

    try:
        infos = socket.getaddrinfo(hostname, None, proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        return None, f"无法解析主机名：{hostname}"
    for info in infos:
        addr = info[4][0]
        try:
            resolved_ip = ipaddress.ip_address(addr.split("%", 1)[0])
        except ValueError:
            continue
        if _is_disallowed_ip(resolved_ip, allow_fake_ip=True):
            return None, "出于安全原因，目标域名解析到内网或保留 IP 地址，已拦截；请勿重复尝试该地址。"
    return url, ""


class _HtmlTextExtractor(HTMLParser):
    """提取 HTML 可见正文与标题，跳过脚本和样式标签。"""

    _SKIP_TAGS = frozenset({"script", "style", "noscript", "svg"})
    _BLOCK_TAGS = frozenset({"p", "div", "section", "article", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "br"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._in_title = False
        self.title_parts: list[str] = []
        self.text_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        lower = tag.lower()
        if lower in self._SKIP_TAGS:
            self._skip_depth += 1
        elif lower == "title" and self._skip_depth == 0:
            self._in_title = True
        elif lower in self._BLOCK_TAGS and self._skip_depth == 0:
            self.text_parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower in self._SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
        elif lower == "title":
            self._in_title = False
        elif lower in self._BLOCK_TAGS and self._skip_depth == 0:
            self.text_parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if self._in_title:
            self.title_parts.append(data)
        self.text_parts.append(data)

    def render(self) -> tuple[str, str]:
        title = re.sub(r"\s+", " ", "".join(self.title_parts)).strip()
        raw = "".join(self.text_parts)
        lines = [re.sub(r"[ \t]+", " ", line).strip() for line in raw.splitlines()]
        compact = "\n".join(line for line in lines if line)
        return title, compact


class _DuckDuckGoHtmlParser(HTMLParser):
    """解析 DuckDuckGo HTML 搜索结果页。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.results: list[dict[str, str]] = []
        self._in_link = False
        self._in_snippet = False
        self._current_href = ""
        self._current_title: list[str] = []
        self._current_snippet: list[str] = []

    @staticmethod
    def _unwrap_href(href: str) -> str:
        if href.startswith("//"):
            href = "https:" + href
        parsed = urlparse(href)
        if "duckduckgo.com" in parsed.netloc and parsed.path.startswith("/l/"):
            uddg = parse_qs(parsed.query).get("uddg")
            if uddg:
                return unquote(uddg[0])
        return href

    def handle_starttag(self, tag: str, attrs) -> None:
        attr_map = dict(attrs)
        cls = attr_map.get("class", "")
        if tag == "a" and "result__a" in cls:
            self._in_link = True
            self._current_href = self._unwrap_href(attr_map.get("href", ""))
            self._current_title = []
        elif tag in {"a", "div", "span"} and "result__snippet" in cls:
            self._in_snippet = True
            self._current_snippet = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._in_link:
            self._in_link = False
            title = re.sub(r"\s+", " ", "".join(self._current_title)).strip()
            if title and self._current_href:
                self.results.append({
                    "title": title,
                    "url": self._current_href,
                    "snippet": "",
                })
        elif self._in_snippet and tag in {"a", "div", "span"}:
            self._in_snippet = False
            snippet = re.sub(r"\s+", " ", "".join(self._current_snippet)).strip()
            if self.results and snippet and not self.results[-1]["snippet"]:
                self.results[-1]["snippet"] = snippet

    def handle_data(self, data: str) -> None:
        if self._in_link:
            self._current_title.append(data)
        elif self._in_snippet:
            self._current_snippet.append(data)


class _BingHtmlParser(HTMLParser):
    """解析 Bing 搜索结果页（<li class="b_algo">）。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.results: list[dict[str, str]] = []
        self._in_algo = False
        self._algo_li_depth = 0
        self._in_h2 = False
        self._in_title_link = False
        self._in_snippet = False
        self._current_href = ""
        self._current_title: list[str] = []
        self._current_snippet: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        attr_map = dict(attrs)
        cls = attr_map.get("class", "")
        if tag == "li":
            if "b_algo" in cls.split():
                self._in_algo = True
                self._algo_li_depth = 1
                return
            if self._in_algo:
                self._algo_li_depth += 1
        if not self._in_algo:
            return
        if tag == "h2":
            self._in_h2 = True
        elif tag == "a" and self._in_h2 and not self._in_title_link:
            href = attr_map.get("href", "")
            if href.startswith(("http://", "https://")):
                self._in_title_link = True
                self._current_href = href
                self._current_title = []
        elif tag == "p" and ("b_lineclamp" in cls or not self._current_snippet):
            self._in_snippet = True
            self._current_snippet = []

    def handle_endtag(self, tag: str) -> None:
        if not self._in_algo:
            return
        if tag == "a" and self._in_title_link:
            self._in_title_link = False
            title = re.sub(r"\s+", " ", "".join(self._current_title)).strip()
            if title and self._current_href:
                self.results.append({
                    "title": title,
                    "url": self._current_href,
                    "snippet": "",
                })
        elif tag == "h2":
            self._in_h2 = False
        elif tag == "p" and self._in_snippet:
            self._in_snippet = False
            snippet = re.sub(r"\s+", " ", "".join(self._current_snippet)).strip()
            if self.results and snippet and not self.results[-1]["snippet"]:
                self.results[-1]["snippet"] = snippet
        elif tag == "li":
            self._algo_li_depth -= 1
            if self._algo_li_depth <= 0:
                self._in_algo = False
                self._in_h2 = False
                self._in_title_link = False
                self._in_snippet = False

    def handle_data(self, data: str) -> None:
        if self._in_title_link:
            self._current_title.append(data)
        elif self._in_snippet:
            self._current_snippet.append(data)


def _fetch_search_results(
    search_url: str,
    query: str,
    *,
    parser_cls: type[HTMLParser],
    headers: dict[str, str],
) -> tuple[list[dict[str, str]], int | None, bool]:
    """执行单次搜索请求并解析 HTML，返回 (结果列表, HTTP 状态码, 是否连接错误)。"""
    try:
        with build_cancellable_http_client(
            timeout=15.0,
            client_cls=httpx.Client,
            follow_redirects=True,
        ) as client:
            with client.stream("GET", search_url, params={"q": query}, headers=headers) as response:
                if response.status_code != 200:
                    return [], response.status_code, False
                data = bytearray()
                for chunk in response.iter_bytes():
                    check_current_cancelled()
                    data.extend(chunk)
                    if len(data) > _MAX_FETCH_BYTES:
                        break
    except httpx.HTTPError:
        check_current_cancelled()
        return [], None, True

    parser = parser_cls()
    parser.feed(data.decode("utf-8", errors="replace"))
    parser.close()
    return list(getattr(parser, "results", [])), 200, False


@tool(parse_docstring=True)
def web_search(query: str, max_results: int = 5) -> str:
    """在公网搜索引擎中检索公开网页信息，返回标题、链接与摘要。每次调用均需用户逐次审批。

    Args:
        query: 搜索关键词或问题，长度 1-300 个字符。
        max_results: 最多返回结果条数，范围 1-10，默认 5。
    """
    cleaned = query.strip()
    if not cleaned:
        return "query 不能为空。"
    if len(cleaned) > _MAX_QUERY_LEN:
        return f"query 不能超过 {_MAX_QUERY_LEN} 个字符。"
    if not 1 <= max_results <= _MAX_RESULTS_LIMIT:
        return f"max_results 必须在 1 到 {_MAX_RESULTS_LIMIT} 之间。"

    custom_url = os.environ.get("AXU_WEB_SEARCH_URL", "").strip()
    headers = {
        "User-Agent": _DEFAULT_USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    if custom_url:
        items, status, conn_err = _fetch_search_results(
            custom_url, cleaned, parser_cls=_DuckDuckGoHtmlParser, headers=headers,
        )
        if conn_err:
            return "网络检索连接失败；请检查网络或稍后重试。"
        if status != 200:
            return f"网络检索失败（HTTP {status}）；请稍后重试。"
    else:
        items, status, conn_err = _fetch_search_results(
            _DEFAULT_SEARCH_URL, cleaned, parser_cls=_DuckDuckGoHtmlParser, headers=headers,
        )
        if not items:
            bing_items, bing_status, bing_err = _fetch_search_results(
                _FALLBACK_BING_SEARCH_URL, cleaned, parser_cls=_BingHtmlParser, headers=headers,
            )
            if bing_items:
                items = bing_items
            elif conn_err and bing_err:
                return "网络检索连接失败；请检查网络或稍后重试。"
            elif status not in (None, 200) and bing_status not in (None, 200):
                return f"网络检索失败（HTTP {status} / {bing_status}）；请稍后重试。"

    items = items[:max_results]
    if not items:
        return f"未检索到与 {cleaned!r} 相关的公开网页结果。"

    lines = [f"网络检索结果（关键词：{cleaned}，共 {len(items)} 条）："]
    for idx, item in enumerate(items, 1):
        lines.append(f"{idx}. {item['title']}\n   链接：{item['url']}")
        if item["snippet"]:
            lines.append(f"   摘要：{item['snippet']}")
    return "\n".join(lines)


def _format_web_output(
    source_url: str,
    title: str,
    body: str,
    max_chars: int,
    *,
    truncated_bytes: bool = False,
    rendered: bool = False,
) -> str:
    """统一格式化网页正文输出，附带来源、标题与截断提示。"""
    cleaned_body = body.strip()
    if not cleaned_body:
        return f"网页未提取到可读文本内容（{source_url}）。"
    clipped = len(cleaned_body) > max_chars
    body_out = cleaned_body[:max_chars]
    header = f"来源：{source_url}"
    if rendered:
        header += "（JS 渲染）"
    if title:
        header += f"\n标题：{title}"
    suffix = "\n[内容已截断]" if (clipped or truncated_bytes) else ""
    return f"{header}\n\n{body_out}{suffix}"


def _fetch_static_web_page(validated_url: str, max_chars: int) -> str:
    """使用可控 httpx 客户端抓取静态网页，支持最多 3 跳逐跳 SSRF 校验的重定向。"""
    headers = {"User-Agent": _DEFAULT_USER_AGENT}
    current_url = validated_url
    try:
        with build_cancellable_http_client(
            timeout=15.0,
            client_cls=httpx.Client,
            follow_redirects=False,
        ) as client:
            for hop in range(_MAX_REDIRECTS + 1):
                check_current_cancelled()
                checked_url, err = _validate_public_url(current_url)
                if checked_url is None:
                    return err
                with client.stream("GET", checked_url, headers=headers) as response:
                    if 300 <= response.status_code < 400:
                        location = (response.headers.get("location") or "").strip()
                        if not location:
                            return f"目标网页返回空重定向（HTTP {response.status_code}）。"
                        if hop >= _MAX_REDIRECTS:
                            return f"目标网页重定向次数超过上限（{_MAX_REDIRECTS} 次），已停止跟随。"
                        current_url = urljoin(checked_url, location)
                        continue
                    if response.status_code != 200:
                        return f"网页读取失败（HTTP {response.status_code}）。"
                    content_type = response.headers.get("content-type", "text/html").split(";", 1)[0].strip().lower()
                    if content_type and not any(content_type.startswith(prefix) for prefix in _TEXT_CONTENT_TYPES):
                        return f"不支持的内容类型（{content_type}），仅支持网页或纯文本内容。"
                    data = bytearray()
                    truncated_bytes = False
                    for chunk in response.iter_bytes():
                        check_current_cancelled()
                        data.extend(chunk)
                        if len(data) > _MAX_FETCH_BYTES:
                            truncated_bytes = True
                            break
                    decoded = data.decode("utf-8", errors="replace")
                    if "html" in content_type or content_type == "":
                        extractor = _HtmlTextExtractor()
                        extractor.feed(decoded)
                        extractor.close()
                        title, body = extractor.render()
                    else:
                        title = ""
                        body = decoded.strip()
                    return _format_web_output(
                        checked_url,
                        title,
                        body,
                        max_chars,
                        truncated_bytes=truncated_bytes,
                    )
    except httpx.TimeoutException:
        check_current_cancelled()
        return "网页请求超时（15 秒）；目标站点响应过慢或不可达，请改用其他来源或稍后重试。"
    except httpx.ConnectError:
        check_current_cancelled()
        return "网页连接失败（无法建立连接，可能是 DNS 解析失败、TLS 异常或站点不可达）；请勿反复重试同一地址，可改用其他来源。"
    except httpx.HTTPError:
        check_current_cancelled()
        return "网页请求失败；请检查网络、目标地址或改用其他来源。"
    return f"目标网页重定向次数超过上限（{_MAX_REDIRECTS} 次），已停止跟随。"


def _is_challenge_page(title: str, body: str, html: str) -> bool:
    """检测常见人机验证或反爬挑战页面，避免盲目等待或返回无效内容。"""
    combined = f"{title}\n{html[:4000]}".lower()
    if any(marker in combined for marker in _CHALLENGE_MARKERS):
        return len(body.strip()) < 600
    return False


def _fetch_rendered_web_page(validated_url: str, max_chars: int) -> str:
    """使用无痕无头 Chromium 渲染 JS 页面，对所有子请求逐一执行 SSRF 校验并支持硬中断。"""
    try:
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
        from playwright.sync_api import sync_playwright
    except Exception as exc:
        return f"当前环境缺少 Playwright 运行时（{type(exc).__name__}），无法启用 JS 渲染。"

    from ..acceptance_runner import find_browser_executable

    browser_exe = find_browser_executable()
    ctx = get_current_context()
    browser_ref: dict[str, object] = {"browser": None, "closed": False}

    def _abort_browser() -> None:
        browser = browser_ref.get("browser")
        if browser is not None and not browser_ref["closed"]:
            browser_ref["closed"] = True
            try:
                browser.close()  # type: ignore[attr-defined]
            except Exception:
                pass

    unregister_abort = ctx.register_abort(_abort_browser) if ctx is not None else (lambda: None)
    try:
        with sync_playwright() as pw:
            launch_kwargs: dict[str, object] = {
                "headless": True,
                "args": ["--disable-dev-shm-usage", "--no-first-run"],
            }
            if browser_exe:
                launch_kwargs["executable_path"] = browser_exe
            browser = pw.chromium.launch(**launch_kwargs)
            browser_ref["browser"] = browser
            context = None
            try:
                context = browser.new_context(
                    service_workers="block",
                    accept_downloads=False,
                    user_agent=_DEFAULT_USER_AGENT,
                )
                page = context.new_page()
                page.set_default_timeout(15_000)

                def _route_guard(route) -> None:
                    check_current_cancelled()
                    req = route.request
                    if getattr(req, "resource_type", "") in {"image", "media", "font"}:
                        route.abort()
                        return
                    req_url = str(getattr(req, "url", "") or "")
                    if req_url == "about:blank":
                        route.continue_()
                        return
                    ok_url, _ = _validate_public_url(req_url)
                    if ok_url is None:
                        route.abort()
                        return
                    route.continue_()

                page.route("**/*", _route_guard)
                response = page.goto(validated_url, wait_until="domcontentloaded", timeout=15_000)
                try:
                    page.wait_for_load_state("networkidle", timeout=4_000)
                except PlaywrightTimeoutError:
                    pass
                check_current_cancelled()

                if response is not None and response.status >= 400:
                    return f"网页读取失败（HTTP {response.status}）。"
                final_url = str(getattr(page, "url", "") or validated_url)
                checked_final, err = _validate_public_url(final_url)
                if checked_final is None:
                    return err

                title = str(page.title() or "").strip()
                try:
                    body = str(page.inner_text("body") or "").strip()
                except Exception:
                    body = ""
                html = str(page.content() or "")
                if _is_challenge_page(title, body, html):
                    return "目标网页受人机验证或反爬挑战拦截，无法自动抓取正文。"
                if not body and html:
                    extractor = _HtmlTextExtractor()
                    extractor.feed(html)
                    extractor.close()
                    extracted_title, body = extractor.render()
                    title = title or extracted_title
                return _format_web_output(checked_final, title, body, max_chars, rendered=True)
            finally:
                if context is not None:
                    try:
                        context.close()
                    except Exception:
                        pass
                _abort_browser()
    except PlaywrightTimeoutError:
        check_current_cancelled()
        return "网页渲染超时（15 秒）；目标站点响应过慢或持续加载，请改用其他来源或稍后重试。"
    except Exception as exc:
        check_current_cancelled()
        return f"JS 渲染抓取失败（{type(exc).__name__}）；可改用静态模式（render_js=False）或其他来源。"
    finally:
        unregister_abort()


@tool(parse_docstring=True)
def fetch_web_page(url: str, max_chars: int = 8000, render_js: bool = False) -> str:
    """抓取指定公开 HTTP/HTTPS 网页的正文文本，用于核对网页内容。每次调用均需用户逐次审批。

    Args:
        url: 要读取的公开 http:// 或 https:// 网页地址。
        max_chars: 返回正文的最大字符数，范围 500-20000，默认 8000；榜单、列表或长文档页建议直接传 20000，避免内容截断后重复请求审批。
        render_js: 是否启用无头浏览器执行 JS 渲染，默认 False（速度快）。仅当静态抓取返回空壳页面或明确需要客户端渲染时设为 True。
    """
    if not _MIN_CHARS <= max_chars <= _MAX_CHARS_LIMIT:
        return f"max_chars 必须在 {_MIN_CHARS} 到 {_MAX_CHARS_LIMIT} 之间。"
    validated_url, err = _validate_public_url(url)
    if validated_url is None:
        return err
    if render_js:
        return _fetch_rendered_web_page(validated_url, max_chars)
    return _fetch_static_web_page(validated_url, max_chars)


WEB_TOOLS = [web_search, fetch_web_page]
