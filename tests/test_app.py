"""界面：排名、标注、手动清单和经历库几页。"""

import re

import psycopg
import pytest

from fake_app import FakeProcess, add_job, app, no_real_waiting, query, text  # noqa: F401
from workflow import config, decide
from workflow.llm import client
from workflow.rag import cards

# ---------- 今日排名 ----------

def test_ranking_page(app, migrated_db, monkeypatch):
    monkeypatch.setattr(config, "MAX_PER_COMPANY", 2)
    add_job(migrated_db, 1, "Applied Intern")                             # tracker 里投过
    for n in (2, 3, 4):
        add_job(migrated_db, n, f"Intern {n}")
    add_job(migrated_db, 5, "Broken Intern", company="Globex", status="extraction_failed")
    app.run()
    assert not app.exception and FakeProcess.started == 1                 # 打开界面自动补抓一轮
    page = text(app)
    assert "Intern 2" in page and "Intern 3" in page and "[Applied Intern]" not in page and "Intern 4" not in page
    assert "Broken Intern" in page and "F01 Pipeline" in page and "毕业时间写得不清楚" in page and "在这家投过 1 个" in page

    app.button(key="skip-2").click().run()
    app.button(key="apply-3").click().run()
    assert not app.exception and FakeProcess.started == 1
    assert query(migrated_db, "select title, user_status from jobs where user_status <> 'none' order by id") \
        == [("Intern 2", "skip"), ("Intern 3", "manual_todo")]
    assert "Intern 4" in text(app)                                        # 不投的让出名额

    app.button(key="undo-2").click().run()
    assert query(migrated_db, "select user_status from jobs where title = 'Intern 2'") == [("none",)]


def test_ranking_can_show_only_forms_i_do_not_fill_by_hand(app, migrated_db):
    for n, (platform, company) in enumerate((("other", "Acme"), ("greenhouse", "Globex"), ("ashby", "Hooli"), ("workday", "Initech")), 2):
        add_job(migrated_db, n, f"Intern {n}", platform=platform, company=company)

    def shown():
        assert not app.exception
        return [n for n in range(2, 6) if f"Intern {n}]" in text(app)]

    app.run()
    assert shown() == [2, 3, 4, 5] and FakeProcess.command == []
    app.radio(key="scope").set_value("auto").run()
    assert shown() == [3, 4]
    assert (FakeProcess.started, FakeProcess.command) == (2, ["--limit", "0"])        # 只细看打分，不重新补抓
    app.radio(key="scope").set_value("assisted").run()
    assert shown() == [3, 4, 5]
    assert query(migrated_db, "select value from settings where key = 'ranking_scope'") == [("assisted",)]


def test_unreadable_tracker_is_announced(app, monkeypatch):
    monkeypatch.setattr(config, "TRACKER_DB_PATH", "")
    app.run()
    assert not app.exception and "没有和 tracker 查重" in app.warning[0].value


def test_manual_add_reports_problems(app):
    app.run()
    app.text_input(key="add-url").set_value("not a link")
    app.button(key="add-submit").click().run()
    assert not app.exception and "http" in app.error[0].value
    assert app.text_input(key="add-url").value == "not a link"           # 填过的内容还在


# ---------- 标注 ----------

def sampling(url):
    """把岗位改成随机抽样会抽到的样子：通过了规则、有粗排分，还没抽取。"""
    with psycopg.connect(url, autocommit=True) as c:
        c.execute("update jd_documents set cleaned_text = 'SQL is required.'")
        c.execute("update jobs set status = 'new', score = null, rough_score = 0.3, reasons = null, "
                  "features = '{\"rule_skills\": [], \"rules_version\": \"x\"}'")


def test_labeling_page(app, migrated_db, monkeypatch):
    monkeypatch.setenv("DASHSCOPE_API_KEY", "fake-key")
    monkeypatch.setattr(config, "LLM_MODEL", "fake-model")
    monkeypatch.setattr(client, "chat", lambda *a, **k: client.LLMReply(
        '{"direction": "Data Analytics", "must_have": [["SQL"]], "nice_to_have": []}', "m", 100, 20, 1))
    for n in (1, 2, 3):
        add_job(migrated_db, n, f"Random {n}")
    sampling(migrated_db)
    app.run()
    app.switch_page("labeling.py").run()
    seen = []
    for button in ("apply", "skip", "ineligible"):                        # 一次只显示一个，点完换下一个
        assert not app.exception and not app.error
        shown = [b.key for b in app.button if b.key.startswith(f"{button}-")]
        assert len(shown) == 1 and "满足 1/1" in text(app) and re.search(r"\*\*\d+\*\*　\*\*Acme", text(app))    # 有分数
        seen.append(int(shown[0].split("-")[1]))
        app.button(key=shown[0]).click().run()
    assert sorted(seen) == [1, 2, 3] and "没有可以标的岗位" in app.info[0].value
    assert query(migrated_db, "select label, sample_reason, (features->>'ineligible')::boolean from labels order by labeled_at") \
        == [("apply", "random", False), ("skip", "random", False), ("skip", "random", True)]
    app.button(key=f"undo-{seen[-1]}").click().run()                      # 只能撤销最近一个
    assert not app.exception and app.button(key=f"skip-{seen[-1]}")


def test_labeling_page_says_why_nothing_is_ready(app, migrated_db, monkeypatch):
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    add_job(migrated_db, 1, "Random 1")
    sampling(migrated_db)
    app.run()
    app.switch_page("labeling.py").run()
    assert not app.exception and "DASHSCOPE_API_KEY" in app.error[0].value
    app.button(key="retry").click().run()
    assert not app.exception and "DASHSCOPE_API_KEY" in app.error[0].value


# ---------- 手动投递清单 ----------

def test_manual_list_times_an_application(app, migrated_db, tmp_path):
    add_job(migrated_db, 1, "Workday Intern")
    with psycopg.connect(migrated_db, autocommit=True) as c:
        decide.decide(c, 1, "apply")
    app.run()
    app.switch_page("manual.py").run()
    assert not app.exception and "Workday Intern" in text(app)
    app.button(key="start-1").click().run()
    app.button(key="done-1").click().run()
    assert not app.exception and "Workday Intern" not in text(app)
    assert query(migrated_db, "select user_status, tracker_sync from jobs") == [("manual_applied", "pending")]
    assert "Workday Intern" in (tmp_path / "timing.csv").read_text(encoding="utf-8-sig")


# ---------- 经历库 ----------

def library(url):
    with psycopg.connect(url) as c:
        return {card.id: card for card in cards.load_all(c)}


@pytest.fixture
def experience(app):
    app.run()
    return app.switch_page("experience.py").run()


def test_edit_add_and_delete_cards(experience, migrated_db):
    app = experience
    assert not app.exception and "共 1 张卡片" in app.main.caption[0].value

    app.text_input(key="title-F01").set_value("Data pipeline")
    app.button(key="save-F01").click().run()
    assert not app.exception and library(migrated_db)["F01"].title == "Data pipeline"

    app.text_input(key="title-new").set_value("Tracker")
    app.text_area(key="statement-new").set_value("Built a tracker.")
    app.multiselect(key="skills-new").set_value(["Python"])
    app.button(key="save-new").click().run()
    assert not app.exception and library(migrated_db)["F02"].skills == ["Python"]

    app.button(key="delete-F02").click().run()
    assert not app.exception and set(library(migrated_db)) == {"F01"}


def test_empty_card_is_refused(experience, migrated_db):
    experience.button(key="save-new").click().run()
    assert experience.error[0].value == "标题和事实都要填" and set(library(migrated_db)) == {"F01"}
