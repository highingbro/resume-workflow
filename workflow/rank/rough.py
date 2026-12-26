"""漏斗第 5 阶段：粗排（§8）。不调 LLM，决定哪些 JD 值得花额度抽取。

    粗排分 = 0.5 × 技能覆盖 + 0.5 × 语义相似
    技能覆盖 = 命中的技能数 ÷ (JD 提到的技能数 + 2)
    语义相似 = JD 每段职责和最相似的那张经历卡片的余弦相似度，取平均，再从 [0.50, 0.68] 拉伸到 [0, 1]

和设计文档的公式有两处不同，依据是 2026-12-22 用 214 份真实 JD 的实测：
- 分母加 2：原公式里只提到 1 个技能、又正好会的 JD 是满分，前 9 名全是只提到 1–3 个技能的 JD；
- 拉伸：bge 模型给出的相似度挤在 0.50–0.67，标准差只有技能覆盖的九分之一，直接加权等于不起作用。
features 里存的是没拉伸的 sem_sim，训练排序模型时会自己标准化。

课程卡片打折（config.COURSE_WEIGHT）：只在课程里用过的技能算半个命中，和课程卡片的相似度超出 SEM_LOW 的部分减半。
不打折时课程作业和实习一样重，前 30 名里 17 个是 ML 和研究岗位（2026-12-26 实测，打折后 5 个）。

分数在数据库里用一条 SQL 算完：云端角色读不到卡片正文，也不用把几万个向量传来传去；改了卡片，全部岗位跟着更新。
"""

from __future__ import annotations

import time
from collections import Counter

import psycopg

from workflow import config
from workflow.jd.clean import NEEDS
from workflow.rag import embed

CHUNK_CHARS = 500           # 约 100 token，和一张卡片的长度接近
MAX_LINE_CHARS = 1_200      # 没有换行的长段落按这个长度切，不超过模型的 512 token
MIN_LINE_CHARS = 25         # 更短的多半是小标题
BATCH = 16                  # 每算完这么多份 JD 就提交一次
COVERAGE_PRIOR = 2
SEM_LOW, SEM_HIGH = 0.50, 0.68

_TO_EMBED = """
select d.jd_hash, d.sections, d.cleaned_text
from jd_documents d
where exists (select 1 from jobs j where j.jd_hash = d.jd_hash and j.is_active and j.status <> 'filtered_out')
  and not exists (select 1 from jd_chunks c where c.jd_hash = d.jd_hash)
order by d.fetched_at desc
"""

_SCORE = """
with me as (
  select skill, max(case when kind = 'course' then %(course)s::float8 else 1 end) as weight
  from experience_items cross join unnest(skills) as skill group by skill
), sem as (
  select jd_hash, avg(best) as sem from (
    select c.jd_hash, max(case when e.kind = 'course' and s.sim > %(low)s
                               then %(low)s + (s.sim - %(low)s) * %(course)s::float8 else s.sim end) as best
    from jd_chunks c cross join experience_items e cross join lateral (select 1 - (c.embedding <=> e.embedding) as sim) s
    where c.embedding is not null and e.embedding is not null
    group by c.jd_hash, c.idx) per_chunk
  group by jd_hash
), counted as (
  select j.id, sem.sem,
    (select count(*) from jsonb_array_elements_text(j.features->'rule_skills')) as total,
    (select coalesce(sum(me.weight), 0) from jsonb_array_elements_text(j.features->'rule_skills') s
     join me on me.skill = s) as hits
  from jobs j left join sem on sem.jd_hash = j.jd_hash
  where j.jd_hash is not null and j.is_active and j.status <> 'filtered_out' and j.features ? 'rule_skills'
), scored as (
  select id, sem, total, hits, hits::float / (total + %(prior)s) as coverage,
    least(1, greatest(0, (sem - %(low)s) / (%(high)s - %(low)s))) as stretched
  from counted
)
update jobs j set
  rough_score = (0.5 * s.coverage + 0.5 * coalesce(s.stretched, s.coverage))::real,
  features = j.features || jsonb_build_object('skill_hits', s.hits, 'skill_total', s.total,
                                              'sem_sim', round(s.sem::numeric, 4))
from scored s
where j.id = s.id
  and j.rough_score is distinct from (0.5 * s.coverage + 0.5 * coalesce(s.stretched, s.coverage))::real
"""


def chunks(sections: list[dict], cleaned_text: str) -> list[str]:
    """职责段落切成 CHUNK_CHARS 左右的块，不拆开一行。认不出职责段落时用清洗后的全文。"""
    duties = "\n".join(s["text"] for s in sections
                       if s["kind"] == "keep" and s["text"] and not NEEDS.search(s["heading"]))
    source = duties if len(duties) >= 300 else cleaned_text
    result, current = [], ""
    for line in (raw.strip(" -•\t") for raw in source.split("\n")):
        if len(line) < MIN_LINE_CHARS:
            continue
        for part in (line[i:i + MAX_LINE_CHARS] for i in range(0, len(line), MAX_LINE_CHARS)):
            if current and len(current) + len(part) > CHUNK_CHARS:
                result.append(current)
                current = ""
            current = f"{current} {part}".strip()
    return result + [current] if current else result


def embed_new(conn: psycopg.Connection, deadline: float, funnel: Counter) -> None:
    """给还没有向量的 JD 切块、算向量。到时间就停，剩下的下次接着算。"""
    rows = conn.execute(_TO_EMBED).fetchall()
    for start in range(0, len(rows), BATCH):
        if time.monotonic() >= deadline:
            funnel["5_embed_left_for_next_run"] = len(rows) - start
            return
        batch = [(h, chunks(sections or [], text) or [text[:MAX_LINE_CHARS]]) for h, sections, text in rows[start:start + BATCH]]
        vectors = iter(embed.embed([c for _, parts in batch for c in parts]))
        records = [(h, i, part, embed.to_pg(next(vectors))) for h, parts in batch for i, part in enumerate(parts)]
        with conn.transaction(), conn.cursor() as cur:
            cur.executemany("insert into jd_chunks (jd_hash, idx, text, embedding) values (%s, %s, %s, %s) "
                            "on conflict do nothing", records)
        funnel["5_embedded"] += len(batch)


def score(conn: psycopg.Connection, funnel: Counter) -> bool:
    """重算全部岗位的粗排分，只写有变化的。经历库是空的就不算，返回 False。"""
    if not conn.execute("select exists (select 1 from experience_items)").fetchone()[0]:
        funnel["5_skipped_no_cards"] = 1
        return False
    funnel["5_scores_changed"] = conn.execute(
        _SCORE, {"prior": COVERAGE_PRIOR, "low": SEM_LOW, "high": SEM_HIGH, "course": config.COURSE_WEIGHT}).rowcount
    return True
