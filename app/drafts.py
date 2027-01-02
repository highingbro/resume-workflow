"""开放题草稿的显示：审核队列和手动投递清单共用（§10、§12）。"""

from __future__ import annotations

import streamlit as st

from common import plain
from workflow.apply import drafting

_PROBLEMS = {"no citation": "没有写出处", "cites ids that were not given": "引用了不存在的编号", "numbers not in the cited text": "出处里没有这个数字",
             "skills not in the cited text": "出处里没有这个技能", "names not in the cited text": "出处里没有这个名字",
             "said about the applicant but only in the job description": "说的是你，但只有 JD 里提到，经历里没有",
             "copies the job description": "照抄了 JD", "mostly repeats the job description": "大半在复述 JD，没有说你自己",
             "empty answer": "没有内容", "too long": "太长"}


def problem(text: str) -> str:
    name, _, detail = text.partition(":")
    return _PROBLEMS.get(name, name) + (f"：{detail.strip()}" if detail and name not in ("too long", "mostly repeats the job description") else "")


def show(draft: dict) -> None:
    """逐句显示，没通过出处校验的标红；下面列出引用到的原文。"""
    failed: dict[str, list[str]] = {}
    for e in draft["check_errors"]:
        failed.setdefault(e["sentence"], []).append(problem(e["problem"]))
    parts = []
    for sentence in drafting.split(draft["text"]):
        shown = f"{plain(drafting.strip_citations(sentence))} :gray[{plain(' '.join(f'[{c}]' for c in drafting.cited(sentence)))}]"
        parts.append(f":red[{shown}（{plain('；'.join(failed[sentence]))}）]" if sentence in failed else shown)
    st.markdown("  \n".join(parts))
    if whole := failed.get(""):
        st.markdown(f":red[{plain('；'.join(whole))}]")
    if draft["sources"]:
        st.caption("  \n".join(f"{i}　{plain(text)}" for i, text in draft["sources"].items()))
