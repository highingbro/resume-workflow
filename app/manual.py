"""手动投递清单（§12）：自己去网站投的岗位，顺便记下每份花了多久。草稿和登记失败的重试在第 2 周加。"""

import streamlit as st
from psycopg.rows import dict_row

import common
from common import PLATFORMS, plain
from workflow import decide

_TODO = """
select id, company, title, platform, url, score, user_status from jobs
where user_status = %s order by score desc nulls last, id
"""

conn = common.connection()


def on_start(job: dict) -> None:
    decide.start_timing(job)


def on_done(job: dict) -> None:
    decide.mark_applied(conn, job["id"])
    minutes = decide.finish_timing(job["id"])
    st.session_state["done"] = f"已标为投完：{job['company']}" + (f"，用了 {minutes} 分钟" if minutes is not None else "")


def on_undo(job: dict) -> None:
    decide.undo(conn, job["id"])


def listing(user_status: str) -> None:
    jobs = conn.cursor(row_factory=dict_row).execute(_TODO, (user_status,)).fetchall()
    if not jobs:
        st.caption("没有")
    for job in jobs:
        started = decide.started_at(job["id"])
        with st.container(border=True):
            left, right = st.columns([4, 2], vertical_alignment="center")
            score = f"**{job['score'] * 100:.0f}**　" if job["score"] is not None else ""
            left.markdown(f"{score}**{plain(job['company'])}**　[{plain(job['title'])}](<{job['url']}>)")
            left.caption(PLATFORMS[job["platform"]] + (f"　·　{started:%H:%M} 开始投" if started else ""))
            with right.container(horizontal=True, horizontal_alignment="right"):
                st.button("重新计时" if started else "开始投", key=f"start-{job['id']}", on_click=on_start, args=(job,))
                st.button("投完了", key=f"done-{job['id']}", type="primary", on_click=on_done, args=(job,))
                st.button("撤销要投", key=f"undo-{job['id']}", on_click=on_undo, args=(job,))


st.title("手动投递清单")
if message := st.session_state.pop("done", None):
    st.toast(message)
st.caption("打开职位页之前点「开始投」，提交之后点「投完了」。没点过「开始投」也可以直接点「投完了」，只是不计时。")
listing("manual_todo")
st.subheader("排队等自动填表")
st.caption("Greenhouse 和 Ashby 的岗位。自动填表第 2 周才做好，急着投的可以先自己投，投完点「投完了」。")
listing("apply")
