# 来源：application-tracker 的 tracker/sources/job_pages.py，commit ecc67de。
# 改动：
# - 去掉了用无界面 Edge 打开页面的兜底（fetch_rendered）。这个模块在 Actions 上运行，那里不装浏览器；
#   接口读不到的岗位由调用方标记为「待本地抓取」，本机的 fetch_pending 再用 Playwright 打开（§6）。
# - fetch() 因此只走公开接口；认不出平台时抛 JobPageError，不再返回 None 后去开页面。
# - read_page 产出的 method 由 web 改为 playwright，对应 jd_documents.fetch_method。
# - fetch_api 用 workflow.net.get 发请求（同一网站限速、429 按 Retry-After 等待后重试 1 次），
#   不再直接调用 requests.get。
# - read_page 除了 description，还读 JobPosting 的 responsibilities、qualifications 等字段（posting_text）：
#   Meta 的 description 只有简介，职责和要求在另外两个字段里，只读 description 会丢掉大半内容。
# - 请求接口的部分拆成 read_api，从列表发现的岗位也用它；429 和人机验证单独用 JobRefusedForNow 表示。

"""从公开的招聘系统接口取 JD，不登录。

支持 Workday、Greenhouse、Lever、Ashby、Eightfold 的公开接口。遇到限流、验证或登录就算没抓到，
不换别的方式再试。

异常的含义：
- JobGone：职位已下线，把 jobs.is_active 设为 false；
- JobBlocked 和其他 JobPageError：这次没抓到，标记为待本地抓取。
"""

from __future__ import annotations

import html
import json
import re
from dataclasses import dataclass
from urllib.parse import parse_qs, unquote, urlsplit, urlunsplit

import requests

from workflow import net
from workflow.dedupe.normalize import role_core, words
from workflow.jd.clean import html_to_text

TIMEOUT_SECONDS = 30
MIN_CHARS = 400  # 比这还短的多半是登录页、报错页或没加载完

_HEADERS = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}
_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_GONE = re.compile(
    r"(job|position|posting|page|requisition|role|opportunity)[^.\n]{0,60}"
    r"(no longer (available|accepting|open|active|posted)|(currently )?unavailable|not (currently )?available|"
    r"(has been|was|is) (filled|closed|removed)|"
    r"not (be )?found|does(n't| not) exist|(has )?expired)", re.I)
_BLOCKED = re.compile(r"verify (that )?you are (a )?human|access denied|unusual traffic|checking your browser|"
                      r"just a moment\.\.\.|enable javascript and cookies", re.I)


class JobPageError(Exception):
    """这次没抓到，可以以后再试或手动复制。"""


class JobBlocked(JobPageError):
    """网站要求登录、验证，或限制了访问。"""


class JobRefusedForNow(JobBlocked):
    """限流，或随机要求人机验证：这次不再试，也不换浏览器去过验证；隔一段时间可以再试。"""


class JobGone(JobPageError):
    """职位已下线，不用再试。"""


@dataclass(frozen=True)
class JobPage:
    title: str
    text: str
    method: str  # api / playwright，对应 jd_documents.fetch_method
    location: str = ""


def tidy(text: str) -> str:
    text = re.sub(r"[\u200b\u200c\u200d\u2060\ufeff]", "", text)  # 零宽字符
    return re.sub(r"\n\s*\n+", "\n\n", text).strip()


def clean_job_url(url: str) -> str:
    """把申请页网址还原成职位页。"""
    parts = urlsplit(url)
    host, path, query = (parts.hostname or "").lower(), parts.path, parts.query
    if host.endswith("myworkdayjobs.com"):
        path = re.sub(r"/(apply|login)(/.*)?$", "", path)
    elif host.endswith("ultipro.com"):
        path = path.replace("/OpportunityApply", "/OpportunityDetail")
    elif host.endswith(("ashbyhq.com", "lever.co")):
        path = re.sub(r"/(application|apply)/?$", "", path)
    elif host == "myjobs.adp.com":
        # 旧链接是申请入口，会跳到登录页；公开的职位页是另一个地址
        found = re.match(r"/([^/]+)/(?:job/legacy|legacy/job)/(\d+)", path)
        if found:
            path, query = f"/{found[1]}/cx/job-details", f"reqId={found[2]}"
    return urlunsplit(parts._replace(path=path, query=query, fragment=""))


