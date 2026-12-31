"""最终打分、按名次选岗位、标注动作和手动添加（§8、§12）。"""

import time
from collections import Counter

import psycopg
import pytest
from psycopg.types.json import Jsonb

from workflow import config, decide, discover, pipeline, label, manual_add, settings
from workflow.jd.fetch import JobGone, JobPage, JobPageError
from workflow.llm import client
from workflow.rank import direction, final
from workflow.settings import JobCriteria

CRITERIA = JobCriteria(terms_any=["Summer 2027"], terms_remote_only=[], graduation="2028-06")
JD = "Requirements\nStrong Python skills. Experience with Spark or SQL is required.\n" \
     + "We build data pipelines with the platform team every day. " * 12


@pytest.fixture
def db_conn(migrated_db, one_card):
    with psycopg.connect(migrated_db, autocommit=True) as c:
        settings.push(c, CRITERIA)
        yield c
        c.execute("truncate jobs, jd_documents, settings, llm_usage restart identity cascade")


def add_job(conn, n, *, must=None, nice=(), company="Acme", platform="greenhouse", days=0, known=None, status="new"):
    conn.execute("insert into jd_documents (jd_hash, cleaned_text, sections, fetch_method) values (%s, %s, '[]', 'api')",
                 (f"h{n}", JD))
    if must is not None:
        conn.execute("insert into jd_extractions (jd_hash, prompt_version, model, must_have, nice_to_have, direction, evidence) "
                     "values (%s, 1, 'm', %s, %s, 'Data Engineering', %s)",
                     (f"h{n}", Jsonb(must), Jsonb(list(nice)), Jsonb({"Python": "Strong Python skills.", "Rust": "Rust required."})))
    return conn.execute(
        "insert into jobs (platform, url_norm, url, company, company_norm, title, title_norm, status, jd_hash, features, date_posted, "
        "rough_score) values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now() - make_interval(days => %s), 0.5) returning id",
        (platform, f"u{n}", f"https://x.com/{n}", company, company.lower(), f"J{n}", f"j{n}", status, f"h{n}",
         Jsonb(known or {"rule_skills": ["Python"], "skill_hits": 1, "skill_total": 2, "sem_sim": 0.59}), days)).fetchone()[0]


def job(conn, job_id, columns):
    return conn.execute(f"select {columns} from jobs where id = %s", (job_id,)).fetchone()


# ---------- 最终打分 ----------

def test_score_and_reasons(db_conn):
    a = add_job(db_conn, 1, must=[["Spark", "SQL"], ["Rust"]], nice=[["Python"]], days=30)
    b = add_job(db_conn, 2)                                                 # 没有抽取结果
    funnel = Counter()
    final.score(db_conn, funnel)
    score, status, features, reasons = job(db_conn, a, "score, status, features, reasons")
    assert funnel["7_scored"] == 1 and status == "scored" and job(db_conn, b, "score, status") == (None, "new")
    # 两项要求满足一项（Spark 或 SQL 会一个就算）；0.59 拉伸后是 0.5；30 天的新鲜度是 e^-1
    assert score == pytest.approx(0.35 * 0.5 + 0.1 * 1 + 0.35 * 0.5 + 0.2 * 0.3679, abs=1e-3)
    assert (features["must_met"], features["must_total"], features["missing_must"], features["direction"]) \
        == (1, 2, 1, "Data Engineering")
    assert features["rule_skills"] == ["Python"]                            # 前面阶段的特征还在
    first, second = reasons["must"]
    assert first["hits"] == ["SQL"] and first["card"] == "F01"
    assert second == {"skills": ["Rust"], "hits": [], "sentence": "Rust required.", "card": None, "weight": 0}


def test_missing_requirements_neither_reward_nor_punish(db_conn):
    a = add_job(db_conn, 1, must=[], nice=[])
    final.score(db_conn, Counter())
    features = job(db_conn, a, "features")[0]
    assert features["must_cov"] == features["nice_cov"] == 0.25             # 用词表的命中：1 / (2 + 2)


def test_proof_is_the_card_closest_to_the_jd():
    cards = {"Python": ["F01", "F02", "S01"]}
    assert final.explain([["Python"]], {}, cards, ["F09", "F02", "F01"])[0]["card"] == "F02"
    assert final.explain([["Python"]], {}, {"Python": ["S01"]}, ["F09"])[0]["card"] == "S01"


