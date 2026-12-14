"""开工前验证第 1 项（§18）：Playwright 控制的浏览器在真实申请页提交时，会不会被平台当成机器人。

用法：python -m spikes.submit_probe greenhouse <申请链接>

1. 打开可见的 Chromium，按 local/profile.yaml 填好基本字段和简历；其余字段由你在窗口里补。
2. 你检查后自己点提交。脚本不点提交，不碰验证码，不用任何伪装或反检测手段。
3. 全程记录：可见验证码、邮件验证码框、拒收或报错文字、确认页、提交请求的返回状态。
4. 结果写到 local/probe/<平台>-<时间>/：result.json（不含任何字段的值）和截图（含个人资料，只留本机）。

看到确认页、关掉窗口，或超过 45 分钟，脚本结束。
"""

from __future__ import annotations

import argparse
import json
import re
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

import yaml
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Page, sync_playwright

from workflow import config

TIMEOUT_MINUTES = 45

# 需要人操作的挑战：只看「挑战框」是否显示出来；后台加载、看不见的 reCAPTCHA 不算
CHALLENGE_FRAMES = {
    "recaptcha_challenge": lambda url: "recaptcha" in url and "bframe" in url,
    "hcaptcha_challenge": lambda url: "hcaptcha" in url and "frame=challenge" in url,
    "turnstile": lambda url: "challenges.cloudflare.com" in url,
}
EMAIL_CODE = "input[autocomplete='one-time-code'], input[placeholder*='code' i], input[aria-label*='security code' i], input[aria-label*='verification code' i]"
# Greenhouse 的邮件验证码框靠属性认不出（2026-12-13 实测漏记），再按页面文字判断
EMAIL_CODE_TEXT = re.compile(r"security code|verification code|enter the code|code (was |has been )?sent to|check your email", re.I)
# 不收 "thank you for your interest"：Lever 上 Match Group 的申请表本身就有这句（2026-12-13 误判）
CONFIRMED = re.compile(r"thank(s| you) for (applying|your application)"
                       r"|application (has been |was )?(successfully )?(submitted|received)"
                       r"|successfully submitted|we('ve| have) received your application", re.I)
# 提交请求只认申请平台自己的域名；cdn-cgi 是 Cloudflare 的检测请求，不是提交
PLATFORM_HOSTS = ("greenhouse.io", "lever.co", "ashbyhq.com")


def is_platform_post(post: dict) -> bool:
    host = post["path"].split("/", 1)[0]
    return host.endswith(PLATFORM_HOSTS) and "/cdn-cgi/" not in post["path"]
REJECTED = re.compile(r"flagged as (possible )?spam|could not be submitted|unable to submit|error submitting"
                      r"|something went wrong|suspicious activity|verify (that )?you are (a )?human", re.I)

# 每个平台：字段名 -> 依次尝试的定位方式。只填这些基本字段
FIELDS = {
    "greenhouse": {
        "first_name": ["#first_name"], "last_name": ["#last_name"], "email": ["#email"], "phone": ["#phone"],
        "linkedin": ["label:LinkedIn"], "resume": ["input#resume", "input[type=file]"],
    },
    "lever": {
        "full_name": ["input[name='name']"], "email": ["input[name='email']"], "phone": ["input[name='phone']"],
        "linkedin": ["input[name='urls[LinkedIn]']"], "github": ["input[name='urls[GitHub]']", "input[name='urls[Portfolio]']"],
        "resume": ["input[name='resume']", "input[type=file]"],
    },
    "ashby": {
        "full_name": ["#_systemfield_name", "label:Name"], "email": ["#_systemfield_email", "label:Email"],
        "linkedin": ["label:LinkedIn"], "github": ["label:Github"],
        "resume": ["input#_systemfield_resume", "label:Resume"],
    },
}


def values(profile: dict) -> dict[str, str]:
    p = profile["profile"]
    return {
        "first_name": p["first_name"], "last_name": p["last_name"], "full_name": f"{p['first_name']} {p['last_name']}",
        "email": p["email"], "phone": p["phone"], "linkedin": p["linkedin"], "github": p["github"],
        "resume": p["resumes"]["default"],
    }


def locate(page: Page, how: str):
    if how.startswith("label:"):
        return page.get_by_label(re.compile(re.escape(how[6:]), re.I)).first
    return page.locator(how).first


def fill_basics(page: Page, platform: str, vals: dict[str, str]) -> tuple[list[str], list[str]]:
    filled, skipped = [], []
    for field, options in FIELDS[platform].items():
        for how in options:
            try:
                target = locate(page, how)
                if field == "resume":
                    target.set_input_files(vals[field], timeout=3000)
                else:
                    target.fill(vals[field], timeout=3000)
                filled.append(field)
                break
            except PlaywrightError:
                continue
        else:
            skipped.append(field)
    return filled, skipped


