"""待回答问题、审核队列、答案库和手动清单的草稿：界面写数据库，worker 接着处理，和真实用法一样。"""

import sqlite3

import pytest

from fake_app import app, no_real_waiting, text  # noqa: F401
from test_apply_flow import FORM, db_conn, graph, llm, queue, run, site, to_review  # noqa: F401
from workflow import config, worker
from workflow.apply.fillers.base import Outcome
from workflow.apply.profile import Profile
from workflow.tools import canary

pytestmark = pytest.mark.usefixtures("llm")


@pytest.fixture
def pages(app, db_conn, graph, site):                                     # noqa: F811
    """界面和 worker 用同一个库。app 会清空数据库并把 LOCAL_DIR 指到同一个临时目录，所以放在最前。"""
    def go(page):
        app.run()
        app.switch_page(page).run()
        assert not app.exception
        return app
    return go


def button(app, prefix, *exclude):                                       # noqa: F811
    return app.button(key=next(b.key for b in app.button if b.key.startswith(prefix) and b.key not in exclude))


def test_answer_review_and_submit(pages, db_conn, graph, site):           # noqa: F811
    _, run_id = queue(db_conn)
    worker.step(db_conn, graph)

    app = pages("questions.py")
    assert "T\\-shirt size" in text(app) and "只写进本机" in text(app)
    app.button(key=f"send-{run_id}").click().run()
    assert "还没有回答" in app.error[0].value and run(db_conn, run_id)["status"] == "waiting_answer"
    app.text_input(key=f"q-{run_id}-shirt").set_value("Medium")
    app.selectbox(key=f"q-{run_id}-clear").set_value("Level-Zeta-5519")
    app.button(key=f"send-{run_id}").click().run()
    assert not app.exception and "没有要你回答的问题" in app.info[0].value
    sent = run(db_conn, run_id)
    assert sent["status"] == "answered" and sent["resume_value"]["shirt"] == {"text": "Medium", "scope": "global"}
    ref = sent["resume_value"]["clear"]["value_ref"]
    assert "5519" not in str(sent["resume_value"]) and Profile.load().value(ref) == "Level-Zeta-5519"

    worker.step(db_conn, graph)
    app = pages("review.py")
    app.button(key=f"open-{run_id}").click().run()
    assert not app.exception and run(db_conn, run_id)["review_opened_at"] is not None
    page = text(app)
    assert "I built it" in page and "F01" in page and "Favorite color" in page and "选项里没有对应的" in page       # 假的签证预设不是 Yes 或 No
    assert any("zebulon.quark@example.test　·　个人资料 email" in s.options for s in app.selectbox)
    assert len(app.selectbox(key=f"field-{run_id}-cv").options) == 3                      # 两份简历和留空
    app.text_area(key=f"text-{run_id}-why").set_value("Edited by me.")
    app.text_input(key=f"field-{run_id}-shirt").set_value("Large")
    app.selectbox(key=f"field-{run_id}-visa").select_index(0)
    app.run()
    app.button(key="approve").click().run()
    assert not app.exception
    sent = run(db_conn, run_id)
    assert sent["status"] == "reviewed" and sent["approved_at"]
    assert sent["resume_value"] == {"action": "approve", "edits": {"why": "Edited by me.", "shirt": "Large"}, "presets": {"visa": None}}

    worker.step(db_conn, graph)
    assert run(db_conn, run_id)["status"] == "submitted" and site.filled["why"] == "Edited by me." and "visa" not in site.filled
    app = pages("review.py")
    assert "已提交" in text(app) and "没有等你审核的申请" in app.info[0].value

    app = pages("library.py")
    assert "共 2 条" in text(app)
    app.text_area(key="answer-text-1").set_value("XL")
    app.button(key="answer-save-1").click().run()
    button(app, "answer-delete-", "answer-delete-1").click().run()
    assert not app.exception and db_conn.execute("select id, answer_text from answers").fetchall() == [(1, "XL")]


