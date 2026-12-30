"""答案库（§10）：我回答过的非敏感问题，和我批准过的开放题。

worker 在 ask_user 恢复后写我的回答、在 review 恢复后写批准过的草稿；手动投递页由我点保存才写。敏感回答永远不进这里（表上也有约束）。
- 问题规范化后完全相同：直接用，审核时标「来自答案库」；
- 只是相似：给我看作建议，或给写草稿时作参考，不自动用；
- 只适用某家公司的（如 Why X），不跨公司复用；问「这个岗位」的，也不给同公司的别的岗位用。
"""

from __future__ import annotations

import re

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from workflow import config
from workflow.apply.classify import COMPANY, FOLLOWS, question_norm
from workflow.rag import embed

_ABOUT_COMPANY = re.compile(r"\b(why|interest(s|ed)?|excite[sd]?|motivates?|draws|this (role|position|job|team|internship|company)|our|join)\b", re.I)
_ABOUT_JOB = re.compile(r"\b(this|the) (role|position|job|internship|opportunity)\b", re.I)


def scope_of(label: str, company: str, citations: list[str] | None = None) -> str:
    """默认适用全局还是只适用这家公司：问的是这家公司、跟着上一题走、或者引用了它的 JD，就不能给别家用。"""
    if FOLLOWS in label or COMPANY in question_norm(label, company) or _ABOUT_COMPANY.search(label):
        return "company"
    return "company" if any(c.startswith("J") for c in citations or []) else "global"


def exact(conn: psycopg.Connection, label: str, company: str, company_norm: str, job_id: int) -> int | None:
    """规范化后完全相同的问题。先找这家公司的，再找全局的。

    问「这个岗位」的，只有这个岗位自己写过草稿的才能用：同公司另一个岗位的回答说的是另一份工作。
    """
    this_job = not _ABOUT_JOB.search(label) or conn.execute(
        "select exists (select 1 from drafts where job_id = %s and question = %s)", (job_id, label)).fetchone()[0]
    row = conn.execute("select id from answers where question_norm = %s and (scope = 'global' or (company_norm = %s and %s)) "
                       "order by scope = 'company' desc limit 1", (question_norm(label, company), company_norm, this_job)).fetchone()
    return row[0] if row else None


def similar(conn: psycopg.Connection, label: str, company: str, *, source: str | None = None, limit: int = 2) -> list[dict]:
    """相似的问题，最像的在前。只作建议或参考。"""
    vector = embed.to_pg(embed.embed([question_norm(label, company)])[0])
    return conn.cursor(row_factory=dict_row).execute(
        "select * from (select id, question_text, answer_text, scope, company_norm, source, "
        "1 - (question_embedding <=> %(v)s::vector) as similarity from answers "
        "where question_embedding is not null and (%(source)s::text is null or source = %(source)s)) a "
        "where similarity >= %(min)s order by similarity desc limit %(limit)s",
        {"v": vector, "source": source, "min": config.ANSWER_SIMILARITY, "limit": limit}).fetchall()


def save(conn: psycopg.Connection, label: str, text: str, *, company: str, company_norm: str, scope: str, category: str,
         source: str, citations: list[str] | None = None) -> int:
    """同一问题、同一适用范围只留一条，后写的覆盖。"""
    normalized = question_norm(label, company)
    vector = embed.to_pg(embed.embed([normalized])[0])
    return conn.execute(
        "insert into answers (question_text, question_norm, question_embedding, category, answer_text, scope, company_norm, source, citations) "
        "values (%s, %s, %s, %s, %s, %s, %s, %s, %s) on conflict (question_norm, scope, company_norm) do update set "
        "question_text = excluded.question_text, category = excluded.category, answer_text = excluded.answer_text, "
        "source = excluded.source, citations = excluded.citations, updated_at = now() returning id",
        (label, normalized, vector, category, text, scope, company_norm if scope == "company" else None, source,
         Jsonb(citations) if citations is not None else None)).fetchone()[0]


def text(conn: psycopg.Connection, answer_id: int) -> str | None:
    row = conn.execute("select answer_text from answers where id = %s", (answer_id,)).fetchone()
    return row[0] if row else None


def update(conn: psycopg.Connection, answer_id: int, new_text: str) -> None:
    conn.execute("update answers set answer_text = %s, updated_at = now() where id = %s", (new_text, answer_id))


def delete(conn: psycopg.Connection, answer_id: int) -> None:
    conn.execute("delete from answers where id = %s", (answer_id,))


def mark_used(conn: psycopg.Connection, answer_ids: list[int]) -> None:
    conn.execute("update answers set use_count = use_count + 1 where id = any(%s)", (answer_ids,))
