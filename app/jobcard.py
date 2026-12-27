"""岗位卡片：今日排名和标注页共用的显示和按钮（§12）。"""

from __future__ import annotations

import psycopg
import streamlit as st
from psycopg.rows import dict_row

from common import PLATFORMS, plain
from workflow import config, decide, tracker_bridge

FLAGS = {"graduation_unclear": "毕业时间写得不清楚", "graduation": "毕业时间不符", "phd_only": "只招博士",
         "year_level": "只招本科某个年级", "bachelor_only": "只写了招在读本科生，硕士能不能投要确认", "term": "学期不符", "term_not_remote": "这个学期只考虑远程，岗位不是远程"}

COLUMNS = """id, company, company_norm, title, platform, url, locations, date_posted, score, rough_score, features, reasons, jd_hash,
  'manual' = any(sources) as manual"""

# JD 框和左边的匹配理由一样高，JD 更长时才出现滚动条。JD 脱离文档流，这一行的高度就只由左边决定；
# 左边很短（没抽取到要求）或窗口太窄、两栏上下排时，至少留 JD_MIN_HEIGHT。
JD_MIN_HEIGHT = 360
STYLE = f"""<style>
[data-testid="stColumn"]:has([class*="st-key-jd-"]) {{ position: relative; min-height: {JD_MIN_HEIGHT}px; }}
[class*="st-key-jd-"] {{ position: absolute; inset: 0; overflow-y: auto; }}
</style>"""


def load_applied() -> tracker_bridge.Applied | None:
    """tracker 里投过的岗位；读不了就明说没有查重。"""
    try:
        return tracker_bridge.Applied.load(config.TRACKER_DB_PATH)
    except tracker_bridge.TrackerUnavailable as exc:
        st.warning(f"没有和 tracker 查重，下面可能有投过的岗位：{exc}")
        return None


# ---------- 按钮 ----------

def on_undo(conn: psycopg.Connection, job_id: int) -> None:
    if not decide.undo(conn, job_id):
        st.toast("这份申请已经开始处理，不能撤销")


def buttons(conn: psycopg.Connection, job_id: int, sample: str) -> None:
    with st.container(horizontal=True, horizontal_alignment="right"):
        st.button("要投", key=f"apply-{job_id}", type="primary", on_click=decide.decide, args=(conn, job_id, "apply", sample))
        st.button("不投", key=f"skip-{job_id}", on_click=decide.decide, args=(conn, job_id, "skip", sample))
        st.button("资格不符", key=f"ineligible-{job_id}", on_click=decide.decide, args=(conn, job_id, "skip", sample, True),
                  help="JD 写明你不能投，比如只收本科生。不算「不喜欢」，不用来训练模型")


def recent(conn: psycopg.Connection, limit: int, sample: str | None = None) -> None:
    """最近标记的几个，可以撤销。"""
    rows = conn.cursor(row_factory=dict_row).execute(
        "select j.id, j.company, j.title, l.label, coalesce((l.features->>'ineligible')::boolean, false) as ineligible "
        "from labels l join jobs j on j.id = l.job_id where j.user_status <> 'manual_applied' "
        "and (%(sample)s::text is null or l.sample_reason = %(sample)s) order by l.labeled_at desc limit %(limit)s",
        {"sample": sample, "limit": limit}).fetchall()
    for row in rows:
        left, right = st.columns([6, 1], vertical_alignment="center")
        verdict = "资格不符" if row["ineligible"] else "要投" if row["label"] == "apply" else "不投"
        left.markdown(f"{verdict}　{plain(row['company'])}　{plain(row['title'])}")
        right.button("撤销", key=f"undo-{row['id']}", on_click=on_undo, args=(conn, row["id"]))


# ---------- 内容 ----------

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


def header(job: dict, applied: tracker_bridge.Applied | None, show_score: bool = True) -> None:
    f = job["features"] or {}
    score = f"**{job['score'] * 100:.0f}**　" if show_score and job["score"] is not None else ""
    st.markdown(f"{score}**{plain(job['company'])}**　[{plain(job['title'])}](<{job['url']}>)")
    facts = ["手动添加" if job["manual"] else "", PLATFORMS[job["platform"]], "、".join(job["locations"][:3]) + ("…" if len(job["locations"]) > 3 else ""),
             f"{job['date_posted'].astimezone():%m-%d} 发布" if job["date_posted"] else "",
             f"必备 {f['must_met']}/{f['must_total']}" if f.get("must_total") else "", f.get("direction", "")]
    st.caption(plain("　·　".join(filter(None, facts))))
    notes = [FLAGS.get(flag, flag) for flag in f.get("flags", [])]
    if applied and (roles := applied.at(job["company"])):
        notes.append(f"在这家投过 {len(roles)} 个：{'、'.join(roles[:3])}{'…' if len(roles) > 3 else ''}")
    if notes:
        st.caption(f":orange[{plain('；'.join(notes))}]")


def details(job: dict, jd: str, titles: dict[str, str]) -> None:
    """左边是匹配理由，右边是 JD。用之前页面里要先放 st.html(STYLE)。"""
    reasons, text = st.columns(2)
    with reasons:
        why(job, titles)
    with text.container(border=True, key=f"jd-{job['id']}"):
        st.text(jd)
