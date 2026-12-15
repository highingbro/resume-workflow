# 来源：application-tracker 的 tests/test_extract.py（关键词和回复核对部分），commit ecc67de。
# 改动：去掉了读写 tracker.db 的测试；补了提示词不带来源注释、方向用 9 个名称两项。

import json

import pytest

from workflow.extract import llm_extract, rules

JD = "Requirements: Python or Java, SQL and Weaviate. Nice to have: k8s, Docker. Strong communication skills. R&D team."


@pytest.fixture(scope="module")
def taxonomy():
    return rules.load_taxonomy()


def reply(direction="Backend", must=(), nice=()):
    return json.dumps({"direction": direction, "must_have": list(must), "nice_to_have": list(nice)})


# ---- 关键词 ----

@pytest.mark.parametrize("text, expected", [
    ("Python, R, or SQL", {"Python", "R", "SQL"}),
    ("our R&D team in Durham, N.C., and Washington, D.C.", set()),
    ("languages such as C, C++, Go (Golang)", {"C", "C++", "Go"}),
    ("Go above and beyond. Excel in a fast team. The rest of the week.", set()),
    ("Python and/or Go", {"Python", "Go"}),
    ("Microsoft Excel, REST APIs", {"Excel", "REST APIs"}),
    ("JavaScript and MySQL", {"JavaScript", "MySQL"}),
    ("React Native", {"React Native"}),
    ("retrieval-augmented generation and fine-tuning", {"RAG", "Fine-tuning"}),
    ("Objective C or Java", {"Objective-C", "Java"}),
    ("ASP.NET and C#", {".NET", "C#"}),
])
def test_tricky_names(taxonomy, text, expected):
    assert set(rules.find(taxonomy.technical, text)) == expected


# ---- 核对 LLM 的回复 ----

def test_reply_is_normalized_and_unsupported_skills_are_dropped(taxonomy):
    text = reply(must=[["python", "Java"], ["SQL"], ["Weaviate"], ["AWS"], ["communication skills"]], nice=[["k8s"], ["SQL"], ["Rust"]])
    result = llm_extract.parse_reply(f"Here it is:\n```json\n{text}\n```", JD, taxonomy)
    assert result.must_have == [["Python", "Java"], ["SQL"], ["Weaviate"]]
    assert result.nice_to_have == [["Kubernetes"]]
    assert result.dropped == ["AWS", "Rust"]


@pytest.mark.parametrize("bad", ["", "sorry", "[]", reply(direction="Wizardry"), '{"direction": "Backend", "must_have": "Python"}',
                                 '{"direction": "Backend", "must_have": [[1]], "nice_to_have": []}', '{"direction": ["Backend"]}'])
def test_unusable_reply_is_refused(taxonomy, bad):
    with pytest.raises(ValueError):
        llm_extract.parse_reply(bad, JD, taxonomy)


# ---- 提示词 ----

def test_prompt_lists_directions_and_skills_without_source_note(taxonomy):
    prompt = llm_extract.build_prompt(taxonomy)
    assert "<!--" not in prompt and "{{" not in prompt
    assert "- Full-Stack / Frontend:" in prompt and "PyTorch" in prompt
    assert len(taxonomy.directions) == 9