def test_course_only_skills_count_less(db_conn):
    db_conn.execute("insert into experience_items (id, kind, title, statement, skills, content_hash) "
                    "values ('F02', 'course', 'Homework', 'Trained it.', '{PyTorch,Python}', 'y')")
    a = add_job(db_conn, 1, must=[["PyTorch"], ["Python"]], nice=[["PyTorch"]])
    final.score(db_conn, Counter())
    features, reasons = job(db_conn, a, "features, reasons")
    assert (features["must_cov"], features["nice_cov"]) == (0.75, 0.5)
    assert (features["must_met"], features["missing_must"]) == (2, 0)                # 界面上仍然算满足
    assert [(r["card"], r["weight"]) for r in reasons["must"]] == [("F02", 0.5), ("F01", 1)]   # Python 用项目那张作证据


def test_decided_and_closed_jobs_keep_their_score(db_conn):
    a = add_job(db_conn, 1, must=[["Python"]])
    db_conn.execute("update jobs set user_status = 'skip' where id = %s", (a,))
    final.score(db_conn, Counter())
    assert job(db_conn, a, "score")[0] is None


# ---------- 每家公司的上限 ----------

def ranked(*pairs):
    return [{"id": i, "company_norm": company, "jd_hash": jd, "manual": False} for i, (company, jd) in enumerate(pairs)]


def test_company_limit(monkeypatch):
    monkeypatch.setattr(config, "MAX_PER_COMPANY", 2)
    jobs = ranked(("a", "1"), ("a", "2"), ("a", "3"), ("b", "4"), ("b", "4"), ("c", "5"))
    assert [j["id"] for j in final.pick(jobs, 10, Counter())] == [0, 1, 3, 5]             # a 只留两个；同一份 JD 只算一次
    assert [j["id"] for j in final.pick(jobs, 2, Counter({"a": 1}))] == [0, 3]            # 已标要投的占名额
    assert [j["id"] for j in final.pick(jobs, 10, Counter({"a": 2}))] == [3, 5]
    jobs[2]["manual"] = True
    assert [j["id"] for j in final.pick(jobs, 10, Counter({"a": 2}))] == [2, 3, 5]        # 手动添加的不受限制


def fake_llm(monkeypatch):
    asked = []
    monkeypatch.setenv("DASHSCOPE_API_KEY", "fake-key")
    monkeypatch.setattr(config, "LLM_MODEL", "fake-model")
    monkeypatch.setattr(client, "chat", lambda system, user, **k: asked.append(user.splitlines()[0]) or client.LLMReply(
        '{"direction": "Data Engineering", "must_have": [["Python"], ["Spark", "SQL"]], "nice_to_have": []}', "m", 100, 20, 1))
    return asked


def test_extraction_respects_company_limit_and_backlog(db_conn, monkeypatch):
    asked = fake_llm(monkeypatch)
    monkeypatch.setattr(config, "MAX_PER_COMPANY", 2)
    ids = [add_job(db_conn, n, days=n) for n in range(4)] + [add_job(db_conn, 9, company="Globex", days=9)]
    decide.decide(db_conn, ids[0], "apply")
    args = (None, time.monotonic() + 60, Counter(), Counter())
    monkeypatch.setattr(config, "UNREAD_BACKLOG", -1)                       # 还有很多没读：只抽要显示的
    monkeypatch.setattr(config, "DISPLAY_TOP_N", 1)
    pipeline.extract_top(db_conn, *args)
    assert asked == ["Job title: J1"]
    monkeypatch.setattr(config, "UNREAD_BACKLOG", 300)
    pipeline.extract_top(db_conn, *args)
    assert asked == ["Job title: J1", "Job title: J9"]                      # Acme：一个要投 + J1，满了


