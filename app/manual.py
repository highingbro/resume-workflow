"""手动投递清单（§12）：自己去网站投的岗位。附开放题草稿，顺便记下每份花了多久；登记到 tracker 失败的在这里重试。"""

import streamlit as st
from psycopg.rows import dict_row

import common
import drafts
import jobcard
from common import PLATFORMS, plain
from workflow import decide
from workflow.apply import drafting, queue
from workflow.llm import client, usage
from workflow.rag import cards

_TODO = """
select j.id, j.company, j.title, j.platform, j.url, j.score, j.manual_reason, j.reasons,
  (select r.error from apply_runs r where r.job_id = j.id and r.status in ('blocked', 'rejected') order by r.created_at desc limit 1) as error
from jobs j where j.user_status = 'manual_todo' order by j.score desc nulls last, j.id
"""
# 还没开始处理的；开始之后的进展看「审核队列」
_QUEUED = """
select j.id, j.company, j.title, j.platform, j.url, j.score, j.manual_reason, j.reasons, null as error
from jobs j join apply_runs r on r.job_id = j.id and r.status = 'queued' where j.user_status = 'apply' order by j.score desc nulls last, j.id
"""
# 每道题只要最后一稿
_DRAFTS = """
select distinct on (job_id, question) job_id, question, text, check_passed, coalesce(check_errors, '[]') as check_errors,
  coalesce(citations->'texts', '{}') as sources
from drafts where run_id is null and job_id = any(%s) and check_passed is not null order by job_id, question, id desc
"""
WHY = {"blocked": "自动填表被拦截", "rejected": "平台拒收了自动填表的那次提交"}

conn = common.connection()


def on_start(job: dict) -> None:
    decide.start_timing(job)


def on_done(job: dict) -> None:
    decide.mark_applied(conn, job["id"])
    minutes = decide.finish_timing(job["id"])
    st.session_state["done"] = f"已标为投完：{job['company']}" + (f"，用了 {minutes} 分钟" if minutes is not None else "")


def on_undo(job: dict) -> None:
    if not decide.undo(conn, job["id"]):
        st.session_state["done"] = "这份申请已经开始处理，不能撤销"


def on_write(job_id: int) -> None:
    """给粘贴的题目写草稿。"""
    question = " ".join(st.session_state[f"question-{job_id}"].split())
    if not question:
        return
    try:
        with st.spinner("正在写草稿…"):
            drafting.write_checked(conn, job_id, question)
        st.session_state[f"question-{job_id}"] = ""
    except (usage.QuotaExhausted, client.LLMCallError) as exc:
        st.session_state["draft-error"] = (job_id, f"没能写草稿：{exc}")


def show_drafts(job: dict, written: list[dict]) -> None:
    with st.expander(f"开放题草稿（{len(written)}）", expanded=st.session_state.get("draft-error", (None,))[0] == job["id"]):
        for d in written:
            st.markdown(f"**{plain(d['question'])}**" + ("" if d["check_passed"] else "　:red[没有通过出处校验，标红的句子请核对或改掉]"))
            st.code(drafting.strip_citations(d["text"]), language=None, wrap_lines=True)
            drafts.show(d)
        if not written:
            st.caption("worker 会自动写两道常见题的草稿（为什么想做这个岗位、为什么想来这家公司）")
        if (error := st.session_state.get("draft-error")) and error[0] == job["id"]:
            st.error(error[1])
            del st.session_state["draft-error"]
        st.text_area("申请表上还有别的开放题？粘贴题目", key=f"question-{job['id']}", height=68)
        st.button("写草稿", key=f"write-{job['id']}", on_click=on_write, args=(job["id"],))


def listing(jobs: list[dict]) -> None:
    if not jobs:
        st.caption("没有")
        return
    titles = {c.id: c.title for c in cards.load_all(conn)}
    written: dict[int, list[dict]] = {}
    for d in conn.cursor(row_factory=dict_row).execute(_DRAFTS, ([j["id"] for j in jobs],)):
        written.setdefault(d["job_id"], []).append(d)
    for job in jobs:
        started = decide.started_at(job["id"])
        with st.container(border=True):
            left, right = st.columns([4, 2], vertical_alignment="center")
            score = f"**{job['score'] * 100:.0f}**　" if job["score"] is not None else ""
            left.markdown(f"{score}**{plain(job['company'])}**　[{plain(job['title'])}](<{job['url']}>)")
            left.caption(PLATFORMS[job["platform"]] + (f"　·　{started:%H:%M} 开始投" if started else ""))
            if why := WHY.get(job["manual_reason"]):
                left.caption(f":orange[{why}{'：' + plain(job['error']) if job['error'] else ''}]")
            with right.container(horizontal=True, horizontal_alignment="right"):
                st.button("重新计时" if started else "开始投", key=f"start-{job['id']}", on_click=on_start, args=(job,))
                st.button("投完了", key=f"done-{job['id']}", type="primary", on_click=on_done, args=(job,))
                st.button("撤销要投", key=f"undo-{job['id']}", on_click=on_undo, args=(job,))
            if job["reasons"]:
                with st.expander("匹配理由"):
                    jobcard.why(job, titles)
            show_drafts(job, written.get(job["id"], []))


def rows(sql: str) -> list[dict]:
    return conn.cursor(row_factory=dict_row).execute(sql).fetchall()


st.title("手动投递清单")
if message := st.session_state.pop("done", None):
    st.toast(message)

if failed := queue.unregistered(conn):
    st.subheader("没能登记到 tracker")
    st.caption("原因见 local/tracker_sync.log。点「重试登记」后由 worker 再试一次。")
    for row in failed:
        left, right = st.columns([5, 1], vertical_alignment="center")
        left.markdown(f"{plain(row['company'])}　{plain(row['title'])}")
        right.button("重试登记", key=f"register-{row['kind']}-{row['key']}", on_click=queue.retry_register, args=(conn, row["kind"], row["key"]))

st.caption("打开职位页之前点「开始投」，提交之后点「投完了」。没点过「开始投」也可以直接点「投完了」，只是不计时。")
listing(rows(_TODO))
st.subheader("排队等自动填表")
st.caption("启动 worker 后会处理 Greenhouse 的岗位，进展看「审核队列」。Ashby 第 3 周才做好，急着投的可以先自己投，投完点「投完了」。")
listing(rows(_QUEUED))
