"""各页面共用：数据库连接、侧边栏状态、后台补抓 JD。只在本机运行，用 DATABASE_URL（可读写全部表）。"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys

import psycopg
import streamlit as st

from workflow import config, db, discover, fetch_pending
from workflow.apply import queue
from workflow.llm import usage
from workflow.tools import backup

FETCH_LOG = config.LOCAL_DIR / "fetch_pending.log"
STALE_HOURS = 48                # 岗位发现每天一次；GitHub 的定时任务常晚几个小时
PLATFORMS = {"greenhouse": "Greenhouse", "lever": "Lever", "ashby": "Ashby", "workday": "Workday", "other": "公司官网"}


@st.cache_resource(show_spinner="正在连接数据库…")
def _open() -> psycopg.Connection:
    return db.connect(autocommit=True)


def connection() -> psycopg.Connection:
    """整个界面共用一个连接。放久了会被服务器断开，用之前先试一下，断了就重连。"""
    conn = _open()
    try:
        conn.execute("select 1")
    except psycopg.Error:
        _open.clear()
        conn = _open()
    return conn


def plain(text: str) -> str:
    """岗位里的文字按原样显示，不当成 Markdown：里面常有 $、*、_ 和方括号。"""
    return re.sub(r"([\\`*_{}\[\]()<>#+\-.!|$~:])", r"\\\1", " ".join(text.split()))


def badge(title: str, n: int) -> str:
    return f"{title}（{n}）" if n else title


# ---------- 后台补抓 ----------

@st.cache_resource
def _fetching() -> dict:
    """整个界面共用：正在运行的补抓进程。"""
    return {}


def start_fetch(*args: str) -> None:
    """另起一个进程补抓 JD，不挡住界面。已经在跑就不重复启动：它最后也会细看和打分，用的是那时的设置。"""
    state = _fetching()
    if "process" in state and state["process"].poll() is None:
        return
    FETCH_LOG.parent.mkdir(exist_ok=True)
    with FETCH_LOG.open("w", encoding="utf-8") as log:
        state["process"] = subprocess.Popen([sys.executable, "-m", "workflow.fetch_pending", *args], cwd=config.BASE_DIR,
                                            stdout=log, stderr=subprocess.STDOUT, env={**os.environ, "PYTHONUTF8": "1"})


def rescore() -> None:
    """只做细看和打分，不补抓：换了排名范围之后用，30 份大约一分钟。"""
    start_fetch("--limit", "0")


def auto_fetch() -> None:
    """打开界面后自动补抓一轮（§6）。"""
    if "process" not in _fetching():
        start_fetch()


def _fetch_result() -> str:
    try:
        log = FETCH_LOG.read_text(encoding="utf-8")
        if fetch_pending.BUSY in log:
            return "worker 正在补抓 JD，这里不重复运行"
        funnel = json.loads(log)
    except (OSError, ValueError):
        return "补抓没有完成，详情见 local/fetch_pending.log"
    read = sum(n for key, n in funnel.items() if key.startswith("fetched_"))
    stopped = "　LLM 额度快用完，已停止抽取" if funnel.get("6_stopped_quota") else ""
    return f"补抓完成：读到 {read} 份 JD，新抽取 {funnel.get('6_extracted', 0)} 份{stopped}"


def _fetch_status() -> None:
    process = _fetching().get("process")
    if process is None:
        return
    if process.poll() is None:
        st.caption("正在后台补抓 JD…")
        return
    st.caption(_fetch_result())
    # 不自动刷新：名单在点按钮的瞬间换位，会点到别的岗位
    if st.button("刷新页面", key="refresh"):
        st.rerun(scope="app")


@st.cache_resource
def weekly_backup() -> None:
    """每次启动界面时看一下，满一周就备份一次。"""
    backup.weekly(connection())


def _llm_quota(conn: psycopg.Connection) -> None:
    if not config.LLM_MODEL:
        st.caption(":orange[没有设置 LLM_MODEL：不会给新岗位打分，也不写草稿]")
        return
    left = config.LLM_TOKEN_CAP - usage.used_tokens(conn, config.LLM_MODEL)
    if left < config.LLM_TOKEN_MARGIN:
        st.error("LLM 额度用完了：新岗位不再打分，也不写草稿。换模型要改 .env 和 GitHub 上的 LLM_MODEL")
    else:
        st.caption(f"LLM 额度：还剩约 {left / 10_000:.0f} 万 token")


def _last_discovery(conn: psycopg.Connection) -> None:
    last = conn.execute("select started_at, now() - started_at > make_interval(hours => %s), errors from discovery_runs "
                        "order by started_at desc limit 1", (STALE_HOURS,)).fetchone()
    if last is None:
        st.caption("还没有运行过岗位发现")
        return
    started, stale, errors = last
    st.caption(f"上次岗位发现：{started.astimezone():%m-%d %H:%M}")
    if stale:
        st.warning("岗位发现超过两天没有运行。去 GitHub 的 Actions 页面看看：仓库 60 天没有改动，定时任务会自动停用")
    if any(key.startswith(discover.LISTINGS_FAILED) for key in errors):
        st.caption(":orange[上次没读到汇总表，只读了各公司的招聘页]")


def sidebar(conn: psycopg.Connection) -> None:
    kept, unread, local = conn.execute(
        "select count(*) filter (where status in ('new', 'scored')), "
        "count(*) filter (where status = 'new' and jd_hash is null), "
        "count(*) filter (where status = 'needs_local_fetch') from jobs where is_active").fetchone()
    process = _fetching().get("process")
    running = process is not None and process.poll() is None
    with st.sidebar:
        st.caption(":green[● worker 正在运行]" if queue.online(conn) else ":gray[○ worker 没有运行]")
        st.metric("保留的岗位", kept)
        st.caption(f"还没读 JD：{unread}　待本机补抓：{local}")
        _last_discovery(conn)
        _llm_quota(conn)
        st.fragment(_fetch_status, run_every=5 if running else None)()
