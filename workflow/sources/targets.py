"""目标公司名单（§6）：从汇总表里当期学期岗位的申请链接中，认出 Greenhouse 和 Ashby 的公司，写入 target_companies。

不需要手动维护；汇总表里没有的公司，也可以直接在表里手动加一行。
Lever 不在名单里：提交时有 hCaptcha 过不去（开工前验证第 1 项），不按公司主动拉取。
"""

from __future__ import annotations

import re
from urllib.parse import parse_qs, unquote, urlsplit

import psycopg

from workflow.sources.base import platform_of
from workflow.sources.simplify import Listing

# 学期里带这些年份的才算当期
TERM_YEARS = ("2027", "2028")
# 这些路径段不是公司的 board token
_NOT_A_BOARD = {"embed", "jobs", "job_app", "v1"}


def board_of(url: str) -> tuple[str, str] | None:
    """申请链接对应的 (platform, board_token)；看不出来就是 None。"""
    parts = urlsplit(url)
    path = [p for p in unquote(parts.path).split("/") if p]
    platform = platform_of(url)
    if platform == "greenhouse":
        token = parse_qs(parts.query).get("for", [""])[0]   # embed/job_app?for=acme&token=123
        if not token and len(path) >= 2 and path[1] == "jobs" and path[0] not in _NOT_A_BOARD:
            token = path[0]
        return ("greenhouse", token.lower()) if token and re.fullmatch(r"[A-Za-z0-9_-]+", token) else None
    if platform == "ashby" and (parts.hostname or "").lower() == "jobs.ashbyhq.com" and path:
        return ("ashby", path[0])     # Ashby 的 board 名区分大小写，不改
    return None


def current_term(listing: Listing) -> bool:
    return any(year in term for term in listing.terms for year in TERM_YEARS)


def from_listings(listings: list[Listing]) -> dict[tuple[str, str], str]:
    """{(platform, board_token): 公司名}。同一个 board 以第一次出现的公司名为准。"""
    targets: dict[tuple[str, str], str] = {}
    for listing in listings:
        if not current_term(listing):
            continue
        board = board_of(listing.url)
        if board and board not in targets:
            targets[board] = listing.company_name
    return targets


def save(conn: psycopg.Connection, targets: dict[tuple[str, str], str]) -> int:
    """新公司插入，已有的不动（保留手动改过的公司名和 active）。返回新增条数。"""
    added = 0
    with conn.transaction():
        for (platform, token), company in targets.items():
            cur = conn.execute(
                "insert into target_companies (platform, board_token, company) values (%s, %s, %s) "
                "on conflict do nothing", (platform, token, company))
            added += cur.rowcount
    return added


def load(conn: psycopg.Connection) -> list[tuple[str, str, str]]:
    """启用中的 (platform, board_token, company)。"""
    return conn.execute("select platform, board_token, company from target_companies "
                        "where active order by platform, board_token").fetchall()
