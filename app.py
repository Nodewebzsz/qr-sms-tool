"""本机二维码短信指令提取服务。

启动命令：python3 app.py
图片、Google 验证链接以及提取出的短信内容仅在内存中短暂处理，不落盘、不外传。
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
import contextlib
from contextlib import asynccontextmanager
from dataclasses import dataclass
import logging
import os
from pathlib import Path
import re
import secrets
import shutil
import time
from typing import Any, AsyncIterator, Awaitable, Callable, Literal
from urllib.parse import parse_qs, unquote, urlsplit

import cv2
import numpy as np
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from playwright.async_api import (
    Browser,
    BrowserContext,
    Error as PlaywrightError,
    Page,
    Playwright,
    Request as PlaywrightRequest,
    Route,
    async_playwright,
)
from pydantic import BaseModel
import uvicorn


LOGGER = logging.getLogger("qr_sms_tool")

ROOT = Path(__file__).parent
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_URL_LENGTH = 4096
SESSION_TTL_SECONDS = max(30, min(900, int(os.getenv("SESSION_TTL_SECONDS", "300"))))
SESSION_HISTORY_LIMIT = 16
SESSION_ID_PATTERN = re.compile(r"^[a-f0-9]{16,32}$")
# NOTE: 容器内 /dev/shm 默认仅 64MB，关闭共享内存缓存可避免 Chromium 崩溃
CHROMIUM_LAUNCH_ARGS = ["--disable-dev-shm-usage"]

GOOGLE_HOSTS = {"accounts.google.com", "myaccount.google.com", "google.com", "www.google.com", "g.co"}
GOOGLE_RESOURCE_SUFFIXES = (".google.com", ".gstatic.com", ".googleapis.com", ".googleusercontent.com")
BUTTON_WORDS = (
    "发送短信",
    "发送信息",
    "傳送簡訊",
    "發送簡訊",
    "send sms",
    "send an sms",
    "send text",
    "send message",
    "验证",
    "驗證",
    "verify",
    "继续",
    "繼續",
    "continue",
    "下一步",
    "next",
)
SMS_ACTION_WORDS = (
    "发送短信",
    "发送信息",
    "傳送簡訊",
    "發送簡訊",
    "send sms",
    "send an sms",
    "send text",
    "send message",
)
VERIFIED_URL_SEGMENTS = (
    "/complete",
    "/completed",
    "/done",
    "/success",
    "/verified",
    "/finish",
    "/finished",
    "/confirmation",
)
VERIFIED_PHRASES = (
    "phone number verified",
    "verification complete",
    "number is verified",
    "you're all set",
    "you’re all set",
    "return to your",
    "go back to your",
    "you can close this",
    "close this window",
    "close this tab",
    "验证完成",
    "验证成功",
    "已完成验证",
    "号码已验证",
    "已验证您的",
    "可以关闭此",
    "请返回",
)

# NOTE: 仅限自动化测试在内存中挂载模拟 Google 路由拦截器，不通过任何环境变量或接口对外暴露
_TEST_ROUTE_INTERCEPTOR: Callable[[Route], Awaitable[bool]] | None = None

SessionState = Literal["polling", "verified", "failed", "expired", "closed"]
FinalSessionState = Literal["verified", "failed", "expired", "closed"]


class SmsPayload(BaseModel):
    """提取后的短信指令数据结构。"""

    recipient: str
    body: str


class ExtractResponse(BaseModel):
    """二维码提取接口统一响应模型。"""

    status: Literal["success", "needs_manual"]
    sms: SmsPayload | None = None
    source: Literal["qr", "google"] | None = None
    message: str | None = None
    verification_url: str | None = None
    session_id: str | None = None


class SessionStatusResponse(BaseModel):
    """后台验证保活会话实时状态响应模型。"""

    session_id: str
    state: SessionState
    remaining_seconds: int
    poll_count: int
    message: str


@dataclass
class PollCounter:
    """记录验证页进入等待态后的后台轮询请求计数。"""

    count: int = 0
    armed: bool = False


@dataclass
class ActiveVerificationSession:
    """持有 Google 验证页无头浏览器实例并负责资源幂等回收的会话对象。"""

    session_id: str
    playwright: Playwright
    browser: Browser
    context: BrowserContext
    page: Page
    poll_counter: PollCounter
    expires_at: float
    state: SessionState = "polling"
    message: str = "验证页已在后台保持转圈等待，发送短信后原二维码页面将自动跳转。"
    monitor_task: asyncio.Task[None] | None = None
    _closed: bool = False

    @property
    def poll_count(self) -> int:
        """返回触发点击后观测到的后台轮询请求次数。"""
        return self.poll_counter.count

    @property
    def remaining_seconds(self) -> int:
        """返回距离后台保活超时的剩余秒数。"""
        if self._closed:
            return 0
        return max(0, int(round(self.expires_at - time.monotonic())))

    def to_status(self) -> SessionStatusResponse:
        """构建当前会话的对外状态快照。"""
        return SessionStatusResponse(
            session_id=self.session_id,
            state=self.state,
            remaining_seconds=self.remaining_seconds,
            poll_count=self.poll_count,
            message=self.message,
        )

    async def close(self, final_state: FinalSessionState, final_message: str) -> None:
        """
        幂等终止后台验证会话并释放 Playwright 与浏览器进程资源。
        :param final_state: 终态标识
        :param final_message: 面向用户的中文终态说明
        """
        if self._closed:
            return
        self._closed = True
        self.state = final_state
        self.message = final_message

        # NOTE: 仅在外部取消时中断巡检协程，避免巡检协程内部调用 close 时取消自身导致资源未释放
        current_task = asyncio.current_task()
        if self.monitor_task is not None and self.monitor_task is not current_task:
            self.monitor_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.monitor_task

        with contextlib.suppress(PlaywrightError, OSError, RuntimeError):
            await self.context.close()
        with contextlib.suppress(PlaywrightError, OSError, RuntimeError):
            await self.browser.close()
        with contextlib.suppress(PlaywrightError, OSError, RuntimeError):
            await self.playwright.stop()


def is_google_error_page(current_url: str) -> bool:
    """
    判断当前页面是否已被 Google 重定向至会话过期或验证失败页。
    :param current_url: 当前页面完整 URL
    :return: 若命中错误路径则返回 True
    """
    path = urlsplit(current_url).path.lower()
    return "/devicephoneverification/error" in path or path.endswith("/error")


def is_google_verified_url(current_url: str) -> bool:
    """
    基于明确正向完成路径片段判断验证页是否已进入成功终态。
    :param current_url: 当前页面完整 URL
    :return: 仅在非错误页且明确匹配完成态路径片段时返回 True
    """
    if is_google_error_page(current_url):
        return False
    path = urlsplit(current_url).path.lower().rstrip("/")
    return any(path.endswith(segment) or f"{segment}/" in path for segment in VERIFIED_URL_SEGMENTS)


class VerificationSessionManager:
    """管理后台驻留的 Google 验证页会话，负责单活替换、定时巡检与退出清理。"""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._active: dict[str, ActiveVerificationSession] = {}
        self._history: OrderedDict[str, SessionStatusResponse] = OrderedDict()

    def _record_history(self, session: ActiveVerificationSession) -> SessionStatusResponse:
        """将已结束会话的终态快照写入有界历史缓存，供前端末次轮询读取。"""
        snapshot = SessionStatusResponse(
            session_id=session.session_id,
            state=session.state,
            remaining_seconds=0,
            poll_count=session.poll_count,
            message=session.message,
        )
        self._history[session.session_id] = snapshot
        self._history.move_to_end(session.session_id)
        while len(self._history) > SESSION_HISTORY_LIMIT:
            self._history.popitem(last=False)
        return snapshot

    async def register(
        self,
        playwright: Playwright,
        browser: Browser,
        context: BrowserContext,
        page: Page,
        poll_counter: PollCounter,
    ) -> ActiveVerificationSession:
        """
        注册新的后台保活会话，并自动回收此前仍在等待的旧会话。
        :param playwright: Playwright 运行时实例
        :param browser: 无头浏览器实例
        :param context: 移动端模拟上下文
        :param page: 正在转圈轮询的 Google 验证页
        :param poll_counter: 轮询请求计数器
        :return: 新创建的活跃会话对象
        """
        session_id = secrets.token_hex(12)
        session = ActiveVerificationSession(
            session_id=session_id,
            playwright=playwright,
            browser=browser,
            context=context,
            page=page,
            poll_counter=poll_counter,
            expires_at=time.monotonic() + SESSION_TTL_SECONDS,
        )

        async with self._lock:
            stale_sessions = list(self._active.values())
            self._active.clear()
            self._active[session_id] = session
            session.monitor_task = asyncio.create_task(self._monitor_loop(session))

        # NOTE: 在锁外关闭旧浏览器进程，避免耗时关闭阻塞新会话状态查询
        for old_session in stale_sessions:
            await old_session.close("closed", "已切换至新的二维码解析任务，旧后台等待会话已关闭。")
            async with self._lock:
                self._record_history(old_session)

        return session

    async def _finalize(
        self,
        session: ActiveVerificationSession,
        final_state: FinalSessionState,
        final_message: str,
    ) -> SessionStatusResponse:
        """原子移除活跃会话引用、关闭无头浏览器并写入历史快照。"""
        async with self._lock:
            self._active.pop(session.session_id, None)
        await session.close(final_state, final_message)
        async with self._lock:
            return self._record_history(session)

    async def _monitor_loop(self, session: ActiveVerificationSession) -> None:
        """定时巡检驻留页面是否超时、报错或已确认完成验证。"""
        try:
            while not session._closed:
                await asyncio.sleep(1.5)
                if session._closed:
                    break

                if time.monotonic() >= session.expires_at:
                    LOGGER.info("后台验证保活会话已达到超时上限，自动结束。")
                    await self._finalize(
                        session,
                        "expired",
                        "后台 5 分钟等待已自动结束。若刚发送完短信请查看原二维码页面。",
                    )
                    return

                if session.page.is_closed() or is_google_error_page(session.page.url):
                    LOGGER.info("后台验证页已关闭或跳转至错误页，结束保活会话。")
                    await self._finalize(
                        session,
                        "failed",
                        "Google 验证会话已过期或中断，请回到原页面刷新二维码后重试。",
                    )
                    return

                verified = is_google_verified_url(session.page.url)
                if not verified:
                    with contextlib.suppress(PlaywrightError):
                        body_text = (await session.page.locator("body").inner_text(timeout=1200)).lower()
                        verified = any(phrase in body_text for phrase in VERIFIED_PHRASES)

                if verified:
                    # NOTE: 额外缓冲 3 秒，确保验证页收尾确认请求完整送达 Google 服务端
                    await asyncio.sleep(3.0)
                    LOGGER.info("检测到 Google 验证页已确认完成，安全回收后台浏览器。")
                    await self._finalize(
                        session,
                        "verified",
                        "Google 验证页已确认完成！原二维码页面即将自动跳转。",
                    )
                    return
        except asyncio.CancelledError:
            raise
        except (PlaywrightError, OSError, RuntimeError):
            LOGGER.warning("后台验证巡检遇到异常，已提前回收浏览器会话。")
            await self._finalize(
                session,
                "failed",
                "后台验证等待意外中断，请刷新原二维码页面后重新截图上传。",
            )

    async def get_status(self, session_id: str) -> SessionStatusResponse:
        """查询指定会话的实时状态或历史终态快照。"""
        async with self._lock:
            active = self._active.get(session_id)
            if active is not None:
                return active.to_status()
            history = self._history.get(session_id)
            if history is not None:
                return history
        return SessionStatusResponse(
            session_id=session_id,
            state="closed",
            remaining_seconds=0,
            poll_count=0,
            message="后台验证等待会话已结束。",
        )

    async def close_session(self, session_id: str) -> SessionStatusResponse:
        """按需立即关闭指定活跃会话。"""
        async with self._lock:
            active = self._active.get(session_id)
        if active is not None:
            return await self._finalize(active, "closed", "已手动停止后台验证等待。")
        return await self.get_status(session_id)

    async def close_all(self) -> None:
        """在服务关闭阶段清理全部仍在驻留的无头浏览器进程。"""
        async with self._lock:
            remaining = list(self._active.values())
            self._active.clear()
        for session in remaining:
            await session.close("closed", "本地服务已停止，后台验证等待已关闭。")
            async with self._lock:
                self._record_history(session)


SESSION_MANAGER = VerificationSessionManager()


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """管理应用生命周期，确保服务退出时安全回收所有驻留无头浏览器进程。"""
    try:
        yield
    finally:
        await SESSION_MANAGER.close_all()


# NOTE: 仅在本地使用的轻量工具，关闭自动生成的在线文档路由以减少暴露面
APP = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)


def _try_detect(detector: cv2.QRCodeDetector, image: np.ndarray) -> str:
    """
    依次使用单码与多码检测器解析图像中的首个有效二维码内容。
    :param detector: OpenCV 二维码检测器实例
    :param image: 待检测图像矩阵
    :return: 识别到的二维码文本，未识别时返回空字符串
    """
    value, _, _ = detector.detectAndDecode(image)
    if value:
        return value
    found, values, _, _ = detector.detectAndDecodeMulti(image)
    if found and values:
        return next((item for item in values if item), "")
    return ""


def decode_qr(image_bytes: bytes) -> str:
    """
    在内存中解码上传图片中的二维码内容，支持针对小码与低对比度截图的多策略回退。
    :param image_bytes: 图片原始字节流
    :return: 去除首尾空白后的二维码文本
    """
    arr = np.frombuffer(image_bytes, dtype=np.uint8)
    image = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if image is None:
        raise ValueError("无法读取图片，请上传 PNG、JPEG 或 WebP 截图。")

    detector = cv2.QRCodeDetector()
    value = _try_detect(detector, image)

    # NOTE: 整屏截图中二维码占比偏小或偏灰时，通过灰度、放大与 Otsu 二值化提升首轮检出率
    if not value:
        gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
        candidates: list[np.ndarray] = [gray]
        if min(gray.shape[:2]) < 900:
            candidates.append(cv2.resize(gray, None, fx=2.0, fy=2.0, interpolation=cv2.INTER_CUBIC))
        _, otsu = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)
        candidates.append(otsu)
        for candidate in candidates:
            value = _try_detect(detector, candidate)
            if value:
                break

    if not value:
        raise ValueError("图片中没有识别到二维码。可在左侧预览图上直接框选二维码区域后重试。")
    return value.strip()


def parse_sms(raw: str) -> dict[str, str] | None:
    """
    解析 sms: 协议链接，保持短信正文内容原样不篡改。
    :param raw: 原始 URI 字符串
    :return: 包含 recipient 与 body 的字典，不合法时返回 None
    """
    if not raw.lower().startswith("sms:"):
        return None
    parts = urlsplit(raw.strip())
    recipient = parts.netloc or parts.path
    recipient = unquote(recipient.lstrip("/").split(";")[0].strip())
    query = parse_qs(parts.query, keep_blank_values=True)
    body = next((values[0] for key, values in query.items() if key.lower() == "body" and values), "")
    if not body:
        path_body = re.search(r"(?:^|[;/&])body=(.*)", parts.path, flags=re.I)
        if path_body:
            body = unquote(path_body.group(1))
    if not body and "&body=" in recipient.lower():
        recipient, body = re.split(r"&body=", recipient, maxsplit=1, flags=re.I)
        body = unquote(body)
    if not recipient or not body:
        return None
    # NOTE: 严格校验短信号码仅包含可选加号与数字，防止协议拼接注入
    if not re.fullmatch(r"\+?[0-9]{5,20}", recipient):
        return None
    return {"recipient": recipient, "body": body}


def checked_url(raw: str) -> str:
    """
    校验二维码中的链接是否属于允许访问的 Google 账号验证 HTTPS 域名。
    :param raw: 二维码解码文本
    :return: 规范化后的安全 HTTPS 验证链接
    """
    if len(raw) > MAX_URL_LENGTH:
        raise ValueError("二维码链接过长。")
    # NOTE: Google 验证二维码有时会省略协议头，直接编码 g.co/verify/...
    if raw.lower().startswith("g.co/"):
        raw = "https://" + raw
    parts = urlsplit(raw)
    if parts.scheme.lower() != "https" or not parts.hostname:
        raise ValueError("二维码需要包含 Google 的 HTTPS 验证链接，或直接包含短信指令。")
    host = parts.hostname.lower().rstrip(".")
    if host not in GOOGLE_HOSTS or parts.username or parts.password or parts.port not in (None, 443):
        raise ValueError("为保护本机安全，仅允许打开 Google 账号验证链接。")
    return raw


def resolve_proxy_server() -> str | None:
    """
    按优先级从环境变量解析浏览器代理地址（支持 HTTP/HTTPS/SOCKS5）。
    :return: 合法代理地址字符串；未配置或协议不支持时返回 None
    """
    for env_key in ("PROXY_URL", "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        raw_proxy = os.getenv(env_key, "").strip()
        if not raw_proxy:
            continue
        if raw_proxy.lower().startswith(("http://", "https://", "socks5://", "socks5h://")):
            return raw_proxy
    return None


def resolve_chromium_executable() -> str | None:
    """
    跨平台自动探测本机已安装的 Chromium 内核浏览器（Chrome / Edge / Brave / Arc / Chromium）。
    :return: 首个可用的可执行文件路径；若本机均未安装则返回 None（交由 Playwright 内置 Chromium 兜底）
    """
    candidates: list[Path] = [
        # macOS 常见 Chromium 内核浏览器安装路径
        Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
        Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
        Path("/Applications/Brave Browser.app/Contents/MacOS/Brave Browser"),
        Path("/Applications/Arc.app/Contents/MacOS/Arc"),
        Path("/Applications/Chromium.app/Contents/MacOS/Chromium"),
    ]

    # Windows 常见安装目录
    for env_key in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        base = os.getenv(env_key)
        if not base:
            continue
        base_path = Path(base)
        candidates.extend([
            base_path / "Google" / "Chrome" / "Application" / "chrome.exe",
            base_path / "Microsoft" / "Edge" / "Application" / "msedge.exe",
            base_path / "BraveSoftware" / "Brave-Browser" / "Application" / "brave.exe",
        ])

    for path in candidates:
        if path.is_file():
            return str(path)

    # Linux 及已加入 PATH 的命令探测
    for binary in (
        "google-chrome",
        "google-chrome-stable",
        "microsoft-edge",
        "microsoft-edge-stable",
        "brave-browser",
        "chromium",
        "chromium-browser",
    ):
        found = shutil.which(binary)
        if found:
            return found
    return None


async def launch_headless_chromium(playwright: Playwright) -> tuple[Browser | None, str]:
    """
    按优先级启动无头 Chromium：用户指定 CHROME_PATH -> 系统已有 Chromium 浏览器 -> Playwright 内置 Chromium。
    :param playwright: Playwright 运行时实例
    :return: (Browser 实例或 None, 失败时的中文提示信息)
    """
    launch_kwargs: dict[str, Any] = {
        "headless": True,
        "args": CHROMIUM_LAUNCH_ARGS,
    }
    proxy_server = resolve_proxy_server()
    if proxy_server:
        launch_kwargs["proxy"] = {"server": proxy_server}
        # NOTE: 仅记录启用状态，严禁输出代理连接串原文以防泄露内含凭据
        LOGGER.info("已启用代理配置启动无头浏览器。")

    custom_path = os.getenv("CHROME_PATH", "").strip()
    if custom_path:
        if not Path(custom_path).is_file():
            return None, "环境变量 CHROME_PATH 指定的浏览器路径不存在，请检查路径或取消该变量。"
        try:
            return await playwright.chromium.launch(executable_path=custom_path, **launch_kwargs), ""
        except PlaywrightError:
            LOGGER.warning("环境变量 CHROME_PATH 指定的浏览器启动失败。")
            return None, "CHROME_PATH 指定的浏览器启动失败，请确认其为可用的 Chromium 内核浏览器。"

    detected_path = resolve_chromium_executable()
    if detected_path:
        try:
            return await playwright.chromium.launch(executable_path=detected_path, **launch_kwargs), ""
        except PlaywrightError:
            # NOTE: 若系统浏览器因权限或外壳差异无法以无头模式启动，自动降级尝试 Playwright 内置内核
            LOGGER.warning("系统检测到的浏览器无头启动失败，尝试回退至 Playwright 内置 Chromium。")

    try:
        return await playwright.chromium.launch(**launch_kwargs), ""
    except PlaywrightError:
        LOGGER.warning("未检测到系统浏览器且 Playwright 内置 Chromium 不可用。")
        return (
            None,
            "未找到可用的浏览器内核。请安装 Chrome / Edge，或在终端运行一次：python3 -m playwright install chromium",
        )


async def capture_sms(verification_url: str) -> tuple[dict[str, str] | None, str, bool, str | None]:
    """
    在隔离的无头浏览器中模拟移动设备打开 Google 验证页，强制点击触发转圈轮询态并移交后台保活。
    :param verification_url: 已通过域名白名单校验的 Google HTTPS 链接
    :return: (短信字典或 None, 提示信息, 是否已明确过期失效, 后台保活会话 ID 或 None)
    """
    captured: list[dict[str, str]] = []
    poll_counter = PollCounter()

    def consider(value: str) -> None:
        parsed = parse_sms(value)
        if parsed and not captured:
            captured.append(parsed)

    playwright = await async_playwright().start()
    browser: Browser | None = None
    context: BrowserContext | None = None
    handed_off = False
    try:
        browser, launch_err = await launch_headless_chromium(playwright)
        if browser is None:
            return None, launch_err, False, None

        # NOTE: Google devicephoneverification 面向手机扫码设计，使用 iPhone 上下文更利于触发 sms: 指令下发
        device_cfg = dict(playwright.devices.get("iPhone 14", {}))
        device_cfg.pop("default_browser_type", None)
        context = await browser.new_context(**device_cfg, accept_downloads=False)
        page = await context.new_page()
        cdp = await context.new_cdp_session(page)
        await cdp.send("Network.enable")
        await cdp.send("Page.enable")
        cdp.on("Network.requestWillBeSent", lambda event: consider(event.get("request", {}).get("url", "")))
        cdp.on("Page.frameRequestedNavigation", lambda event: consider(event.get("url", "")))
        cdp.on("Page.windowOpen", lambda event: consider(event.get("url", "")))

        async def guard(route: Route) -> None:
            """拦截非 Google 域名请求并捕获 sms:/smsto: 导航协议。"""
            target = urlsplit(route.request.url)
            host = (target.hostname or "").lower().rstrip(".")
            if target.scheme in ("sms", "smsto"):
                consider(route.request.url.replace("smsto:", "sms:", 1))
                await route.abort()
                return
            if target.scheme == "https" and (
                host in GOOGLE_HOSTS or any(host.endswith(suffix) for suffix in GOOGLE_RESOURCE_SUFFIXES)
            ):
                if _TEST_ROUTE_INTERCEPTOR is not None and await _TEST_ROUTE_INTERCEPTOR(route):
                    return
                await route.continue_()
            else:
                await route.abort()

        def on_request(request: PlaywrightRequest) -> None:
            """监听导航与后台 XHR/Fetch 轮询请求。"""
            consider(request.url)
            if (
                poll_counter.armed
                and request.resource_type in ("xhr", "fetch")
                and ("batchexecute" in request.url or "/devicephoneverification/" in request.url)
            ):
                poll_counter.count += 1

        await context.route("**/*", guard)
        page.on("request", on_request)
        page.on("framenavigated", lambda frame: consider(frame.url))
        page.on("popup", lambda popup: consider(popup.url))
        try:
            await page.goto(verification_url, wait_until="networkidle", timeout=15000)
        except PlaywrightError:
            LOGGER.debug("验证页加载阶段触发导航中断或超时，继续检查页面状态与已捕获指令。")

        async def read_sms_links() -> None:
            """读取当前页面 DOM 中已存在的 sms:/smsto: 超链接作为保底捕获源。"""
            try:
                links = await page.locator('a[href^="sms:"], a[href^="smsto:"]').evaluate_all(
                    "els => els.map(el => el.href)"
                )
                for link in links:
                    consider(link.replace("smsto:", "sms:", 1))
            except PlaywrightError:
                LOGGER.debug("读取 DOM 内 sms 链接时页面状态已变更。")

        if is_google_error_page(page.url):
            return (
                None,
                "该 Google 验证二维码已过期或失效，请回到 Google 页面重新生成最新二维码后再截图上传。",
                True,
                None,
            )

        # NOTE: 必须真实点击触发 Google 页面进入“转圈待验证”轮询态，避免仅读 DOM 属性导致原二维码页不跳转
        poll_counter.armed = True
        clicked_trigger = False
        sms_anchor = page.locator('a[href^="sms:"], a[href^="smsto:"]').first

        await read_sms_links()
        try:
            if await sms_anchor.count() > 0 and await sms_anchor.is_visible():
                await sms_anchor.click(timeout=4000)
                clicked_trigger = True
                await page.wait_for_timeout(1500)
        except PlaywrightError:
            LOGGER.debug("页面 sms 锚点点击未完成，回退尝试按按钮文案触发。")

        if not clicked_trigger:
            try:
                pattern = re.compile("|".join(re.escape(word) for word in BUTTON_WORDS), re.I)
                control = page.locator("button, [role='button'], a").filter(has_text=pattern).first
                await control.wait_for(state="visible", timeout=10000)
                await control.click(timeout=5000)
                clicked_trigger = True
                await page.wait_for_timeout(1500)
            except PlaywrightError:
                LOGGER.debug("未自动触发页面主验证按钮或按钮不存在。")

            if not captured:
                await read_sms_links()
                try:
                    if await sms_anchor.count() > 0 and await sms_anchor.is_visible():
                        await sms_anchor.click(timeout=4000)
                        await page.wait_for_timeout(1500)
                except PlaywrightError:
                    LOGGER.debug("二次补点 sms 链接未完成。")

            if not captured:
                try:
                    sms_pattern = re.compile("|".join(re.escape(word) for word in SMS_ACTION_WORDS), re.I)
                    sms_control = page.locator("button, [role='button'], a").filter(has_text=sms_pattern).first
                    if await sms_control.count() > 0 and await sms_control.is_visible():
                        await sms_control.click(timeout=4000)
                        await page.wait_for_timeout(1500)
                        await read_sms_links()
                except PlaywrightError:
                    LOGGER.debug("二次补点发送短信按钮未完成。")

        if not captured and is_google_error_page(page.url):
            return (
                None,
                "该 Google 验证二维码已过期或失效，请回到 Google 页面重新生成最新二维码后再截图上传。",
                True,
                None,
            )

        if not captured:
            await page.wait_for_timeout(1500)
            await read_sms_links()

        if captured:
            session = await SESSION_MANAGER.register(
                playwright=playwright,
                browser=browser,
                context=context,
                page=page,
                poll_counter=poll_counter,
            )
            handed_off = True
            LOGGER.info("已捕获短信指令并启动后台验证等待会话。")
            return captured[0], "", False, session.session_id

        return (
            None,
            "已识别二维码，但该 Google 页面没有向自动浏览器提供短信指令。可在正常浏览器打开链接并手动点击验证。",
            False,
            None,
        )
    finally:
        if not handed_off:
            with contextlib.suppress(PlaywrightError, OSError, RuntimeError):
                if context is not None:
                    await context.close()
            with contextlib.suppress(PlaywrightError, OSError, RuntimeError):
                if browser is not None:
                    await browser.close()
            with contextlib.suppress(PlaywrightError, OSError, RuntimeError):
                await playwright.stop()


def validate_session_id(session_id: str) -> str:
    """
    校验会话标识格式，避免非法路径参数进入内存查询逻辑。
    :param session_id: 客户端传入的会话 ID
    :return: 校验通过的会话 ID
    """
    if not SESSION_ID_PATTERN.fullmatch(session_id):
        raise HTTPException(400, "无效的会话标识。")
    return session_id


@APP.get("/health")
async def health() -> dict[str, str]:
    """提供轻量健康检查接口，供 Docker 探针检测服务存活状态。"""
    return {"status": "ok"}


@APP.get("/")
async def index() -> FileResponse:
    """返回前端单页应用，并禁用浏览器缓存以便本地调试与隐私清理。"""
    return FileResponse(ROOT / "index.html", headers={"Cache-Control": "no-store"})


@APP.post("/api/extract", response_model=ExtractResponse, response_model_exclude_none=True)
async def extract(request: Request) -> ExtractResponse:
    """接收二维码图片字节流，在内存中识别并返回短信指令、保活会话标识或手动验证回退链接。"""
    content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if content_type not in {"image/png", "image/jpeg", "image/webp"}:
        raise HTTPException(415, "请上传 PNG、JPEG 或 WebP 图片。")
    data = await request.body()
    if not data or len(data) > MAX_IMAGE_BYTES:
        raise HTTPException(413, "图片不能为空，且不能超过 8 MB。")
    try:
        raw = await asyncio.to_thread(decode_qr, data)
        direct = parse_sms(raw)
        if direct:
            return ExtractResponse(status="success", sms=SmsPayload(**direct), source="qr")
        url = checked_url(raw)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    sms, message, is_expired, session_id = await capture_sms(url)
    if sms:
        return ExtractResponse(
            status="success",
            sms=SmsPayload(**sms),
            source="google",
            session_id=session_id,
        )
    if is_expired:
        raise HTTPException(400, message)
    return ExtractResponse(status="needs_manual", message=message, verification_url=url)


@APP.get("/api/session/{session_id}", response_model=SessionStatusResponse)
async def get_session_status(session_id: str) -> SessionStatusResponse:
    """查询后台驻留验证会话的实时轮询倒计时与完成状态。"""
    validated_id = validate_session_id(session_id)
    return await SESSION_MANAGER.get_status(validated_id)


@APP.delete("/api/session/{session_id}", response_model=SessionStatusResponse)
async def delete_session(session_id: str) -> SessionStatusResponse:
    """主动停止并清理后台驻留验证会话。"""
    validated_id = validate_session_id(session_id)
    return await SESSION_MANAGER.close_session(validated_id)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    uvicorn.run(
        APP,
        host=os.getenv("HOST", "127.0.0.1"),
        port=int(os.getenv("PORT", "8765")),
        access_log=False,
    )
