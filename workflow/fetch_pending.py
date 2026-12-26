"""本机补抓 JD（§6）：公开接口读不到的岗位，用本机的无界面浏览器打开职位页来读。

打开界面和启动 worker 时会自动跑一轮，也可以手动运行：
    python -m workflow.fetch_pending [--limit 数量] [--minutes 分钟]

1. 取 needs_local_fetch 的岗位，新发布的先读；有公开接口的先再试一次接口（上次可能只是限流）；
2. 剩下的用浏览器读，每读完一个就写库，中途关掉也不丢；
3. 读到的 JD 走和岗位发现一样的规则硬过滤、粗排和 LLM 抽取。

没读到的记下次数和原因（features.local_fetch），隔 LOCAL_FETCH_GAP_HOURS 才再试，满 LOCAL_FETCH_ATTEMPTS 次就不再试；
网站明确不让自动读取的，一次就停。这些岗位只能手动粘贴 JD。
接口限流或要求人机验证的（Workday 大的服务器组会随机要求），不换浏览器去过验证，隔一段时间再试接口。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections import Counter

import psycopg
from psycopg.types.json import Jsonb

from workflow import config, db, discover, net, settings
from workflow.jd import browser
from workflow.jd.acquire import get_jd
from workflow.jd.fetch import JobBlocked, JobGone, JobPage, JobPageError, JobRefusedForNow, api_url

RANK_SECONDS = 300
LOCK_KEY = 7_201_607        # 界面和 worker 可能同时启动补抓，只让一个跑

_PENDING = """
select id, url, title, coalesce((features->'local_fetch'->>'attempts')::int, 0)
from jobs
where status = 'needs_local_fetch' and is_active
  and coalesce((features->'local_fetch'->>'attempts')::int, 0) < %s
  and coalesce((features->'local_fetch'->>'last_at')::timestamptz, '-infinity') < now() - make_interval(hours => %s)
order by date_posted desc nulls last, id
limit %s
"""


def record_failure(conn: psycopg.Connection, job_id: int, attempts: int, exc: JobPageError) -> None:
    if isinstance(exc, JobBlocked) and not isinstance(exc, JobRefusedForNow):
        attempts = config.LOCAL_FETCH_ATTEMPTS
    conn.execute(
        "update jobs set features = coalesce(features, '{}'::jsonb) || "
        "jsonb_build_object('local_fetch', jsonb_build_object('attempts', %s::int, 'last_at', now(), 'reason', %s::text)) "
        "where id = %s", (attempts, str(exc), job_id))


def run(conn: psycopg.Connection, deadline: float, limit: int | None = None) -> Counter:
    funnel: Counter = Counter()
    criteria = settings.load(conn)
    discover.drop_old(conn, funnel)
    rows = conn.execute(_PENDING, (config.LOCAL_FETCH_ATTEMPTS, config.LOCAL_FETCH_GAP_HOURS, limit)).fetchall()
    funnel["pending"] = len(rows)
    tried = {job_id: attempts for job_id, _, _, attempts in rows}

    def store(target: browser.Target, result: JobPage | JobPageError, seconds: float = 0.0) -> None:
        if isinstance(result, JobPage):
            discover.save_jd(conn, target.job_id, result)
            funnel[f"fetched_{result.method}"] += 1
        elif isinstance(result, JobGone):
            discover.mark_gone(conn, target.job_id)
            funnel["gone"] += 1
        else:
            record_failure(conn, target.job_id, tried[target.job_id] + 1, result)
            funnel[f"failed_{result}"] += 1

    for_browser = []
    for job_id, url, title, _ in rows:
        target = browser.Target(job_id, url, title)
        endpoint = api_url(url)
        if endpoint and net.resting(endpoint):
            funnel["resting"] += 1                  # 没有请求，不算一次尝试
            continue
        if endpoint and time.monotonic() < deadline:
            try:
                store(target, get_jd(url, title))
                continue
            except (JobGone, JobBlocked) as exc:
                store(target, exc)
                continue
            except JobPageError:
                pass                                # 接口还是不通，再试页面本身
        for_browser.append(target)
    if for_browser:
        funnel["left_for_next_run"] = browser.read_all(for_browser, store, deadline)
    discover.apply_rules(conn, criteria, funnel)
    errors: Counter = Counter()
    # 浏览器可能用完了时间，后面这几步另给几分钟
    discover.rank_and_extract(conn, None, max(deadline, time.monotonic() + RANK_SECONDS), funnel, errors)
    return funnel + Counter({f"error_{k}": v for k, v in errors.items()})


def main(argv: list[str]) -> int:
    from dotenv import load_dotenv

    parser = argparse.ArgumentParser(prog="python -m workflow.fetch_pending")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--minutes", type=float, default=config.LOCAL_FETCH_BUDGET_MIN)
    args = parser.parse_args(argv[1:])
    load_dotenv(config.BASE_DIR / ".env")
    url = os.environ.get("DISCOVER_DATABASE_URL") or os.environ.get("DATABASE_URL")
    try:
        with db.connect(url, autocommit=True) as conn:
            if not conn.execute("select pg_try_advisory_lock(%s)", (LOCK_KEY,)).fetchone()[0]:
                print("另一个补抓正在运行")
                return 0
            funnel = run(conn, time.monotonic() + args.minutes * 60, args.limit)
    except Exception as exc:  # noqa: BLE001  只打印类型：异常信息里可能有连接串的主机和用户名
        print(f"运行失败：{type(exc).__name__}")
        return 1
    print(json.dumps(dict(sorted(funnel.items())), ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
