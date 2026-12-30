"""discover 的 0–3 阶段（§6、§8）。来源数据和求职条件都是虚构的，不联网；整次运行以 discover_role 身份执行。"""

import contextlib
import time
from collections import Counter

import numpy as np
import pytest
import requests

from workflow import config, discover, pipeline, settings
from workflow.extract import hard
from workflow.jd.fetch import JobGone, JobPage, JobPageError
from workflow.settings import JobCriteria
from workflow.sources import ashby, greenhouse, simplify
from workflow.sources.base import Posting

CRITERIA = JobCriteria(terms_any=["Summer 2027"], terms_remote_only=["Spring 2027"], graduation="2028-06")
YESTERDAY = int(time.time()) - 86_400
LONG = "Build data pipelines in Python and SQL for the analytics team. " * 20


def listing(i, **kw):
    record = dict(id=f"l{i}", company_name="Acme", title=f"Data Intern {i}",
                  url=f"https://job-boards.greenhouse.io/acme/jobs/{1000 + i}", locations=["NYC"],
                  terms=["Summer 2027"], category="AI/ML/Data", degrees=[], active=True, is_visible=True,
                  date_posted=YESTERDAY, date_updated=YESTERDAY)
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
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    monkeypatch.setattr(simplify, "download", lambda: (list(state["listings"]), 0))
    monkeypatch.setattr(pipeline.rough.embed, "embed", lambda texts: np.ones((len(texts), 384)) / 384 ** 0.5)   # 不下载模型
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


def run_as_discover(conn, deadline=None, criteria=CRITERIA):
    with conn.transaction():
        settings.push(conn, criteria)
    conn.execute("set role discover_role")
    try:
        return discover.run(conn, deadline if deadline is not None else time.monotonic() + 3600)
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


@pytest.mark.parametrize("problem, code", [(requests.ConnectionError(), 0), (simplify.ListingsFormatChanged("x"), 1)])
def test_boards_are_still_read_without_the_listings(aconn, world, monkeypatch, problem, code):
    """汇总表读不到：公司接口照常读；只有汇总表才有的学期不会被清空，过滤掉的也不会跑回来。"""
    run_as_discover(aconn)
    world["board"] += [Posting(source="greenhouse", platform="greenhouse", external_id="1002", company="Acme", title="Data Intern 2",
                               url="https://acme.com/careers?gh_jid=1002"),
                       Posting(source="greenhouse", platform="greenhouse", external_id="1009", company="Acme", title="Fresh Intern",
                               url="https://acme.com/careers?gh_jid=1009")]

    def broken():
        raise problem
    monkeypatch.setattr(simplify, "download", broken)
    funnel, errors = run_as_discover(aconn)
    got = jobs(aconn)
    assert errors[f"listings_{type(problem).__name__}"] == 1 and got["Fresh Intern"][:3] == ("new", None, True)
    assert got["Data Intern 2"][:2] == ("filtered_out", "meta:term")
    assert aconn.execute("select terms from jobs where title = 'Data Intern 2'").fetchone()[0] == ["Summer 2026"]
    monkeypatch.setattr(discover.db, "connect", lambda *a, **k: contextlib.nullcontext(None))
    monkeypatch.setattr(discover, "run", lambda conn, deadline: (funnel, errors))
    assert discover.main() == code                                          # 格式变了要改代码：让 Actions 显示失败


def test_closed_listing_does_not_touch_a_similar_job(aconn, world):
    """下线的旧岗位只按编号或链接找：同一家公司名字一样的新岗位不受影响。"""
    run_as_discover(aconn)
    world["listings"], world["board"] = [listing(9, title="Data Intern 1", active=False)], []      # 新岗位这次没出现在列表里
    run_as_discover(aconn)
    assert jobs(aconn)["Data Intern 1"][:3] == ("new", None, True)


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


