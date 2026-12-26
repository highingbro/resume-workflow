"""迁移、RLS 和 discover_role 的权限（§7）。数据全是虚构的。"""

from contextlib import contextmanager

import psycopg
import pytest

from workflow import db

BUSINESS_TABLES = {
    "jobs", "jd_documents", "jd_chunks", "jd_extractions", "experience_items", "answers",
    "target_companies", "settings", "labels", "model_versions", "apply_runs", "drafts",
    "llm_usage", "discovery_runs",
}
CHECKPOINT_TABLES = {"checkpoints", "checkpoint_blobs", "checkpoint_writes"}


def vec(i: int, dim: int = 384) -> str:
    """第 i 维为 1 的单位向量，写成 pgvector 的文本格式。"""
    v = ["0"] * dim
    v[i] = "1"
    return "[" + ",".join(v) + "]"


def insert_job(conn, n: int = 1) -> int:
    return conn.execute(
        "insert into jobs (platform, external_id, url_norm, company, company_norm, title, title_norm, url) "
        "values ('greenhouse', %s, %s, 'Acme', 'acme', 'ML Intern', 'ml intern', %s) returning id",
        (f"ext-{n}", f"boards.greenhouse.io/acme/jobs/{n}", f"https://boards.greenhouse.io/acme/jobs/{n}"),
    ).fetchone()[0]


@contextmanager
def as_discover(conn: psycopg.Connection):
    """以 discover_role 身份执行。用保存点包住：出错回滚时 set role 也一起撤销。"""
    with conn.transaction():
        conn.execute("set role discover_role")
        yield
        conn.execute("reset role")


# ---------- 迁移 ----------

def test_migrate_creates_all_tables(conn):
    tables = {r[0] for r in conn.execute("select tablename from pg_tables where schemaname = 'public'")}
    assert BUSINESS_TABLES <= tables
    assert CHECKPOINT_TABLES <= tables
    assert len(BUSINESS_TABLES) == 14


def test_migrate_is_idempotent(migrated_db):
    assert db.migrate(migrated_db) == []


def test_every_table_has_rls(conn):
    assert db.tables_without_rls(conn) == []


def test_vectors_are_384_dims(conn):
    conn.execute("insert into jd_documents (jd_hash, cleaned_text, fetch_method) values ('h1', 'text', 'api')")
    conn.execute("insert into jd_chunks (jd_hash, idx, text, embedding) values ('h1', 0, 't', %s)", (vec(0),))
    with pytest.raises(psycopg.errors.DataException), conn.transaction():
        conn.execute("insert into jd_chunks (jd_hash, idx, text, embedding) values ('h1', 1, 't', %s)",
                     (vec(0, 1024),))


# ---------- 约束 ----------

def test_direction_uses_tracker_labels(conn):
    conn.execute("insert into jd_documents (jd_hash, cleaned_text, fetch_method) values ('h1', 'text', 'api')")
    conn.execute("insert into jd_extractions (jd_hash, prompt_version, model, direction) "
                 "values ('h1', 1, 'm', 'Machine Learning')")
    with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
        conn.execute("insert into jd_extractions (jd_hash, prompt_version, model, direction) "
                     "values ('h1', 2, 'm', 'llm_application')")


def test_answers_never_store_sensitive(conn):
    with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
        conn.execute("insert into answers (question_text, question_norm, category, answer_text, source) "
                     "values ('Are you a citizen?', 'are you a citizen', 'sensitive', 'x', 'user')")


def test_answers_unique_per_scope_including_global(conn):
    insert = ("insert into answers (question_text, question_norm, category, answer_text, source) "
              "values ('Start date?', 'start date', 'availability', 'June', 'user')")
    conn.execute(insert)
    with pytest.raises(psycopg.errors.UniqueViolation), conn.transaction():
        conn.execute(insert)


def test_one_open_run_per_job(conn):
    job = insert_job(conn)
    first = conn.execute("insert into apply_runs (job_id) values (%s) on conflict do nothing returning id",
                         (job,)).fetchone()
    assert first is not None
    again = conn.execute("insert into apply_runs (job_id) values (%s) on conflict do nothing returning id",
                         (job,)).fetchone()
    assert again is None  # 重复点「要投」不会产生第二个 run
    conn.execute("update apply_runs set status = 'abandoned' where id = %s", (first[0],))
    retry = conn.execute("insert into apply_runs (job_id) values (%s) on conflict do nothing returning id",
                         (job,)).fetchone()
    assert retry is not None  # 放弃之后可以重新申请


def test_only_one_active_model_version(conn):
    insert = ("insert into model_versions (feature_names, means, stds, coef, intercept, is_active) "
              "values ('{a}', '{0}', '{1}', '{0.5}', 0, true)")
    conn.execute(insert)
    with pytest.raises(psycopg.errors.UniqueViolation), conn.transaction():
        conn.execute(insert)


# ---------- 混合检索 ----------

