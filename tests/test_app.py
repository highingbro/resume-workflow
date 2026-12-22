"""界面：在进程内运行页面，连本机测试库，向量用假的。"""

import psycopg
import pytest

from workflow import config
from workflow.rag import cards
from workflow.rag.cards import Card

testing = pytest.importorskip("streamlit.testing.v1")


@pytest.fixture(autouse=True)
def no_real_waiting():
    """盖掉 conftest 里的同名夹具：界面测试工具靠真的 time.sleep 等页面跑完。"""


@pytest.fixture
def app(migrated_db, one_card, monkeypatch):
    import dotenv
    import streamlit as st

    monkeypatch.setattr(dotenv, "load_dotenv", lambda *a, **k: False)     # 不读真实的 .env
    monkeypatch.setenv("DATABASE_URL", migrated_db)
    st.cache_resource.clear()
    yield testing.AppTest.from_file(str(config.BASE_DIR / "app" / "main.py"), default_timeout=15)
    st.cache_resource.clear()


def library(url):
    with psycopg.connect(url) as c:
        return {card.id: card for card in cards.load_all(c)}


def test_edit_add_and_delete_cards(app, migrated_db):
    app.run()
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


def test_empty_card_is_refused(app, migrated_db):
    app.run()
    app.button(key="save-new").click().run()
    assert app.error[0].value == "标题和事实都要填" and set(library(migrated_db)) == {"F01"}
