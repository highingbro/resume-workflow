"""申请流程和 worker（§9）：真的 LangGraph 和 Postgres checkpointer，页面和 LLM 用假的。资料都是虚构的。"""

import json
import sqlite3
import sys
from contextlib import contextmanager
from datetime import date

import psycopg
import pytest
from langgraph.checkpoint.postgres import PostgresSaver
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from workflow import config, decide, tracker_bridge, worker
from workflow.apply import answers, nodes
from workflow.apply import queue as queue_ui
from workflow.apply.fillers.base import Outcome
from workflow.apply.graph import build
from workflow.apply.profile import Profile, save_custom
from workflow.jd.fetch import JobGone, JobPageError
from workflow.llm import client
from workflow.tools import backup, canary

PROFILE = """profile:
  first_name: Zebulon
  last_name: Quark
  email: zebulon.quark@example.test
  phone: "+1 555-010-7788"
  resumes:
    default: C:/zq/resume_general.pdf
    Data Engineering: C:/zq/resume_data.pdf
  employment:
    - company: Zeta Robotics
      title: Zeta Intern
      start_date: "2025-06"
preset:
  sponsorship: "Nope-7731"
  eeo:
    gender: Prefer-not-8842
  custom: {}      # 自动写入
"""


def field(field_id, label, kind="text", required=True, options=(), multi=False, max_chars=None):
    return {"field_id": field_id, "label": label, "type": kind, "required": required, "options": list(options), "multi": multi,
            "max_chars": max_chars, "locator": f"#{field_id}"}


FORM = [field("name", "First Name"), field("mail", "Email"), field("cv", "Resume/CV", "file"),
        field("visa", "Will you require visa sponsorship?", "select", options=["Yes", "Nope-7731"]),
        field("sex", "Gender", "select", required=False, options=["Male", "Female"]),
        field("shirt", "T-shirt size"), field("clear", "Security level held", "select", options=["None", "Level-Zeta-5519"]),
        field("why", "Why Acme?", "textarea"), field("extra", "Favorite color", required=False)]
CLASSES = {"T-shirt size": "ask_user", "Security level held": "sensitive", "Favorite color": "ask_user"}


class FakeSite:
    """假的 Greenhouse 填表模块：记下填了什么。"""
    is_submission = staticmethod(lambda request: True)

    def __init__(self):
        self.form, self.status, self.present, self.filled, self.outcomes, self.changes = FORM, 200, True, {}, [Outcome("submitted")], []
        self.fill_result = {}

    def open_form(self, page, url):
        return self.status, object() if self.present else None

    def parse(self, page, frame):
        return self.changes.pop(0) if self.changes else self.form

    def same_form(self, planned, current):
        return planned == current

    def fill(self, page, frame, f, value):
        self.filled[f["field_id"]] = value
        return self.fill_result.get(f["field_id"], True)

    def form_present(self, page):
        return True

    def wait(self, page, posts, **kwargs):
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class FakePage:
    def on(self, *args):
        pass


class FakeLLM:
    """分类按表回答；草稿第一稿没有出处，第二稿合格。"""

    def __init__(self):
        self.calls, self.down, self.never_cites, self.presets = [], False, False, {}

    def __call__(self, system, user, **kwargs):
        if self.down:
            raise client.LLMCallError("down")
        self.calls.append(user)
        if "sort questions" in system:
            fields = json.loads(user[user.index("["):user.rindex("]") + 1]) if '"label"' in user else []
            result = [{"id": f["id"], "category": CLASSES[f["label"]], "preset": self.presets.get(f["label"])} for f in fields]
            text = json.dumps({"fields": result})
        else:
            text = "I built it. [F01]" if "failed these checks" in user and not self.never_cites else "I built it."
        return client.LLMReply(text, "m", 10, 5, 1)


@pytest.fixture
def db_conn(migrated_db, one_card, monkeypatch, tmp_path):
    profile = tmp_path / "profile.yaml"
    profile.write_text(PROFILE.replace("C:/zq", tmp_path.as_posix()), encoding="utf-8")
    for name in ("resume_general.pdf", "resume_data.pdf"):
        (tmp_path / name).write_bytes(b"%PDF")
    monkeypatch.setattr(config, "PROFILE_PATH", profile)
    monkeypatch.setattr(config, "LOCAL_DIR", tmp_path)
    monkeypatch.setattr(config, "TRACKER_DB_PATH", str(tmp_path / "tracker.db"))
    monkeypatch.setattr(config, "TRACKER_REPO_DIR", "")                     # 没填路径：登记不会真的运行
    monkeypatch.setattr(tracker_bridge, "SYNC_LOG", tmp_path / "tracker_sync.log")
    with sqlite3.connect(tmp_path / "tracker.db") as t:
        t.execute("create table if not exists applications (company text, role text, url text, apply_url text, ats text, external_id text)")
    t.close()
    with psycopg.connect(migrated_db, autocommit=True) as c:
        yield c
        c.execute("truncate jobs, jd_documents, settings, llm_usage, answers, drafts, apply_runs, checkpoints, checkpoint_blobs, "
                  "checkpoint_writes restart identity cascade")


