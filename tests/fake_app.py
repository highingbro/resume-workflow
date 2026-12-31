"""界面测试共用：在进程内运行页面，连本机测试库，向量用假的，不真的启动补抓进程。"""

import sqlite3
import subprocess

import psycopg
import pytest

from workflow import config, decide

testing = pytest.importorskip("streamlit.testing.v1")


@pytest.fixture(autouse=True)
def no_real_waiting():
    """盖掉 conftest 里的同名夹具：界面测试工具靠真的 time.sleep 等页面跑完。"""


class FakeProcess:
    started, command = 0, []

    def __init__(self, command, **kwargs):
        type(self).started += 1
        type(self).command = command[3:]                                  # python -m workflow.fetch_pending 后面的参数

    def poll(self):
        return 0


def clear(url):
    with psycopg.connect(url, autocommit=True) as c:
        c.execute("truncate jobs, jd_documents, settings, answers, checkpoints, checkpoint_blobs, checkpoint_writes restart identity cascade")


@pytest.fixture
def app(migrated_db, one_card, monkeypatch, tmp_path):
    import dotenv
    import streamlit as st

    monkeypatch.setattr(dotenv, "load_dotenv", lambda *a, **k: False)     # 不读真实的 .env
    monkeypatch.setenv("DATABASE_URL", migrated_db)
    monkeypatch.setattr(subprocess, "Popen", FakeProcess)
    monkeypatch.setattr(config, "LOCAL_DIR", tmp_path)
    monkeypatch.setattr(config, "TRACKER_DB_PATH", str(tmp_path / "tracker.db"))
    monkeypatch.setattr(decide, "TIMING_PATH", tmp_path / "timing.csv")
    monkeypatch.setattr(decide.start_timing, "__defaults__", (tmp_path / "timing.csv",))
    monkeypatch.setattr(decide.finish_timing, "__defaults__", (tmp_path / "timing.csv",))
    monkeypatch.setattr(decide.started_at, "__defaults__", (tmp_path / "timing.csv",))
    with sqlite3.connect(tmp_path / "tracker.db") as c:
        c.execute("create table applications (company text, role text, url text, apply_url text, ats text, external_id text)")
        c.execute("insert into applications (company, role) values ('Acme Inc.', 'Applied Intern')")
    c.close()
    FakeProcess.started = 0
    clear(migrated_db)                                                    # 岗位编号从 1 开始
    st.cache_resource.clear()
    yield testing.AppTest.from_file(str(config.BASE_DIR / "app" / "main.py"), default_timeout=20)
    st.cache_resource.clear()
    clear(migrated_db)


def query(url, sql):
    with psycopg.connect(url) as c:
        return c.execute(sql).fetchall()


def add_job(url, n, title, platform="workday", company="Acme", status="scored"):
    with psycopg.connect(url, autocommit=True) as c:
        c.execute("insert into jd_documents (jd_hash, cleaned_text, fetch_method) values (%s, 'Pay is $20 * hours', 'api')", (f"h{n}",))
        c.execute("insert into jobs (platform, url_norm, url, company, company_norm, title, title_norm, status, jd_hash, score, "
                  "features, reasons, locations) values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
                  "'{\"must_met\": 1, \"must_total\": 2, \"flags\": [\"graduation_unclear\"]}', "
                  "'{\"must\": [{\"skills\": [\"SQL\"], \"hits\": [\"SQL\"], \"sentence\": \"SQL [must]\", \"card\": \"F01\"}], "
                  "\"nice\": [], \"closest\": \"F01\"}', '{NYC}')",
                  (platform, f"u{n}", f"https://x.com/{n}", company, company.lower(), title, title.lower(), status, f"h{n}", 1 - n / 100))


def text(app):
    return "\n".join(m.value for m in [*app.main.markdown, *app.main.caption])
