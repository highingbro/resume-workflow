"""向量、经历库和粗排（§8、§11）。向量用假的：每个主题词一个维度，不加载模型。"""

import time
from collections import Counter

import numpy as np
import pytest
from psycopg.types.json import Jsonb
from pydantic import ValidationError

from workflow import config
from workflow.rag import cards, embed
from workflow.rag.cards import Card
from workflow.rank import rough

TOPICS = ["python", "kitchen", "java"]


def fake_embed(texts):
    vectors = np.full((len(texts), config.EMBED_DIM), 0.0, dtype=np.float32)
    for i, text in enumerate(texts):
        vectors[i, 100] = 0.2
        for j, topic in enumerate(TOPICS):
            vectors[i, j] = float(topic in text.lower())
    return vectors / np.linalg.norm(vectors, axis=1, keepdims=True) if len(texts) else vectors


@pytest.fixture
def fake_model(monkeypatch):
    calls = []
    monkeypatch.setattr(embed, "embed", lambda texts: calls.extend(texts) or fake_embed(texts))
    return calls


def card(cid="F01", **kw):
    return Card(**{"id": cid, "kind": "project", "title": "Python pipeline", "statement": "Built a Python pipeline.",
                   "skills": ["Python", "SQL"], **kw})


# ---------- 向量 ----------

def test_changed_model_files_are_refused(tmp_path):
    for name in embed._SHA256:
        (tmp_path / name).write_bytes(b"something else")
    with pytest.raises(embed.ModelFilesChanged):
        embed.verify(tmp_path)


@pytest.mark.skipif(not embed.CACHE_DIR.exists(), reason="没有下载过模型")
def test_real_model_puts_related_texts_closer():
    a, b, c = embed.embed(["Built data pipelines in Python", "Python ETL jobs for analytics", "Cooks pasta in a kitchen"])
    assert a.shape == (config.EMBED_DIM,) and a @ b > a @ c


# ---------- 经历卡片 ----------

def test_card_skills_must_use_taxonomy_names():
    with pytest.raises(ValidationError, match="词表里没有"):
        card(skills=["Pythn"])


def test_only_changed_cards_are_embedded_again(conn, fake_model):
    assert cards.save(conn, [card(), card("F02", title="Kitchen app")]) == 2
    assert cards.save(conn, [card(org="Acme", skills=["Python"]), card("F02", title="Kitchen app 2")]) == 1
    assert fake_model[-1].startswith("Kitchen app 2")
    assert conn.execute("select org, skills, embedding is not null from experience_items where id = 'F01'").fetchone() \
        == ("Acme", ["Python"], True)


def test_skills_card_has_no_vector(conn, fake_model):
    cards.save(conn, [card("S01", kind="skills")])
    assert conn.execute("select embedding is null from experience_items").fetchone() == (True,) and fake_model == []


def test_import_does_not_overwrite_edits_unless_asked(conn, fake_model, tmp_path):
    path = tmp_path / "cards.yaml"
    path.write_text("- {id: F01, kind: work, title: From file, statement: Python., skills: [Python]}\n"
                    "- {id: F02, kind: work, title: New, statement: Java., skills: [Java]}\n", encoding="utf-8")
    cards.save(conn, [card(title="Edited in the app")])
    assert cards.import_file(conn, path) == (1, 1)
    assert [c.title for c in cards.load_all(conn)] == ["Edited in the app", "New"]
    assert cards.next_id(cards.load_all(conn)) == "F03"
    cards.import_file(conn, path, overwrite=True)
    assert cards.load_all(conn)[0].title == "From file"


# ---------- 切块 ----------

def test_chunks_use_duties_not_requirements():
    duty = "Build and operate data pipelines for the analytics team. " * 3
    sections = [{"heading": "Responsibilities", "kind": "keep", "text": f"- {duty}\n- {duty}\n- {duty}\n- {duty}"},
                {"heading": "Qualifications", "kind": "keep", "text": "- Must like kitchens and long walks on the beach"},
                {"heading": "Benefits", "kind": "drop", "text": "Free lunch in the kitchen every single day"}]
    got = rough.chunks(sections, "unused")
    assert len(got) >= 2 and "kitchen" not in " ".join(got) and all(len(c) <= rough.CHUNK_CHARS for c in got)


def test_long_lines_are_split_and_unknown_layout_uses_full_text():
    got = rough.chunks([], "word " * 1000)
    assert max(map(len, got)) <= rough.MAX_LINE_CHARS and sum(map(len, got)) > 4900


# ---------- 粗排 ----------

def add_job(conn, n, text, skills, status="new"):
    conn.execute("insert into jd_documents (jd_hash, cleaned_text, sections, fetch_method) values (%s, %s, '[]', 'api')",
                 (f"h{n}", text))
    conn.execute("insert into jobs (platform, url_norm, url, company, company_norm, title, title_norm, status, jd_hash, features) "
                 "values ('other', %s, %s, 'Acme', 'acme', %s, %s, %s, %s, %s)",
                 (f"u{n}", f"u{n}", f"J{n}", f"j{n}", status, f"h{n}", Jsonb({"rule_skills": skills})))


def scores(conn):
    return dict(conn.execute("select title, rough_score from jobs where rough_score is not null").fetchall())


def rank(conn):
    funnel = Counter()
    rough.embed_new(conn, time.monotonic() + 60, funnel)
    assert rough.score(conn, funnel)
    return funnel


def test_rough_ranking(conn, fake_model):
    cards.save(conn, [card()])
    add_job(conn, 1, "Write Python services all day long", ["Python", "SQL", "Go", "Rust"])
    add_job(conn, 2, "Run the kitchen of our restaurant", ["Python", "SQL", "Go", "Rust"])   # 技能一样，内容无关
    add_job(conn, 3, "Run the kitchen of our restaurant.", ["Python"])                        # 只提到 1 个技能
    add_job(conn, 4, "Write Python services", ["Python"], status="filtered_out")
    funnel = rank(conn)
    got = scores(conn)
    assert set(got) == {"J1", "J2", "J3"} and got["J1"] > got["J2"]
    assert got["J2"] == pytest.approx(0.5 * 2 / 6) and got["J3"] == pytest.approx(0.5 * 1 / 3)      # 不是满分
    assert got["J1"] == pytest.approx(0.5 * 2 / 6 + 0.5)
    assert funnel["5_embedded"] == 3 and funnel["5_scores_changed"] == 3
    assert rank(conn)["5_scores_changed"] == 0                                                 # 没变化就不写


def test_changing_cards_changes_scores(conn, fake_model):
    cards.save(conn, [card()])
    add_job(conn, 1, "Write Java services all day long", ["Java"])
    rank(conn)
    before = scores(conn)["J1"]
    cards.save(conn, [card("F02", title="Java service", statement="Built a Java service.", skills=["Java"])])
    rank(conn)
    assert scores(conn)["J1"] > before


def test_course_cards_count_less(conn, fake_model):
    add_job(conn, 1, "Write Python services all day long", ["Python", "Go"])
    cards.save(conn, [card()])
    rank(conn)
    full = scores(conn)["J1"]
    cards.save(conn, [card(kind="course")])
    rank(conn)
    assert scores(conn)["J1"] == pytest.approx(0.5 * 0.5 / 4 + 0.5 * 1) and full == pytest.approx(0.5 * 1 / 4 + 0.5)


def test_empty_library_scores_nothing(conn, fake_model):
    add_job(conn, 1, "Write Python services all day long", ["Python"])
    assert rough.score(conn, Counter()) is False and scores(conn) == {}