def api_url(url: str) -> str | None:
    """职位页对应的公开接口；认不出就是 None。"""
    parts = urlsplit(clean_job_url(url))
    host, path = (parts.hostname or "").lower(), unquote(parts.path).strip("/")
    query = parse_qs(parts.query)
    if host.endswith("myworkdayjobs.com"):
        found = re.fullmatch(r"(?:[a-z]{2}-[A-Z]{2}/)?([^/]+)/(job/.+)", path)
        return f"https://{host}/wday/cxs/{host.split('.')[0]}/{found[1]}/{found[2]}" if found else None
    if host.endswith("greenhouse.io"):
        found = re.match(r"([^/]+)/jobs/(\d+)", path)
        board, job = (found[1], found[2]) if found else (query.get("for", [""])[0], query.get("token", [""])[0])
        return f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs/{job}" if board and job else None
    if host in ("jobs.lever.co", "jobs.eu.lever.co"):
        found = re.match(rf"([^/]+)/({_UUID})", path)
        return f"https://{host.replace('jobs.', 'api.')}/v0/postings/{found[1]}/{found[2]}" if found else None
    if host == "jobs.ashbyhq.com":
        found = re.match(rf"([^/]+)/({_UUID})", path)
        return f"https://api.ashbyhq.com/posting-api/job-board/{found[1]}#{found[2]}" if found else None
    if host.endswith("eightfold.ai"):
        found = re.match(r"careers/job/(\d+)", path)
        job = found[1] if found else query.get("pid", [""])[0]
        return f"https://{host}/api/apply/v2/jobs/{job}" if job else None
    return None


def parse_api(url: str, data: dict) -> JobPage:
    """把各家接口的返回整理成同一种格式。url 是 api_url 的结果。"""
    parts = urlsplit(url)
    host = parts.hostname or ""
    if host.endswith("myworkdayjobs.com"):
        job = data.get("jobPostingInfo") or {}
        title, body = job.get("title"), job.get("jobDescription")
        location = "; ".join([job.get("location") or "", *(job.get("additionalLocations") or [])]).strip("; ")
    elif host.endswith("greenhouse.io"):
        # content 是转义过的 HTML
        title, body = data.get("title"), html.unescape(data.get("content") or "")
        location = (data.get("location") or {}).get("name")
    elif host.endswith("lever.co"):
        sections = [f"<h3>{s.get('text', '')}</h3><ul>{s.get('content', '')}</ul>" for s in data.get("lists") or []]
        title = data.get("text")
        body = "".join([data.get("description") or "", *sections, data.get("additional") or ""])
        location = (data.get("categories") or {}).get("location")
    elif host.endswith("ashbyhq.com"):
        job = next((j for j in data.get("jobs") or [] if j.get("id") == parts.fragment), None)
        if job is None:
            raise JobGone("职位已下线")
        title, body, location = job.get("title"), job.get("descriptionHtml"), job.get("location")
    else:
        title, body = data.get("name"), data.get("job_description")
        location = "; ".join(data.get("locations") or []) or data.get("location")
    return JobPage((title or "").strip(), tidy(html_to_text(body or "")), "api", location or "")


