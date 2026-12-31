"""今日排名（§12）：没标注、仍开放、没投过的岗位里分数最高的几个，逐个点要投或不投。手动添加的排在最前。"""

import streamlit as st
from psycopg.rows import dict_row

import common
import jobcard
from workflow import config, manual_add, settings
from workflow.rag import cards
from workflow.rank import final

_JOBS = f"""
select {jobcard.COLUMNS}
from jobs where status = %s and is_active and user_status = 'none' and (%s::text[] is null or platform = any(%s))
order by manual desc, score desc nulls last, rough_score desc nulls last, id
"""

SCOPE_NAMES = {"all": "全部", "auto": "能自动填的（Greenhouse、Ashby）", "assisted": "加上用插件填的 Workday"}

conn = common.connection()


def on_scope() -> None:
    settings.save_scope(conn, st.session_state["scope"])
    common.rescore()


def on_add() -> None:
    values = {name: st.session_state[f"add-{name}"] for name in ("url", "company", "title", "text")}
    try:
        _, st.session_state["added"] = manual_add.add(conn, **values)
    except manual_add.CannotAdd as exc:
        st.session_state["add-error"] = str(exc)
        return
    for name in values:
        st.session_state[f"add-{name}"] = ""


def show(job: dict, jd: str) -> None:
    with st.container(border=True):
        left, right = st.columns([7, 3], vertical_alignment="center")
        with left:
            jobcard.header(job, applied)
        with right:
            jobcard.buttons(conn, job["id"], "top")
        with st.expander("匹配理由和 JD 要点"):
            jobcard.details(job, jd, titles)


st.html(jobcard.STYLE)
st.title("今日排名")
top = st.columns([1, 3], vertical_alignment="bottom")
shown = top[0].number_input("显示几个", 1, 50, config.DISPLAY_TOP_N)
top[1].button("立即补抓 JD", on_click=common.start_fetch)
scope = settings.load_scope(conn)
st.radio("看哪些岗位", list(SCOPE_NAMES), list(SCOPE_NAMES).index(scope), format_func=SCOPE_NAMES.get, key="scope", horizontal=True, on_change=on_scope,
         help="LLM 也只细看你选的这些。换了之后在后台细看打分，大约一分钟（正在补抓的话，要等它补完），看左边的进度，好了点「刷新页面」")
if message := st.session_state.pop("added", None):
    st.success(message)

with st.expander("手动添加岗位", expanded="add-error" in st.session_state):
    if error := st.session_state.pop("add-error", None):
        st.error(error)
    with st.form("add", border=False):
        st.text_input("链接", key="add-url")
        company, title = st.columns(2)
        company.text_input("公司", key="add-company")
        title.text_input("职位名", key="add-title", placeholder="Greenhouse、Lever、Ashby、Workday 可以不填")
        st.text_area("JD 正文（可选；网站读不到时粘贴）", key="add-text", height=120)
        st.form_submit_button("添加", on_click=on_add, key="add-submit")

applied = jobcard.load_applied()


only = list(settings.SCOPES[scope] or ()) or None


def open_jobs(status: str) -> list[dict]:
    rows = conn.cursor(row_factory=dict_row).execute(_JOBS, (status, only, only)).fetchall()
    return [r for r in rows if applied is None or not applied.has(r["url"], r["company"], r["title"])]


waiting = open_jobs("scored")
picked = final.pick(waiting, shown, final.chosen(conn))
failed = open_jobs("extraction_failed")
titles = {c.id: c.title for c in cards.load_all(conn)}
texts = dict(conn.execute("select jd_hash, cleaned_text from jd_documents where jd_hash = any(%s)",
                          ([j["jd_hash"] for j in picked + failed],)).fetchall())

if not picked:
    st.info("现在没有打过分的岗位。点「立即补抓 JD」会接着抽取和打分，或者等下一次岗位发现。"
            + ("也可以在上面改成看全部。" if only else ""))
for job in picked:
    show(job, texts.get(job["jd_hash"], ""))
if len(waiting) > len(picked):
    st.caption(f"还有 {len(waiting) - len(picked)} 个打过分的没有显示（同一公司最多 {config.MAX_PER_COMPANY} 个，已标要投的也算）")

if failed:
    st.subheader("没有抽取到要求的岗位")
    st.caption("LLM 的回复两次都不合格，缺少必备技能，不和上面的混排。")
    for job in failed:
        show(job, texts.get(job["jd_hash"], ""))

with st.expander("最近标记的"):
    jobcard.recent(conn, 10)