@pytest.fixture
def site(monkeypatch):
    fake = FakeSite()

    @contextmanager
    def browser(headless):
        yield FakePage()

    monkeypatch.setitem(nodes.FILLERS, "greenhouse", fake)
    monkeypatch.setattr(nodes, "open_browser", browser)
    monkeypatch.setattr(nodes.base, "blocked_reason", lambda page, status: "网站返回 403，限制了访问" if status == 403 else None)
    monkeypatch.setattr(nodes.base, "wait_for_submission", fake.wait)
    fake.jd = lambda *a: None
    monkeypatch.setattr(nodes, "get_jd", lambda *a: fake.jd())
    return fake


@pytest.fixture
def llm(monkeypatch):
    fake = FakeLLM()
    monkeypatch.setattr(client, "chat", fake)
    return fake


@pytest.fixture
def graph(db_conn, migrated_db):
    with psycopg.connect(migrated_db, autocommit=True, row_factory=dict_row) as saved:
        yield build(nodes.Nodes(db_conn, show_browser=False), PostgresSaver(saved))


def add_job(conn, n=1, *, platform="greenhouse", company="Acme", user_status="apply", score=0.5):
    conn.execute("insert into jd_documents (jd_hash, cleaned_text, sections, fetch_method) values (%s, %s, '[]', 'api')",
                 (f"h{n}", "Our Search team cares about ranking quality."))
    return conn.execute(
        "insert into jobs (platform, url_norm, url, company, company_norm, title, title_norm, locations, status, jd_hash, features, user_status, score) "
        "values (%s, %s, %s, %s, %s, %s, %s, '{Springfield}', 'scored', %s, %s, %s, %s) returning id",
        (platform, f"u{n}", f"https://example.test/{n}", company, company.lower(), f"Intern {n}", f"intern {n}", f"h{n}",
         Jsonb({"direction": "Data Engineering", "rule_skills": ["Python"]}), user_status, score)).fetchone()[0]


def queue(conn, n=1, **kwargs):
    job_id = add_job(conn, n, **kwargs)
    return job_id, conn.execute("insert into apply_runs (job_id) values (%s) returning id::text", (job_id,)).fetchone()[0]


def run(conn, run_id):
    return conn.cursor(row_factory=dict_row).execute("select * from apply_runs where id = %s::uuid", (run_id,)).fetchone()


def send(conn, run_id, status, value):
    conn.execute("update apply_runs set status = %s, resume_value = %s where id = %s::uuid", (status, Jsonb(value), run_id))


def answer(conn, run_id):
    """和界面做的一样：私密回答写进 profile.yaml，数据库里只放引用。"""
    ref = save_custom("security level held", "Level-Zeta-5519")
    send(conn, run_id, "answered", {"shirt": {"text": "Medium", "scope": "global"}, "clear": {"answered": True, "value_ref": ref}})


def to_review(conn, graph, run_id):
    assert worker.step(conn, graph)
    if run(conn, run_id)["status"] == "waiting_answer":
        answer(conn, run_id)
        assert worker.step(conn, graph)
    assert run(conn, run_id)["status"] == "waiting_review", run(conn, run_id)["error"]


