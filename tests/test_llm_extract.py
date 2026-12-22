"""LLM 抽取（§8）：结构校验、重试 1 次、证据句。不联网，回复都是虚构的。"""

import json
from typing import get_args

import pytest

from workflow.extract import llm_extract, rules
from workflow.llm import client

JD = "Requirements\n- Python or Java, and SQL.\nNice to have\n- Docker experience is a plus."


@pytest.fixture(scope="module")
def taxonomy():
    return rules.load_taxonomy()


def reply(text, tokens=(100, 20)):
    return client.LLMReply(text, "m", tokens[0], tokens[1], 5)


def good(direction="Backend"):
    return json.dumps({"direction": direction, "must_have": [["Python", "Java"], ["SQL"]],
                       "nice_to_have": [["Docker"]]})


def scripted(monkeypatch, *answers):
    queue = list(answers)

    def chat(system, user, **kwargs):
        answer = queue.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer
    monkeypatch.setattr(client, "chat", chat)


def test_directions_match_the_taxonomy(taxonomy):
    assert list(get_args(llm_extract.Direction)) == list(taxonomy.directions)


def test_good_reply_with_evidence(monkeypatch, taxonomy):
    scripted(monkeypatch, reply(good()))
    result = llm_extract.extract_jd("Backend Intern", JD, taxonomy)
    assert result.requirements.must_have == [["Python", "Java"], ["SQL"]]
    assert result.evidence["SQL"] == "- Python or Java, and SQL."
    assert result.evidence["Docker"].startswith("- Docker experience")
    assert len(result.replies) == 1


def test_evidence_prefers_the_requirements_section(monkeypatch, taxonomy):
    jd = "The Role\nYou could get practical experience with Python and Java.\nKey Requirements\n- A degree with Python or Java experience, and SQL."
    scripted(monkeypatch, reply(good()))
    result = llm_extract.extract_jd("Backend Intern", jd, taxonomy)
    assert result.evidence["Python"].startswith("- A degree with")


def test_bad_reply_is_retried_once_then_fails(monkeypatch, taxonomy):
    scripted(monkeypatch, reply("sorry"), reply('{"direction": "llm_application", "must_have": [], "nice_to_have": []}'))
    with pytest.raises(llm_extract.ExtractionFailed) as caught:
        llm_extract.extract_jd("Backend Intern", JD, taxonomy)
    assert len(caught.value.replies) == 2          # 两次都要记账


def test_second_try_can_succeed(monkeypatch, taxonomy):
    scripted(monkeypatch, reply("not json"), reply(good()))
    assert len(llm_extract.extract_jd("Backend Intern", JD, taxonomy).replies) == 2


def test_too_many_groups_are_rejected(monkeypatch, taxonomy):
    many = json.dumps({"direction": "Backend", "must_have": [["SQL"]] * 16, "nice_to_have": []})
    scripted(monkeypatch, reply(many), reply(many))
    with pytest.raises(llm_extract.ExtractionFailed):
        llm_extract.extract_jd("Backend Intern", JD, taxonomy)


def test_http_error_keeps_earlier_replies_for_accounting(monkeypatch, taxonomy):
    scripted(monkeypatch, reply("not json"), client.LLMCallError("HTTP 403", 403))
    with pytest.raises(client.LLMCallError) as caught:
        llm_extract.extract_jd("Backend Intern", JD, taxonomy)
    assert len(caught.value.replies) == 1
