"""手动投递清单（§12）：自己去网站投的岗位。附开放题草稿，顺便记下每份花了多久；登记到 tracker 失败的在这里重试。

贴进来的题目先查以前的回答，没有才写草稿；改好的文字可以存进答案库，下一份直接用。
常用资料从本机 profile.yaml 读出来，方便复制，不经过云端。
"""

import re

import streamlit as st
from psycopg.rows import dict_row

import common
import drafts
import jobcard
from common import PLATFORMS, plain
from workflow import decide
from workflow.apply import answers, drafting, private, queue
from workflow.apply.classify import question_norm
from workflow.apply.profile import Profile, ProfileError, custom_ref, save_custom
from workflow.llm import client, usage
from workflow.rag import cards

_TODO = """
select j.id, j.company, j.company_norm, j.title, j.platform, j.url, j.score, j.manual_reason, j.reasons,
  (select r.error from apply_runs r where r.job_id = j.id and r.status in ('blocked', 'rejected') order by r.created_at desc limit 1) as error
from jobs j where j.user_status = 'manual_todo' order by j.score desc nulls last, j.id
"""
# 还没开始处理的；开始之后的进展看「审核队列」
_QUEUED = """
select j.id, j.company, j.company_norm, j.title, j.platform, j.url, j.score, j.manual_reason, j.reasons, null as error
from jobs j join apply_runs r on r.job_id = j.id and r.status = 'queued' where j.user_status = 'apply' order by j.score desc nulls last, j.id
"""
# 每道题只要最后一稿
_DRAFTS = """
select distinct on (job_id, question) id, job_id, question, text, check_passed, coalesce(check_errors, '[]') as check_errors,
  coalesce(citations->'texts', '{}') as sources
from drafts where run_id is null and job_id = any(%s) and check_passed is not null order by job_id, question, id desc
"""
WHY = {"blocked": "自动填表被拦截", "rejected": "平台拒收了自动填表的那次提交"}

SCOPES = {"global": "所有公司都适用", "company": "只适用这家公司"}
# 填表时常要复制的，按这个顺序显示；没填的不显示
_COPY = {"姓名": "profile.full_name", "邮箱": "profile.email", "电话": "profile.phone", "LinkedIn": "profile.linkedin", "GitHub": "profile.github",
         "城市": "profile.city", "州": "profile.state", "邮编": "profile.zip", "学校": "profile.school", "学位": "profile.degree", "专业": "profile.major",
         "入学": "profile.enroll_date", "毕业": "profile.grad_date"}
_JOB_FIELDS = {"公司": "company", "职位": "title", "开始": "start_date", "结束": "end_date"}

conn = common.connection()
try:
    profile = Profile.load()
except ProfileError:
    profile = None


def copyable(items: dict[str, str]) -> None:
    columns = st.columns(4)
    for i, (label, ref) in enumerate((label, ref) for label, ref in items.items() if profile.value(ref)):
        with columns[i % 4]:
            st.caption(label)
            st.code(profile.value(ref), language=None, wrap_lines=True)


def show_profile() -> None:
    with st.expander("常用资料（从本机读取，点右上角复制）"):
        if profile is None:
            st.caption("读不了 local/profile.yaml")
            return
        copyable(_COPY)
        n = 0
        while profile.value(f"profile.employment.{n}.company"):
            st.caption(f"第 {n + 1} 段工作经历")
            copyable({label: f"profile.employment.{n}.{key}" for label, key in _JOB_FIELDS.items()})
            n += 1


def on_start(job: dict) -> None:
    decide.start_timing(job)


def on_done(job: dict) -> None:
    decide.mark_applied(conn, job["id"])
    minutes = decide.finish_timing(job["id"])
    st.session_state["done"] = f"已标为投完：{job['company']}" + (f"，用了 {minutes} 分钟" if minutes is not None else "")
    st.session_state["search"] = ""                          # 搜到的那个已经不在清单里了，回到完整的清单


def on_undo(job: dict) -> None:
    if not decide.undo(conn, job["id"]):
        st.session_state["done"] = "这份申请已经开始处理，不能撤销"


def answered(job: dict, question: str) -> tuple[str | None, list[dict]]:
    """以前怎么答的：(完全相同的题目的回答, 相似的题目)。个人信息类的只在本机找。"""
    own = profile.value(custom_ref(question_norm(question, job["company"]))) if profile else None
    if own:
        return own, []
    found = answers.exact(conn, question, job["company"], job["company_norm"], job["id"])
    return (answers.text(conn, found), []) if found else (None, answers.similar(conn, question, job["company"]))


def on_find(job: dict) -> None:
    """贴进来的题目：答过一样的直接显示，有相似的先给我看，都没有就写草稿。"""
    question = " ".join(st.session_state[f"question-{job['id']}"].split())
    if not question:
        return
    same, similar = answered(job, question)
    if same or similar:
        st.session_state["found"] = {"job": job["id"], "question": question, "same": same, "similar": similar}
    else:
        write(job["id"], question)


def on_write(job_id: int, question: str) -> None:
    write(job_id, question)


