"""一道题有没有现成的答案：规则 → 本机的资料和预设 → 答案库 → LLM 分类。

自动申请（nodes.py）和 Workday 插件（questions.py）共用，两边的顺序和隐私规则才不会走样。
"""

from __future__ import annotations

from dataclasses import dataclass

import psycopg

from workflow.apply import answers, classify, options
from workflow.apply.profile import Profile, custom_ref
from workflow.llm import client, usage


@dataclass(frozen=True)
class Found:
    category: str                                # basic / sensitive / known / open / ask_user
    ref: str | None = None                       # 本机资料里的哪一项
    answer_id: int | None = None                 # 答案库里的哪一条
    unknown: bool = False                        # 规则认不出、也没有答过：要交给 LLM 分类


def find(conn: psycopg.Connection | None, profile: Profile, field: dict, job: dict) -> Found:
    """资料里的值，或者以前答过的（个人信息只查本机，不查云端的答案库），要在选项里选得出来才能用。conn 为 None 时只查本机。"""
    rule = classify.by_rule(field["label"], field["type"], job["company"])
    category, ref = rule or ("ask_user", None)
    if field["type"] == "file":
        return Found(category, ref)
    own = custom_ref(classify.question_norm(field["label"], job["company"]))
    held = [r for r in (ref, own) if r and profile.value(r)]
    if held:
        # 选不出来的：必填就问我，回答只存本机，下次直接用；选填的留着，填表时提醒我在浏览器里选
        usable = [r for r in held if options.fits(profile.value(r), field["options"], field["multi"])]
        ref = usable[0] if usable else None if field["required"] else held[0]
        return Found("sensitive" if ref == own or category not in ("basic", "sensitive") else category, ref)
    if category in ("open", "ask_user"):
        answer_id = answers.exact(conn, field["label"], job["company"], job["company_norm"], job["id"]) if conn else None
        if answer_id is not None:
            return Found("known", ref, answer_id)
        return Found(category, ref, unknown=rule is None)
    return Found(category, ref)


def ask_llm(conn: psycopg.Connection, fields: list[dict], profile: Profile, *, job_id: int | None,
            run_id: str | None = None) -> dict[str, tuple[str, str | None]]:
    """LLM 用不了或回复不合格时返回空，这些字段由我回答。"""
    if not fields:
        return {}
    result, replies, ok = {}, [], False
    try:
        usage.ensure_budget(conn)
        result, replies = classify.by_llm(fields, profile.preset_refs())
        ok = True
    except usage.QuotaExhausted:
        return {}
    except (classify.ClassifyFailed, client.LLMCallError) as exc:
        replies = getattr(exc, "replies", [])
    for i, reply in enumerate(replies or [None]):
        usage.record(conn, "classify", reply, ok=ok and i == len(replies) - 1, job_id=job_id, run_id=run_id)
    return result