def visible_challenges(page: Page) -> set[str]:
    found = set()
    for frame in page.frames:
        for name, match in CHALLENGE_FRAMES.items():
            if not match(frame.url):
                continue
            try:
                element = frame.frame_element()
                box = element.bounding_box()
                if element.is_visible() and box and box["height"] > 100:
                    found.add(name)
            except PlaywrightError:
                pass
    try:
        if page.locator(EMAIL_CODE).first.is_visible():
            found.add("email_code")
    except PlaywrightError:
        pass
    return found


def page_text(page: Page) -> str:
    try:
        return page.locator("body").inner_text(timeout=2000)
    except PlaywrightError:
        return ""


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("platform", choices=sorted(FIELDS))
    parser.add_argument("url")
    args = parser.parse_args()

    profile = yaml.safe_load(config.PROFILE_PATH.read_text(encoding="utf-8"))
    out = config.LOCAL_DIR / "probe" / f"{args.platform}-{datetime.now():%Y%m%d-%H%M%S}"
    out.mkdir(parents=True)
    started = time.monotonic()
    events: list[dict] = []
    posts: list[dict] = []

    def log(kind: str, detail: str = "") -> None:
        events.append({"t": round(time.monotonic() - started, 1), "event": kind, "detail": detail})
        print(f"[{events[-1]['t']:>7}s] {kind} {detail}", flush=True)

    def shot(page: Page, name: str) -> None:
        try:
            page.screenshot(path=str(out / f"{len(events):02d}-{name}.png"), full_page=True)
        except PlaywrightError:
            pass

    result = {"platform": args.platform, "url": args.url, "started": datetime.now().isoformat(timespec="seconds")}
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)
        page = browser.new_page()
        page.on("response", lambda r: posts.append({"t": round(time.monotonic() - started, 1), "status": r.status,
                                                     "path": urlsplit(r.url).netloc + urlsplit(r.url).path})
                if r.request.method == "POST" else None)
        # 不等 networkidle：有的页面（如 Lever 上的 Tinder）一直有后台请求，永远等不到
        response = page.goto(args.url, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(5000)
        log("opened", f"HTTP {response.status if response else '?'}")
        result["navigator_webdriver"] = page.evaluate("navigator.webdriver")
        filled, skipped = fill_basics(page, args.platform, values(profile))
        result["filled"], result["not_filled"] = filled, skipped
        log("filled", f"filled={filled} not_filled={skipped}")
        print("\n请在浏览器里补完其余字段，检查无误后自己点提交。脚本在旁边记录，不会点任何按钮。\n", flush=True)
        shot(page, "after-fill")

        seen: set[str] = set()
        checked_posts = 0
        submit_posts = 0
        filled_at = round(time.monotonic() - started, 1)
        outcome = "timeout"
        while time.monotonic() - started < TIMEOUT_MINUTES * 60:
            try:
                page.wait_for_timeout(1000)
                now = visible_challenges(page)
            except PlaywrightError:
                outcome = "window_closed"
                break
            for name in sorted(now - seen):
                log("challenge_shown", name)
                shot(page, name)
            seen |= now
            text = page_text(page)
            if EMAIL_CODE_TEXT.search(text) and "email_code" not in seen:
                seen.add("email_code")
                log("challenge_shown", f"email_code（页面文字：{EMAIL_CODE_TEXT.search(text)[0]}）")
                shot(page, "email_code")
            for post in posts[checked_posts:]:
                if not is_platform_post(post) or post["t"] < filled_at:
                    continue
                if post["status"] >= 400:
                    log("post_error_status", f"{post['status']} {post['path']}")
                    seen.add(f"http_{post['status']}")
                    shot(page, f"http-{post['status']}")
                else:
                    submit_posts += 1
                    log("platform_post", f"{post['status']} {post['path']}")
            checked_posts = len(posts)
            if REJECTED.search(text) and "rejected_text" not in seen:
                seen.add("rejected_text")
                log("rejected_or_error_text", REJECTED.search(text)[0])
                shot(page, "rejected")
            # 先要有发往平台的成功 POST，再认确认页；否则申请表上的客套话会被当成确认页
            if submit_posts and (CONFIRMED.search(text) or re.search(r"confirmation|thank", page.url, re.I)):
                log("confirmed", CONFIRMED.search(text)[0] if CONFIRMED.search(text) else page.url)
                page.wait_for_timeout(3000)
                shot(page, "confirmed")
                outcome = "submitted"
                break
        else:
            log("timeout")
        try:
            browser.close()
        except PlaywrightError:
            pass

    result.update(outcome=outcome, challenges=sorted(seen), events=events,
                  post_responses=[r for r in posts if is_platform_post(r)],
                  captcha_posts=[r for r in posts if any(k in r["path"] for k in ("recaptcha", "hcaptcha"))])
    (out / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n结果：{outcome}，出现过的挑战：{sorted(seen) or '无'}。记录在 {out}")


if __name__ == "__main__":
    main()
