"""各来源统一输出的岗位格式，以及按链接识别平台和职位编号。"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from urllib.parse import parse_qs, unquote, urlsplit

from workflow.jd.fetch import clean_job_url

_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
# 只认职位名里明确的实习字样；\b 保证 internal、international 不算
_INTERN_TITLE = re.compile(r"\b(intern|interns|internship|internships|co-?op)\b", re.I)


class BoardGone(Exception):
    """这家公司的 board 不存在了（404）。"""


@dataclass
class Posting:
    source: str                      # simplify / greenhouse / ashby
    platform: str                    # greenhouse / lever / ashby / workday / other，对应 jobs.platform
    external_id: str | None          # 平台上的职位编号；认不出就是 None，靠链接去重
    company: str
    title: str
    url: str
    locations: list[str] = field(default_factory=list)
    date_posted: datetime | None = None
    active: bool = True
    terms: list[str] = field(default_factory=list)      # 以下三项只有汇总表有
    category: str | None = None
    degrees: list[str] = field(default_factory=list)
    jd_endpoint: str | None = None   # 取 JD 的接口；没有就用 jd.fetch.api_url(url) 推
    jd_html: str | None = None       # 列表里已经带了 JD（Ashby），就不用再请求


def platform_of(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower()
    if host.endswith("greenhouse.io"):
        return "greenhouse"
    if host.endswith("lever.co"):
        return "lever"
    if host.endswith("ashbyhq.com"):
        return "ashby"
    if host.endswith("myworkdayjobs.com"):
        return "workday"
    return "other"


def external_id(url: str) -> str | None:
    """平台上的职位编号，用于 jobs 的唯一键 (platform, external_id)。

    Greenhouse 的数字编号和 Lever、Ashby 的 UUID 是全平台唯一的；Workday 的 R/JR 编号只在一家公司内唯一，
    所以前面加上租户名。其他网站返回 None。
    """
    parts = urlsplit(clean_job_url(url))
    host, path = (parts.hostname or "").lower(), unquote(parts.path)
    query = parse_qs(parts.query)
    platform = platform_of(url)
    if platform == "greenhouse":
        found = re.search(r"/jobs/(\d+)", path)
        job = found[1] if found else (query.get("gh_jid") or query.get("token") or [""])[0]
        return job if job.isdigit() else None
    if platform in ("lever", "ashby"):
        found = re.search(_UUID, path.lower())
        return found[0] if found else None
    if platform == "workday":
        found = re.search(r"/job/(?:.*/)?[^/]*?_([A-Za-z0-9-]+)$", path)
        return f"{host.split('.')[0]}:{found[1]}" if found else None
    return None


def is_internship(title: str) -> bool:
    return bool(_INTERN_TITLE.search(title))


def parse_time(value: str | None) -> datetime | None:
    """接口里的 ISO 时间；没有或格式不对返回 None。"""
    try:
        return datetime.fromisoformat(value) if value else None
    except ValueError:
        return None
