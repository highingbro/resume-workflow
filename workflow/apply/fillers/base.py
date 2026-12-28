"""各平台填表代码共用的部分（§9、§14）：识别要我处理的挑战、等我点提交、判断提交结果。

程序从不点提交、不碰验证码、不替我登录，也不用任何伪装或反检测手段。
判断「已提交」分两步：先有发往平台自己域名的成功 POST，再看到确认页；只看文字会把申请表上的客套话当成确认页（实测过）。
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Frame, Page

GOTO_TIMEOUT_MS = 45_000

# 只看「挑战框」是否显示出来；后台加载、看不见的 reCAPTCHA 不算拦截
_CHALLENGE_FRAMES = {
    "reCAPTCHA 验证": lambda url: "recaptcha" in url and "bframe" in url,
    "hCaptcha 验证": lambda url: "hcaptcha" in url and "frame=challenge" in url,
    "Cloudflare 验证": lambda url: "challenges.cloudflare.com" in url,
}
_EMAIL_CODE = ("input[autocomplete='one-time-code'], input[aria-label*='security code' i], input[aria-label*='verification code' i], "
               "input[id*='security-input' i], input[name*='security_code' i]")
_EMAIL_CODE_TEXT = re.compile(r"(enter|type) the (security |verification )?code|(security|verification) code (was |has been )?sent|"
                              r"code (was |has been )?sent to", re.I)
_HUMAN_CHECK = re.compile(r"verify (that )?you are (a )?human|checking your browser|unusual traffic|access denied", re.I)
_LOGIN_URL = re.compile(r"/(login|log-in|signin|sign-in|sso)\b", re.I)
_CONFIRMED = re.compile(r"thank(s| you) for (applying|your application)|application (has been |was )?(successfully )?(submitted|received)"
                        r"|successfully submitted|we('ve| have) received your application", re.I)
_CONFIRMED_URL = re.compile(r"confirmation|thank", re.I)
_REJECTED = re.compile(r"flagged as (possible )?spam|could not be submitted|unable to submit|error submitting|suspicious activity", re.I)

VERIFY = "平台要求验证，请到弹出的浏览器窗口里处理（输入邮件验证码或完成验证码），处理完会继续等确认页"


@dataclass
class Outcome:
    result: str                                      # submitted / rejected / not_submitted
    reason: str = ""


@dataclass
class Posts:
    """记下发往平台自己域名的 POST。只记时间、状态码和路径，不记内容。"""
    hosts: tuple[str, ...]
    seen: list[tuple[float, int, str]] = field(default_factory=list)

    def watch(self, page: Page) -> None:
        page.on("response", self._add)

    def _add(self, response) -> None:
        parts = urlsplit(response.url)
        # cdn-cgi 是 Cloudflare 的检测请求，不是提交
        if response.request.method == "POST" and (parts.hostname or "").endswith(self.hosts) and "/cdn-cgi/" not in parts.path:
            self.seen.append((time.monotonic(), response.status, parts.path))


def page_text(page: Page) -> str:
    texts = []
    for frame in page.frames:
        try:
            texts.append(frame.locator("body").inner_text(timeout=1500))
        except PlaywrightError:
            continue
    return "\n".join(texts)


def visible_challenge(page: Page) -> str | None:
    """页面上要人操作的验证：可见的验证码，或邮件验证码输入框。"""
    for frame in page.frames:
        for name, matches in _CHALLENGE_FRAMES.items():
            if not matches(frame.url):
                continue
            try:
                element = frame.frame_element()
                box = element.bounding_box()
                if element.is_visible() and box and box["height"] > 100:
                    return name
            except PlaywrightError:
                pass
        try:
            if frame.locator(_EMAIL_CODE).first.is_visible():
                return "邮件验证码"
        except PlaywrightError:
            pass
    return None


def blocked_reason(page: Page, status: int | None) -> str | None:
    """刚打开页面时要不要停下来交给我（§14 的四种信号）。没有就返回 None。"""
    if status in (403, 429):
        return f"网站返回 {status}，限制了访问"
    if challenge := visible_challenge(page):
        return f"页面要求{challenge}"
    if _LOGIN_URL.search(urlsplit(page.url).path):
        return "跳转到了登录页"
    try:
        if page.locator("input[type=password]").first.is_visible():
            return "页面要求登录"
    except PlaywrightError:
        pass
    text = page_text(page)
    if _HUMAN_CHECK.search(text) and len(text) < 3000:       # 拦截页都很短；长页面里出现这几个词是 JD 内容
        return "页面要求确认不是机器人"
    return None


def wait_for_submission(page: Page, posts: Posts, *, seconds: float, marked: Callable[[], bool], attention: Callable[[str | None], None],
                        form_present: Callable[[], bool]) -> Outcome:
    """填好之后等我检查并点提交。marked 是界面上的「已提交」按钮，attention 把要我处理的提醒显示在界面上。"""
    started = time.monotonic()
    asked: str | None = None
    while time.monotonic() - started < seconds:
        try:
            page.wait_for_timeout(1000)
            if marked():
                return Outcome("submitted", "我在界面上确认的")
            sent = [status for at, status, _ in posts.seen if at >= started]
            challenge = visible_challenge(page)
            text = page_text(page)
            url = page.url
        except PlaywrightError:
            return Outcome("submitted", "我在界面上确认的") if marked() else Outcome("not_submitted", "浏览器窗口关掉了")
        # Greenhouse 要求邮件验证码时，提交请求返回 428
        waiting = VERIFY if challenge or (sent and sent[-1] == 428) or (sent and _EMAIL_CODE_TEXT.search(text)) else None
        if any(200 <= status < 400 for status in sent) and not form_present() and \
                (_CONFIRMED.search(text) or _CONFIRMED_URL.search(urlsplit(url).path)):
            return Outcome("submitted")
        if sent and not waiting and _REJECTED.search(text):
            return Outcome("rejected", _REJECTED.search(text)[0])
        if waiting != asked:
            attention(waiting)
            asked = waiting
    return Outcome("not_submitted", "等待提交超时")


def frames_with(page: Page, selector: str) -> Frame | None:
    """申请表可能直接在页面上，也可能在公司官网嵌的 iframe 里。"""
    for frame in page.frames:
        try:
            if frame.locator(selector).count():
                return frame
        except PlaywrightError:
            continue
    return None