def test_after_filling(pages, db_conn, graph, site):                      # noqa: F811
    """中断的要先问点过没有；没认出确认页的可以自己标成已提交；放弃的可以重新排队。"""
    _, first = queue(db_conn, 1)
    to_review(db_conn, graph, first)
    app = pages("review.py")
    app.button(key=f"open-{first}").click().run()
    app.button(key="approve").click().run()
    site.outcomes = [ValueError(), Outcome("not_submitted", "等待提交超时")]
    worker.step(db_conn, graph)
    app = pages("review.py")
    assert "上次填写中断" in text(app)
    app.button(key=f"no-{first}").click().run()
    worker.step(db_conn, graph)
    app = pages("review.py")
    assert "等待提交超时" in app.warning[0].value
    app.button(key=f"sent-{first}").click().run()
    assert not app.exception and (run(db_conn, first)["status"], run(db_conn, first)["tracker_sync"]) == ("submitted", "pending")
    assert db_conn.execute("select sum(use_count) from answers").fetchone()[0] == 2

    _, second = queue(db_conn, 2, company="Globex")
    to_review(db_conn, graph, second)
    app = pages("review.py")
    app.button(key=f"open-{second}").click().run()
    app.button(key="abandon").click().run()
    worker.step(db_conn, graph)
    app = pages("review.py")
    app.button(key=f"requeue-{second}").click().run()
    assert not app.exception and run(db_conn, second)["status"] == "queued"

    # 正在填写：提醒和「我已经提交了」
    db_conn.execute("update apply_runs set status = 'running', attention = '已填好，请检查' where id = %s::uuid", (second,))
    app = pages("review.py")
    assert "已填好" in app.info[0].value
    app.button(key=f"sent-{second}").click().run()
    assert not app.exception and run(db_conn, second)["user_marked_submitted_at"] and "已记下" in text(app)


def test_personal_details_in_answers_stay_local(pages, db_conn, graph, site):                # noqa: F811
    """在普通问题里写了姓名或邮箱：填得上，但云端只有引用。"""
    _, run_id = queue(db_conn)
    worker.step(db_conn, graph)
    app = pages("questions.py")
    app.text_input(key=f"q-{run_id}-shirt").set_value("Ask Zebulon, size M")
    app.selectbox(key=f"q-{run_id}-clear").set_value("None")
    app.button(key=f"send-{run_id}").click().run()
    assert not app.exception and "Zebulon" not in str(run(db_conn, run_id)["resume_value"])
    worker.step(db_conn, graph)
    app = pages("review.py")
    app.button(key=f"open-{run_id}").click().run()
    app.text_area(key=f"text-{run_id}-why").set_value("Mail me: zebulon.quark@example.test").run()
    app.button(key="approve").click().run()
    assert not app.exception
    worker.step(db_conn, graph)
    assert run(db_conn, run_id)["status"] == "submitted"
    assert (site.filled["shirt"], site.filled["why"]) == ("Ask Zebulon, size M", "Mail me: zebulon.quark@example.test")
    assert canary.scan_database(db_conn, canary.secrets(Profile.load())) == [] and db_conn.execute("select count(*) from answers").fetchone()[0] == 0


def test_keep_an_answer_on_this_computer(pages, db_conn, graph, site):                       # noqa: F811
    """程序没看出来是个人信息的，我可以自己选只存本机；答案库里不能改成带个人资料的。"""
    _, run_id = queue(db_conn)
    worker.step(db_conn, graph)
    app = pages("questions.py")
    app.text_input(key=f"q-{run_id}-shirt").set_value("Medium-private")
    app.radio(key=f"scope-{run_id}-shirt").set_value("private")
    app.selectbox(key=f"q-{run_id}-clear").set_value("None")
    app.button(key=f"send-{run_id}").click().run()
    sent = run(db_conn, run_id)["resume_value"]
    assert not app.exception and "Medium" not in str(sent) and Profile.load().value(sent["shirt"]["value_ref"]) == "Medium-private"

    db_conn.execute("insert into answers (question_text, question_norm, category, answer_text, scope, source) "
                    "values ('Q', 'q', 'ask_user', 'old', 'global', 'user')")
    app = pages("library.py")
    for wrong, message in (("Mail zebulon.quark@example.test", "个人资料"), ("  ", "不能是空的")):
        app.text_area(key="answer-text-1").set_value(wrong)
        app.button(key="answer-save-1").click().run()
        assert not app.exception and message in app.error[0].value
    assert db_conn.execute("select answer_text from answers").fetchall() == [("old",)]


def test_missing_resume_and_unclear_submission_are_explained(pages, db_conn, graph, site, llm, tmp_path):   # noqa: F811
    _, run_id = queue(db_conn)
    llm.presets = {"Security level held": "preset.sponsorship"}
    site.form = [f | ({"options": ["None", "Nope-7731"]} if f["field_id"] == "clear" else {}) for f in FORM]
    to_review(db_conn, graph, run_id)
    app = pages("review.py")
    app.button(key=f"open-{run_id}").click().run()
    assert "找不到这个文件" not in text(app) and "LLM 建议的，请核对" in text(app)
    (tmp_path / "resume_data.pdf").unlink()
    app.run()
    assert "找不到这个文件" in text(app)
    app.button(key="approve").click().run()
    site.outcomes = [Outcome("unclear", "表单已经发出去了")]
    worker.step(db_conn, graph)
    app = pages("review.py")
    assert "表单已经发出去了" in text(app) and "你点过提交吗" in text(app)
    app.button(key=f"yes-{run_id}").click().run()
    assert not app.exception and run(db_conn, run_id)["status"] == "submitted"