def test_extraction_follows_the_platforms_i_look_at(db_conn, monkeypatch):
    asked = fake_llm(monkeypatch)
    for n, platform in enumerate(("other", "greenhouse", "workday", "ashby", "lever"), 1):
        db_conn.execute("update jobs set platform = %s, company_norm = %s where id = %s", (platform, platform, add_job(db_conn, n, days=n)))
    db_conn.execute("update jobs set sources = '{manual}' where platform = 'lever'")

    def run(scope):
        asked.clear()
        settings.save_scope(db_conn, scope)
        pipeline.extract_top(db_conn, None, time.monotonic() + 60, Counter(), Counter())
        return [a.removeprefix("Job title: ") for a in asked]

    assert run("auto") == ["J5", "J2", "J4"]                                 # 手动添加的总是要看
    assert run("assisted") == ["J3"] and run("all") == ["J1"]                # 看过的不重复花额度
    with pytest.raises(ValueError):
        settings.save_scope(db_conn, "everything")
    db_conn.execute("update settings set value = '\"gone\"' where key = 'ranking_scope'")
    assert settings.load_scope(db_conn) == "all"                             # 认不出的当作全部


def test_newer_jobs_are_extracted_first(db_conn, monkeypatch):
    """匹配差不多时先抽新发布的；旧岗位匹配明显更好时仍然排前面。很久以前发布的也不会算出错。"""
    asked = fake_llm(monkeypatch)
    old, _, best = add_job(db_conn, 1, days=90), add_job(db_conn, 2, days=1), add_job(db_conn, 3, days=90_000)
    db_conn.execute("update jobs set rough_score = 0.6 where id = %s", (old,))
    db_conn.execute("update jobs set rough_score = 0.9 where id = %s", (best,))
    pipeline.extract_top(db_conn, None, time.monotonic() + 60, Counter(), Counter())
    assert asked == ["Job title: J3", "Job title: J2", "Job title: J1"]


def test_preferred_directions_are_extracted_and_ranked_first(db_conn, monkeypatch):
    asked = fake_llm(monkeypatch)
    settings.push_directions(db_conn, {"AI Engineering": 1, "Data Engineering": 0.8, "Machine Learning": 0.5})
    ids = [add_job(db_conn, n) for n in range(3)]
    for job_id, title in zip(ids, ["Machine Learning Intern", "Office Intern", "Applied AI Engineer Intern"]):
        db_conn.execute("update jobs set title = %s, rough_score = 0.5 where id = %s", (title, job_id))
    db_conn.execute("update jobs set rough_score = 0.6 where id = %s", (ids[1],))      # 猜不出方向的按最低的权重算
    pipeline.extract_top(db_conn, None, time.monotonic() + 60, Counter(), Counter())
    assert asked == [f"Job title: {t}" for t in ("Applied AI Engineer Intern", "Office Intern", "Machine Learning Intern")]
    final.score(db_conn, Counter())
    before, features = job(db_conn, ids[0], "score, features")
    assert features["direction_weight"] == 0.8                                       # 用 LLM 给的方向，不用猜的
    settings.push_directions(db_conn, {})
    final.score(db_conn, Counter())
    assert job(db_conn, ids[0], "score")[0] * 0.8 == pytest.approx(before, abs=1e-3)


def test_direction_weights_are_checked(db_conn):
    for wrong in ({"Cooking": 1}, {"Backend": 0}, {"Backend": 1.5}, {"Backend": "high"}):
        with pytest.raises(ValueError):
            settings.push_directions(db_conn, wrong)
    assert settings.load_directions(db_conn) == {}


@pytest.mark.parametrize("title, skills, expected", [
    ("Applied AI Engineer Intern", [], "AI Engineering"), ("Agentic AI Intern", [], "AI Engineering"),
    ("AI/ML Intern", [], "Machine Learning"), ("Machine Learning Engineer Intern - LLM", [], "Machine Learning"),
    ("Data Analyst Intern", [], "Data Analytics"), ("Data Engineer Intern", [], "Data Engineering"),
    ("Software Engineer Intern", ["RAG", "LLMs"], "Software Engineering"), ("Test Automation Intern", [], "Software Engineering"),
    ("Technology Intern", ["RAG", "LLMs"], "AI Engineering"), ("Technology Intern", ["Excel"], "Other"),
    ("Maintenance Intern", [], "Other"),                              # 单词里面有 ai、ml 不算
])
def test_direction_guess(title, skills, expected):
    assert direction.guess(title, skills) == expected


