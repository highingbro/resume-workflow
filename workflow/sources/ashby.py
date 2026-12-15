"""Ashby Job Postings API（§6）：一次返回公司的全部岗位，JD（descriptionHtml）也在里面，不用再逐个请求。

大公司一次返回可达几 MB（2026-12-14 实测 2.4 MB）。实习的判断：employmentType 为 Intern，或职位名带实习字样。
"""

from __future__ import annotations

from datetime import datetime
from urllib.parse import quote

from workflow import net
from workflow.sources.base import Posting, is_internship

API = "https://api.ashbyhq.com/posting-api/job-board"
_HEADERS = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}


class BoardGone(Exception):
    """这家公司的 board 不存在了（404）。"""


def _time(value: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if value else None
    except ValueError:
        return None


def list_jobs(board_name: str) -> list[dict]:
    response = net.get(f"{API}/{quote(board_name, safe='')}", headers=_HEADERS, timeout=60)
    if response.status_code == 404:
        raise BoardGone(board_name)
    response.raise_for_status()
    return response.json().get("jobs") or []


def to_postings(board_name: str, company: str, jobs: list[dict]) -> list[Posting]:
    postings = []
    for job in jobs:
        title = (job.get("title") or "").strip()
        if not title or not job.get("id") or job.get("isListed") is False:
            continue
        if job.get("employmentType") != "Intern" and not is_internship(title):
            continue
        locations = [job.get("location") or ""] + [
            (loc.get("location") or "") if isinstance(loc, dict) else str(loc)
            for loc in job.get("secondaryLocations") or []]
        postings.append(Posting(
            source="ashby",
            platform="ashby",
            external_id=job["id"],
            company=company,
            title=title,
            url=job.get("jobUrl") or f"https://jobs.ashbyhq.com/{board_name}/{job['id']}",
            locations=[loc for loc in locations if loc],
            date_posted=_time(job.get("publishedAt")),
            jd_html=job.get("descriptionHtml") or None,
        ))
    return postings


def postings(board_name: str, company: str) -> list[Posting]:
    return to_postings(board_name, company, list_jobs(board_name))