def test_blocked_api_is_left_for_local_fetch_with_a_reason(aconn, world, monkeypatch):
    def blocked(url, title, jd_html=None, jd_endpoint=None):
        raise JobPageError("网站限制了访问（429）")
    monkeypatch.setattr(discover, "get_jd", blocked)
    funnel, errors = run_as_discover(aconn)
    assert funnel["3_needs_local_fetch_greenhouse"] == 2 and funnel["3_needs_local_fetch_other"] == 1
    assert errors == {"jd_greenhouse: 网站限制了访问（429）": 2}       # 没有接口的网站本来就读不到，不算错误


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
    assert features["rules_version"] == hard.check_version(CRITERIA) and {"Python", "SQL"} <= set(features["rule_skills"])


def test_rules_are_not_rerun_for_the_same_version(aconn, world):
    run_as_discover(aconn)
    funnel, _ = run_as_discover(aconn)
    assert not [k for k in funnel if k.startswith("4_")]      # 第一次已按当前版本查过，不再重查


def test_changed_criteria_recheck_rule_filtered_jobs(aconn, world, monkeypatch):
    page = "Requirements: Python and SQL. You must graduate between September 2027 and December 2027. " + LONG
    monkeypatch.setattr(discover, "get_jd", lambda url, title, jd_html=None, jd_endpoint=None: JobPage(title, page, "api"))
    run_as_discover(aconn)
    assert jobs(aconn)["Data Intern 1"][:2] == ("filtered_out", "rule:graduation")
    run_as_discover(aconn, criteria=CRITERIA.model_copy(update={"graduation": "2027-12"}))
    assert jobs(aconn)["Data Intern 1"][:2] == ("new", None)


# ---------- 阶段 6：LLM 抽取 ----------

from workflow.extract import llm_extract  # noqa: E402
from workflow.llm import client  # noqa: E402


@pytest.fixture
def llm(monkeypatch, one_card):
    """假的 LLM：按队列返回；记下被问了哪些职位。"""
    state = {"answers": [], "asked": []}
    monkeypatch.setenv("DASHSCOPE_API_KEY", "fake-key")
    monkeypatch.setattr(config, "LLM_MODEL", "fake-model")

    def chat(system, user, **kwargs):
        state["asked"].append(user.splitlines()[0])
        answer = state["answers"].pop(0) if state["answers"] else client.LLMReply(
            '{"direction": "Data Engineering", "must_have": [["Python"], ["SQL"]], "nice_to_have": []}',
            "fake-model-2026", 1500, 80, 10)
        if isinstance(answer, Exception):
            raise answer
        return answer
    monkeypatch.setattr(client, "chat", chat)
    return state


def test_extraction_is_stored_and_counted(aconn, world, llm):
    funnel, _ = run_as_discover(aconn)
    row = aconn.execute("select must_have, direction, evidence ? 'SQL' from jd_extractions").fetchone()
    assert row == ([["Python"], ["SQL"]], "Data Engineering", True)
    # 用量按请求时的模型名记，接口返回的名字不同也不影响额度计算
    assert aconn.execute("select model, sum(prompt_tokens + completion_tokens) from llm_usage group by 1").fetchall() \
        == [("fake-model", 1580)]
    assert funnel["6_extracted"] == 1 and funnel["6_tokens"] == 1580
    funnel, _ = run_as_discover(aconn)
    assert funnel["6_candidates"] == 0                      # 同一份 JD 不再抽取


def test_bad_replies_mark_extraction_failed(aconn, world, llm):
    llm["answers"] = [client.LLMReply("sorry", "m", 10, 5, 1), client.LLMReply("still no", "m", 10, 5, 1)]
    funnel, _ = run_as_discover(aconn)
    assert jobs(aconn)["Data Intern 1"][0] == "extraction_failed"
    assert aconn.execute("select count(*), bool_or(ok) from llm_usage").fetchone() == (2, False)