def test_failed_draft_is_marked_and_applied_by_hand(pages, db_conn, graph, site, llm):       # noqa: F811
    job_id, run_id = queue(db_conn)
    llm.never_cites = True
    to_review(db_conn, graph, run_id)
    app = pages("review.py")
    app.button(key=f"open-{run_id}").click().run()
    assert "没有通过出处校验" in text(app) and ":red[" in text(app) and "没有写出处" in text(app)
    # 在别处投过了：同一份不能再批准
    db_conn.execute("update apply_runs set status = 'abandoned'")
    app.button(key="approve").click().run()
    assert not app.exception and run(db_conn, run_id)["status"] == "abandoned"


def test_manual_list_drafts_and_registration(pages, db_conn, llm, monkeypatch):              # noqa: F811
    job_id, _ = queue(db_conn, platform="workday", user_status="manual_todo")
    db_conn.execute("delete from apply_runs")
    db_conn.execute("update jobs set manual_reason = 'blocked', tracker_sync = 'failed'")
    app = pages("manual.py")
    assert "自动填表被拦截" in text(app) and "worker 会自动写" in text(app)
    app.text_area(key=f"question-{job_id}").set_value("Describe a  project")
    app.button(key=f"find-{job_id}").click().run()
    assert not app.exception and "I built it." in [c.value for c in app.main.code]
    assert db_conn.execute("select distinct question, job_id, run_id from drafts").fetchall() == [("Describe a project", job_id, None)]
    llm.down = True
    app.text_area(key=f"question-{job_id}").set_value("Another one")
    app.button(key=f"find-{job_id}").click().run()
    assert not app.exception and "没能写草稿" in app.error[0].value and app.text_area(key=f"question-{job_id}").value == "Another one"
    app.button(key=f"register-job-{job_id}").click().run()
    assert not app.exception and db_conn.execute("select tracker_sync from jobs").fetchone()[0] == "pending"
    app = pages("experience.py")
    assert any("草稿引用过 1 次" in e.label for e in app.expander)


def test_manual_list_can_be_searched(pages, db_conn):                                        # noqa: F811
    first, _ = queue(db_conn, 1, platform="workday", user_status="manual_todo", company="TD Globex")
    second, _ = queue(db_conn, 2, platform="workday", user_status="manual_todo", company="Initech Robot Labs")
    db_conn.execute("update jobs set platform = 'other' where id = %s", (second,))
    for job_id, title in ((first, "AI Pioneer Internship"), (second, "Data Intern")):
        db_conn.execute("update jobs set title = %s where id = %s", (title, job_id))
    app = pages("manual.py")

    def shown(words):
        app.text_input(key="search").set_value(words).run()
        assert not app.exception
        return [i for i in (first, second) if any(b.key == f"done-{i}" for b in app.button)]

    assert shown("") == [first, second]
    assert shown("tdglobex") == shown("td GLOBEX") == shown("pioneer") == shown("globex ai") == [first]
    assert shown("intern") == [first, second] and shown("globex data") == []
    assert "没有符合搜索的" in text(app)
    assert shown("IRL") == shown("ir data") == [second] and shown("rl") == []                # 公司简称，从头开始才算
    assert shown("workday") == [first] and shown("公司官网") == [second]
    assert shown("(") == [first, second]                                     # 只有标点等于没搜

    shown("globex")
    app.button(key=f"done-{first}").click().run()
    assert app.text_input(key="search").value == "" and any(b.key == f"done-{second}" for b in app.button)
    assert db_conn.execute("select user_status from jobs where id = %s", (first,)).fetchone() == ("manual_applied",)


