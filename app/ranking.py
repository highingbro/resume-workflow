"""今日排名（§12）：没标注、仍开放、没投过的岗位里分数最高的几个，逐个点要投或不投。手动添加的排在最前。"""

import streamlit as st
from psycopg.rows import dict_row

import common
from common import PLATFORMS, plain
from workflow import config, decide, manual_add, tracker_bridge
from workflow.rag import cards
from workflow.rank import final

FLAGS = {"graduation_unclear": "毕业时间写得不清楚", "graduation": "毕业时间不符", "phd_only": "只招博士",
         "year_level": "只招本科某个年级", "bachelor_only": "只写了招在读本科生，硕士能不能投要确认", "term": "学期不符", "term_not_remote": "这个学期只考虑远程，岗位不是远程"}

_JOBS = """
select id, company, company_norm, title, platform, url, locations, date_posted, score, rough_score, features, reasons, jd_hash,
  'manual' = any(sources) as manual
from jobs where status = %s and is_active and user_status = 'none'
order by manual desc, score desc nulls last, rough_score desc nulls last, id
"""
_RECENT = """
select j.id, j.company, j.title, l.label from labels l join jobs j on j.id = l.job_id
where j.user_status <> 'manual_applied' order by l.labeled_at desc limit 10
"""

# JD 框和左边的匹配理由一样高，JD 更长时才出现滚动条。JD 脱离文档流，这一行的高度就只由左边决定；
# 左边很短（没抽取到要求）或窗口太窄、两栏上下排时，至少留 JD_MIN_HEIGHT。
JD_MIN_HEIGHT = 360
_STYLE = f"""<style>
[data-testid="stColumn"]:has([class*="st-key-jd-"]) {{ position: relative; min-height: {JD_MIN_HEIGHT}px; }}
[class*="st-key-jd-"] {{ position: absolute; inset: 0; overflow-y: auto; }}
</style>"""

conn = common.connection()


def on_decide(job_id: int, label: str) -> None:
    decide.decide(conn, job_id, label)


def on_undo(job_id: int) -> None:
    if not decide.undo(conn, job_id):
        st.toast("这份申请已经开始处理，不能撤销")


def on_add() -> None:
    values = {name: st.session_state[f"add-{name}"] for name in ("url", "company", "title", "text")}
    try:
        _, st.session_state["added"] = manual_add.add(conn, **values)
    except manual_add.CannotAdd as exc:
        st.session_state["add-error"] = str(exc)
        return
    for name in values:
        st.session_state[f"add-{name}"] = ""


def requirement(row: dict, titles: dict[str, str]) -> str:
    names = " / ".join(f"**{plain(s)}**" if s in row["hits"] else plain(s) for s in row["skills"])
    line = f"{'✅' if row['hits'] else '❌'} {names}"
    if row["card"]:
        line += f" ← {row['card']} {plain(titles.get(row['card'], '（卡片已删除）'))}"
    if 0 < row.get("weight", 1) < 1:
        line += "（只在课程里用过，分数打折）"
    return line + (f"  \n:gray[{plain(row['sentence'].lstrip('-•* '))}]" if row["sentence"] else "")


def why(job: dict, titles: dict[str, str]) -> None:
    reasons = job["reasons"] or {}
    for name, key in (("必备", "must"), ("加分", "nice")):
        if rows := reasons.get(key):
            st.markdown(f"**{name}**：满足 {sum(bool(r['hits']) for r in rows)}/{len(rows)}")
            st.markdown("\n".join(f"- {requirement(r, titles)}" for r in rows))
        elif reasons:
            st.caption(f"JD 里没有写{name}技能")
    if card := reasons.get("closest"):
        st.markdown(f"**和职责最像的经历**：{card} {plain(titles.get(card, '（卡片已删除）'))}")