def test_whole_application(db_conn, graph, site, llm, tmp_path):
    job_id, run_id = queue(db_conn)
    assert worker.step(db_conn, graph) and not worker.step(db_conn, graph)         # 停下来等我，不会被再次认领
    r = run(db_conn, run_id)
    assert r["status"] == "waiting_answer" and [(q["field_id"], q["private"]) for q in r["pending_questions"]] == [("shirt", False), ("clear", True)]

    answer(db_conn, run_id)
    worker.step(db_conn, graph)
    r = run(db_conn, run_id)
    assert r["status"] == "waiting_review" and r["resume_value"] is None and r["pending_questions"] is None
    assert db_conn.execute("select attempt, check_passed from drafts order by id").fetchall() == [(1, False), (2, True)]
    plan = graph.get_state(worker.thread(run_id)).values["plan"]
    assert plan["cv"]["value_ref"] == "profile.resumes.Data Engineering" and plan["extra"]["category"] == "ask_user"
    assert plan["shirt"]["category"] == "known" and site.filled == {}

    send(db_conn, run_id, "reviewed", {"action": "approve", "edits": {"shirt": "Large"}, "presets": {}})
    worker.step(db_conn, graph)
    r = run(db_conn, run_id)
    assert (r["status"], r["tracker_sync"], r["error"]) == ("submitted", "pending", None) and r["submitted_at"] and r["fill_started_at"]
    assert site.filled == {"name": "Zebulon", "mail": "zebulon.quark@example.test", "cv": f"{tmp_path.as_posix()}/resume_data.pdf", "visa": "Nope-7731", "sex": "Prefer-not-8842",
                           "shirt": "Large", "clear": "Level-Zeta-5519", "why": "I built it."}
    assert r["review_result"]["fields"]["shirt"] == {"category": "known", "type": "text", "required": True, "edited": True,
                                                     "check_passed": None, "filled": True}
    library = db_conn.execute("select question_norm, answer_text, scope, source, citations, use_count from answers order by id").fetchall()
    assert library == [("t shirt size", "Large", "global", "user", [], 1), ("why <company>", "I built it.", "company", "approved_draft", ["F01"], 1)]
    steps = db_conn.execute("select step, count(*) from llm_usage where ok group by 1 order by 1").fetchall()
    assert steps == [("classify", 1), ("draft", 2)]
    # 云端任何地方都没有真实值：包括解码后的流程状态
    assert canary.scan_database(db_conn, canary.secrets(Profile.load())) == []
    db_conn.execute("update apply_runs set error = 'called (555) 010-7788'")
    assert [(h.where, h.ref) for h in canary.scan_database(db_conn, canary.secrets(Profile.load()))] == [("apply_runs", "profile.phone")]

    # 本机存了一份交了什么；登记失败再试时不重写
    worker.sync_tracker(db_conn, graph)
    saved, = (tmp_path / "submitted").glob("*.md")
    text = saved.read_text(encoding="utf-8")
    for piece in ("Acme - Intern 1", "zebulon.quark@example.test", "Nope-7731", "Large", "I built it.", "resume_data.pdf", "cares about ranking quality"):
        assert piece in text
    assert "**Favorite color**\n\n（程序没有填）" in text
    saved.write_text("mine", encoding="utf-8")
    db_conn.execute("update apply_runs set tracker_sync = 'pending'")
    worker.sync_tracker(db_conn, graph)
    assert saved.read_text(encoding="utf-8") == "mine" and len(list((tmp_path / "submitted").iterdir())) == 1

    # 第二家公司：同一个问题不用再问，私密回答也找得到；Why X 不跨公司
    llm.calls.clear()
    _, second = queue(db_conn, 2, company="Globex")
    site.form = [f | {"label": f["label"].replace("Acme", "Globex")} for f in FORM]
    worker.step(db_conn, graph)
    assert run(db_conn, second)["status"] == "waiting_review"
    plan = graph.get_state(worker.thread(second)).values["plan"]
    assert plan["shirt"]["answer_id"] == 1 and plan["clear"]["value_ref"].startswith("preset.custom.") and plan["why"]["answer_id"] is None
    assert not any("Zebulon" in c or "7731" in c for c in llm.calls)


def test_not_submitted_goes_back_to_review_then_abandon(db_conn, graph, site, llm):
    job_id, run_id = queue(db_conn)
    to_review(db_conn, graph, run_id)
    site.outcomes = [Outcome("not_submitted", "浏览器窗口关掉了"), Outcome("not_submitted", "浏览器窗口关掉了")]
    site.fill_result = {"visa": None}
    send(db_conn, run_id, "reviewed", {"action": "approve", "edits": {"why": ""}, "presets": {"visa": "preset.eeo.gender"}})
    worker.step(db_conn, graph)
    r = run(db_conn, run_id)
    assert r["status"] == "waiting_review" and "浏览器窗口关掉了" in r["attention"] and r["submitted_at"] is None
    assert site.filled["visa"] == "Prefer-not-8842" and "why" not in site.filled                   # 换用了预设；清空的不填
    assert r["review_result"]["fields"]["visa"]["filled"] is False and r["review_result"]["fields"]["why"]["edited"]
    # 清空过的草稿不会在第二次审核时又冒出来
    state = queue_ui.load_state(graph.checkpointer.conn, run_id)
    why = next(r for r in queue_ui.rows(db_conn, state, Profile.load()) if r["field_id"] == "why")
    assert why["text"] is None and why["draft"] is None
    send(db_conn, run_id, "reviewed", {"action": "approve", "edits": {}, "presets": {}})
    worker.step(db_conn, graph)
    assert "why" not in site.filled
    send(db_conn, run_id, "reviewed", {"action": "abandon"})
    worker.step(db_conn, graph)
    assert run(db_conn, run_id)["status"] == "abandoned" and run(db_conn, run_id)["tracker_sync"] is None


def test_form_changed_once_is_replanned_twice_goes_manual(db_conn, graph, site, llm):
    job_id, run_id = queue(db_conn)
    to_review(db_conn, graph, run_id)
    approve = {"action": "approve", "edits": {}, "presets": {}}
    changed = FORM[:-1]
    site.changes = [changed]
    send(db_conn, run_id, "reviewed", approve)
    worker.step(db_conn, graph)
    assert run(db_conn, run_id)["status"] == "waiting_review" and site.filled == {}                # 回答过的不再问，重新审核
    assert set(graph.get_state(worker.thread(run_id)).values["plan"]) == {f["field_id"] for f in changed}
    send(db_conn, run_id, "reviewed", approve)
    worker.step(db_conn, graph)                                                                    # 又变回来了：第二次对不上
    assert run(db_conn, run_id)["status"] == "blocked"
    assert db_conn.execute("select user_status, manual_reason from jobs where id = %s", (job_id,)).fetchone() == ("manual_todo", "blocked")