def test_jobs_older_than_the_limit_are_dropped(db_conn):
    ids = [add_job(db_conn, 1, days=59), add_job(db_conn, 2, days=61, status="scored"),
           add_job(db_conn, 3, days=61, status="needs_local_fetch"), add_job(db_conn, 4, days=61),
           add_job(db_conn, 5, days=61), add_job(db_conn, 6, days=61)]
    db_conn.execute("update jobs set sources = '{manual}' where id = %s", (ids[3],))
    decide.decide(db_conn, ids[4], "apply")
    db_conn.execute("update jobs set date_posted = null where id = %s", (ids[5],))      # 没有日期：按第一次看到的时间
    funnel = Counter()
    pipeline.drop_old(db_conn, funnel)
    assert [job(db_conn, i, "filter_reason")[0] for i in ids] == [None, "meta:too_old", "meta:too_old", None, None, None]
    assert funnel["1_filtered_too_old"] == 2


# ---------- 要投、不投、撤销 ----------

def runs(conn, job_id):
    return [r[0] for r in conn.execute("select status from apply_runs where job_id = %s order by created_at", (job_id,))]


@pytest.mark.parametrize("platform, user_status, reason, queued", [
    ("greenhouse", "apply", None, ["queued"]), ("ashby", "apply", None, ["queued"]),
    ("workday", "manual_todo", "workday", []), ("lever", "manual_todo", "other", []), ("other", "manual_todo", "other", [])])
def test_apply_goes_to_the_queue_or_the_manual_list(db_conn, platform, user_status, reason, queued):
    a = add_job(db_conn, 1, must=[["Python"]], platform=platform)
    final.score(db_conn, Counter())
    decide.decide(db_conn, a, "apply")
    decide.decide(db_conn, a, "apply")                                      # 连点两下也只有一份申请
    assert job(db_conn, a, "user_status, manual_reason") == (user_status, reason) and runs(db_conn, a) == queued
    label, sample, features = db_conn.execute("select label, sample_reason, features from labels").fetchone()
    assert (label, sample, features["must_total"]) == ("apply", "top", 1) and features["score"] > 0


def test_change_of_mind_and_undo(db_conn):
    a = add_job(db_conn, 1)
    decide.decide(db_conn, a, "apply")
    decide.decide(db_conn, a, "skip")
    assert job(db_conn, a, "user_status")[0] == "skip" and runs(db_conn, a) == ["abandoned"]
    assert db_conn.execute("select label from labels").fetchall() == [("skip",)]
    assert decide.undo(db_conn, a)
    assert job(db_conn, a, "user_status")[0] == "none" and db_conn.execute("select count(*) from labels").fetchone()[0] == 0


def test_started_application_cannot_be_undone(db_conn):
    a = add_job(db_conn, 1)
    decide.decide(db_conn, a, "apply")
    db_conn.execute("update apply_runs set status = 'waiting_review'")
    assert decide.undo(db_conn, a) is False and job(db_conn, a, "user_status")[0] == "apply"


def test_manual_application_waits_for_registration(db_conn):
    a = add_job(db_conn, 1)
    decide.decide(db_conn, a, "apply")
    decide.mark_applied(db_conn, a)
    assert job(db_conn, a, "user_status, tracker_sync, applied_at is not null") == ("manual_applied", "pending", True)
    assert runs(db_conn, a) == ["abandoned"] and decide.undo(db_conn, a) is False      # worker 不会再投一次


def test_manual_timing(tmp_path):
    path, row = tmp_path / "timing.csv", {"id": 7, "company": "公司, Inc", "title": "Intern", "platform": "workday"}
    assert decide.finish_timing(7, path) is None
    decide.start_timing(row, path)
    decide.start_timing(row, path)                                          # 重新计时不留下两条
    assert decide.started_at(7, path) is not None and decide.started_at(8, path) is None
    assert decide.finish_timing(7, path) == 0.0 and decide.started_at(7, path) is None
    assert [(r["company"], r["minutes"]) for r in decide._read_timing(path)] == [("公司, Inc", "0.0")]


# ---------- 标注页抽样 ----------

class Applied:
    def has(self, url, company, title):
        return title == "J3"


