"""和 application-tracker 的全部接触都在这个文件里（§5）；删掉它，两个项目就完全独立。

现在只有连接点 1：只读查重。连接点 2（提交后调用 tracker 的 add 登记）在 worker 里接上。

只读打开 tracker.db，并且只允许读 applications 一张表：代码里试图读 emails 会直接报错。

判断「已投递」比 tracker 的 add 命令多做两件事（2026-12-22 用真实数据测过）：
- 公司名先去掉 Inc.、Systems 这类后缀：tracker 里是 TikTok Inc.、Adobe Systems，岗位来源写的是 TikTok、Adobe；
- 职位编号相同还要求公司相同、职位名相近：编号会跨公司重复，隐藏错了用户就看不到这个岗位。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from workflow.dedupe.match import JobIndex
from workflow.dedupe.normalize import _REQ_ID, words
from workflow.sources.base import external_id, platform_of

ALLOWED_TABLE = "applications"
COLUMNS = ("company", "role", "url", "apply_url", "ats", "external_id")

# 来源：tracker/match.py 的 _GENERIC_TAIL，commit ecc67de
_TAIL = {"inc", "incorporated", "llc", "llp", "lp", "ltd", "limited", "corp", "corporation", "co", "company", "plc", "gmbh",
         "group", "systems", "technologies", "technology", "solutions", "services", "holdings", "software", "international",
         "insurance", "manufacturing", "studios", "consultancy", "language", "distributors", "robotics", "energy", "ai",
         "labs", "enterprises"}
_WHEN = {"summer", "fall", "winter", "spring", "2026", "2027", "2028"}


class TrackerUnavailable(Exception):
    """没填路径、文件不在或读不了。界面要明说「没有查重」，不能当成没投过。"""


def _authorizer(action, arg1, arg2, db_name, trigger):
    if action == sqlite3.SQLITE_READ and arg1 != ALLOWED_TABLE:
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


def connect(db_path: str) -> sqlite3.Connection:
    # as_uri 会转义路径里的中文、空格和问号
    conn = sqlite3.connect(f"{Path(db_path).resolve().as_uri()}?mode=ro", uri=True, timeout=5)
    conn.set_authorizer(_authorizer)
    conn.row_factory = sqlite3.Row
    return conn


def load_applied(db_path: str) -> list[dict]:
    if not db_path:
        raise TrackerUnavailable(".env 里没有填 TRACKER_DB_PATH")
    try:
        conn = connect(db_path)
        try:
            return [dict(r) for r in conn.execute(f"select {', '.join(COLUMNS)} from {ALLOWED_TABLE}")]
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise TrackerUnavailable(f"读不了 tracker.db（{type(exc).__name__}）") from exc


def company_core(company: str) -> str:
    tokens = words(company)
    if tokens[:1] == ["the"] and len(tokens) > 1:
        tokens = tokens[1:]
    while len(tokens) > 1 and tokens[-1] in _TAIL:
        tokens = tokens[:-1]
    return " ".join(tokens)


def role_key(role: str) -> str:
    """去掉编号、年份和季节，不看词序。括号里的字要留着：TikTok 有十几个只差括号内容的岗位。"""
    return " ".join(sorted(set(words(_REQ_ID.sub(" ", role))) - _WHEN))


@dataclass
class Applied:
    """tracker 里的全部投递，用来判断一个岗位投过没有。"""
    index: JobIndex = field(default_factory=JobIndex)
    roles: dict[str, list[str]] = field(default_factory=dict)      # 公司 → 投过的职位

    @classmethod
    def load(cls, db_path: str) -> Applied:
        applied = cls()
        for i, app in enumerate(load_applied(db_path), 1):
            company = company_core(app["company"])
            applied.roles.setdefault(company, []).append(app["role"])
            for url in {app["url"], app["apply_url"]} - {None, ""}:
                applied.index.add(i, platform_of(url), external_id(url), url, company, app["role"])
        return applied

    def has(self, url: str, company: str, title: str) -> bool:
        core = company_core(company)
        if any(role_key(role) == role_key(title) for role in self.roles.get(core, [])):
            return True
        return self.index.find(platform_of(url), external_id(url), url, core, title) is not None

    def at(self, company: str) -> list[str]:
        """在这家公司投过的职位，给界面提示用。"""
        return self.roles.get(company_core(company), [])
