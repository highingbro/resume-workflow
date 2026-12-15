"""discover 的 0–3 阶段（§6、§8）。来源数据和求职条件都是虚构的，不联网；整次运行以 discover_role 身份执行。"""

import time
from collections import Counter

import pytest

from workflow import discover, settings
from workflow.jd.fetch import JobGone, JobPage, JobPageError
from workflow.settings import JobCriteria
from workflow.sources import ashby, greenhouse, simplify
from workflow.sources.base import Posting

CRITERIA = JobCriteria(terms_any=["Summer 2027"], terms_remote_only=["Spring 2027"], graduation="2028-03")
LONG = "Build data pipelines in Python and SQL for the analytics team. " * 20


def listing(i, **kw):
    record = dict(id=f"l{i}", company_name="Acme", title=f"Data Intern {i}",
                  url=f"https://job-boards.greenhouse.io/acme/jobs/{1000 + i}", locations=["NYC"],
                  terms=["Summer 2027"], category="AI/ML/Data", degrees=[], active=True, is_visible=True,
                  date_posted=1780000000, date_updated=1780000000)
    record.update(kw)
    return simplify.Listing.model_validate(record)


@pytest.fixture
def world(monkeypatch):
    """可修改的假来源：汇总表、Greenhouse board 和取 JD 的结果。"""
    state = {
        "listings": [
            listing(1),                                                        # 正常
            listing(2, terms=["Summer 2026"]),                                 # 元数据过滤
            listing(3, url="https://careers.globex.com/jobs/77", company_name="Globex",
                    title="ML Intern"),                                        # 没有公开接口
            listing(4, title="Gone Intern"),                                   # JD 接口说已下线
        ],
        "board": [Posting(source="greenhouse", platform="greenhouse", external_id="1001", company="Acme",
                          title="Data Intern 1", url="https://acme.com/careers?gh_jid=1001",
                          jd_endpoint="https://boards-api.greenhouse.io/v1/boards/acme/jobs/1001")],
        "jd_calls": [],
    }
    monkeypatch.setattr(simplify, "download", lambda: (list(state["listings"]), 0))
    monkeypatch.setattr(greenhouse, "postings", lambda token, company: list(state["board"]))
    monkeypatch.setattr(ashby, "postings", lambda token, company: [])

    def fake_get_jd(url, title, jd_html=None, jd_endpoint=None):
        state["jd_calls"].append((title, jd_endpoint))
        if "Gone" in title:
            raise JobGone("closed")
        if "globex" in url:
            raise JobPageError("no public api")
        return JobPage(title, f"{title}\nRequirements\n{LONG}", "api")
    monkeypatch.setattr(discover, "get_jd", fake_get_jd)
    return state


def run_as_discover(conn, deadline=None):
    with conn.transaction():
        settings.push(conn, CRITERIA)
    conn.execute("set role discover_role")
    try:
        return discover.run(conn, deadline if deadline is not None else time.monotonic() + 60)
    finally:
        conn.execute("reset role")


@pytest.fixture
def aconn(migrated_db):
    """autocommit 连接；结束时清掉这次测试写的数据。"""
    import psycopg
    with psycopg.connect(migrated_db, autocommit=True) as c:
        yield c
        c.execute("truncate jobs, jd_documents, discovery_runs, target_companies, settings restart identity cascade")


def jobs(conn):
    rows = conn.execute("select title, status, filter_reason, is_active, jd_hash is not null, sources "
                        "from jobs order by title").fetchall()
    return {r[0]: r[1:] for r in rows}