def test_early_endings(db_conn, graph, site, llm):
    def status(n, **kwargs):
        job_id, run_id = queue(db_conn, n, **kwargs)
        worker.step(db_conn, graph)
        return run(db_conn, run_id)["status"], db_conn.execute("select manual_reason from jobs where id = %s", (job_id,)).fetchone()[0]

    site.status = 403
    assert status(1) == ("blocked", "blocked")
    site.status, site.present = 200, False
    assert status(2) == ("blocked", "blocked")
    site.jd = lambda: (_ for _ in ()).throw(JobGone("gone"))
    assert status(3) == ("closed", None)
    site.jd, site.present = (lambda: (_ for _ in ()).throw(JobPageError("x"))), True
    assert status(4)[0] == "waiting_answer"                                                        # 接口读不到不算关闭
    with sqlite3.connect(config.TRACKER_DB_PATH) as t:
        t.execute("insert into applications (company, role) values ('Acme Inc.', 'Intern 5')")
    t.close()
    assert status(5) == ("abandoned", None)
    _, waiting = queue(db_conn, 6, platform="lever")
    assert not worker.step(db_conn, graph) and run(db_conn, waiting)["status"] == "queued"         # 还没有填表代码的平台不认领


def test_rejected_submission_goes_to_manual_list(db_conn, graph, site, llm):
    job_id, run_id = queue(db_conn)
    to_review(db_conn, graph, run_id)
    site.outcomes = [Outcome("rejected", "flagged as possible spam")]
    send(db_conn, run_id, "reviewed", {"action": "approve"})
    worker.step(db_conn, graph)
    assert run(db_conn, run_id)["status"] == "rejected" and run(db_conn, run_id)["error"] == "flagged as possible spam"
    assert db_conn.execute("select manual_reason from jobs").fetchone()[0] == "rejected"


def test_stopped_while_filling_asks_before_retrying(db_conn, graph, site, llm):
    _, run_id = queue(db_conn)
    to_review(db_conn, graph, run_id)
    site.outcomes = [ValueError("zebulon.quark@example.test"), Outcome("submitted")]
    send(db_conn, run_id, "reviewed", {"action": "approve"})
    worker.step(db_conn, graph)
    r = run(db_conn, run_id)
    assert (r["status"], r["error"]) == ("interrupted", "ValueError") and not worker.step(db_conn, graph)      # 错误原文可能带资料，不存
    send(db_conn, run_id, "reviewed", worker.RETRY_FILL)
    worker.step(db_conn, graph)
    assert run(db_conn, run_id)["status"] == "submitted"


def test_sent_without_a_confirmation_page_asks_me(db_conn, graph, site, llm, tmp_path):
    """表单发出去过就不能说「没有提交」：停下来问我。我说点过，就照常登记、存一份。"""
    _, run_id = queue(db_conn)
    to_review(db_conn, graph, run_id)
    site.outcomes = [Outcome("unclear", "表单已经发出去了")]
    send(db_conn, run_id, "reviewed", {"action": "approve"})
    worker.step(db_conn, graph)
    r = run(db_conn, run_id)
    assert (r["status"], r["attention"]) == ("interrupted", "表单已经发出去了") and not worker.step(db_conn, graph)
    assert queue_ui.confirm_submitted(db_conn, run_id)
    worker.sync_tracker(db_conn, graph)
    assert "I built it." in next((tmp_path / "submitted").glob("*.md")).read_text(encoding="utf-8")


def test_checks_right_before_filling(db_conn, graph, site, llm):
    """批准之后、填表之前再查一次：岗位关了，或者在别处投过了，都不填。"""
    def approved(n, company):
        _, run_id = queue(db_conn, n, company=company)
        to_review(db_conn, graph, run_id)
        send(db_conn, run_id, "reviewed", {"action": "approve"})
        return run_id
    closed = approved(1, "Acme")
    site.jd = lambda: (_ for _ in ()).throw(JobGone("gone"))
    worker.step(db_conn, graph)
    site.jd = lambda: None
    applied = approved(2, "Globex")
    with sqlite3.connect(config.TRACKER_DB_PATH) as t:
        t.execute("insert into applications (company, role) values ('Globex', 'Intern 2')")
    t.close()
    worker.step(db_conn, graph)
    assert [run(db_conn, r)["status"] for r in (closed, applied)] == ["closed", "abandoned"] and site.filled == {}


def test_submitted_job_cannot_be_queued_again(db_conn):
    """数据库本身就不允许：同一岗位提交过之后，不能再有第二份申请。"""
    job_id, _ = queue(db_conn)
    db_conn.execute("update apply_runs set status = 'submitted'")
    with pytest.raises(psycopg.errors.UniqueViolation):
        db_conn.execute("insert into apply_runs (job_id) values (%s)", (job_id,))