def test_random_sample_is_stable_and_has_no_repeats(db_conn, monkeypatch):
    ids = [add_job(db_conn, n) for n in range(8)]
    order = [r["id"] for r in label.upcoming(db_conn, None)]
    assert len(order) == config.LABEL_AHEAD and order != sorted(order) and order == [r["id"] for r in label.upcoming(db_conn, None)]
    monkeypatch.setattr(config, "LABEL_AHEAD", 100)
    db_conn.execute("update jobs set jd_hash = 'h0' where id = %s", (ids[1],))        # 和 J0 是同一份 JD
    db_conn.execute("update jobs set status = 'filtered_out' where id = %s", (ids[2],))
    db_conn.execute("update jobs set rough_score = null where id = %s", (ids[4],))
    titles = lambda: sorted(r["title"] for r in label.upcoming(db_conn, Applied()))   # J3 在 tracker 里投过
    assert titles() == ["J0", "J5", "J6", "J7"]
    decide.decide(db_conn, ids[0], "skip", "random")
    assert titles() == ["J5", "J6", "J7"]                                             # 同一份 JD 不再问第二次


def test_sampled_jobs_get_requirements_and_a_score(db_conn, monkeypatch):
    asked = fake_llm(monkeypatch)
    a, b, other = add_job(db_conn, 1), add_job(db_conn, 2), add_job(db_conn, 3, must=[["Python"]])
    db_conn.execute("update jobs set status = 'scored', score = 0.123 where id = %s", (other,))
    assert label.prepare(db_conn, [a, b]) is None
    assert asked == ["Job title: J1", "Job title: J2"]
    assert [job(db_conn, i, "status")[0] for i in (a, b)] == ["scored", "scored"] and job(db_conn, a, "score")[0] > 0
    assert job(db_conn, other, "score")[0] == pytest.approx(0.123)                    # 不动排名页的分数
    assert {r["id"]: r["ready"] for r in label.upcoming(db_conn, None)} == {a: True, b: True, other: True}


def test_why_a_sampled_job_is_not_ready(db_conn, monkeypatch):
    a = add_job(db_conn, 1)
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    assert "DASHSCOPE_API_KEY" in label.prepare(db_conn, [a])
    fake_llm(monkeypatch)
    monkeypatch.setattr(config, "LLM_TOKEN_CAP", 0)
    assert "额度" in label.prepare(db_conn, [a])
    monkeypatch.setattr(config, "LLM_TOKEN_CAP", 1_000_000)

    def refuse(*args, **kwargs):
        raise client.LLMCallError("nope", 401)
    monkeypatch.setattr(client, "chat", refuse)
    assert "llm_http_401" in label.prepare(db_conn, [a])
    monkeypatch.setattr(client, "chat", lambda *a, **k: client.LLMReply("not json", "m", 1, 1, 1))
    assert label.prepare(db_conn, [a]) is None and label.upcoming(db_conn, None) == []          # 回复不合格：换下一个


def test_only_usable_labels_are_counted(db_conn):
    ids = [add_job(db_conn, n) for n in range(5)]
    decide.decide(db_conn, ids[0], "apply")
    decide.decide(db_conn, ids[1], "skip", "random")
    decide.decide(db_conn, ids[2], "skip", "random", ineligible=True)
    decide.decide(db_conn, ids[3], "skip")
    db_conn.execute("update jobs set status = 'filtered_out', filter_reason = 'rule:year_level' where id = %s", (ids[3],))
    assert label.counts(db_conn) == Counter(top=1, random=1)
    assert job(db_conn, ids[2], "user_status")[0] == "skip"                            # 资格不符也不再出现
    decide.decide(db_conn, ids[2], "skip", "random")                                   # 改成「不投」就算数了
    assert label.counts(db_conn)["random"] == 2


# ---------- 手动添加 ----------

URL = "https://boards.greenhouse.io/acme/jobs/1001"


def api(monkeypatch, result):
    def get_jd(url, title, *args):
        if isinstance(result, Exception):
            raise result
        return result
    monkeypatch.setattr(manual_add, "get_jd", get_jd)


def test_add_by_link(db_conn, monkeypatch):
    asked = fake_llm(monkeypatch)
    api(monkeypatch, JobPage("Data Intern", JD, "api"))
    job_id, message = manual_add.add(db_conn, URL, "Acme")
    assert job(db_conn, job_id, "status, sources, title, external_id") == ("scored", ["manual"], "Data Intern", "1001")
    assert "匹配分" in message and len(asked) == 1
    decide.decide(db_conn, job_id, "skip")
    with pytest.raises(manual_add.CannotAdd, match="不投"):
        manual_add.add(db_conn, URL, "Acme")


