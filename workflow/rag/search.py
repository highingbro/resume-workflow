"""经历库混合检索（§11）：全文和向量各查一路，用 RRF 合并，SQL 在 db/migrations/020_search.sql。

全文那一路只放 JD 的必备技能名，用 or 连接。整句问题拿去查，会要求一张卡片同时包含所有词，几乎不会命中，
就退化成纯向量检索了；所以问题原文只用来算向量。
"""

from __future__ import annotations

import psycopg

from workflow import config
from workflow.rag import embed
from workflow.rag.cards import SKILLS_ONLY, Card


def keywords(skills: list[str]) -> str:
    return " or ".join(f'"{s}"' if " " in s else s for s in (s.replace('"', " ").strip().lower() for s in skills) if s)


def facts(conn: psycopg.Connection, question: str, skills: list[str], limit: int = config.FACTS_PER_QUESTION) -> list[Card]:
    """和问题、岗位要求最相关的事实卡片。只列技能名的卡片没有事实可引用，不要。"""
    vector = embed.to_pg(embed.embed([question])[0])
    rows = conn.execute("select id, kind, title, org, period, statement, skills from hybrid_search_facts(%s, %s::vector, %s) "
                        "where kind <> %s", (keywords(skills), vector, limit, SKILLS_ONLY)).fetchall()
    return [Card.model_construct(**dict(zip(Card.model_fields, row))) for row in rows]
