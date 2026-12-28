"""和 application-tracker 的全部接触都在这个文件里（§5）；删掉它，两个项目就完全独立。

连接点 1：只读查重（Applied）。连接点 2：提交后调用 tracker 自己的 add 命令登记（register），由 worker 执行；绝不直接写 tracker.db。

只读打开 tracker.db，并且只允许读 applications 一张表：代码里试图读 emails 会直接报错。

判断「已投递」比 tracker 的 add 命令多做两件事（2026-12-22 用真实数据测过）：
- 公司名先去掉 Inc.、Systems 这类后缀：tracker 里是 TikTok Inc.、Adobe Systems，岗位来源写的是 TikTok、Adobe；
- 职位编号相同还要求公司相同、职位名相近：编号会跨公司重复，隐藏错了用户就看不到这个岗位。
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from workflow import config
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


# ---------- 连接点 2：登记 ----------

ADD_TIMEOUT = 300                        # 秒；add 内部会读职位页，实测 3–4 秒
SYNC_LOG = config.LOCAL_DIR / "tracker_sync.log"
_LOCKED = "另一个 tracker 命令正在运行"


def register(url: str, company: str, title: str, location: str, applied_on: date) -> str:
    """把一份投递登记进 tracker，返回 done、failed，或 retry（tracker 正忙，下次再试）。

    不看退出码：实测保存成功和「查重后选择不继续」都是 0。只以登记前后各查一次为准。
    失败时把 tracker 输出的最后几行写进 local/tracker_sync.log，只留本机。
    """
    if Applied.load(config.TRACKER_DB_PATH).has(url, company, title):
        return "done"
    python, folder = config.TRACKER_PYTHON, config.TRACKER_REPO_DIR
    if not (python and folder):
        _log(company, title, ".env 里没有填 TRACKER_PYTHON 或 TRACKER_REPO_DIR")
        return "failed"
    try:
        result = subprocess.run(
            [python, "-m", "tracker", "add", url, "--company", company, "--role", title, "--location", location,
             "--date", applied_on.isoformat()],
            cwd=folder, input="n\n",       # 万一 tracker 仍判定重复并提问，回答「不继续」，不做任何改动
            text=True, encoding="utf-8", errors="replace", capture_output=True, timeout=ADD_TIMEOUT,
            env={**os.environ, "PYTHONUTF8": "1"})
        output = result.stdout + result.stderr
    except (OSError, subprocess.TimeoutExpired) as exc:
        output = type(exc).__name__
    if Applied.load(config.TRACKER_DB_PATH).has(url, company, title):
        return "done"
    if _LOCKED in output:
        return "retry"
    _log(company, title, output)
    return "failed"


def _log(company: str, title: str, output: str) -> None:
    SYNC_LOG.parent.mkdir(exist_ok=True)
    with SYNC_LOG.open("a", encoding="utf-8") as f:
        f.write(f"{date.today()} {company} - {title}\n" + "\n".join(output.strip().splitlines()[-8:]) + "\n\n")