def test_manual_list_reuses_and_saves_answers(pages, db_conn, llm):                          # noqa: F811
    """贴进来的题目先找以前的回答；改好的文字存起来，下一个岗位直接用；带个人资料的只存本机。"""
    first, _ = queue(db_conn, 1, platform="workday", user_status="manual_todo")
    second, _ = queue(db_conn, 2, platform="workday", user_status="manual_todo", company="Globex")
    db_conn.execute("delete from apply_runs")

    def find(job_id, question):
        app = pages("manual.py")
        app.text_area(key=f"question-{job_id}").set_value(question)
        app.button(key=f"find-{job_id}").click().run()
        assert not app.exception
        return app

    def save(app, text):
        key = next(b.key for b in app.button if b.key.startswith("save-"))
        app.text_area(key=key.replace("save-", "text-")).set_value(text)
        app.button(key=key).click().run()
        assert not app.exception

    app = find(first, "Describe a project")                                                   # 没答过：写草稿
    assert "zebulon.quark@example.test" in [c.value for c in app.main.code] and "Zeta Robotics" in [c.value for c in app.main.code]
    save(app, "I built a robot.")
    assert db_conn.execute("select answer_text, scope, source from answers").fetchall() == [("I built a robot.", "global", "user")]

    llm.calls.clear()
    app = find(second, "Describe a project?")                                                 # 答过一样的：直接显示
    assert "以前答过一样的题" in text(app) and "I built a robot." in [c.value for c in app.main.code] and llm.calls == []
    app.button(key=f"write-{second}").click().run()                                           # 不合适，还是写一篇
    assert not app.exception and llm.calls and db_conn.execute("select count(*) from drafts where job_id = %s", (second,)).fetchone()[0]

    app = find(first, "Describe one project")                                                 # 只是相似：给我看，不直接用
    assert "相似的题" in text(app) and "I built a robot." in [c.value for c in app.main.code]

    db_conn.execute("truncate answers")
    save(pages("manual.py"), "Mail zebulon.quark@example.test")
    assert db_conn.execute("select count(*) from answers").fetchone()[0] == 0 and "zebulon.quark@example.test" in str(Profile.load().data["preset"]["custom"])


def test_give_up_unanswered_and_failed_applications(pages, db_conn, graph, site):              # noqa: F811
    job_id, run_id = queue(db_conn)
    worker.step(db_conn, graph)
    app = pages("questions.py")
    app.button(key=f"drop-{run_id}").click().run()
    assert not app.exception and run(db_conn, run_id)["status"] == "abandoned" and not worker.step(db_conn, graph)

    # 出错的一直显示，不会被后来结束的挤掉；可以重试，也可以改成自己投
    db_conn.execute("update apply_runs set status = 'failed', error = 'TimeoutError' where id = %s::uuid", (run_id,))
    for n in range(2, 14):
        queue(db_conn, n, company=f"Company {n}")
    db_conn.execute("update apply_runs set status = 'closed', claimed_at = now() where id <> %s::uuid", (run_id,))
    app = pages("review.py")
    assert "出错的" in [s.value for s in app.subheader] and "TimeoutError" in text(app)
    app.button(key=f"manual-{run_id}").click().run()
    assert not app.exception and run(db_conn, run_id)["status"] == "abandoned"
    assert db_conn.execute("select user_status, manual_reason from jobs where id = %s", (job_id,)).fetchone() == ("manual_todo", "other")


def test_sidebar_warnings(pages, db_conn, monkeypatch):
    def side(app):
        return "\n".join(e.value for e in [*app.sidebar.caption, *app.sidebar.warning, *app.sidebar.error])
    monkeypatch.setattr(config, "LLM_MODEL", "m")
    db_conn.execute("truncate discovery_runs, llm_usage restart identity cascade")
    db_conn.execute("insert into discovery_runs (started_at, errors) values (now() - interval '3 days', '{\"listings_ConnectionError\": 1}')")
    db_conn.execute("insert into llm_usage (step, model, prompt_tokens, completion_tokens, ok) values ('draft', 'm', 300000, 0, true)")
    shown = side(pages("library.py"))
    assert "超过两天没有运行" in shown and "没读到汇总表" in shown and "还剩约 70 万" in shown
    db_conn.execute("insert into discovery_runs default values")
    db_conn.execute("insert into llm_usage (step, model, prompt_tokens, completion_tokens, ok) values ('draft', 'm', 699000, 0, true)")
    shown = side(pages("library.py"))
    assert "超过两天" not in shown and "汇总表" not in shown and "额度用完了" in shown
    monkeypatch.setattr(config, "LLM_MODEL", "")
    assert "没有设置 LLM_MODEL" in side(pages("library.py"))
    db_conn.execute("truncate discovery_runs restart identity cascade")


def test_missing_profile_is_explained(pages, db_conn, monkeypatch, tmp_path):                # noqa: F811
    monkeypatch.setattr(config, "PROFILE_PATH", tmp_path / "none.yaml")
    app = pages("review.py")
    assert "none.yaml" in app.error[0].value
    assert "读不了 local/profile.yaml" in text(pages("manual.py"))