def test_first_run(aconn, world):
    funnel, errors = run_as_discover(aconn)
    got = jobs(aconn)
    assert got["Data Intern 1"] == ("new", None, True, True, ["greenhouse", "simplify"])   # 两个来源合并
    assert got["Data Intern 2"][:2] == ("filtered_out", "meta:term")
    assert got["ML Intern"][:2] == ("needs_local_fetch", None)
    assert got["Gone Intern"][:3] == ("filtered_out", "jd:gone", False)
    # 汇总表 + board 的重复记录用接口取 JD
    assert ("Data Intern 1", "https://boards-api.greenhouse.io/v1/boards/acme/jobs/1001") in world["jd_calls"]
    assert ("Data Intern 2", None) not in [(t, e) for t, e in world["jd_calls"]]          # 过滤掉的不取 JD
    assert aconn.execute("select count(*) from target_companies").fetchone()[0] == 1
    assert funnel["2_new_jobs"] == 4 and funnel["1_filtered_term"] == 1 and errors == Counter()
    run = aconn.execute("select finished_at is not null, funnel->>'2_new_jobs' from discovery_runs").fetchone()
    assert run == (True, "4")


def test_second_run_is_idempotent_and_follows_new_criteria(aconn, world):
    run_as_discover(aconn)
    world["jd_calls"].clear()
    world["listings"][1] = listing(2, terms=["Summer 2027"])          # 汇总表更正了学期
    funnel, _ = run_as_discover(aconn)
    got = jobs(aconn)
    assert funnel["2_new_jobs"] == 0 and len(got) == 4
    assert got["Data Intern 2"][:2] == ("new", None)                   # 元数据过滤按最新数据重算
    assert [t for t, _ in world["jd_calls"]] == ["Data Intern 2"]      # 已有 JD 的不再请求
    assert got["Gone Intern"][:3] == ("filtered_out", "jd:gone", False)  # 汇总表还挂着，也不改回在线


def test_closed_listing_marks_job_inactive(aconn, world):
    run_as_discover(aconn)
    world["listings"][0] = listing(1, active=False)
    world["board"] = []
    run_as_discover(aconn)
    assert jobs(aconn)["Data Intern 1"][2] is False


def test_time_budget_leaves_work_for_next_run(aconn, world):
    funnel, _ = run_as_discover(aconn, deadline=time.monotonic() - 1)
    assert funnel["3_left_for_next_run"] == funnel["3_pending"] == 3
    assert aconn.execute("select count(*) from jd_documents").fetchone()[0] == 0
    funnel, _ = run_as_discover(aconn)
    assert funnel["3_fetched_greenhouse"] == 1


def test_one_bad_jd_does_not_stop_the_run(aconn, world, monkeypatch):
    def broken(url, title, jd_html=None, jd_endpoint=None):
        raise KeyError("unexpected format")
    monkeypatch.setattr(discover, "get_jd", broken)
    _, errors = run_as_discover(aconn)
    assert errors["jd_KeyError"] == 3
    assert {r[0] for r in aconn.execute("select status from jobs where is_active and filter_reason is null")} == {"needs_local_fetch"}


def test_rules_run_after_jd_and_record_skills(aconn, world, monkeypatch):
    world["listings"].append(listing(5, title="PhD Research Intern"))

    def jd(url, title, jd_html=None, jd_endpoint=None):
        body = "Currently pursuing a PhD in Statistics. " if "PhD" in title else "Requirements: Python and SQL. "
        return JobPage(title, body + LONG, "api")
    monkeypatch.setattr(discover, "get_jd", jd)
    funnel, _ = run_as_discover(aconn)
    got = jobs(aconn)
    assert got["PhD Research Intern"][:2] == ("filtered_out", "rule:phd_only")
    assert funnel["4_filtered_phd_only"] == 1 and funnel["4_kept"] >= 1
    features = aconn.execute("select features from jobs where title = 'Data Intern 1'").fetchone()[0]
    assert features["rules_version"] == "1" and {"Python", "SQL"} <= set(features["rule_skills"])


def test_rules_are_not_rerun_for_the_same_version(aconn, world):
    run_as_discover(aconn)
    funnel, _ = run_as_discover(aconn)
    assert not [k for k in funnel if k.startswith("4_")]      # 第一次已按当前版本查过，不再重查
