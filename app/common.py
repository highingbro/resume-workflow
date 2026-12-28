"""各页面共用：数据库连接、侧边栏状态、后台补抓 JD。只在本机运行，用 DATABASE_URL（可读写全部表）。"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys

import psycopg
import streamlit as st

from workflow import config, db
from workflow.apply import queue

FETCH_LOG = config.LOCAL_DIR / "fetch_pending.log"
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


def start_fetch() -> None:
    """另起一个进程补抓 JD，不挡住界面。已经在跑就不重复启动。"""
    state = _fetching()
    if "process" in state and state["process"].poll() is None:
        return
    FETCH_LOG.parent.mkdir(exist_ok=True)
    with FETCH_LOG.open("w", encoding="utf-8") as log:
        state["process"] = subprocess.Popen([sys.executable, "-m", "workflow.fetch_pending"], cwd=config.BASE_DIR,
                                            stdout=log, stderr=subprocess.STDOUT, env={**os.environ, "PYTHONUTF8": "1"})


def auto_fetch() -> None:
    """打开界面后自动补抓一轮（§6）。"""
    if "process" not in _fetching():
        start_fetch()


def _fetch_result() -> str:
    try:
        funnel = json.loads(FETCH_LOG.read_text(encoding="utf-8"))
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


def sidebar(conn: psycopg.Connection) -> None:
    kept, unread, local = conn.execute(
        "select count(*) filter (where status in ('new', 'scored')), "
        "count(*) filter (where status = 'new' and jd_hash is null), "
        "count(*) filter (where status = 'needs_local_fetch') from jobs where is_active").fetchone()
    last = conn.execute("select max(started_at) from discovery_runs").fetchone()[0]
    process = _fetching().get("process")
    running = process is not None and process.poll() is None
    with st.sidebar:
        st.caption(":green[● worker 正在运行]" if queue.online(conn) else ":gray[○ worker 没有运行]")
        st.metric("保留的岗位", kept)
        st.caption(f"还没读 JD：{unread}　待本机补抓：{local}")
        st.caption(f"上次岗位发现：{last.astimezone():%m-%d %H:%M}" if last else "还没有运行过岗位发现")
        st.fragment(_fetch_status, run_every=5 if running else None)()
