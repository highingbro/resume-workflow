"""用本机的无界面 Chromium 读公开的职位页（§6）。只在本机用，Actions 上不装浏览器。

页面读取的做法来自 application-tracker 的 fetch_rendered（commit ecc67de），改动：
- 一次开一个浏览器读多个岗位：不同网站同时读，同一网站一个接一个、间隔不小于 MIN_INTERVAL；
- 不等网络空闲：有的网站一直有请求，每页都会等满。改为正文里出现职位名、而且长度不再变化就开始读；
- JobPosting 结构化数据要和页面正文比对：Oracle 等网站的 description 只有开头的简介，要求只在页面正文里；
- 核对职位名时容许词形变化（Engineer 和 Engineering）；
- 不下载图片、字体和视频。

每个页面都是空白环境，不带用户的登录状态，也不伪装成普通浏览器；网站不让自动读取就算没抓到。
"""

from __future__ import annotations

import asyncio
import re
import time
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from urllib.parse import urlsplit

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page, async_playwright

from workflow import config
from workflow.dedupe.normalize import role_core, words
from workflow.jd.acquire import check_api_page, says_gone
from workflow.jd.clean import split_sections
from workflow.jd.fetch import MIN_CHARS, JobBlocked, JobPage, JobPageError, clean_job_url, read_page, tidy

GOTO_TIMEOUT_MS = 45_000
SETTLE_TIMEOUT = 15.0           # 秒
STABLE_SECONDS = 1.5            # 正文这么久没变化就算加载完
STABLE_SECONDS_UNSURE = 8.0     # 正文里还没有职位名时多等一会儿：可能只加载了导航栏
_SKIPPED_RESOURCES = {"image", "media", "font"}
_VISIBLE_TEXT = "() => document.title + '\\n' + (document.body ? document.body.innerText : '')"
_REMOVE_CHROME = """document.querySelectorAll('nav, footer, [role=navigation], [role=contentinfo]')
  .forEach(e => e.remove())"""


@dataclass(frozen=True)
class Target:
    job_id: int
    url: str
    title: str


Result = JobPage | JobPageError


async def _settle(page: Page, title: str) -> None:
    """等到正文加载完；到时间还在变就读多少算多少。"""
    text, since, end = None, time.monotonic(), time.monotonic() + SETTLE_TIMEOUT
    while (now := time.monotonic()) < end:
        try:
            current = await page.evaluate(_VISIBLE_TEXT)
        except PlaywrightError:
            current = None                          # 正在跳转
        # 轮播、计数器会让长度一直小幅变化，变化不到 2% 当作没变
        if current is None or text is None or abs(len(current) - len(text)) > len(text) * 0.02:
            text, since = current, now
        else:
            short = len(text) < MIN_CHARS * 3
            sure = says_gone(text) if short else mentions_title(title, text)
            if now - since >= (STABLE_SECONDS if sure else STABLE_SECONDS_UNSURE):
                return
        await asyncio.sleep(0.25)


_NEEDS = re.compile(r"qualif|requirement|skills|minimum|preferred|basic|nice.to.have|you have|you bring|"
                    r"you(?:'|’)?ll (?:need|bring)|looking for|who you are|about you|experience", re.I)


def complete_text(text: str, page_text: str, title: str) -> str:
    """结构化数据里没有「任职要求」一类的段落、页面上却有，就改用页面正文（从第一次出现职位名的那行起）。

    已经有要求段落的不换：页面正文里还有申请表单和其他岗位，会带进无关内容。
    """
    def has_needs(value: str) -> bool:
        return any(kind == "keep" and _NEEDS.search(heading) and len(body) >= 40
                   for heading, kind, body in split_sections(value))
    if has_needs(text) or not has_needs(page_text):
        return text
    lines = page_text.split("\n")
    start = next((i for i, line in enumerate(lines) if len(line) <= 200 and mentions_title(title, line)), 0)
    return "\n".join(lines[start:])


def mentions_title(title: str, text: str) -> bool:
    """和 fetch.mentions_role 一样要求职位名的大部分词都出现，但词形不同（一个是另一个的开头）也算。"""
    core, found = set(role_core(title)), set(words(text))

    def present(word: str) -> bool:
        return word in found or (len(word) >= 5 and any(
            f.startswith(word) or (len(f) >= 5 and word.startswith(f)) for f in found))
    return bool(core) and sum(map(present, core)) / len(core) >= 0.7


def check_page(page: JobPage, title: str) -> JobPage:
    check_api_page(page)
    if not mentions_title(title, f"{page.title}\n{page.text}"):
        raise JobPageError("页面内容和职位名对不上")
    return page


async def read(browser, url: str, title: str) -> JobPage:
    """打开一个页面读 JD。没读到抛 JobPageError。"""
    context = await browser.new_context(locale="en-US")
    try:
        await context.route("**/*", lambda route: route.abort()
                            if route.request.resource_type in _SKIPPED_RESOURCES else route.continue_())
        page = await context.new_page()
        response = await page.goto(url, wait_until="domcontentloaded", timeout=GOTO_TIMEOUT_MS)
        if response and response.status >= 400:
            read_page(response.status, "", [], [], "")      # 下线或被拒的，不用等正文
        await _settle(page, title)
        await page.evaluate(_REMOVE_CHROME)
        scripts = await page.locator('script[type="application/ld+json"]').all_text_contents()
        areas = [a.strip() for a in await page.locator("main, [role=main]").all_inner_texts()]
        body = await page.inner_text("body")
        found = read_page(response.status if response else 200, await page.title(), scripts, areas, body)
        main = max(areas, key=len, default="")
        return replace(found, text=complete_text(found.text, tidy(main if len(main) >= MIN_CHARS else body), title))
    except PlaywrightError as exc:
        raise JobPageError("页面打不开") from exc
    finally:
        await context.close()


async def _read_all(targets: Iterable[Target], on_result: Callable[[Target, Result, float], None],
                    deadline: float, concurrency: int) -> int:
    by_host: dict[str, list[Target]] = defaultdict(list)
    for target in targets:
        by_host[urlsplit(target.url).hostname or ""].append(target)
    slots = asyncio.Semaphore(concurrency)
    left = 0

    async def one_host(browser, queue: list[Target]) -> None:
        nonlocal left
        for done, target in enumerate(queue):
            async with slots:
                if time.monotonic() >= deadline:
                    left += len(queue) - done
                    return
                started = time.monotonic()
                try:
                    result: Result = check_page(await read(browser, clean_job_url(target.url), target.title), target.title)
                except JobPageError as exc:
                    result = exc
                except Exception as exc:  # noqa: BLE001  单个页面的意外错误不该停掉整轮
                    result = JobPageError(f"意外错误（{type(exc).__name__}）")
                seconds = time.monotonic() - started
            on_result(target, result, seconds)
            if isinstance(result, JobBlocked):
                left += len(queue) - done - 1       # 网站拒绝自动读取，这一轮不再请求它
                return
            await asyncio.sleep(max(0.0, config.MIN_INTERVAL - seconds))

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        try:
            await asyncio.gather(*(one_host(browser, queue) for queue in by_host.values()))
        finally:
            await browser.close()
    return left


def read_all(targets: Iterable[Target], on_result: Callable[[Target, Result, float], None],
             deadline: float, concurrency: int = config.BROWSER_CONCURRENCY) -> int:
    """逐个读，每读完一个就回调 on_result(岗位, JobPage 或异常, 用时)。返回没来得及读的数量。"""
    return asyncio.run(_read_all(targets, on_result, deadline, concurrency))