def read_api(endpoint: str) -> JobPage:
    if net.resting(endpoint):
        raise JobRefusedForNow("网站要求人机验证，暂停请求")
    try:
        response = net.get(endpoint, headers=_HEADERS, timeout=TIMEOUT_SECONDS)
        if net.is_challenge(response):
            raise JobRefusedForNow("网站要求人机验证")
        if response.status_code in (404, 410):
            raise JobGone("职位已下线")
        if response.status_code == 429:
            raise JobRefusedForNow("网站限制了访问（429）")
        if response.status_code in (401, 403):
            raise JobBlocked(f"网站限制了访问（{response.status_code}）")
        response.raise_for_status()
        return parse_api(endpoint, response.json())
    except (requests.RequestException, ValueError) as exc:
        raise JobPageError(f"接口没有返回职位（{type(exc).__name__}）") from exc


def fetch_api(url: str) -> JobPage | None:
    endpoint = api_url(url)
    return None if endpoint is None else read_api(endpoint)


def job_posting(scripts: list[str]) -> dict | None:
    """在页面的 JSON-LD 里找 JobPosting。"""
    for script in scripts:
        try:
            stack = [json.loads(script, strict=False)]
        except ValueError:
            continue
        while stack:
            item = stack.pop()
            if isinstance(item, list):
                stack.extend(item)
            elif isinstance(item, dict):
                if item.get("@type") == "JobPosting" and item.get("description"):
                    return item
                stack.extend(item.get("@graph") or [])
    return None


_POSTING_FIELDS = (("responsibilities", "Responsibilities"), ("qualifications", "Qualifications"),
                   ("experienceRequirements", "Experience"), ("educationRequirements", "Education"),
                   ("skills", "Skills"))


def posting_text(posting: dict) -> str:
    """JobPosting 里的 JD 全文。description 里已经有的内容不重复加。"""
    # 有的网站把描述转义了两次
    text = tidy(html_to_text(html.unescape(posting["description"])))
    for key, heading in _POSTING_FIELDS:
        value = posting.get(key)
        if isinstance(value, list):
            value = "\n".join(v for v in value if isinstance(v, str))
        if not isinstance(value, str):
            continue                        # 有的网站这里是结构化对象，没有可读的句子
        extra = tidy(html_to_text(html.unescape(value)))
        if extra and extra not in text:
            text += f"\n\n{heading}\n{extra}"
    return text


def read_page(status: int, title: str, scripts: list[str], areas: list[str], body: str) -> JobPage:
    """从浏览器读到的页面内容里取 JD。浏览器部分在本机的 fetch_pending 里。"""
    if status in (404, 410):
        raise JobGone("职位已下线")
    if status in (401, 403, 429) or _BLOCKED.search(f"{title}\n{body[:3000]}"):
        raise JobBlocked("网站不允许自动读取")
    posting = job_posting(scripts)
    if posting:
        text = posting_text(posting)
        if len(text) >= MIN_CHARS:
            return JobPage(str(posting.get("title") or title).strip(), text, "playwright")
    main = max(areas, key=len, default="")
    text = main if len(main) >= MIN_CHARS else body
    return JobPage(title.strip(), tidy(text), "playwright")


def mentions_role(role: str, text: str) -> bool:
    """职位名的大部分词都出现才算同一个职位，避免把列表页、登录页存成 JD。"""
    core, found = set(role_core(role)), set(words(text))
    return bool(core) and len(core & found) / len(core) >= 0.7


def check(page: JobPage, role: str) -> JobPage:
    if len(page.text) < MIN_CHARS * 3 and _GONE.search(page.text):
        raise JobGone("职位已下线")
    if len(page.text) < MIN_CHARS:
        raise JobPageError("正文太短，可能要登录")
    if not mentions_role(role, f"{page.title}\n{page.text}"):
        raise JobPageError("页面内容和职位名对不上")
    return page


def fetch(url: str, role: str) -> JobPage:
    """用公开接口取一个职位的 JD。抓不到抛 JobPageError（调用方标记待本地抓取），已下线抛 JobGone。"""
    page = fetch_api(clean_job_url(url))
    if page is None:
        raise JobPageError("没有公开接口")
    return check(page, role)
