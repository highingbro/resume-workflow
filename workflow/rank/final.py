"""漏斗第 7 阶段：最终打分和匹配理由（§8）。只处理有 LLM 抽取结果的岗位，不调 LLM。

    分数 = (0.35 × 必备覆盖 + 0.1 × 加分覆盖 + 0.35 × 语义相似 + 0.2 × 新鲜度) × 方向权重

- 必备、加分按「要求」计数：[["Python", "Java"], ["SQL"]] 是两项要求，第一项会其中一个就算满足；
- 只在课程里用过的技能按 config.COURSE_WEIGHT 算，界面上仍然算满足，只是分数低；
- JD 没写必备技能时，用粗排的技能覆盖代替；没写加分技能时，加分覆盖等于必备覆盖，不奖也不罚；
- 语义相似用和粗排一样的拉伸，新鲜度 = exp(-发布天数 / τ)。

新鲜度原设计是 0.1、τ = 14 天，2026-12-26 按我的要求加重：原来前 10 名里 6 个发布超过两个月。
权重是初值，不是实测结果；标注够了换成逻辑回归，这个公式留作对比的基线（§15）。
理由里的经历只存卡片编号：云端角色读不到卡片正文，由界面去查。
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Iterable
from datetime import datetime, timezone

import psycopg
from psycopg.types.json import Jsonb

from workflow import config, settings
from workflow.rank import direction as directions
from workflow.rank import rough

W_MUST, W_NICE, W_SEM, W_RECENCY = 0.35, 0.1, 0.35, 0.2

_ROWS = """
select j.id, j.jd_hash, j.features, coalesce(j.date_posted, j.first_seen_at),
  x.must_have, x.nice_to_have, x.direction, x.evidence
from jobs j
join lateral (select * from jd_extractions e where e.jd_hash = j.jd_hash
              order by e.prompt_version desc, e.created_at desc limit 1) x on true
where j.is_active and j.user_status = 'none' and j.status in ('new', 'scored', 'extraction_failed')
  and j.features ? 'rule_skills' and (%(only)s::bigint[] is null or j.id = any(%(only)s))
"""

# 每份 JD 和每张卡片的平均相似度，最像的在前
_CLOSENESS = """
select c.jd_hash, e.id
from jd_chunks c cross join experience_items e
where c.jd_hash = any(%s) and c.embedding is not null and e.embedding is not null
group by c.jd_hash, e.id
order by c.jd_hash, avg(1 - (c.embedding <=> e.embedding)) desc, e.id
"""


def explain(groups: list[list[str]], evidence: dict[str, str], cards: dict[str, list[str]],
            closest: list[str], courses: frozenset[str] = frozenset()) -> list[dict]:
    """每项要求一条：命中了哪些技能、JD 原句、对应的经历、算多少分。
    有几张卡片都有这个技能时，先取不是课程的，再取和这份 JD 最像的一张。"""
    order = {card: i for i, card in enumerate(closest)}
    result = []
    for group in groups:
        hits = [skill for skill in group if skill in cards]
        proof = min((c for skill in hits for c in cards[skill]), key=lambda c: (c in courses, order.get(c, len(order))),
                    default=None)
        sentence = next((evidence[s] for s in hits + group if s in evidence), "")
        result.append({"skills": group, "hits": hits, "sentence": sentence, "card": proof,
                       "weight": 0 if proof is None else config.COURSE_WEIGHT if proof in courses else 1})
    return result


def features(must: list[dict], nice: list[dict], known: dict, posted: datetime, now: datetime) -> dict:
    met, wanted = sum(bool(r["hits"]) for r in must), len(must)
    fallback = known.get("skill_hits", 0) / (known.get("skill_total", 0) + rough.COVERAGE_PRIOR)
    must_cov = sum(r["weight"] for r in must) / wanted if wanted else fallback
    nice_cov = sum(r["weight"] for r in nice) / len(nice) if nice else must_cov
    days = max(0.0, (now - posted).total_seconds() / 86400)
    return {"must_met": met, "must_total": wanted, "must_cov": round(must_cov, 4), "nice_cov": round(nice_cov, 4),
            "missing_must": wanted - met, "recency": round(math.exp(-days / config.RECENCY_TAU_DAYS), 4)}


def hand_weighted(f: dict) -> float:
    sem = f.get("sem_sim")
    stretched = f["must_cov"] if sem is None else \
        min(1.0, max(0.0, (float(sem) - rough.SEM_LOW) / (rough.SEM_HIGH - rough.SEM_LOW)))
    return W_MUST * f["must_cov"] + W_NICE * f["nice_cov"] + W_SEM * stretched + W_RECENCY * f["recency"]


def score(conn: psycopg.Connection, funnel: Counter, only: list[int] | None = None) -> None:
    """重算全部有抽取结果、还没标注的岗位。卡片、公式或日期变了都直接重跑，只有几十到几百行。
    标注页只算 only 里的几个：不动排名页的其他分数，也不会和后台补抓同时改同一批行。"""
    rows = conn.execute(_ROWS, {"only": only}).fetchall()
    if not rows:
        return
    cards: dict[str, list[str]] = {}
    courses = frozenset(r[0] for r in conn.execute("select id from experience_items where kind = 'course'"))
    for card, skills in conn.execute("select id, skills from experience_items order by id"):
        for skill in skills:
            cards.setdefault(skill, []).append(card)
    closest: dict[str, list[str]] = {}
    for jd_hash, card in conn.execute(_CLOSENESS, (list({r[1] for r in rows}),)):
        closest.setdefault(jd_hash, []).append(card)
    weights = settings.load_directions(conn)
    now = datetime.now(timezone.utc)
    updates = []
    for job_id, jd_hash, known, posted, must_have, nice_to_have, direction, evidence in rows:
        near = closest.get(jd_hash, [])
        must = explain(must_have, evidence or {}, cards, near, courses)
        nice = explain(nice_to_have, evidence or {}, cards, near, courses)
        new = {**features(must, nice, known, posted, now), "direction": direction,
               "direction_weight": directions.weight(weights, direction)}
        updates.append((hand_weighted({**known, **new}) * new["direction_weight"], Jsonb(new),
                        Jsonb({"must": must, "nice": nice, "closest": near[0] if near else None}), job_id))
    with conn.transaction(), conn.cursor() as cur:
        cur.executemany("update jobs set status = 'scored', score = %s, features = features || %s, reasons = %s, "
                        "model_version = null, scored_at = now() where id = %s", updates)
    funnel["7_scored"] = len(updates)


# ---------- 按名次选岗位：排名页和 LLM 抽取共用 ----------

def chosen(conn: psycopg.Connection) -> Counter:
    """每家公司已经标了「要投」的数量。"""
    return Counter(dict(conn.execute("select company_norm, count(*) from jobs "
                                     "where user_status in ('apply', 'manual_todo', 'manual_applied') group by 1")))


def pick(ranked: Iterable[dict], limit: int, taken: Counter) -> list[dict]:
    """从排好序的岗位里取前 limit 个：同一份 JD 只取一次，同一公司最多 MAX_PER_COMPANY 个（含已标要投的）。
    手动添加的不受公司上限限制。"""
    count, seen, picked = Counter(taken), set(), []
    for job in ranked:
        if len(picked) >= limit:
            break
        if job["jd_hash"] in seen:
            continue
        if count[job["company_norm"]] >= config.MAX_PER_COMPANY and not job["manual"]:
            continue
        seen.add(job["jd_hash"])
        count[job["company_norm"]] += 1
        picked.append(job)
    return picked
