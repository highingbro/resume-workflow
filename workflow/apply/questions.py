"""Workday 页面上公司自己出的问题和自愿披露怎么答（§20 第 2 阶段）。

顺序和自动申请一样，见 lookup.py。区别是这里没有审核页：我就在页面上看着。所以凡是推出来的、LLM 认的、相似问题的回答和草稿，
都标上 check，插件涂成橙色让我核对；规则认出的预设和以前答过的原题才算有把握。没有依据的不给，留给我自己填。
"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import date
from urllib.parse import urlsplit

import psycopg

from workflow import config
from workflow.apply import answers, classify, drafting, lookup, remembered
from workflow.apply.profile import Profile
from workflow.llm import client, usage
from workflow.sources.base import external_id
from workflow.tracker_bridge import company_core

# 收到一个答案就给插件一个，不等全部想完：(字段编号, 值, 从哪来, 要不要核对)
Give = Callable[[str, "str | list[str]", str, bool], None]

# 「Have you been previously employed by any <company> Company?」
_WORKED_HERE = re.compile(r"^have you (ever |previously )?(been )?(previously )?(work(ed)?|employed)\b.*<company>", re.I)
_KINDS = {"select", "radio", "checkbox", "text", "textarea", "date"}
_classified: dict[tuple[str, str], tuple[str, str | None]] = {}      # 同一道题反复点「填这一页」不用再问 LLM


def find_job(conn: psycopg.Connection | None, url: str) -> dict:
    """这个岗位在库里的信息。没有这个岗位时 id 是 None，公司名用网址里的，只能填有现成答案的。"""
    job = external_id(url)
    row = conn.execute("select id, company, company_norm, title from jobs where platform = 'workday' and external_id = %s", (job,)).fetchone() \
        if conn and job else None
    if row:
        return dict(zip(("id", "company", "company_norm", "title"), row))
    tenant = (urlsplit(url).hostname or "").split(".")[0]
    return {"id": None, "company": tenant, "company_norm": tenant, "title": ""}


def _worked_here(profile: Profile, company: str) -> str | None:
    """以前在这家工作过吗：看资料里的工作经历。公司名不知道就不答。"""
    core = company_core(company)
    past = [company_core(str(job.get("company") or "")) for job in profile.data["profile"].get("employment") or []]
    return None if not core or not past else "Yes" if core in past else "No"


def _hispanic(profile: Profile) -> str | None:
    """单独问「是不是西语裔」的：我的族裔预设里写明了才答。"""
    race = (profile.value("preset.eeo.race") or "").lower()
    return "No" if "not hispanic" in race else "Yes" if race.startswith("hispanic") else None


def _source(conn: psycopg.Connection | None) -> str | None:
    """从哪里知道这个岗位的：用我最近一次的回答。"""
    if conn is None:
        return None
    rows = conn.execute("select question_text, answer_text from answers where category = 'ask_user' order by updated_at desc").fetchall()
    return next((text for question, text in rows if classify.SOURCE.search(question)), None)


def _derived(conn: psycopg.Connection | None, profile: Profile, field: dict, job: dict) -> str | list[str] | None:
    """按页面自带的编号认出来、能从资料里推出来的几项。"""
    name = field["field_id"].split("--")[-1]
    if name == "candidateIsPreviousWorker" or (field["type"] in classify.CHOICE and _WORKED_HERE.search(classify.mask_company(field["label"], job["company"]))):
        return _worked_here(profile, job["company"])
    if name == "hispanicOrLatino":
        return _hispanic(profile)
    if name == "source":
        return _source(conn)
    if name == "disabilityStatus":
        return profile.value("preset.eeo.disability")
    if name == "dateSignedOn":
        today = date.today()
        return [str(today.month), str(today.day), str(today.year)]
    return None


def fields_of(questions: list[dict]) -> list[dict]:
    """插件发来的题目，整理成和自动申请一样的格式。同名的编号、跟随题接上一题（classify.name_questions）。"""
    result = []
    for q in questions:
        if isinstance(q, dict) and q.get("kind") in _KINDS and isinstance(q.get("id"), str) and isinstance(q.get("label"), str) and q["label"].strip():
            choices = [o for o in q.get("options") or [] if isinstance(o, str)]
            limit = q.get("limit") if isinstance(q.get("limit"), int) and q["limit"] > 0 else None
            result.append({"field_id": q["id"], "label": q["label"].strip().rstrip("*").strip(), "type": q["kind"], "options": choices, "multi": False,
                           "required": True, "max_chars": limit})
    return classify.name_questions(result)


def answer(conn: psycopg.Connection | None, profile: Profile, questions: list[dict], job: dict, give: Give) -> None:
    """先给有现成答案的，再问 LLM，最后写草稿。conn 为 None（连不上数据库）时只用本机的资料。"""
    unknown, open_ones, own = [], [], remembered.load(profile)
    for f in fields_of(questions):
        if value := remembered.exact(own, f["label"], job["company"]):
            give(f["field_id"], value, "你以前填的", True)
            continue
        if value := _derived(conn, profile, f, job):
            give(f["field_id"], value, "按资料推断", True)
            continue
        found = lookup.find(conn, profile, f, job)
        if found.ref and (value := profile.value(found.ref)):
            give(f["field_id"], value, "本机资料", False)
        elif found.answer_id is not None and (value := answers.text(conn, found.answer_id)):
            give(f["field_id"], value, "答过的原题", False)
        elif found.category == "open":
            open_ones.append(f)
        elif found.unknown:
            unknown.append(f)
    near = remembered.similar(own, [f["label"] for f in unknown], job["company"])
    for f, value in zip(unknown, near):
        if value:
            give(f["field_id"], value, "相似的题你以前填的", True)
    unknown = [f for f, value in zip(unknown, near) if not value]
    if conn is None:
        return
    new = [f for f in unknown if (f["label"], f["type"]) not in _classified]
    by_id = {f["field_id"]: f for f in new}
    for field_id, kind in lookup.ask_llm(conn, new, profile, job_id=job["id"]).items():
        _classified[by_id[field_id]["label"], by_id[field_id]["type"]] = kind
    for f in unknown:
        # LLM 用不了或者漏掉的，不知道是不是个人信息：留给我填
        category, preset = _classified.get((f["label"], f["type"]), ("sensitive", None))
        if preset and (value := profile.value(preset)):
            give(f["field_id"], value, "LLM 认的预设", True)
        elif category == "open":
            open_ones.append(f)
        elif category == "ask_user" and classify.FOLLOWS not in f["label"] and (old := answers.similar(conn, f["label"], job["company"], limit=1)) and \
                (old[0]["scope"] == "global" or old[0]["company_norm"] == job["company_norm"]):
            give(f["field_id"], old[0]["answer_text"], "相似问题的回答", True)
    if job["id"] is None:                        # 库里没有这个岗位，没有 JD 可以依据
        return
    for f in open_ones:
        try:
            text, passed = _draft(conn, job["id"], f)
        except (usage.QuotaExhausted, client.LLMCallError):
            return
        give(f["field_id"], text, "草稿" if passed else "草稿，没有通过出处校验", True)


def _draft(conn: psycopg.Connection, job_id: int, field: dict) -> tuple[str, bool]:
    """写过的直接用：通过了核对的，或者已经写满次数的。"""
    last = conn.execute("select id, attempt, check_passed from drafts where run_id is null and job_id = %s and question = %s and check_passed is not null "
                        "order by id desc limit 1", (job_id, field["label"])).fetchone()
    draft_id = last[0] if last and (last[2] or last[1] >= config.DRAFT_ATTEMPTS) else \
        drafting.write_checked(conn, job_id, field["label"], max_chars=field["max_chars"])
    text, passed = conn.execute("select text, check_passed from drafts where id = %s", (draft_id,)).fetchone()
    return drafting.strip_citations(text), bool(passed)
