"""每日岗位发现（§6、§8），在 GitHub Actions 上运行，也可以在本机运行。

漏斗的 0–7 阶段：
  0. 汇总表和目标公司接口 → 1. 元数据过滤 → 2. 库内去重 → 3. 读 JD 并清洗 → 4. 规则硬过滤 → 5. 粗排 → 6. LLM 抽取
  → 7. 最终打分和匹配理由
手动添加的岗位（sources 里有 manual）不会被过滤，不符合的条件记在 features.flags 里，由界面提示。

- 第 0–2 阶段很便宜，每次都完整跑一遍、成批写库；求职条件改了，已有岗位的元数据过滤结果也会更新。
- 第 3 阶段每个岗位单独提交；接近 TIME_BUDGET_MIN 就不再领取新岗位，正常退出，下次从没处理完的继续。
- 日志只打印数量和错误类型：公开仓库的 Actions 日志所有人可见。

用法：python -m workflow.discover
连接：优先 DISCOVER_DATABASE_URL（discover_role），没有就用 DATABASE_URL。Actions 上 DATABASE_URL 就是 discover_role。
"""

from __future__ import annotations

import json
import math
import os
import sys
import time
from collections import Counter
from dataclasses import dataclass, field

import psycopg
import requests
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from workflow import config, db, settings
from workflow.dedupe.match import JobIndex, company_norm, title_norm, url_norm
from workflow.extract import hard, llm_extract, rules
from workflow.llm import client, usage
from workflow.filters import meta_reason
from workflow.jd.acquire import get_jd
from workflow.jd.clean import clean_jd, rule_text
from workflow.jd.fetch import JobGone, JobPage, JobPageError
from workflow.rank import direction, final, rough
from workflow.settings import JobCriteria
from workflow.sources import ashby, greenhouse, simplify, targets
from workflow.sources.base import Posting

STOP_MARGIN_SECONDS = 60
LLM_RESERVE_SECONDS = 180     # 有 key 时给 LLM 抽取留的时间：读 JD 能把预算用满，30 次调用约 3 分钟
EMBED_RESERVE_SECONDS = 300   # 给算向量留的时间：本机每份 JD 约 0.16 秒，算不完的下次接着算
_METADATA_PRIORITY = {"simplify": 0}   # 汇总表的元数据最全（学期、类别、学位），其次是公司接口


@dataclass
class Group:
    """这次运行里读到的、属于同一个岗位的几条记录。"""
    job_id: int | None                  # 库里已有的岗位；新岗位为 None
    postings: list[Posting] = field(default_factory=list)

    @property
    def primary(self) -> Posting:
        """元数据以汇总表为准。"""
        return min(self.postings, key=lambda p: _METADATA_PRIORITY.get(p.source, 1))

    @property
    def identity(self) -> Posting:
        """(platform, external_id) 优先用公司接口的，其次是认得出编号的记录。"""
        with_id = [p for p in self.postings if p.external_id]
        return next((p for p in with_id if p.source != "simplify"), with_id[0] if with_id else self.primary)

    @property
    def jd_source(self) -> Posting | None:
        """JD 以接口版本为准（§6）：列表自带 JD 或知道详情接口的记录。"""
        return next((p for p in self.postings if p.jd_html or p.jd_endpoint), None)


# ---------- 阶段 0：读来源 ----------

def collect(conn: psycopg.Connection, funnel: Counter, errors: Counter) -> list[Posting]:
    listings, bad = simplify.download()
    funnel["0_listings"] = len(listings) + bad
    funnel["0_listings_bad"] = bad
    funnel["0_targets_added"] = targets.save(conn, targets.from_listings(listings))
    postings = [simplify.to_posting(listing) for listing in listings]
    boards = targets.load(conn)
    funnel["0_boards"] = len(boards)
    for platform, token, company in boards:
        module = greenhouse if platform == "greenhouse" else ashby
        try:
            found = module.postings(token, company)
        except module.BoardGone:
            errors[f"{platform}_board_gone"] += 1
            continue
        except (requests.RequestException, ValueError) as exc:
            errors[f"{platform}_list_{type(exc).__name__}"] += 1
            continue
        funnel[f"0_{platform}_interns"] += len(found)
        postings += found
    funnel["0_active_postings"] = sum(p.active for p in postings)
    return postings


# ---------- 阶段 1、2：元数据过滤与库内去重 ----------

def load_index(conn: psycopg.Connection) -> JobIndex:
    index = JobIndex()
    for job_id, platform, external_id, url, company, title in conn.execute(
            "select id, platform, external_id, url, company, title from jobs order by id"):
        index.add(job_id, platform, external_id, url, company, title)
    return index


