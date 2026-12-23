"""LLM 用量与免费额度（§7 llm_usage）。

只用百炼的免费额度：每个模型约 LLM_TOKEN_CAP（100 万）token，换模型由用户手动改 LLM_MODEL。
用量按模型累计，从数据库读，因为 Actions 和本机共用同一份额度。剩余不足 LLM_TOKEN_MARGIN 就不再发起新调用，
剩下的岗位留到换了模型之后。

注意：这里只算得到 workflow 自己的调用。tracker 用同一个 key 和模型调用时不会记在这里，
真正的保险是百炼控制台的「免费额度用完即停」。
"""

from __future__ import annotations

import psycopg

from workflow import config
from workflow.llm.client import LLMReply


class QuotaExhausted(Exception):
    """当前模型的免费额度快用完了。"""


def used_tokens(conn: psycopg.Connection, model: str) -> int:
    row = conn.execute("select coalesce(sum(prompt_tokens + completion_tokens), 0) from llm_usage where model = %s",
                       (model,)).fetchone()
    return int(row[0])


def ensure_budget(conn: psycopg.Connection, model: str | None = None) -> int:
    """返回还能用的 token 数；不足 LLM_TOKEN_MARGIN 时抛 QuotaExhausted。"""
    left = config.LLM_TOKEN_CAP - used_tokens(conn, model or config.LLM_MODEL)
    if left < config.LLM_TOKEN_MARGIN:
        raise QuotaExhausted(f"剩余约 {max(left, 0)} token")
    return left


def record(conn: psycopg.Connection, step: str, reply: LLMReply | None, *, model: str | None = None, ok: bool,
           job_id: int | None = None, run_id: str | None = None, discovery_run_id: int | None = None) -> None:
    """记一次调用。reply 为 None 表示请求没拿到回复（不计 token）。

    模型名一律用请求时的名字，不用接口返回的：两者写法可能不同，那样 used_tokens 就按名字对不上，额度永远不减。
    """
    conn.execute(
        "insert into llm_usage (step, job_id, run_id, discovery_run_id, model, prompt_tokens, completion_tokens, "
        "latency_ms, ok) values (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (step, job_id, run_id, discovery_run_id, model or config.LLM_MODEL,
         reply.prompt_tokens if reply else 0, reply.completion_tokens if reply else 0,
         reply.latency_ms if reply else None, ok))
