"""岗位入库之后的步骤：存 JD、规则硬过滤、粗排、LLM 抽取、打分（§8 的第 3–7 阶段）。

每日岗位发现（discover）、本机补抓（fetch_pending）、手动添加（manual_add）和标注页（label）走的是同一套步骤，都从这里调用。
"""

from __future__ import annotations

import math
import os
import time
from collections import Counter

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from workflow import config, settings
from workflow.extract import hard, llm_extract, rules
from workflow.jd.clean import clean_jd, rule_text
from workflow.jd.fetch import JobPage
from workflow.llm import client, usage
from workflow.rank import direction, final, rough
from workflow.settings import JobCriteria

LLM_RESERVE_SECONDS = 180     # 有 key 时给 LLM 抽取留的时间：读 JD 能把预算用满，30 次调用约 3 分钟


# ---------- 岗位的状态 ----------

def drop_old(conn: psycopg.Connection, funnel: Counter) -> None:
    """过滤发布超过 MAX_AGE_DAYS 天的岗位（没有发布日期的按第一次看到的时间算）。手动添加的和标注过的不动。

    在 write 之后按库里的日期判断：岗位是一天天变旧的，不在列表里的也要查。原因带 meta: 前缀，
    write 每次会先放回来再由这里重新判断，所以把天数改大后它们会自己回来。
    """
    funnel["1_filtered_too_old"] = conn.execute(
        "update jobs set status = 'filtered_out', filter_reason = 'meta:too_old' "
        "where status in ('new', 'scored', 'extraction_failed', 'needs_local_fetch') and user_status = 'none' "
        "and not 'manual' = any(sources) "
        "and coalesce(date_posted, first_seen_at) < now() - make_interval(days => %s)", (config.MAX_AGE_DAYS,)).rowcount


def mark_gone(conn: psycopg.Connection, job_id: int) -> None:
    """汇总表常比招聘系统更新得慢；记下原因，之后汇总表还显示在招也不再改回在线。"""
    conn.execute("update jobs set is_active = false, status = 'filtered_out', filter_reason = 'jd:gone' "
                 "where id = %s", (job_id,))


def save_jd(conn: psycopg.Connection, job_id: int, page: JobPage) -> None:
    cleaned = clean_jd(page.text, config.MAX_JD_CHARS)
    with conn.transaction():
        conn.execute("insert into jd_documents (jd_hash, cleaned_text, sections, fetch_method) "
                     "values (%s, %s, %s, %s) on conflict do nothing",
                     (cleaned.jd_hash, cleaned.text, Jsonb(cleaned.sections), page.method))
        # 换了 JD，之前的规则结论作废
        conn.execute("update jobs set jd_hash = %s, status = 'new', "
                     "features = coalesce(features, '{}'::jsonb) - 'rules_version' - 'local_fetch' where id = %s",
                     (cleaned.jd_hash, job_id))


# ---------- 阶段 4：规则硬过滤 ----------

_RULE_UPDATE = """
update jobs set
  status = case when %(reason)s::text is not null then 'filtered_out'
                when status = 'filtered_out' then 'new' else status end,
  filter_reason = %(reason)s::text,
  features = coalesce(features, '{}'::jsonb) || %(features)s
where id = %(id)s
"""


