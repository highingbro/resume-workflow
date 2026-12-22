"""tracker.db 只读查重（§5）。库是在临时目录里现建的，全是虚构数据。"""

import sqlite3

import pytest

from workflow import tracker_bridge
from workflow.tracker_bridge import Applied, TrackerUnavailable


@pytest.fixture
def tracker_db(tmp_path):
    folder = tmp_path / "数据 1"                      # 路径里有中文和空格
    folder.mkdir()
    path = folder / "tracker.db"
    with sqlite3.connect(path) as c:
        c.execute("create table applications (id integer primary key, company text, role text, url text, apply_url text, "
                  "ats text, external_id text, notes text)")
        c.execute("create table emails (body text)")
        c.execute("insert into emails values ('secret')")
        c.executemany("insert into applications (company, role, url, apply_url) values (?, ?, ?, ?)", [
            ("Acme Inc.", "Data Intern", "https://app.joinhandshake.com/jobs/1", "https://boards.greenhouse.io/acme/jobs/1001"),
            ("Globex Systems", "2027 Intern - Machine Learning Engineer", "https://careers.globex.com/job/R171519", None),
            ("Initech", "ML Intern (Search) - Summer 2027", None, None),
        ])
    c.close()
    return str(path)


def test_only_applications_can_be_read(tracker_db):
    c = tracker_bridge.connect(tracker_db)
    assert c.execute("select count(company) from applications").fetchone()[0] == 3
    for query in ("select body from emails", "select name from sqlite_master"):
        with pytest.raises(sqlite3.DatabaseError):
            c.execute(query)
    with pytest.raises(sqlite3.OperationalError):
        c.execute("insert into applications (company) values ('x')")
    c.close()


@pytest.mark.parametrize("url, company, title, applied", [
    ("https://job-boards.greenhouse.io/acme/jobs/1001?utm_source=x", "Acme", "Another title", True),        # 编号相同
    ("https://acme.com/other", "Acme", "Data Intern - Summer 2027", True),                                 # 公司后缀和学期不影响
    ("https://globex.com/apply/R171519", "Globex", "Machine Learning Engineer Intern", True),              # 职位编号 + 公司 + 职位相近
    ("https://hooli.com/apply/R171519", "Hooli", "Machine Learning Engineer Intern", False),               # 编号碰巧相同，公司不同
    ("https://initech.com/1", "Initech", "ML Intern (Search)", True),
    ("https://initech.com/2", "Initech", "ML Intern (Ads)", False),                                        # 只差括号里的字，是另一个岗位
    ("https://initech.com/3", "Initech", "ML Intern", False),
])
def test_applied_jobs_are_recognised(tracker_db, url, company, title, applied):
    assert Applied.load(tracker_db).has(url, company, title) is applied


def test_earlier_applications_at_the_same_company(tracker_db):
    assert Applied.load(tracker_db).at("Initech LLC") == ["ML Intern (Search) - Summer 2027"]


@pytest.mark.parametrize("path", ["", "no/such/tracker.db"])
def test_missing_database_is_reported_not_ignored(path):
    with pytest.raises(TrackerUnavailable):
        Applied.load(path)