def write(job_id: int, question: str) -> None:
    st.session_state.pop("found", None)
    try:
        with st.spinner("正在写草稿…"):
            drafting.write_checked(conn, job_id, question)
        st.session_state[f"question-{job_id}"] = ""
    except (usage.QuotaExhausted, client.LLMCallError) as exc:
        st.session_state["draft-error"] = (job_id, f"没能写草稿：{exc}")


def on_save(job: dict, question: str, key: str) -> None:
    """改好的文字存起来，下次遇到同样的题直接用。带个人资料的只存本机。"""
    text, scope = st.session_state[f"text-{key}"].strip(), st.session_state[f"scope-{key}"]
    if not text:
        st.session_state["done"] = "没有内容，没有保存"
    elif profile is None:
        st.session_state["done"] = "没有保存：读不了 local/profile.yaml，没法检查有没有个人资料"
    elif private.contains(text, profile):
        try:
            save_custom(question_norm(question, job["company"]), text)
            st.session_state["done"] = "里面有个人资料，只存在本机"
        except ProfileError as exc:
            st.session_state["done"] = f"没有保存：{exc}"
    else:
        answers.save(conn, question, text, company=job["company"], company_norm=job["company_norm"], scope=scope, category="open", source="user")
        st.session_state["done"] = "已存进答案库"


def show_found(job: dict) -> None:
    found = st.session_state.get("found")
    if not found or found["job"] != job["id"]:
        return
    st.markdown(f"**{plain(found['question'])}**")
    if found["same"]:
        st.caption("以前答过一样的题：")
        st.code(found["same"], language=None, wrap_lines=True)
    for old in found["similar"]:
        st.caption(f"相似的题：{plain(old['question_text'])}")
        st.code(old["answer_text"], language=None, wrap_lines=True)
    st.button("都不合适，写一篇新的草稿", key=f"write-{job['id']}", on_click=on_write, args=(job["id"], found["question"]))


def keep(job: dict, draft: dict) -> None:
    """每篇草稿下面：改好之后存进答案库。"""
    key = f"{job['id']}-{draft['id']}"
    with st.popover("改好后存进答案库"):
        st.text_area("回答", drafting.strip_citations(draft["text"]), key=f"text-{key}", height="content")
        here = answers.scope_of(draft["question"], job["company"], list(draft["sources"])) == "company"
        st.radio("适用范围", SCOPES, 1 if here else 0, format_func=SCOPES.get, key=f"scope-{key}", horizontal=True)
        st.button("保存", key=f"save-{key}", type="primary", on_click=on_save, args=(job, draft["question"], key))


def show_drafts(job: dict, written: list[dict]) -> None:
    with st.expander(f"开放题草稿（{len(written)}）", expanded=job["id"] in (st.session_state.get("draft-error", (None,))[0], (st.session_state.get("found") or {}).get("job"))):
        for d in written:
            st.markdown(f"**{plain(d['question'])}**" + ("" if d["check_passed"] else "　:red[没有通过出处校验，标红的句子请核对或改掉]"))
            st.code(drafting.strip_citations(d["text"]), language=None, wrap_lines=True)
            keep(job, d)
            drafts.show(d)
        if not written:
            st.caption("worker 会自动写两道常见题的草稿（为什么想做这个岗位、为什么想来这家公司）")
        if (error := st.session_state.get("draft-error")) and error[0] == job["id"]:
            st.error(error[1])
            del st.session_state["draft-error"]
        st.text_area("申请表上还有别的问题？粘贴题目，先找以前的回答，没有再写草稿", key=f"question-{job['id']}", height=68)
        st.button("找回答", key=f"find-{job['id']}", on_click=on_find, args=(job,))
        show_found(job)


def searched(jobs: list[dict]) -> list[dict]:
    """公司名、职位名或平台里含有搜索框里的每个词。不管大小写、空格和标点：tdsynnex 能找到 TD Synnex，hpe 能找到 Hewlett Packard Enterprise。"""
    squeeze = lambda text: re.sub(r"[\W_]+", "", text.lower())                 # noqa: E731
    words = [w for w in map(squeeze, st.session_state.get("search", "").split()) if w]
    text = {j["id"]: squeeze(j["company"] + j["title"] + PLATFORMS[j["platform"]]) for j in jobs}
    initials = {j["id"]: "".join(w[0] for w in re.findall(r"\w+", j["company"].lower())) for j in jobs}
    return [j for j in jobs if all(w in text[j["id"]] or len(w) > 1 and initials[j["id"]].startswith(w) for w in words)]


def listing(everything: list[dict]) -> None:
    jobs = searched(everything)
    if not jobs:
        st.caption("没有符合搜索的" if everything else "没有")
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

show_profile()
st.caption("打开职位页之前点「开始投」，提交之后点「投完了」。没点过「开始投」也可以直接点「投完了」，只是不计时。")
todo = rows(_TODO)
st.text_input(f"搜索（清单里有 {len(todo)} 个）", key="search", placeholder="公司名、简称、职位名或平台（如 workday），输入后按回车")
listing(todo)
st.subheader("排队等自动填表")
st.caption("启动 worker 后会自动处理，进展看「审核队列」。急着投的也可以先自己投，投完点「投完了」。")
listing(rows(_QUEUED))
