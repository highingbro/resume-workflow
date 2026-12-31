import os
import time
import types

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict

from workflow import db

LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


def pytest_terminal_summary(terminalreporter):
    """没有测试库时会跳过一百多个测试，结尾却是绿的：明说一声。"""
    skipped = sum("TEST_DATABASE_URL" in str(report.longrepr) for report in terminalreporter.stats.get("skipped", []))
    if skipped:
        terminalreporter.write_line(f"注意：没有设置 TEST_DATABASE_URL，跳过了 {skipped} 个数据库测试，这次结果不完整", yellow=True)


@pytest.fixture(scope="session")
def test_db_url() -> str:
    """CI 里是 pgvector 服务容器；本机需要自己起一个测试库。测试会清空 public schema。"""
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("没有设置 TEST_DATABASE_URL")
    if conninfo_to_dict(url).get("host") not in LOCAL_HOSTS:
        pytest.fail("TEST_DATABASE_URL 只能指向本机测试库：测试会清空 public schema")
    return url


@pytest.fixture(scope="session")
def migrated_db(test_db_url: str) -> str:
    with psycopg.connect(test_db_url, autocommit=True) as conn:
        conn.execute("drop schema if exists public cascade")
        conn.execute("create schema public")
        conn.execute("drop role if exists discover_role")
    db.migrate(test_db_url)
    return test_db_url


@pytest.fixture
def conn(migrated_db: str):
    """每个测试一个事务，结束时回滚，测试之间互不影响。"""
    with psycopg.connect(migrated_db) as c:
        yield c
        c.rollback()



@pytest.fixture(autouse=True)
def no_real_waiting(monkeypatch):
    """net.get 的限速和退避不真的等，只记下要等多久；每个测试从零开始计时。

    只换掉 net 里的那个 time：直接改 time.sleep，测试自己写的等待也会变成不等，快的电脑上碰巧能过，慢的就失败。
    """
    from workflow import net

    waits: list[float] = []
    monkeypatch.setattr(net, "_last_request", {})
    monkeypatch.setattr(net, "_challenges", {})
    monkeypatch.setattr(net, "time", types.SimpleNamespace(**{**vars(time), "sleep": waits.append}))
    return waits


@pytest.fixture
def one_card(migrated_db, monkeypatch):
    """经历库里放一张卡片，向量用假的（不加载模型）。粗排和 LLM 抽取要有卡片才会运行。"""
    import numpy as np

    from workflow import config
    from workflow.rag import embed

    monkeypatch.setattr(embed, "embed", lambda texts: np.full((len(texts), config.EMBED_DIM), config.EMBED_DIM ** -0.5))
    with psycopg.connect(migrated_db, autocommit=True) as c:
        c.execute("insert into experience_items (id, kind, title, statement, skills, embedding, content_hash) "
                  "values ('F01', 'project', 'Pipeline', 'Built it.', '{Python,SQL}', %s, 'x')",
                  (embed.to_pg(embed.embed(["x"])[0]),))
        yield
        c.execute("truncate experience_items cascade")