def test_hybrid_search_facts_merges_fulltext_and_vector(conn):
    cards = [
        ("T1", "Streaming pipeline", "Built a streaming ETL job with Kafka and Spark.", 0),
        ("T2", "Image classifier", "Trained a PyTorch classifier on 10,000 images.", 1),
        ("T3", "Sales dashboard", "Made weekly dashboards in Tableau.", 2),
    ]
    for cid, title, statement, i in cards:
        conn.execute("insert into experience_items (id, kind, title, statement, embedding, content_hash) "
                     "values (%s, 'project', %s, %s, %s, 'h')", (cid, title, statement, vec(i)))
    rows = conn.execute("select id from hybrid_search_facts(%s, %s::vector, 3)",
                        ("pytorch or classifier or kafka", vec(1))).fetchall()
    ids = [r[0] for r in rows]
    assert ids[0] == "T2"            # 全文命中两个词、向量最近，两边都排第一
    assert ids[1] == "T1"            # 只有全文命中的排在只有向量排名的 T3 前面


# ---------- discover_role ----------

@pytest.mark.parametrize("query", [
    "select * from apply_runs",
    "select * from answers",
    "select * from drafts",
    "select * from labels",
    "select * from checkpoints",
    "select * from checkpoint_writes",
    "select * from checkpoint_blobs",
    "select * from schema_migrations",
    "select statement from experience_items",
    "insert into settings (key, value) values ('k', '1')",
    "delete from jobs",
    "update model_versions set is_active = false",
])
def test_discover_role_is_denied(conn, query):
    with pytest.raises(psycopg.errors.InsufficientPrivilege), as_discover(conn):
        conn.execute(query)


def test_discover_role_can_run_discovery(conn):
    conn.execute("insert into settings (key, value) values ('job_criteria', '{\"grad\": \"fictional\"}')")
    conn.execute("insert into experience_items (id, kind, title, statement, skills, embedding, content_hash) "
                 "values ('T1', 'project', 't', 's', '{Python}', %s, 'h')", (vec(0),))
    with as_discover(conn):
        run_id = conn.execute("insert into discovery_runs default values returning id").fetchone()[0]
        conn.execute("insert into target_companies (platform, board_token, company) "
                     "values ('greenhouse', 'acme', 'Acme')")
        conn.execute("insert into jd_documents (jd_hash, cleaned_text, fetch_method) values ('h1', 'text', 'api')")
        conn.execute("insert into jd_chunks (jd_hash, idx, text, embedding) values ('h1', 0, 't', %s)", (vec(3),))
        conn.execute("insert into jd_extractions (jd_hash, prompt_version, model, direction) "
                     "values ('h1', 1, 'm', 'Data Science')")
        job = insert_job(conn)
        conn.execute("update jobs set status = 'scored', score = 0.7, jd_hash = 'h1' where id = %s", (job,))
        conn.execute("insert into llm_usage (step, job_id, discovery_run_id, model, prompt_tokens, ok) "
                     "values ('extract', %s, %s, 'm', 100, true)", (job, run_id))
        conn.execute("update discovery_runs set finished_at = now(), funnel = '{\"listed\": 1}' where id = %s",
                     (run_id,))
        assert conn.execute("select id, kind, skills, embedding from experience_items").fetchall()
        assert conn.execute("select value from settings").fetchall()
        assert conn.execute("select count(*) from model_versions").fetchone()[0] == 0


def test_cannot_target_lever_boards(conn):
    with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
        conn.execute("insert into target_companies (platform, board_token, company) values ('lever', 'x', 'X')")


# ---------- discover_role 的密码与连接串 ----------

def test_alter_role_stores_our_scram_verifier(conn):
    verifier = db.scram_sha256("fictional-password")
    conn.execute(psycopg.sql.SQL("alter role discover_role password {}").format(psycopg.sql.Literal(verifier)))
    stored = conn.execute("select rolpassword from pg_authid where rolname = 'discover_role'").fetchone()[0]
    assert stored == verifier  # 服务器原样收下了摘要，没有把它当明文再算一遍


def test_discover_url_uses_pooler_username():
    admin = "postgresql://postgres.abcdref:fake@aws-0-us-west-1.pooler.example.com:5432/postgres"
    url = db.discover_url(admin, "p@ss/w")
    assert url == ("postgresql://discover_role.abcdref:p%40ss%2Fw"
                   "@aws-0-us-west-1.pooler.example.com:5432/postgres?sslmode=require")


def test_set_env_var_replaces_or_appends(tmp_path):
    env = tmp_path / ".env"
    env.write_text("A=1\nDISCOVER_DATABASE_URL=old\nB=2\n", encoding="utf-8")
    db.set_env_var(env, "DISCOVER_DATABASE_URL", "new")
    assert env.read_text(encoding="utf-8") == "A=1\nDISCOVER_DATABASE_URL=new\nB=2\n"
    db.set_env_var(env, "C", "3")
    assert env.read_text(encoding="utf-8").endswith("\nC=3\n")
