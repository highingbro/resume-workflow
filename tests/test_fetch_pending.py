import time

import pytest

from workflow import config, fetch_pending, settings
from workflow.jd.fetch import JobBlocked, JobGone, JobPage, JobPageError, JobRefusedForNow
from workflow.settings import JobCriteria

CRITERIA = JobCriteria(terms_any=["Summer 2027"], terms_remote_only=[], graduation="2028-03")
LONG = "Requirements: Python and SQL. " + "We build data pipelines with the platform team. " * 20


@pytest.fixture
def db_conn(migrated_db):
    import psycopg
    with psycopg.connect(migrated_db, autocommit=True) as c:
        settings.push(c, CRITERIA)
        c.execute("grant discover_role to current_user")
        c.execute("set role discover_role")
        yield c
        c.execute("reset role")
        c.execute("truncate jobs, jd_documents, settings restart identity cascade")


def add(conn, n, url=None, status="needs_local_fetch", active=True):
    return conn.execute(
        "insert into jobs (platform, url_norm, url, company, company_norm, title, title_norm, status, is_active) "
        "values ('other', %s, %s, 'Acme', 'acme', %s, %s, %s, %s) returning id",
        (f"u{n}", url or f"https://careers.acme.com/{n}", f"Data Intern {n}", f"data intern {n}", status, active)).fetchone()[0]


def row(conn, job_id):
    return conn.execute("select status, filter_reason, is_active, jd_hash is not null, features->'local_fetch' "
                        "from jobs where id = %s", (job_id,)).fetchone()


@pytest.fixture
def pages(monkeypatch, one_card):
    """假的浏览器：按岗位 id 返回结果；记下读了哪些。"""
    state = {"results": {}, "asked": []}
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)

    def read_all(targets, on_result, deadline):
        for t in targets:
            state["asked"].append(t.job_id)
            on_result(t, state["results"].get(t.job_id) or JobPage(t.title, f"{t.title}\n{LONG}", "playwright"), 0.1)
        return 0
    monkeypatch.setattr(fetch_pending.browser, "read_all", read_all)
    return state


def go(conn):
    return fetch_pending.run(conn, time.monotonic() + 60)


def test_results_are_saved_and_rules_run(db_conn, pages):
    ok, phd, gone, failed = (add(db_conn, n) for n in range(4))
    add(db_conn, 8, status="new"), add(db_conn, 9, active=False)         # 这两个不归本机补抓
    pages["results"] = {phd: JobPage("Data Intern 1", "Must be pursuing a PhD in Statistics. " + LONG, "playwright"),
                        gone: JobGone("职位已下线"), failed: JobPageError("页面打不开")}
    funnel = go(db_conn)
    assert sorted(pages["asked"]) == sorted([ok, phd, gone, failed])
    assert row(db_conn, ok)[:4] == ("new", None, True, True)
    assert row(db_conn, phd)[:2] == ("filtered_out", "rule:phd_only")
    assert row(db_conn, gone)[:3] == ("filtered_out", "jd:gone", False)
    status, _, _, has_jd, note = row(db_conn, failed)
    assert (status, has_jd, note["attempts"], note["reason"]) == ("needs_local_fetch", False, 1, "页面打不开")
    assert funnel["fetched_playwright"] == 2 and funnel["gone"] == 1 and funnel["failed_页面打不开"] == 1
    assert db_conn.execute("select rough_score is not null from jobs where id = %s", (ok,)).fetchone() == (True,)
    assert db_conn.execute("select distinct fetch_method from jd_documents").fetchall() == [("playwright",)]


def test_failures_wait_and_stop_after_the_limit(db_conn, pages):
    job = add(db_conn, 1)
    pages["results"] = {job: JobPageError("页面打不开")}
    go(db_conn)
    go(db_conn)
    assert pages["asked"] == [job]                                       # 刚试过，间隔没到不再试
    for _ in range(5):
        db_conn.execute("update jobs set features = jsonb_set(features, '{local_fetch,last_at}', "
                        "to_jsonb(now() - interval '2 days'))")
        go(db_conn)
    assert len(pages["asked"]) == config.LOCAL_FETCH_ATTEMPTS


def test_blocked_site_is_not_tried_again(db_conn, pages):
    job = add(db_conn, 1)
    pages["results"] = {job: JobBlocked("网站不允许自动读取")}
    go(db_conn)
    assert row(db_conn, job)[4]["attempts"] == config.LOCAL_FETCH_ATTEMPTS


def test_human_check_waits_instead_of_using_the_browser(db_conn, pages, monkeypatch):
    first = add(db_conn, 1, "https://acme.wd1.myworkdayjobs.com/x/job/NYC/Data-Intern_JR1")
    second = add(db_conn, 2, "https://globex.wd1.myworkdayjobs.com/x/job/NYC/Data-Intern_JR2")
    asked = []

    def get_jd(url, title):
        asked.append(url)
        monkeypatch.setattr(fetch_pending.net, "resting", lambda endpoint: True)
        raise JobRefusedForNow("网站要求人机验证")
    monkeypatch.setattr(fetch_pending, "get_jd", get_jd)
    funnel = go(db_conn)
    notes = [row(db_conn, job)[4] for job in (first, second)]
    assert len(asked) == 1 and pages["asked"] == [] and funnel["resting"] == 1
    assert sorted(note["attempts"] if note else 0 for note in notes) == [0, 1]      # 没请求的不算一次；以后还会再试


def test_api_is_tried_before_the_browser(db_conn, pages, monkeypatch):
    first = add(db_conn, 1, "https://boards.greenhouse.io/acme/jobs/1001")
    second = add(db_conn, 2, "https://boards.greenhouse.io/acme/jobs/1002")

    def get_jd(url, title):
        if url.endswith("1001"):
            return JobPage(title, f"{title}\n{LONG}", "api")
        raise JobPageError("接口没有返回职位")
    monkeypatch.setattr(fetch_pending, "get_jd", get_jd)
    funnel = go(db_conn)
    assert pages["asked"] == [second] and row(db_conn, first)[3]
    assert funnel["fetched_api"] == 1 and funnel["fetched_playwright"] == 1