def test_unreadable_tracker_stops_the_application(db_conn, graph, site, llm, monkeypatch):
    """读不了 tracker 就没法查重，不能当成没投过。"""
    monkeypatch.setattr(config, "TRACKER_DB_PATH", "")
    _, run_id = queue(db_conn)
    worker.step(db_conn, graph)
    assert run(db_conn, run_id)["status"] == "failed" and "TRACKER_DB_PATH" in run(db_conn, run_id)["error"]


def test_missing_resume_does_not_stop_filling(db_conn, graph, site, llm, tmp_path, monkeypatch):
    _, run_id = queue(db_conn)
    to_review(db_conn, graph, run_id)
    (tmp_path / "resume_data.pdf").unlink()
    site.outcomes = [Outcome("not_submitted", "x")]
    reminders = []

    def wait(*args, **kwargs):
        for note in (None, nodes.base.STILL_OPEN, nodes.base.VERIFY):
            kwargs["attention"](note)
            reminders.append(run(db_conn, run_id)["attention"])
        return site.wait(*args, **kwargs)
    monkeypatch.setattr(nodes.base, "wait_for_submission", wait)
    send(db_conn, run_id, "reviewed", {"action": "approve"})
    worker.step(db_conn, graph)
    assert run(db_conn, run_id)["status"] == "waiting_review" and "cv" not in site.filled and site.filled["name"] == "Zebulon"
    assert "Resume/CV" in reminders[0] and "Resume/CV" in reminders[1] and nodes.base.STILL_OPEN in reminders[1] and reminders[2] == nodes.base.VERIFY
    assert run(db_conn, run_id)["review_result"]["fields"]["cv"]["filled"] is False


def test_lost_database_does_not_close_the_window(migrated_db):
    """等我提交时断网：查「已提交」和写提醒都不能抛错，不然浏览器会被关掉。"""
    with psycopg.connect(migrated_db, autocommit=True) as c:
        waiting = nodes.Nodes(c)
    assert c.closed and waiting._marked({"run_id": "x"}) is False and waiting._remind({"run_id": "x"}, "hi") is None


def test_details_that_do_not_match_the_choices_are_asked_once(db_conn, graph, site, llm):
    """资料里的写法不在选项里：必填的问一次，只存本机，以后遇到同样的题直接用；选填的不问，填表时提醒我。"""
    profile = Profile.load()
    assert profile.value("preset.eeo.gender") == "Prefer-not-8842"
    subjects = ["Computer Science", "Statistics"]
    save_custom("unused", "x")                                               # custom 里已经有别的回答
    text = config.PROFILE_PATH.read_text(encoding="utf-8").replace("  phone:", "  major: Robot Science\n  phone:")
    config.PROFILE_PATH.write_text(text, encoding="utf-8")
    site.form = [field("major", "Education: Discipline", "select", options=subjects), field("sex", "Gender", "select", options=["Man", "Woman"]),
                 field("sex2", "What is your gender?", "select", required=False, options=["Man", "Woman"])]
    _, first = queue(db_conn, 1)
    worker.step(db_conn, graph)
    questions = run(db_conn, first)["pending_questions"]
    assert [(q["field_id"], q["private"], q["options"]) for q in questions] == [("major", True, subjects), ("sex", True, ["Man", "Woman"])]
    send(db_conn, first, "answered", {"major": {"answered": True, "value_ref": save_custom("education discipline", "Computer Science")},
                                      "sex": {"answered": True, "value_ref": save_custom("gender", "Woman")}})
    worker.step(db_conn, graph)
    assert run(db_conn, first)["status"] == "waiting_review" and graph.get_state(worker.thread(first)).values["plan"]["sex2"]["value_ref"] == "preset.eeo.gender"

    _, second = queue(db_conn, 2, company="Globex")
    worker.step(db_conn, graph)
    send(db_conn, second, "reviewed", {"action": "approve"})
    worker.step(db_conn, graph)
    assert (site.filled["major"], site.filled["sex"]) == ("Computer Science", "Woman") and llm.calls == []
    levels = {s.ref.split(".")[2].rsplit("_", 1)[0]: s.level for s in canary.secrets(Profile.load()) if ".custom." in s.ref}
    assert levels == {"education_discipline": "common", "gender": "private"}          # 专业名到处都有，不能当成隐私

    site.form = [field("major", "Education: Discipline", "select", options=["Mathematics", "Other"])]      # 答过的在这张表里也没有
    _, third = queue(db_conn, 3, company="Initech")
    worker.step(db_conn, graph)
    assert [q["field_id"] for q in run(db_conn, third)["pending_questions"]] == ["major"]


def test_suggested_preset_must_match_the_choices(db_conn, graph, site, llm):
    """LLM 建议的预设在选项里选不出来：必填的改成问我。"""
    llm.presets = {"Security level held": "preset.sponsorship"}
    _, run_id = queue(db_conn)
    worker.step(db_conn, graph)
    assert [q["field_id"] for q in run(db_conn, run_id)["pending_questions"]] == ["shirt", "clear"]