def apply_rules(conn: psycopg.Connection, criteria: JobCriteria, funnel: Counter) -> None:
    """对有 JD、还没按当前规则版本检查过的岗位跑硬条件，并用词表找出 JD 里的技能。

    上一版规则过滤掉的岗位也重查：规则或求职条件改宽了，它们会回到 new。
    """
    version = hard.check_version(criteria)
    rows = conn.execute(
        "select j.id, j.title, j.terms, j.locations, d.sections, d.cleaned_text, 'manual' = any(j.sources) "
        "from jobs j join jd_documents d on d.jd_hash = j.jd_hash "
        "where j.is_active and (j.status in ('new', 'scored', 'extraction_failed') "
        "  or (j.status = 'filtered_out' and j.filter_reason like 'rule:%%')) "
        "and coalesce(j.features->>'rules_version', '') <> %s", (version,)).fetchall()
    if not rows:
        return
    taxonomy = rules.load_taxonomy()
    updates = []
    for job_id, title, terms, locations, sections, cleaned_text, manual in rows:
        result = hard.check(rule_text(sections), terms, locations, criteria, title)
        if manual and result.reason:
            result = hard.RuleResult(None, [result.reason])
        updates.append({
            "id": job_id,
            "reason": f"rule:{result.reason}" if result.reason else None,
            # 技能只从发给 LLM 的那部分找：公司介绍里的技术栈不算岗位要求
            "features": Jsonb({"rules_version": version, "flags": result.flags,
                               "rule_skills": rules.find(taxonomy.technical, cleaned_text)}),
        })
        funnel[f"4_filtered_{result.reason}" if result.reason else "4_kept"] += 1
        for flag in result.flags:
            funnel[f"4_flag_{flag}"] += 1
    with conn.transaction(), conn.cursor() as cur:
        cur.executemany(_RULE_UPDATE, updates)


# ---------- 阶段 6：LLM 抽取 ----------

def _platforms(conn: psycopg.Connection) -> list[str] | None:
    only = settings.SCOPES[settings.load_scope(conn)]
    return list(only) if only else None


def extract_top(conn: psycopg.Connection, discovery_run_id: int | None, deadline: float,
                funnel: Counter, errors: Counter) -> None:
    """保证粗排前 LLM_TOP_K 名、还没标注的岗位都有抽取结果，缺的才调 LLM。同一公司最多占 MAX_PER_COMPANY 名，
    手动添加的排在最前，之前没抽取成的会补上。

    这里的名次是（粗排分 + 新鲜度）× 方向权重，抽取过的用准确的方向，没抽取的按职位名猜。
    新鲜度和方向只在最终分里算的话，新岗位和想投的方向进不了前几名，根本没有机会打分。
    rough_score 本身不含这两项，只表示匹配程度。

    排名页选了只看某些平台时，只在这些平台里取前几名（settings.SCOPES）；手动添加的总是算上。
    只看前几名，不往下抽：没有新岗位进前几名，重复运行就不花额度。
    还有大量 JD 没读时（第一次全量要分几次），名次会大变，只抽界面上要显示的那几份。
    """
    unread = conn.execute("select count(*) from jobs where status = 'new' and jd_hash is null and is_active").fetchone()[0]
    limit = config.LLM_TOP_K if unread <= config.UNREAD_BACKLOG else min(config.LLM_TOP_K, config.DISPLAY_TOP_N)
    ranked = conn.cursor(row_factory=dict_row).execute(
        "select j.id, j.company_norm, j.jd_hash, 'manual' = any(j.sources) as manual, j.title, j.rough_score, "
        "coalesce(j.features->'rule_skills', '[]') as skills, x.direction, greatest(0, "
        "extract(epoch from now() - coalesce(j.date_posted, j.first_seen_at))::float8 / 86400) as days "
        "from jobs j left join lateral (select direction from jd_extractions e where e.jd_hash = j.jd_hash "
        "  order by e.prompt_version desc, e.created_at desc limit 1) x on true "
        "where j.status in ('new', 'scored') and j.is_active and j.user_status = 'none' and j.rough_score is not null "
        "and (%(only)s::text[] is null or j.platform = any(%(only)s) or 'manual' = any(j.sources)) "
        "order by j.first_seen_at, j.id", {"only": _platforms(conn)}).fetchall()
    weights = settings.load_directions(conn)

    def priority(job: dict) -> float:
        fresh = config.ROUGH_RECENCY_WEIGHT * math.exp(-job["days"] / config.RECENCY_TAU_DAYS)
        return ((1 - config.ROUGH_RECENCY_WEIGHT) * job["rough_score"] + fresh) \
            * direction.weight(weights, job["direction"] or direction.guess(job["title"], job["skills"]))

    ranked.sort(key=lambda job: (not job["manual"], -priority(job)))
    top = final.pick(ranked, limit, final.chosen(conn))
    extract(conn, [job["id"] for job in top], discovery_run_id, deadline, funnel, errors)


