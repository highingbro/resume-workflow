"""各页面共用：数据库连接、侧边栏状态。只在本机运行，用 DATABASE_URL（可读写全部表）。"""

from __future__ import annotations

import psycopg
import streamlit as st

from workflow import db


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


def sidebar(conn: psycopg.Connection) -> None:
    kept, unread, local = conn.execute(
        "select count(*) filter (where status in ('new', 'scored')), "
        "count(*) filter (where status = 'new' and jd_hash is null), "
        "count(*) filter (where status = 'needs_local_fetch') from jobs where is_active").fetchone()
    last = conn.execute("select max(started_at) from discovery_runs").fetchone()[0]
    with st.sidebar:
        st.metric("保留的岗位", kept)
        st.caption(f"还没读 JD：{unread}　待本机补抓：{local}")
        st.caption(f"上次岗位发现：{last.astimezone():%m-%d %H:%M}" if last else "还没有运行过岗位发现")