def group(postings: list[Posting], index: JobIndex) -> tuple[dict[int, Group], set[int]]:
    """把记录归到岗位上。返回 ({键: Group}, 要标为下线的已有岗位 id)。

    已有岗位的键是 jobs.id；这次新出现的岗位用负数作临时键，同一次运行里的重复记录也会合并到一起。
    已下线的记录只按编号或链接完全相同（规则 1、2）去找已有岗位，避免把同名的新岗位标成下线。
    """
    groups: dict[int, Group] = {}
    gone: set[int] = set()
    next_temp = -1
    for posting in postings:
        if not posting.active:
            found = index.find_exact(posting.platform, posting.external_id, posting.url)
            if found is not None and found > 0:
                gone.add(found)
            continue
        key = index.find(posting.platform, posting.external_id, posting.url, posting.company, posting.title)
        if key is None:
            key, next_temp = next_temp, next_temp - 1
        groups.setdefault(key, Group(key if key > 0 else None)).postings.append(posting)
        index.add(key, posting.platform, posting.external_id, posting.url, posting.company, posting.title)
    return groups, gone - set(groups)


_INSERT = """
insert into jobs (sources, platform, external_id, url_norm, company, company_norm, title, title_norm,
                  locations, url, terms, category, degrees, date_posted, status, filter_reason)
values (%(sources)s, %(platform)s, %(external_id)s, %(url_norm)s, %(company)s, %(company_norm)s, %(title)s,
        %(title_norm)s, %(locations)s, %(url)s, %(terms)s, %(category)s, %(degrees)s, %(date_posted)s,
        %(status)s, %(reason)s)
on conflict do nothing
returning id
"""

# 元数据过滤的结果每次按最新条件重算；后面阶段（规则、LLM）给出的过滤原因不动
_UPDATE = """
update jobs set
  sources = array(select distinct s from unnest(sources || %(sources)s::text[]) s order by 1),
  locations = %(locations)s, terms = %(terms)s, degrees = %(degrees)s,
  category = coalesce(%(category)s, category),
  date_posted = coalesce(date_posted, %(date_posted)s),
  last_seen_at = now(),
  is_active = filter_reason is distinct from 'jd:gone',   -- 接口说已关闭的，汇总表还挂着也不改回来
  status = case
    when filter_reason is not null and filter_reason not like 'meta:%%' then status
    when %(reason)s::text is not null and not 'manual' = any(sources) then 'filtered_out'
    when status = 'filtered_out' then 'new'
    else status end,
  filter_reason = case
    when filter_reason is not null and filter_reason not like 'meta:%%' then filter_reason
    when 'manual' = any(sources) then null
    else %(reason)s::text end
where id = %(id)s
"""


def _row(g: Group, criteria: JobCriteria) -> dict:
    primary, ident = g.primary, g.identity
    reason = meta_reason(primary, criteria)
    return {
        "id": g.job_id,
        "sources": sorted({p.source for p in g.postings}),
        "platform": ident.platform, "external_id": ident.external_id,
        "url_norm": url_norm(primary.url), "url": primary.url,
        "company": primary.company, "company_norm": company_norm(primary.company),
        "title": primary.title, "title_norm": title_norm(primary.title),
        "locations": primary.locations or next((p.locations for p in g.postings if p.locations), []),
        "terms": primary.terms, "category": primary.category, "degrees": primary.degrees,
        "date_posted": primary.date_posted or next((p.date_posted for p in g.postings if p.date_posted), None),
        "status": "filtered_out" if reason else "new", "reason": reason,
    }


def write(conn: psycopg.Connection, groups: dict[int, Group], gone: set[int], criteria: JobCriteria,
          funnel: Counter) -> dict[int, Group]:
    """成批写库，返回 {jobs.id: Group}（新岗位换成真实 id）。"""
    new = [(key, _row(g, criteria)) for key, g in groups.items() if g.job_id is None]
    old = [_row(g, criteria) for g in groups.values() if g.job_id is not None]
    by_id: dict[int, Group] = {g.job_id: g for g in groups.values() if g.job_id is not None}
    reasons = Counter(row["reason"] for _, row in new) + Counter(row["reason"] for row in old)
    with conn.transaction(), conn.cursor() as cur:
        if new:
            cur.executemany(_INSERT, [row for _, row in new], returning=True)
            for key, _ in new:
                found = cur.fetchone()
                if found:
                    by_id[found[0]] = groups[key]
                else:
                    funnel["2_insert_conflicts"] += 1
                cur.nextset()
        if old:
            cur.executemany(_UPDATE, old)
        if gone:
            cur.execute("update jobs set is_active = false where id = any(%s) and is_active", (list(gone),))
            funnel["2_marked_inactive"] = cur.rowcount
    funnel["2_jobs_seen"] = len(groups)
    funnel["2_new_jobs"] = len(new)
    funnel["1_kept"] = reasons.pop(None, 0)
    for reason, count in reasons.items():
        funnel[f"1_filtered_{reason.removeprefix('meta:')}"] = count
    return by_id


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


# ---------- 阶段 3：读 JD 并清洗 ----------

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