def test_answers_follow_their_question_company_and_job(db_conn, graph, site, llm):
    """跟随题带着上一题，两处各答各的，也不用到别的公司；问「这个岗位」的，换了岗位要重新写。"""
    explain = "Worked here? → If yes, please explain", "Relatives here? → If yes, please explain"
    site.form = [field("a", explain[0], "textarea"), field("b", explain[1], "textarea"), field("role", "Why this role?", "textarea")]
    CLASSES.update(dict.fromkeys(explain, "ask_user"))
    _, first = queue(db_conn, 1)
    worker.step(db_conn, graph)
    scopes = {q["field_id"]: answers.scope_of(q["label"], "Acme") for q in run(db_conn, first)["pending_questions"]}
    assert scopes == {"a": "company", "b": "company"}
    send(db_conn, first, "answered", {"a": {"text": "In 2025", "scope": "company"}, "b": {"text": "My cousin", "scope": "company"}})
    worker.step(db_conn, graph)
    send(db_conn, first, "reviewed", {"action": "approve", "edits": {"role": "Because of the first job."}})
    worker.step(db_conn, graph)
    assert site.filled == {"a": "In 2025", "b": "My cousin", "role": "Because of the first job."}

    _, same_company = queue(db_conn, 2)
    worker.step(db_conn, graph)
    plan = graph.get_state(worker.thread(same_company)).values["plan"]
    assert run(db_conn, same_company)["status"] == "waiting_review" and plan["role"]["answer_id"] is None and plan["role"]["draft_id"]
    assert plan["a"]["answer_id"] and plan["a"]["answer_id"] != plan["b"]["answer_id"]
    _, other = queue(db_conn, 3, company="Globex")
    worker.step(db_conn, graph)
    assert {q["field_id"] for q in run(db_conn, other)["pending_questions"]} == {"a", "b"}


def test_recover_after_a_crash(db_conn, graph, site, llm, monkeypatch):
    _, filling = queue(db_conn, 1)
    to_review(db_conn, graph, filling)
    _, parsing = queue(db_conn, 2, company="Globex")
    _, untouched = queue(db_conn, 3, company="Initech")
    _, applied = queue(db_conn, 4, company="Umbrella")
    # 模拟进程被杀：直接停在节点中间
    site.outcomes = [KeyboardInterrupt(), KeyboardInterrupt()]

    def crash(*a, **k):
        raise KeyboardInterrupt
    monkeypatch.setattr(nodes.base, "wait_for_submission", crash)
    send(db_conn, filling, "reviewed", {"action": "approve"})
    with pytest.raises(KeyboardInterrupt):
        worker.step(db_conn, graph)
    parse, site.parse = site.parse, crash
    with pytest.raises(KeyboardInterrupt):
        worker.step(db_conn, graph)
    site.parse = parse
    db_conn.execute("update apply_runs set status = 'running' where id in (%s::uuid, %s::uuid)", (untouched, parsing))
    worker.recover(db_conn, graph)
    assert [run(db_conn, r)["status"] for r in (filling, parsing, untouched, applied)] == ["interrupted", "waiting_review", "queued", "queued"]
    # 停在 fill 而 tracker 里已经有了：就是提交过
    db_conn.execute("update apply_runs set status = 'running' where id = %s::uuid", (filling,))
    with sqlite3.connect(config.TRACKER_DB_PATH) as t:
        t.execute("insert into applications (company, role) values ('Acme', 'Intern 1')")
    t.close()
    worker.recover(db_conn, graph)
    assert run(db_conn, filling)["status"] == "submitted"
    # 这时读不了 tracker：照样启动，问我点过没有
    db_conn.execute("update apply_runs set status = 'running' where id = %s::uuid", (filling,))
    monkeypatch.setattr(config, "TRACKER_DB_PATH", "")
    worker.recover(db_conn, graph)
    assert run(db_conn, filling)["status"] == "interrupted"


def test_failed_run_can_be_queued_again(db_conn, graph, site, llm):
    _, run_id = queue(db_conn)
    parse, site.parse = site.parse, lambda *a: 1 / 0
    worker.step(db_conn, graph)
    assert (run(db_conn, run_id)["status"], run(db_conn, run_id)["error"]) == ("failed", "ZeroDivisionError")
    site.parse = parse
    db_conn.execute("update apply_runs set status = 'queued'")
    worker.step(db_conn, graph)
    assert run(db_conn, run_id)["status"] == "waiting_answer" and run(db_conn, run_id)["error"] is None


def test_without_llm_everything_unknown_is_mine(db_conn, graph, site, llm):
    _, run_id = queue(db_conn)
    llm.down = True
    worker.step(db_conn, graph)
    assert {q["field_id"]: q["private"] for q in run(db_conn, run_id)["pending_questions"]} == {"shirt": True, "clear": True}    # 分不清的只存本机
    answer(db_conn, run_id)
    worker.step(db_conn, graph)
    assert run(db_conn, run_id)["status"] == "waiting_review" and db_conn.execute("select count(*) from drafts").fetchone()[0] == 0
    send(db_conn, run_id, "reviewed", {"action": "approve", "edits": {"why": "My own words."}})
    worker.step(db_conn, graph)
    assert site.filled["why"] == "My own words."