def show(job: dict, jd: str, titles: dict[str, str], applied: tracker_bridge.Applied | None) -> None:
    f = job["features"] or {}
    with st.container(border=True):
        left, right = st.columns([4, 1], vertical_alignment="center")
        score = f"**{job['score'] * 100:.0f}**　" if job["score"] is not None else ""
        left.markdown(f"{score}**{plain(job['company'])}**　[{plain(job['title'])}](<{job['url']}>)")
        facts = ["手动添加" if job["manual"] else "", PLATFORMS[job["platform"]], "、".join(job["locations"][:3]) + ("…" if len(job["locations"]) > 3 else ""),
                 f"{job['date_posted'].astimezone():%m-%d} 发布" if job["date_posted"] else "",
                 f"必备 {f['must_met']}/{f['must_total']}" if f.get("must_total") else "", f.get("direction", "")]
        left.caption(plain("　·　".join(filter(None, facts))))
        notes = [FLAGS.get(flag, flag) for flag in f.get("flags", [])]
        if applied and (roles := applied.at(job["company"])):
            notes.append(f"在这家投过 {len(roles)} 个：{'、'.join(roles[:3])}{'…' if len(roles) > 3 else ''}")
        if notes:
            left.caption(f":orange[{plain('；'.join(notes))}]")
        with right.container(horizontal=True, horizontal_alignment="right"):
            st.button("要投", key=f"apply-{job['id']}", type="primary", on_click=on_decide, args=(job["id"], "apply"))
            st.button("不投", key=f"skip-{job['id']}", on_click=on_decide, args=(job["id"], "skip"))
        with st.expander("匹配理由和 JD 要点"):
            reasons, text = st.columns(2)
            with reasons:
                why(job, titles)
            with text.container(border=True, key=f"jd-{job['id']}"):
                st.text(jd)


st.html(_STYLE)
st.title("今日排名")
top = st.columns([1, 3], vertical_alignment="bottom")
shown = top[0].number_input("显示几个", 1, 50, config.DISPLAY_TOP_N)
top[1].button("立即补抓 JD", on_click=common.start_fetch)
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

try:
    applied = tracker_bridge.Applied.load(config.TRACKER_DB_PATH)
except tracker_bridge.TrackerUnavailable as exc:
    applied = None
    st.warning(f"没有和 tracker 查重，下面可能有投过的岗位：{exc}")


def open_jobs(status: str) -> list[dict]:
    rows = conn.cursor(row_factory=dict_row).execute(_JOBS, (status,)).fetchall()
    return [r for r in rows if applied is None or not applied.has(r["url"], r["company"], r["title"])]


waiting = open_jobs("scored")
picked = final.pick(waiting, shown, final.chosen(conn))
failed = open_jobs("extraction_failed")
titles = {c.id: c.title for c in cards.load_all(conn)}
texts = dict(conn.execute("select jd_hash, cleaned_text from jd_documents where jd_hash = any(%s)",
                          ([j["jd_hash"] for j in picked + failed],)).fetchall())

if not picked:
    st.info("现在没有打过分的岗位。点「立即补抓 JD」会接着抽取和打分，或者等下一次岗位发现。")
for job in picked:
    show(job, texts.get(job["jd_hash"], ""), titles, applied)
if len(waiting) > len(picked):
    st.caption(f"还有 {len(waiting) - len(picked)} 个打过分的没有显示（同一公司最多 {config.MAX_PER_COMPANY} 个，已标要投的也算）")

if failed:
    st.subheader("没有抽取到要求的岗位")
    st.caption("LLM 的回复两次都不合格，缺少必备技能，不和上面的混排。")
    for job in failed:
        show(job, texts.get(job["jd_hash"], ""), titles, applied)

if recent := conn.execute(_RECENT).fetchall():
    with st.expander("最近标记的"):
        for job_id, company, title, label in recent:
            left, right = st.columns([6, 1], vertical_alignment="center")
            left.markdown(f"{'要投' if label == 'apply' else '不投'}　{plain(company)}　{plain(title)}")
            right.button("撤销", key=f"undo-{job_id}", on_click=on_undo, args=(job_id,))