def extract(conn: psycopg.Connection, job_ids: list[int], discovery_run_id: int | None, deadline: float,
            funnel: Counter, errors: Counter) -> None:
    """按给定的先后抽取。同一份 JD（jd_hash）只抽一次，换了模型也不重抽；
    额度快用完、key 被拒或免费额度用完（4xx）就停掉这一步，剩下的留到下次。"""
    model = config.LLM_MODEL
    rows = conn.execute(
        "select j.id, j.title, j.jd_hash, d.cleaned_text from jobs j join jd_documents d on d.jd_hash = j.jd_hash "
        "where j.id = any(%(ids)s) and not exists "
        "(select 1 from jd_extractions e where e.jd_hash = j.jd_hash and e.prompt_version = %(version)s) "
        "order by array_position(%(ids)s::bigint[], j.id)",
        {"ids": job_ids, "version": llm_extract.PROMPT_VERSION}).fetchall()
    funnel["6_candidates"] = len(rows)
    if not rows:
        return
    taxonomy = rules.load_taxonomy()
    prompt = llm_extract.build_prompt(taxonomy)
    for job_id, title, jd_hash, text in rows:
        if time.monotonic() >= deadline:
            break
        try:
            usage.ensure_budget(conn, model)
        except usage.QuotaExhausted:
            funnel["6_stopped_quota"] = 1
            break
        try:
            result = llm_extract.extract_jd(title, text, taxonomy, prompt=prompt)
        except llm_extract.ExtractionFailed as exc:
            with conn.transaction():
                for reply in exc.replies:
                    usage.record(conn, "extract", reply, model=model, ok=False, job_id=job_id,
                                 discovery_run_id=discovery_run_id)
                conn.execute("update jobs set status = 'extraction_failed' where jd_hash = %s and status = 'new'",
                             (jd_hash,))
            funnel["6_failed"] += 1
            continue
        except client.LLMCallError as exc:
            with conn.transaction():
                for reply in getattr(exc, "replies", []):
                    usage.record(conn, "extract", reply, model=model, ok=False, job_id=job_id,
                                 discovery_run_id=discovery_run_id)
                usage.record(conn, "extract", None, model=model, ok=False, job_id=job_id,
                             discovery_run_id=discovery_run_id)
            errors[f"llm_http_{exc.status}"] += 1
            if exc.status is not None and 400 <= exc.status < 500 and exc.status != 429:
                funnel["6_stopped_rejected"] = 1      # key 错了或额度用完，后面的也会一样
                break
            continue
        req = result.requirements
        with conn.transaction():
            for reply in result.replies:
                usage.record(conn, "extract", reply, model=model, ok=reply is result.replies[-1], job_id=job_id,
                             discovery_run_id=discovery_run_id)
            conn.execute(
                "insert into jd_extractions (jd_hash, prompt_version, model, must_have, nice_to_have, "
                "direction, evidence) values (%s, %s, %s, %s, %s, %s, %s) on conflict do nothing",
                (jd_hash, llm_extract.PROMPT_VERSION, model,
                 Jsonb(req.must_have), Jsonb(req.nice_to_have), req.direction, Jsonb(result.evidence)))
        funnel["6_extracted"] += 1
        funnel["6_tokens"] += sum(r.prompt_tokens + r.completion_tokens for r in result.replies)


# ---------- 第 5–7 阶段 ----------

def can_extract() -> bool:
    return bool(os.environ.get("DASHSCOPE_API_KEY") and config.LLM_MODEL)


def rank_and_extract(conn: psycopg.Connection, run_id: int | None, deadline: float,
                     funnel: Counter, errors: Counter) -> None:
    """第 5–7 阶段。本机补抓 JD 之后也走这里。"""
    llm = can_extract()
    try:
        rough.embed_new(conn, deadline - (LLM_RESERVE_SECONDS if llm else 0), funnel)
    except Exception as exc:  # noqa: BLE001  模型下载失败等：没有向量也能只按技能覆盖排
        errors[f"embed_{type(exc).__name__}"] += 1
    if not rough.score(conn, funnel):
        return
    if llm:
        extract_top(conn, run_id, deadline, funnel, errors)
    else:
        funnel["6_skipped_no_key_or_model"] = 1
    final.score(conn, funnel)