def test_contact_details_missing_from_the_profile_are_private(db_conn, graph, site, llm):
    """地址不在 profile.yaml 里：问一次，只存本机，下次直接用；工作和教育的同名字段分开答。"""
    site.form = [field("addr", "Physical Address"), field("firm", "Employment: Company name"), field("job", "Employment: End date year"),
                 field("edu", "Education: End date year")]
    save_custom("education end date year", "2028")
    _, first = queue(db_conn, 1)
    worker.step(db_conn, graph)
    asked = {q["field_id"]: q["private"] for q in run(db_conn, first)["pending_questions"]}
    assert asked == {"addr": True, "job": True}                               # 公司名在 profile.yaml 里，不用问；离职时间没写才问
    ref, year = save_custom("physical address", "1 Zeta Street"), save_custom("employment end date year", "2026")
    send(db_conn, first, "answered", {"addr": {"answered": True, "value_ref": ref}, "job": {"answered": True, "value_ref": year}})
    worker.step(db_conn, graph)
    _, second = queue(db_conn, 2, company="Globex")
    worker.step(db_conn, graph)
    assert run(db_conn, second)["status"] == "waiting_review" and llm.calls == []
    send(db_conn, second, "reviewed", {"action": "approve"})
    worker.step(db_conn, graph)
    assert site.filled == {"addr": "1 Zeta Street", "firm": "Zeta Robotics", "job": "2026", "edu": "2028"}
    assert canary.scan_database(db_conn, canary.secrets(Profile.load())) == []


# ---------- 答案库 ----------

def test_library_scopes(db_conn, one_card):
    def save(label, text, scope, company="Acme", source="user"):
        return answers.save(db_conn, label, text, company=company, company_norm=company.lower(), scope=scope, category="ask_user", source=source)

    everywhere = save("T-shirt size?", "M", "global")
    here = save("T-shirt size", "L", "company")

    def exact(label, company):
        return answers.exact(db_conn, label, company, company.lower(), 1)
    assert exact("T-Shirt Size", "Acme") == here and exact("T-shirt size", "Globex") == everywhere
    assert save("T-shirt size", "XL", "global") == everywhere and answers.text(db_conn, everywhere) == "XL"            # 只留一条，后写的覆盖
    assert exact("Shirt size", "Acme") is None and len(answers.similar(db_conn, "Shirt size", "Acme")) == 2
    assert answers.similar(db_conn, "Shirt size", "Acme", source="approved_draft") == []
    assert answers.scope_of("Why Acme?", "Acme") == answers.scope_of("Describe a project", "Acme", ["F1", "J2"]) == "company"
    assert answers.scope_of("Describe a project you are proud of", "Acme", ["F1"]) == "global"
    save("Can you get to this position's office?", "Yes", "company"), save("Is the role a fit?", "Yes", "global")
    assert exact("Can you get to this position's office?", "Acme") is None and exact("Is the role a fit?", "Acme")      # 我选了所有公司都适用的照用


# ---------- 登记和手动草稿 ----------

FAKE_TRACKER = """
import sqlite3, sys, pathlib
mode = pathlib.Path("mode").read_text()
if mode == "locked":
    print("另一个 tracker 命令正在运行，请稍后再试"); sys.exit(1)
if mode == "ok":
    a = sys.argv
    c = sqlite3.connect("../tracker.db")
    c.execute("insert into applications (company, role, url) values (?, ?, ?)", (a[a.index("--company") + 1], a[a.index("--role") + 1], a[2]))
    c.commit()
print("done")
"""


def test_registering_with_the_tracker(db_conn, graph, tmp_path, monkeypatch):
    folder = tmp_path / "repo"
    (folder / "tracker").mkdir(parents=True)
    (folder / "tracker" / "__init__.py").touch()
    (folder / "tracker" / "__main__.py").write_text(FAKE_TRACKER, encoding="utf-8")
    monkeypatch.setattr(config, "TRACKER_REPO_DIR", str(folder))
    monkeypatch.setattr(config, "TRACKER_PYTHON", sys.executable)
    job_id, run_id = queue(db_conn)
    db_conn.execute("update apply_runs set status = 'submitted', submitted_at = now(), tracker_sync = 'pending'")
    by_hand = add_job(db_conn, 2, company="Globex")
    decide.mark_applied(db_conn, by_hand)

    def state():
        return db_conn.execute("select (select tracker_sync from apply_runs), (select tracker_sync from jobs where id = %s)", (by_hand,)).fetchone()

    for mode, expected in (("locked", ("pending", "pending")), ("silent", ("failed", "failed"))):
        (folder / "mode").write_text(mode)
        worker.sync_tracker(db_conn, graph)
        assert state() == expected
    assert "Globex - Intern 2" in (tmp_path / "tracker_sync.log").read_text(encoding="utf-8")
    db_conn.execute("update apply_runs set tracker_sync = 'pending'")
    db_conn.execute("update jobs set tracker_sync = 'pending' where id = %s", (by_hand,))
    (folder / "mode").write_text("ok")
    worker.sync_tracker(db_conn, graph)
    assert state() == ("done", "done")
    (folder / "mode").write_text("silent")
    assert tracker_bridge.register("https://example.test/1", "Acme", "Intern 1", "x", date.today()) == "done"         # 已经有了就不再登记