def test_pasted_text_completes_a_job_the_site_blocks(db_conn, monkeypatch):
    fake_llm(monkeypatch)
    api(monkeypatch, JobPageError("no api"))
    job_id, message = manual_add.add(db_conn, "https://careers.globex.com/1", "Globex", "ML Intern")
    assert job(db_conn, job_id, "status")[0] == "needs_local_fetch" and "粘贴" in message
    assert manual_add.add(db_conn, "https://careers.globex.com/1", "", "", JD)[0] == job_id
    assert job(db_conn, job_id, "status")[0] == "scored"
    assert db_conn.execute("select fetch_method from jd_documents").fetchall() == [("manual",)]


def test_manual_job_without_requirements_is_extracted_first_next_time(db_conn, monkeypatch):
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    api(monkeypatch, JobPage("Data Intern", JD, "api"))
    job_id, message = manual_add.add(db_conn, URL, "Acme")
    assert "没有抽取到" in message and job(db_conn, job_id, "status")[0] == "new"
    add_job(db_conn, 1)
    db_conn.execute("update jobs set rough_score = 0.99 where id <> %s", (job_id,))
    asked = fake_llm(monkeypatch)
    monkeypatch.setattr(config, "LLM_TOP_K", 1)
    pipeline.extract_top(db_conn, None, time.monotonic() + 60, Counter(), Counter())
    assert asked == ["Job title: Data Intern"]


def test_manual_jobs_are_flagged_not_filtered(db_conn, monkeypatch):
    """自己加的岗位不符合条件也留着，只提示；之后重跑规则和岗位发现也不会把它过滤掉。"""
    fake_llm(monkeypatch)
    api(monkeypatch, JobPage("Data Intern", JD + "\nPhD students only: currently pursuing a PhD is required.", "api"))
    job_id, _ = manual_add.add(db_conn, URL, "Acme")
    status, features = job(db_conn, job_id, "status, features")
    assert status == "scored" and features["flags"] == ["phd_only"]
    posting = manual_add.Posting("simplify", "greenhouse", "1001", "Acme", "Data Intern", URL, terms=["Summer 2020"])
    discover.write(db_conn, {job_id: discover.Group(job_id, [posting])}, set(), CRITERIA, Counter())
    assert job(db_conn, job_id, "status, filter_reason, sources") == ("scored", None, ["manual", "simplify"])


def test_adding_a_filtered_job_brings_it_back(db_conn, monkeypatch):
    fake_llm(monkeypatch)
    api(monkeypatch, JobPageError("should not matter"))
    a = add_job(db_conn, 1, status="filtered_out")
    db_conn.execute("update jobs set filter_reason = 'rule:term', url_norm = 'x.com/1' where id = %s", (a,))
    assert manual_add.add(db_conn, "https://x.com/1")[0] == a
    assert job(db_conn, a, "status, filter_reason") == ("scored", None)


@pytest.mark.parametrize("args, result, message", [
    (("ftp://x.com",), None, "http"),
    ((URL, "Acme", "", "too short"), None, "太短"),
    ((URL, "Acme"), JobGone("closed"), "关闭"),
    ((URL, "Acme"), JobPageError("down"), "职位名"),
    ((URL, ""), JobPage("Data Intern", JD, "api"), "公司要填"),
])
def test_what_cannot_be_added(db_conn, monkeypatch, args, result, message):
    api(monkeypatch, result)
    with pytest.raises(manual_add.CannotAdd, match=message):
        manual_add.add(db_conn, *args)
    assert db_conn.execute("select count(*) from jobs").fetchone()[0] == 0


# ---------- 规则改了，已打分的也要重查 ----------

def test_scored_jobs_are_rechecked_when_rules_change(db_conn):
    a = add_job(db_conn, 1, must=[["Python"]])
    b = add_job(db_conn, 2, must=[["Python"]])
    final.score(db_conn, Counter())
    db_conn.execute("update jd_documents set sections = %s where jd_hash = 'h1'",
                    (Jsonb([{"heading": "", "kind": "keep", "text": "Currently pursuing a PhD is required. PhD students only."}]),))
    pipeline.apply_rules(db_conn, CRITERIA, Counter())
    assert job(db_conn, a, "status, filter_reason") == ("filtered_out", "rule:phd_only")
    assert job(db_conn, b, "status")[0] == "scored"
