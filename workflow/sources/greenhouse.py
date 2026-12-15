"""Greenhouse Job Board API（§6）：先拉不带 content 的岗位列表，按职位名筛出实习；JD 之后再逐个取。

读取不需要鉴权。eu、anz 区域的公司也用同一个接口地址（2026-12-14 实测）。
"""

from __future__ import annotations

from datetime import datetime

from workflow import net
from workflow.sources.base import Posting, is_internship

API = "https://boards-api.greenhouse.io/v1/boards"
_HEADERS = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}


class BoardGone(Exception):
    """这家公司的 board 不存在了（404）。"""


def _time(value: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if value else None
    except ValueError:
        return None


def list_jobs(board_token: str) -> list[dict]:
    response = net.get(f"{API}/{board_token}/jobs", headers=_HEADERS)
    if response.status_code == 404:
        raise BoardGone(board_token)
    response.raise_for_status()
    return response.json().get("jobs") or []


def to_postings(board_token: str, company: str, jobs: list[dict]) -> list[Posting]:
    postings = []
    for job in jobs:
        title = (job.get("title") or "").strip()
        if not title or not job.get("id") or not is_internship(title):
            continue
        postings.append(Posting(
            source="greenhouse",
            platform="greenhouse",
            external_id=str(job["id"]),
            company=company,
            title=title,
            url=job.get("absolute_url") or f"https://job-boards.greenhouse.io/{board_token}/jobs/{job['id']}",
            locations=[name] if (name := (job.get("location") or {}).get("name")) else [],
            date_posted=_time(job.get("first_published")) or _time(job.get("updated_at")),
            # absolute_url 常是公司自己的网站，认不出接口，所以直接给出详情接口
            jd_endpoint=f"{API}/{board_token}/jobs/{job['id']}",
        ))
    return postings


def postings(board_token: str, company: str) -> list[Posting]:
    return to_postings(board_token, company, list_jobs(board_token))