def test_applying_by_hand_ends_the_waiting_run(db_conn, graph, site, llm):
    job_id, run_id = queue(db_conn)
    to_review(db_conn, graph, run_id)
    decide.mark_applied(db_conn, job_id)
    assert run(db_conn, run_id)["status"] == "abandoned"


def test_generic_drafts_for_manual_jobs(db_conn, llm, monkeypatch):
    monkeypatch.setenv("DASHSCOPE_API_KEY", "x")
    monkeypatch.setattr(config, "LLM_MODEL", "m")
    add_job(db_conn, 1, platform="workday", user_status="manual_todo", score=0.2)
    best = add_job(db_conn, 2, platform="workday", user_status="manual_todo", score=0.9)
    assert worker.draft_manual(db_conn)
    assert db_conn.execute("select distinct job_id from drafts").fetchall() == [(best,)]
    assert db_conn.execute("select count(distinct question) from drafts where check_passed").fetchone()[0] == 2
    assert worker.draft_manual(db_conn) and not worker.draft_manual(db_conn)
    db_conn.execute("truncate drafts")
    llm.down = True
    assert not worker.draft_manual(db_conn)


def test_heartbeat(db_conn):
    assert not queue_ui.online(db_conn)
    worker.beat(db_conn)
    assert queue_ui.online(db_conn)
    db_conn.execute("update settings set updated_at = now() - interval '5 minutes'")
    assert not queue_ui.online(db_conn)


def test_weekly_backup(db_conn, tmp_path, monkeypatch):
    job_id = add_job(db_conn)
    decide.decide(db_conn, job_id, "apply")
    answers.save(db_conn, "T-shirt size", "M", company="Acme", company_norm="acme", scope="global", category="ask_user", source="user")
    path = backup.weekly(db_conn)
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["answers"][0]["answer_text"] == "M" and data["labels"][0]["url"] == "https://example.test/1" and data["experience_items"][0]["id"] == "F01"
    assert backup.weekly(db_conn) is None                                    # 一周之内不重复
    path.rename(path.with_name("2020-01-01.json"))
    for n in range(2, 11):
        (path.parent / f"2020-01-{n:02d}.json").write_text("{}")
    assert backup.weekly(db_conn) and len(list(path.parent.iterdir())) == backup.KEEP
    monkeypatch.setattr(backup, "folder", lambda: tmp_path / "tracker.db")    # 写不进去也不影响使用
    assert backup.weekly(db_conn) is None


def test_canary_searches_requests(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "LOCAL_DIR", tmp_path)
    profile = Profile({"profile": {"first_name": "Zebulon", "email": "z@example.test", "school": "Example University"},
                              "preset": {"sponsorship": "Yes", "race": "Martian", "custom": {"ended": "2026", "month": "August"}}})
    wanted = canary.secrets(profile)
    assert canary.skipped(profile) == ["preset.sponsorship", "preset.custom.ended", "preset.custom.month"]
    folder = tmp_path / "llm_requests"
    folder.mkdir()

    def write(name, user):
        (folder / name).write_text(json.dumps({"messages": [{"role": "user", "content": user}]}), encoding="utf-8")

    write("ok.json", 'Preset keys: preset.race\n\nFields:\n[{"label": "Race", "options": ["Martian"]}]')       # 选项是表单上的
    write("draft.json", "Course project (Example University): Built it.")
    assert canary.scan_requests(wanted) == ([], 2)
    write("bad1.json", 'Preset keys: preset.race = Martian\n\nFields:\n[]')
    write("bad2.json", "Contact: Z@example.test")
    hits, n = canary.scan_requests(wanted)
    assert [(h.where, h.ref) for h in hits] == [("bad1.json", "preset.race"), ("bad2.json", "profile.email")] and n == 4


def test_main_loop(db_conn, migrated_db, monkeypatch, capsys):
    """一次只能开一个；运行时有心跳，按 Ctrl+C 停止后心跳清掉。"""
    monkeypatch.setenv("DATABASE_URL", migrated_db)
    monkeypatch.setattr(worker.subprocess, "Popen", lambda *a, **k: None)
    monkeypatch.setattr(worker, "draft_manual", lambda conn: False)
    seen = []

    def stop(seconds):
        seen.append(queue_ui.online(db_conn))
        raise KeyboardInterrupt
    monkeypatch.setattr(worker.time, "sleep", stop)
    db_conn.execute("select pg_advisory_lock(%s)", (worker.LOCK_KEY,))
    assert worker.main() == 1 and "已经有一个 worker" in capsys.readouterr().out
    db_conn.execute("select pg_advisory_unlock(%s)", (worker.LOCK_KEY,))
    assert worker.main() == 0 and seen == [True] and not queue_ui.online(db_conn)
