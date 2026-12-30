"""待回答问题（§12）：申请表里程序不确定的必填项，由我回答。答完 worker 接着处理。

个人信息类的回答只写进本机 profile.yaml，数据库里只留一个引用；其他回答进答案库，以后遇到相同的问题直接用。
"""

import streamlit as st

import common
from common import plain
from workflow.apply import answers, private, queue
from workflow.apply.classify import question_norm
from workflow.apply.profile import Profile, ProfileError, save_custom

SCOPES = {"global": "所有公司都适用", "company": "只适用这家公司", "private": "只存本机，所有公司都适用"}

conn = common.connection()


def ask(run: dict, q: dict) -> tuple[str, str]:
    """一个问题，返回 (回答, 适用范围)。多选用换行分隔，和填表时一致。"""
    key = f"{run['id']}-{q['field_id']}"
    st.markdown(f"**{plain(q['label'])}**")
    if q["type"] == "checkbox" and len(q["options"]) == 1:
        value = q["options"][0] if st.checkbox("勾选", key=f"q-{key}") else ""
    elif q["options"] and q["multi"]:
        value = "\n".join(st.multiselect(q["label"], q["options"], key=f"q-{key}", placeholder="选一个或几个", label_visibility="collapsed"))
    elif q["options"]:
        value = st.selectbox(q["label"], q["options"], None, key=f"q-{key}", placeholder="选一个", label_visibility="collapsed") or ""
    elif q["type"] == "textarea":
        value = st.text_area(q["label"], key=f"q-{key}", label_visibility="collapsed")
    else:
        value = st.text_input(q["label"], key=f"q-{key}", label_visibility="collapsed",
                              placeholder="" if q["type"] == "text" else "选项太多没有列出来，填表时会按你写的去搜")
    if q["private"]:
        st.caption("这是个人信息，或者你的资料对不上这里的选项。回答只写进本机的 local/profile.yaml，不上传，下次遇到同样的问题直接用。")
        return value.strip(), "private"
    for old in similar(q["label"], run["company"]):
        st.caption(f"答过相似的问题：{plain(old['question_text'])} → {plain(old['answer_text'])}")
    only_here = answers.scope_of(q["label"], run["company"]) == "company"
    return value.strip(), st.radio("适用范围", SCOPES, 1 if only_here else 0, format_func=SCOPES.get, key=f"scope-{key}", horizontal=True,
                                   label_visibility="collapsed")


@st.cache_data(ttl=600, show_spinner="正在查答过的相似问题…")
def similar(label: str, company: str) -> list[dict]:
    return answers.similar(conn, label, company)


def send(run: dict, given: dict[str, tuple[str, str]]) -> str | None:
    """写入回答。返回错误说明，成功返回 None。"""
    if missing := [q["label"] for q in run["pending_questions"] if not given[q["field_id"]][0]]:
        return f"还没有回答：{'、'.join(missing)}"
    replies = {}
    for q in run["pending_questions"]:
        value, scope = given[q["field_id"]]
        if scope == "private" or private.contains(value, Profile.load()):      # 回答里写了姓名、邮箱这类，也只存本机
            try:
                ref = save_custom(question_norm(q["label"], run["company"]), value)
            except ProfileError as exc:
                return f"没能写进 local/profile.yaml：{exc}"
            replies[q["field_id"]] = {"answered": True, "value_ref": ref}
        else:
            replies[q["field_id"]] = {"text": value, "scope": scope}
    return None if queue.answer(conn, run["id"], replies) else "这份申请的状态已经变了，没有写入"


st.title("待回答问题")
if message := st.session_state.pop("answered", None):
    st.toast(message)
runs = queue.runs(conn, "waiting_answer")
if not runs:
    st.info("没有要你回答的问题。")
elif not queue.online(conn):
    st.caption("worker 没有运行。可以先回答，启动 worker 后会接着处理。")
for run in runs:
    with st.form(f"answers-{run['id']}"):
        st.markdown(f"**{plain(run['company'])}**　[{plain(run['title'])}](<{run['url']}>)")
        given = {q["field_id"]: ask(run, q) for q in run["pending_questions"]}
        with st.container(horizontal=True):
            sent = st.form_submit_button("提交回答", type="primary", key=f"send-{run['id']}")
            dropped = st.form_submit_button("放弃这份申请", key=f"drop-{run['id']}")
        if dropped:
            queue.abandon_unanswered(conn, run["id"])
            st.session_state["answered"] = "已放弃。改主意的话，可以在「审核队列」的「最近结束的」里重新排队"
            st.rerun()
        if sent:
            if error := send(run, given):
                st.error(error)
            else:
                similar.clear()
                st.session_state["answered"] = "已提交，worker 会接着处理这份申请"
                st.rerun()
