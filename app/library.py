"""答案库（§12）：我回答过的和批准过的开放题。只能改和删；新增由 worker 在回答或批准之后写入。"""

import streamlit as st
from psycopg.rows import dict_row

import common
from common import plain
from workflow.apply import answers, private
from workflow.apply.profile import Profile, ProfileError

SOURCES = {"user": "我回答的", "approved_draft": "批准过的草稿"}

conn = common.connection()


def refused(text: str) -> str | None:
    """答案库在云端，写了姓名、邮箱这类个人资料的不能存进来。"""
    if not text.strip():
        return "回答不能是空的；不想再用就删除"
    try:
        found = private.contains(text, Profile.load())
    except ProfileError as exc:
        return f"没有保存：读不了 local/profile.yaml，没法检查有没有个人资料（{exc}）"
    return "没有保存：里面有个人资料，而答案库存在云端。删掉这条，下次遇到这道题时选「只存本机」" if found else None


st.title("答案库")
if message := st.session_state.pop("saved", None):
    st.toast(message)
rows = conn.cursor(row_factory=dict_row).execute(
    "select id, question_text, answer_text, scope, company_norm, source, use_count from answers order by updated_at desc").fetchall()
st.caption(f"共 {len(rows)} 条。遇到完全相同的问题会直接用，相似的只作参考。个人信息类的回答不在这里，在本机 local/profile.yaml。")
for row in rows:
    where = "所有公司" if row["scope"] == "global" else f"只用于 {plain(row['company_norm'])}"
    with st.expander(f"{plain(row['question_text'])}　:gray[{where}　·　{SOURCES[row['source']]}　·　用过 {row['use_count']} 次]"):
        with st.form(f"answer-{row['id']}", border=False):
            text = st.text_area("回答", row["answer_text"], key=f"answer-text-{row['id']}", height="content")
            if st.form_submit_button("保存", type="primary", key=f"answer-save-{row['id']}"):
                if problem := refused(text):
                    st.error(problem)
                else:
                    answers.update(conn, row["id"], text.strip())
                    st.session_state["saved"] = "已保存"
                    st.rerun()
        with st.popover("删除"):
            st.write("确定删除？下次遇到这个问题会重新问你。")
            if st.button("确定删除", key=f"answer-delete-{row['id']}"):
                answers.delete(conn, row["id"])
                st.session_state["saved"] = "已删除"
                st.rerun()
