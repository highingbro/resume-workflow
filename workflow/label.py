"""标注页的抽样（§8）：从通过规则的岗位里随机抽，补上排名页标不到的低分岗位。

只标排名靠前的，模型学不到低分区长什么样。排名页标的记为 top，标注页标的记为 random，两边各占一半左右。
- 随机顺序由 JD 的哈希定下来：刷新也不会换一个，免得不自觉地挑着标；同一份 JD 只出现一次；
- 抽到的大多没有 LLM 抽取结果，要先补做，每条标注才有完整的特征和匹配理由。
"""

from __future__ import annotations

import time
from collections import Counter

import psycopg
from psycopg.rows import dict_row

from workflow import config, pipeline, tracker_bridge
from workflow.rank import final

SECONDS = 180

# 能用来训练的标注：资格不符的不算，标完之后才被新规则过滤掉的也不算
USABLE = "not coalesce((l.features->>'ineligible')::boolean, false) and not starts_with(coalesce(j.filter_reason, ''), 'rule:')"

_POOL = """
select id, company, title, url, status = 'scored' as ready from (
  select distinct on (md5(jd_hash)) id, company, title, url, status, jd_hash from jobs
  where is_active and user_status = 'none' and status in ('new', 'scored') and rough_score is not null
  order by md5(jd_hash), status desc, id) j
where not exists (select 1 from labels l join jobs o on o.id = l.job_id where o.jd_hash = j.jd_hash)
order by md5(jd_hash)
"""


def counts(conn: psycopg.Connection) -> Counter:
    """能用来训练的标注数量，按样本来源分。"""
    return Counter(dict(conn.execute(f"select l.sample_reason, count(*) from labels l join jobs j on j.id = l.job_id "
                                     f"where {USABLE} group by 1").fetchall()))


def upcoming(conn: psycopg.Connection, applied: tracker_bridge.Applied | None) -> list[dict]:
    """接下来要标的几个岗位，ready 表示已经抽取并打过分。tracker 里投过的跳过。"""
    rows = conn.cursor(row_factory=dict_row).execute(_POOL).fetchall()
    result = []
    for row in rows:
        if len(result) == config.LABEL_AHEAD:
            break
        if applied is None or not applied.has(row["url"], row["company"], row["title"]):
            result.append(row)
    return result


def prepare(conn: psycopg.Connection, job_ids: list[int]) -> str | None:
    """给这几个岗位补做抽取和打分。有没准备好的就返回原因，给用户看；回复不合格的已经离开抽样范围，不算。"""
    if not pipeline.can_extract():
        return "没有设 DASHSCOPE_API_KEY 或 LLM_MODEL，不能抽取 JD 的要求"
    funnel, errors = Counter(), Counter()
    pipeline.extract(conn, job_ids, None, time.monotonic() + SECONDS, funnel, errors)
    final.score(conn, funnel, job_ids)
    left = conn.execute("select count(*) from jobs where id = any(%s) and status = 'new'", (job_ids,)).fetchone()[0]
    if not left:
        return None
    if funnel["6_stopped_quota"]:
        return "LLM 额度快用完了，已停止抽取"
    return f"LLM 没有返回结果：{'、'.join(errors) or '超时'}"
