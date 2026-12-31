"""各平台填表代码共用的部分（§9、§14）：识别要我处理的挑战、等我点提交、判断提交结果。

程序从不点提交、不碰验证码、不替我登录，也不用任何伪装或反检测手段。
判断「已提交」分两步：先有发往平台提交域名的成功 POST，再看到确认页；只看文字会把申请表上的客套话当成确认页（实测过）。
只有 POST、没看到确认页的，不能说成没提交：我会照着再投一次。这种情况记为 unclear，由界面问我点过没有。
"""

from __future__ import annotations

import re
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Frame, Page, Request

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
STILL_OPEN = "等了很久还没有看到提交。窗口会一直开着，你写的内容不会丢；不想投了就直接关掉窗口"
_MARK_EVERY = 3                                      # 每隔几秒查一次界面上的「已提交」按钮，不用每秒都查云端数据库


@dataclass
class Outcome:
    result: str                                      # submitted / rejected / not_submitted / unclear
    reason: str = ""


@dataclass
class Posts:
    """记下算作「提交」的请求。只记时间、状态码和路径，不记内容。

    哪个请求算提交由各平台的填表模块判断：Greenhouse 看域名就够；Ashby 的所有请求都发往同一个地址，要看操作名。
    """
    is_submission: Callable[[Request], bool]
    seen: list[tuple[float, int, str]] = field(default_factory=list)
    sent: list[float] = field(default_factory=list)  # 发出的时间，包括还没有回应的

    def watch(self, page: Page) -> None:
        page.on("request", self._sent)
        page.on("response", self._add)

    def _sent(self, request: Request) -> None:
        if self.is_submission(request):
            self.sent.append(time.monotonic())

    def _add(self, response) -> None:
        if self.is_submission(response.request):
            self.seen.append((time.monotonic(), response.status, urlsplit(response.url).path))

    def statuses(self, since: float) -> list[int]:
        return [status for at, status, _ in self.seen if at >= since]

    def maybe_received(self, since: float) -> bool:
        """平台有没有可能已经收下：回应是成功或服务器出错，或者发出去了还没等到回应。"""
        statuses = self.statuses(since)
        return any(200 <= s < 400 or s >= 500 for s in statuses) or sum(at >= since for at in self.sent) > len(statuses)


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


def _rejections(text: str) -> Counter[str]:
    return Counter(m[0].lower() for m in _REJECTED.finditer(text))


def same_form(planned: list[dict], current: list[dict]) -> bool:
    """字段、标签、类型、是否必填和选项都没变才算同一张表。"""
    def key(fields: list[dict]) -> list[tuple]:
        return sorted((f["field_id"], f["label"], f["type"], bool(f["required"]), tuple(f["options"])) for f in fields)
    return key(planned) == key(current)


def same_text(wanted: str, shown: str) -> bool:
    """文本框填完读回来核对。电话会被自动加上空格和括号，只比数字和字母的末尾。"""
    return re.sub(r"\W", "", shown).endswith(re.sub(r"\W", "", wanted)[-10:])


def wait_for_submission(page: Page, posts: Posts, *, remind_after: float, marked: Callable[[], bool], attention: Callable[[str | None], None],
                        form_present: Callable[[], bool], confirmed: Callable[[], bool] = lambda: False,
                        refused: Callable[[], str | None] = lambda: None) -> Outcome:
    """填好之后等我检查并点提交，直到看到结果或者我关掉窗口。marked 是界面上的「已提交」按钮，attention 把要我处理的提醒显示在界面上。
    confirmed 和 refused 是平台自己的成功、拒收标志，有的话比认文字可靠。

    等久了只提醒，不关窗口：我可能正在补写内容。
    """
    started = time.monotonic()
    asked: str | None = None
    already = _rejections(page_text(page))           # 职位描述里本来就有的「suspicious activity」不是平台的拒收提示
    tick = -1
    while True:
        tick += 1
        try:
            page.wait_for_timeout(1000)
            if tick % _MARK_EVERY == 0 and marked():
                return Outcome("submitted", "我在界面上确认的")
            sent = posts.statuses(started)
            challenge = visible_challenge(page)
            text = page_text(page)
            url, success, why = page.url, confirmed(), refused()
        except PlaywrightError:
            if marked():
                return Outcome("submitted", "我在界面上确认的")
            if posts.maybe_received(started):
                return Outcome("unclear", "窗口关掉之前，表单已经发出去了，但没有看到确认页")
            return Outcome("not_submitted", "浏览器窗口关掉了")
        # Greenhouse 要求邮件验证码时，提交请求返回 428
        waiting = VERIFY if challenge or (sent and sent[-1] == 428) or (sent and _EMAIL_CODE_TEXT.search(text)) else None
        if any(200 <= status < 400 for status in sent) and \
                (success or not form_present() and (_CONFIRMED.search(text) or _CONFIRMED_URL.search(urlsplit(url).path))):
            return Outcome("submitted")
        if sent and why:
            return Outcome("rejected", why)
        if sent and not waiting and (new := _rejections(text) - already):
            return Outcome("rejected", next(iter(new)))
        note = waiting or (STILL_OPEN if time.monotonic() - started >= remind_after else None)
        if note != asked:
            attention(note)
            asked = note


def frames_with(page: Page, selector: str) -> Frame | None:
    """申请表可能直接在页面上，也可能在公司官网嵌的 iframe 里。"""
    for frame in page.frames:
        try:
            if frame.locator(selector).count():
                return frame
        except PlaywrightError:
            continue
    return None