def read_jds(conn: psycopg.Connection, by_id: dict[int, Group], deadline: float,
             funnel: Counter, errors: Counter) -> None:
    rows = conn.execute("select id, url, title, platform from jobs "
                        "where status = 'new' and jd_hash is null and is_active "
                        "order by date_posted desc nulls last, id").fetchall()     # 一次读不完时，新发布的先读
    funnel["3_pending"] = len(rows)
    for done, (job_id, url, title, platform) in enumerate(rows):
        if time.monotonic() >= deadline:
            funnel["3_left_for_next_run"] = len(rows) - done
            break
        source = by_id.get(job_id).jd_source if job_id in by_id else None
        try:
            page = get_jd(url, title, source.jd_html if source else None, source.jd_endpoint if source else None)
        except JobGone:
            mark_gone(conn, job_id)
            funnel[f"3_gone_{platform}"] += 1
            continue
        except JobPageError as exc:
            conn.execute("update jobs set status = 'needs_local_fetch' where id = %s", (job_id,))
            funnel[f"3_needs_local_fetch_{platform}"] += 1
            if platform != "other":                     # 有接口却没读到：记下原因（状态码或错误类型），看是不是被限流
                errors[f"jd_{platform}: {exc}"] += 1
            continue
        except Exception as exc:  # noqa: BLE001  单个岗位的意外错误不该停掉整次运行
            conn.execute("update jobs set status = 'needs_local_fetch' where id = %s", (job_id,))
            errors[f"jd_{type(exc).__name__}"] += 1
            continue
        save_jd(conn, job_id, page)
        funnel[f"3_fetched_{platform}"] += 1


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

def extract_top(conn: psycopg.Connection, discovery_run_id: int | None, deadline: float,
                funnel: Counter, errors: Counter) -> None:
    """保证粗排前 LLM_TOP_K 名、还没标注的岗位都有抽取结果，缺的才调 LLM。同一公司最多占 MAX_PER_COMPANY 名，
    手动添加的排在最前，之前没抽取成的会补上。

    这里的名次是（粗排分 + 新鲜度）× 方向权重，抽取过的用准确的方向，没抽取的按职位名猜。
    新鲜度和方向只在最终分里算的话，新岗位和想投的方向进不了前几名，根本没有机会打分。
    rough_score 本身不含这两项，只表示匹配程度。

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
        "order by j.first_seen_at, j.id").fetchall()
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
                "insert into jd_extractions (jd_hash, prompt_version, model, rule_skills, must_have, nice_to_have, "
                "direction, evidence) values (%s, %s, %s, %s, %s, %s, %s, %s) on conflict do nothing",
                (jd_hash, llm_extract.PROMPT_VERSION, model, rules.find(taxonomy.technical, text),
                 Jsonb(req.must_have), Jsonb(req.nice_to_have), req.direction, Jsonb(result.evidence)))
        funnel["6_extracted"] += 1
        funnel["6_tokens"] += sum(r.prompt_tokens + r.completion_tokens for r in result.replies)


# ---------- 整次运行 ----------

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


def run(conn: psycopg.Connection, deadline: float) -> tuple[Counter, Counter]:
    funnel: Counter = Counter()
    errors: Counter = Counter()
    criteria = settings.load(conn)
    run_id = conn.execute("insert into discovery_runs default values returning id").fetchone()[0]
    try:
        postings = collect(conn, funnel, errors)
        groups, gone = group(postings, load_index(conn))
        by_id = write(conn, groups, gone, criteria, funnel)
        drop_old(conn, funnel)
        read_jds(conn, by_id, deadline - EMBED_RESERVE_SECONDS - LLM_RESERVE_SECONDS, funnel, errors)
        apply_rules(conn, criteria, funnel)
        rank_and_extract(conn, run_id, deadline, funnel, errors)
    finally:
        conn.execute("update discovery_runs set finished_at = now(), funnel = %s, errors = %s where id = %s",
                     (Jsonb(dict(funnel)), Jsonb(dict(errors)), run_id))
    return funnel, errors


def main() -> int:
    try:
        from dotenv import load_dotenv  # 本机才有；Actions 上用环境变量
        load_dotenv(config.BASE_DIR / ".env")
    except ImportError:
        pass
    deadline = time.monotonic() + config.TIME_BUDGET_MIN * 60 - STOP_MARGIN_SECONDS
    url = os.environ.get("DISCOVER_DATABASE_URL") or os.environ.get("DATABASE_URL")
    try:
        with db.connect(url, autocommit=True) as conn:
            funnel, errors = run(conn, deadline)
    except simplify.ListingsFormatChanged:
        print("汇总表格式变了，本次失败")
        return 1
    except Exception as exc:  # noqa: BLE001  只打印类型：异常信息里可能有连接串的主机和用户名
        print(f"运行失败：{type(exc).__name__}")
        return 1
    print(json.dumps({"funnel": dict(sorted(funnel.items())), "errors": dict(sorted(errors.items()))},
                     ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
