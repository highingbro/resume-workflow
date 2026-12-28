"""经历库页：事实卡片的增删改。保存后重算这张卡片的向量和全部岗位的分数。"""

from collections import Counter

import streamlit as st
from pydantic import ValidationError

import common
from workflow.extract.rules import load_taxonomy
from workflow.rag import cards
from workflow.rag.cards import KINDS, Card
from workflow.rank import final, rough

KIND_NAMES = {"work": "实习", "project": "项目", "course": "课程", "research": "科研", "skills": "技能栏"}

_MISSING_SKILLS = """
select s, count(*) from jobs j, jsonb_array_elements_text(j.features->'rule_skills') s
where j.is_active and j.status <> 'filtered_out'
  and s not in (select unnest(skills) from experience_items)
group by s order by 2 desc, 1 limit 15
"""

# 核对过的草稿里只留下真正引用到的编号；同一道题重写几稿只算一次
_CITED = """
select card, count(distinct (coalesce(d.run_id::text, d.job_id::text), d.question))
from drafts d, jsonb_object_keys(d.citations->'texts') card where d.check_passed is not null group by card
"""

conn = common.connection()
names = list(load_taxonomy().technical)


def apply(message: str) -> None:
    rough.score(conn, Counter())
    final.score(conn, Counter())
    st.session_state["done"] = message
    st.rerun()


def edit_form(card: Card | None, new_id: str = "") -> None:
    key = card.id if card else "new"
    with st.form(f"form-{key}", border=False):
        left, middle, right = st.columns([1, 2, 2])
        kind = left.selectbox("类型", KINDS, KINDS.index(card.kind) if card else 0, format_func=KIND_NAMES.get, key=f"kind-{key}")
        org = middle.text_input("机构", card.org or "" if card else "", key=f"org-{key}")
        period = right.text_input("时间", card.period or "" if card else "", key=f"period-{key}")
        title = st.text_input("标题", card.title if card else "", key=f"title-{key}")
        statement = st.text_area("事实（英文，1–3 句，只写一件事）", card.statement if card else "", height=120, key=f"statement-{key}")
        skills = st.multiselect("技能（只能选词表里的标准名）", names, card.skills if card else [], key=f"skills-{key}")
        if st.form_submit_button("保存", type="primary", key=f"save-{key}"):
            try:
                changed = Card(id=card.id if card else new_id, kind=kind, title=title, org=org or None,
                               period=period or None, statement=statement, skills=skills)
            except ValidationError:
                st.error("标题和事实都要填")
                return
            with st.spinner("正在保存并重算排名…"):
                cards.save(conn, [changed])
            apply(f"已保存 {changed.id}")
    if card:
        with st.popover("删除"):
            st.write(f"确定删除 {card.id}？删了不能恢复。")
            if st.button("确定删除", key=f"delete-{card.id}"):
                cards.delete(conn, card.id)
                apply(f"已删除 {card.id}")


st.title("经历库")
if message := st.session_state.pop("done", None):
    st.toast(message)

library = cards.load_all(conn)
st.caption(f"共 {len(library)} 张卡片，{len({s for c in library for s in c.skills})} 个技能。岗位匹配和开放题草稿都只用这里的内容。")

with st.expander("新增卡片"):
    edit_form(None, cards.next_id(library))

with st.expander("岗位常要求、但卡片里没有的技能"):
    missing = conn.execute(_MISSING_SKILLS).fetchall()
    st.caption("会的话就加到对应的卡片里，不会的不要加：匹配分会虚高，写草稿时也会引用。")
    st.dataframe([{"技能": s, "提到它的岗位数": n} for s, n in missing], hide_index=True, width="content")

shown = st.pills("类型", [k for k in KINDS if any(c.kind == k for c in library)], format_func=KIND_NAMES.get)
cited = dict(conn.execute(_CITED).fetchall())
for item in library:
    if shown and item.kind != shown:
        continue
    with st.expander(f"**{item.id}**　{item.title}　·　{KIND_NAMES[item.kind]}" + (f"　·　草稿引用过 {cited[item.id]} 次" if item.id in cited else "")):
        edit_form(item)
