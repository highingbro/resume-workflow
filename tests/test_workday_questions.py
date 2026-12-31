"""Workday 页面上的问题：答案库、LLM 分类和草稿。真的 Postgres，LLM 是假的，资料是虚构的。"""

import pytest

from test_apply_flow import CLASSES, add_job, db_conn, llm                     # noqa: F401
from workflow.apply import answers, questions
from workflow.apply.profile import Profile, save_custom
from workflow.apply.classify import question_norm

URL = "https://acme.wd1.myworkdayjobs.com/en-US/x/job/NYC/Data-Intern_JR1/apply/applyManually"


@pytest.fixture(autouse=True)
def forget(monkeypatch):
    monkeypatch.setattr(questions, "_classified", {})
    monkeypatch.setattr(answers, "similar", lambda *a, **k: [])                # 假的向量让所有题都一样像


@pytest.fixture
def job(db_conn):                                                              # noqa: F811
    job_id = add_job(db_conn, platform="workday", user_status="manual_todo")
    db_conn.execute("update jobs set external_id = 'acme:JR1' where id = %s", (job_id,))
    found = questions.find_job(db_conn, URL)
    assert found == {"id": job_id, "company": "Acme", "company_norm": "acme", "title": "Intern 1"}
    return found


def q(field_id, label, kind="select", options=(), limit=None):
    return {"id": field_id, "label": label, "kind": kind, "options": list(options), "limit": limit}


def ask(conn, job, *asked):                                                    # noqa: F811
    given = {}
    questions.answer(conn, Profile.load(), list(asked), job, lambda i, *rest: given.update({i: rest}))
    return given


def save(conn, label, text, scope="global", company="Acme"):
    answers.save(conn, label, text, company=company, company_norm=company.lower(), scope=scope, category="ask_user", source="user")


def test_known_answers_come_first_and_the_llm_sees_only_the_rest(db_conn, llm, job, monkeypatch):      # noqa: F811
    monkeypatch.setitem(CLASSES, "Can you juggle", "ask_user")
    save(db_conn, "Do you like robots?", "Yes")
    save_custom(question_norm("Do you hold a drone licence?", "Acme"), "Licence-9910")
    given = ask(db_conn, job, q("a", "Do you like robots?*"), q("b", "Do you hold a drone licence?*", "text"), q("c", "Will you require visa sponsorship?*"),
                q("d", "Can you juggle*"))
    assert given == {"a": ("Yes", "答过的原题", False), "b": ("Licence-9910", "本机资料", False), "c": ("Nope-7731", "本机资料", False)}
    assert len(llm.calls) == 1 and "juggle" in llm.calls[0] and not any(s in llm.calls[0] for s in ("robots", "drone licence", "9910", "7731", "sponsorship?"))

    ask(db_conn, job, q("d", "Can you juggle*"))
    assert len(llm.calls) == 1                                                 # 同一道题不再问 LLM


def test_guesses_are_marked_for_checking(db_conn, llm, job, monkeypatch):      # noqa: F811
    monkeypatch.setitem(CLASSES, "Which box describes you", "sensitive")
    llm.presets["Which box describes you"] = "preset.eeo.gender"
    monkeypatch.setitem(CLASSES, "Do you enjoy juggling", "ask_user")
    monkeypatch.setattr(answers, "similar", lambda *a, **k: [{"answer_text": "Yes", "scope": "global", "company_norm": None}])
    save(db_conn, "How did you hear about Globex?", "Job fair", company="Globex")
    given = ask(db_conn, job, q("a", "Which box describes you"), q("b", "Do you enjoy juggling"), q("source--source", "How Did You Hear About Us?*"))
    assert given == {"source--source": ("Job fair", "按资料推断", True), "a": ("Prefer-not-8842", "LLM 认的预设", True), "b": ("Yes", "相似问题的回答", True)}


def test_another_companys_similar_answer_is_not_used(db_conn, llm, job, monkeypatch):                  # noqa: F811
    monkeypatch.setitem(CLASSES, "Do you enjoy juggling", "ask_user")
    monkeypatch.setattr(answers, "similar", lambda *a, **k: [{"answer_text": "Yes", "scope": "company", "company_norm": "globex"}])
    assert ask(db_conn, job, q("b", "Do you enjoy juggling")) == {}


def test_drafts_are_written_once_and_kept(db_conn, llm, job):                  # noqa: F811
    given = ask(db_conn, job, q("why", "Why Acme?*", "textarea", limit=300))
    assert given == {"why": ("I built it.", "草稿", True)}                      # 引用编号去掉了
    calls = len(llm.calls)
    assert ask(db_conn, job, q("why", "Why Acme?*", "textarea")) == given and len(llm.calls) == calls


def test_a_draft_that_never_passes_says_so_and_is_not_rewritten(db_conn, llm, job):                    # noqa: F811
    llm.never_cites = True
    given = ask(db_conn, job, q("why", "Why Acme?*", "textarea"))
    assert given["why"][1:] == ("草稿，没有通过出处校验", True)
    calls = len(llm.calls)
    ask(db_conn, job, q("why", "Why Acme?*", "textarea"))
    assert len(llm.calls) == calls


def test_a_job_i_do_not_have_gets_no_draft(db_conn, llm):                      # noqa: F811
    unknown = questions.find_job(db_conn, URL)
    assert unknown["id"] is None and unknown["company"] == "acme"
    assert ask(db_conn, unknown, q("why", "Why Acme?*", "textarea"), q("c", "Will you require visa sponsorship?")) == {"c": ("Nope-7731", "本机资料", False)}
    assert llm.calls == []


def test_without_the_llm_the_rest_is_left_to_me(db_conn, llm, job):            # noqa: F811
    llm.down = True
    assert ask(db_conn, job, q("a", "Can you juggle"), q("why", "Why Acme?*", "textarea"), q("c", "Will you require visa sponsorship?")) == {
        "c": ("Nope-7731", "本机资料", False)}


def test_follow_ups_are_read_with_the_question_before(db_conn, llm, job, monkeypatch):                 # noqa: F811
    monkeypatch.setitem(CLASSES, "Can you juggle", "ask_user")
    monkeypatch.setitem(CLASSES, "Can you juggle → If yes, please explain:", "ask_user")
    near = {"answer_text": "Wrong answer", "scope": "global", "company_norm": None}
    monkeypatch.setattr(answers, "similar", lambda conn, label, *a, **k: [near] if "explain" in label else [])
    save(db_conn, "If yes, please explain:", "Wrong answer")
    assert ask(db_conn, job, q("a", "Can you juggle*"), q("b", "If yes, please explain:", "textarea")) == {}
