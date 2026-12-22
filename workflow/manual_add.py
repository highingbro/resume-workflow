"""手动添加岗位（§6）：给链接就走公开接口读 JD，粘贴了正文就直接清洗，之后和自动发现的岗位走同样的步骤。

手动添加的不过滤：是用户自己挑的，不符合的条件只作提示。也不受「只抽取前几名」的限制，马上抽取并打分；
这次没抽取成的（额度用完、要等浏览器补抓），之后运行时优先补上。
"""

from __future__ import annotations

import os
import time
from collections import Counter
from urllib.parse import urlsplit

import psycopg

from workflow import discover, settings
from workflow.jd import fetch
from workflow.jd.acquire import get_jd
from workflow.jd.fetch import JobGone, JobPage, JobPageError
from workflow.rank import final, rough
from workflow.sources.base import Posting, external_id, platform_of

SECONDS = 120
_DECIDED = {"apply": "要投", "manual_todo": "要投", "manual_applied": "已投递", "skip": "不投"}


class CannotAdd(Exception):
    """信息不够，或者不用加。说明直接显示给用户。"""


def add(conn: psycopg.Connection, url: str, company: str = "", title: str = "", text: str = "") -> tuple[int, str]:
    """返回 (jobs.id, 给用户看的结果)。"""
    url, company, title, text = url.strip(), company.strip(), title.strip(), fetch.tidy(text)
    if urlsplit(url).scheme not in ("http", "https"):
        raise CannotAdd("链接要以 http:// 或 https:// 开头")
    if text and len(text) < fetch.MIN_CHARS:
        raise CannotAdd("粘贴的 JD 太短，请复制完整的职位描述")
    index = discover.load_index(conn)
    job_id = index.find(platform_of(url), external_id(url), url, company, title)
    has_jd = False
    if job_id is not None:
        decided, has_jd, title, company = conn.execute(
            "select user_status, jd_hash is not null and filter_reason is distinct from 'jd:gone', title, company "
            "from jobs where id = %s", (job_id,)).fetchone()      # 之前判断已关闭的，重新读一次确认
        if decided in _DECIDED:
            raise CannotAdd(f"这个岗位已经标过「{_DECIDED[decided]}」：{company} - {title}")

    page: JobPage | None = JobPage(title, text, "manual") if text else None
    if page is None and not has_jd:
        try:
            page = get_jd(url, title)
        except JobGone as exc:
            raise CannotAdd("这个岗位已经关闭了") from exc
        except JobPageError:
            pass                                    # 留给本机浏览器补抓
    title = title or (page.title if page else "")
    if not (company and title):
        raise CannotAdd("公司要填" if title else "公司和职位名都要填" if not company else "这个链接读不到职位名，请填上")

    if job_id is None:
        posting = Posting("manual", platform_of(url), external_id(url), company, title, url)
        row = discover._row(discover.Group(None, [posting]), settings.load(conn))
        job_id = conn.execute(discover._INSERT, {**row, "status": "new", "reason": None}).fetchone()[0]
    else:
        conn.execute("update jobs set sources = array(select distinct s from unnest(sources || '{manual}'::text[]) s order by 1), "
                     "is_active = true, filter_reason = null, "
                     "status = case when status = 'filtered_out' then 'new' else status end, "
                     "features = coalesce(features, '{}'::jsonb) - 'rules_version' where id = %s", (job_id,))
    if page is None and not has_jd:
        conn.execute("update jobs set status = 'needs_local_fetch', features = coalesce(features, '{}'::jsonb) - 'local_fetch' "
                     "where id = %s", (job_id,))
        return job_id, "已添加。这个网站没有公开接口，点「立即补抓 JD」用浏览器读，或者把 JD 正文粘贴进来"
    if page is not None:
        discover.save_jd(conn, job_id, page)
    return job_id, _rank(conn, job_id)


def _rank(conn: psycopg.Connection, job_id: int) -> str:
    funnel, errors, deadline = Counter(), Counter(), time.monotonic() + SECONDS
    discover.apply_rules(conn, settings.load(conn), funnel)
    rough.embed_new(conn, deadline, funnel)
    if not rough.score(conn, funnel):
        return "已添加，但经历库是空的，还不能打分"
    if os.environ.get("DASHSCOPE_API_KEY"):
        discover.extract(conn, [job_id], None, deadline, funnel, errors)
    final.score(conn, funnel)
    score = conn.execute("select score from jobs where id = %s and status = 'scored'", (job_id,)).fetchone()
    return f"已添加，匹配分 {score[0] * 100:.0f}" if score else "已添加，但没有抽取到要求（额度用完或回复不合格），还没有匹配分"