def test_rejected_key_stops_the_llm_step(aconn, world, llm, monkeypatch):
    world["listings"].append(listing(6, title="Data Intern 6"))
    monkeypatch.setattr(discover, "get_jd", lambda url, title, jd_html=None, jd_endpoint=None: JobPage(      # 两份内容不同的 JD
        title, f"{title}\nRequirements\nTeam {title}. {LONG}", "api"))
    llm["answers"] = [client.LLMCallError("HTTP 403 free tier exhausted", 403)]
    funnel, errors = run_as_discover(aconn)
    assert funnel["6_stopped_rejected"] == 1 and errors["llm_http_403"] == 1
    assert len(llm["asked"]) == 1                            # 第二份 JD 没再请求


def test_quota_guard_stops_before_calling(aconn, world, llm):
    aconn.execute("insert into llm_usage (step, model, prompt_tokens, completion_tokens, ok) "
                  "values ('extract', 'fake-model', %s, 0, true)",
                  (config.LLM_TOKEN_CAP - config.LLM_TOKEN_MARGIN + 1,))
    funnel, _ = run_as_discover(aconn)
    assert funnel["6_stopped_quota"] == 1 and llm["asked"] == []


def test_no_model_configured_means_no_llm_calls(aconn, world, llm, monkeypatch):
    monkeypatch.setattr(config, "LLM_MODEL", "")
    funnel, _ = run_as_discover(aconn)
    assert funnel["6_skipped_no_key_or_model"] == 1 and llm["asked"] == []


def test_only_the_top_ranked_jobs_are_extracted(aconn, world, llm, monkeypatch):
    """反复运行只看前几名，不往下抽；用户处理掉一个，后面的才补上来。"""
    world["listings"].append(listing(6, title="Data Intern 6"))
    monkeypatch.setattr(discover, "get_jd", lambda url, title, jd_html=None, jd_endpoint=None: JobPage(
        title, f"{title}\nRequirements\n{'Python and SQL' if title.endswith('1') else 'Python, Rust and Kotlin'}. {LONG}", "api"))
    monkeypatch.setattr(config, "LLM_TOP_K", 1)
    run_as_discover(aconn)
    run_as_discover(aconn)
    assert llm["asked"] == ["Job title: Data Intern 1"]
    monkeypatch.setattr(config, "LLM_MODEL", "another-model")
    run_as_discover(aconn)
    assert len(llm["asked"]) == 1                            # 换模型不重抽
    aconn.execute("update jobs set user_status = 'skip' where title = 'Data Intern 1'")
    run_as_discover(aconn)
    assert len(llm["asked"]) == 2


def test_without_cards_nothing_is_ranked_or_extracted(aconn, world, monkeypatch):
    monkeypatch.setenv("DASHSCOPE_API_KEY", "fake-key")
    monkeypatch.setattr(client, "chat", lambda *a, **k: pytest.fail("不该调用 LLM"))
    monkeypatch.setattr(pipeline.rough.embed, "embed", lambda texts: np.ones((len(texts), 384)))
    funnel, _ = run_as_discover(aconn)
    assert funnel["5_skipped_no_cards"] == 1


def test_ranking_still_works_when_the_model_cannot_load(aconn, world, llm, monkeypatch):
    def broken(texts):
        raise OSError("download failed")
    monkeypatch.setattr(pipeline.rough.embed, "embed", broken)
    funnel, errors = run_as_discover(aconn)
    assert errors["embed_OSError"] == 1 and funnel["6_extracted"] == 1


def test_old_postings_are_not_read_and_return_when_the_limit_grows(aconn, world, monkeypatch):
    world["listings"] = [listing(5, title="Old Intern", date_posted=YESTERDAY - 90 * 86_400)]
    world["board"] = []
    for _ in range(2):
        funnel, _errors = run_as_discover(aconn)
        assert funnel["1_filtered_too_old"] == 1 and world["jd_calls"] == []
        assert aconn.execute("select status, filter_reason from jobs").fetchall() == [("filtered_out", "meta:too_old")]
    monkeypatch.setattr(config, "MAX_AGE_DAYS", 120)
    run_as_discover(aconn)
    assert aconn.execute("select status, filter_reason from jobs").fetchall() == [("new", None)]
    assert [title for title, _ in world["jd_calls"]] == ["Old Intern"]
