"""检索对比工具（§15）：统计和盲评表。不联网、不调 LLM，内容是虚构的。"""

from workflow.tools import compare_rag


def draft(mode, passed, cited, tokens, job=1, question="Q1"):
    return {"job_id": job, "job": "Acme - Intern", "question": question, "mode": mode, "passed": passed, "sentences": 4,
            "bad_sentences": 0 if passed else 1, "problems": [] if passed else ["no citation"], "tokens": tokens, "cited_cards": cited,
            "retrieved_cards": ["F1", "F2"], "text": f"text of {mode}"}


RESULTS = [draft("retrieved", True, ["F1"], 100), draft("all", False, ["F1", "F9"], 200), draft("retrieved", False, ["F2"], 120, question="Q2")]


def test_summary():
    table = compare_rag.summary(RESULTS)
    assert table["retrieved"] == {"drafts": 2, "passed": 1, "sentences": 8, "bad_sentences": 1, "tokens_per_draft": 110, "problems": {"no citation": 1}}
    assert (table["all"]["tokens_per_draft"], table["all"]["cited_cards"], table["all"]["cited_but_not_retrieved"]) == (200, 2, 1)


def test_blind_sheet_hides_which_is_which():
    sheet, key = compare_rag.blind_sheet(RESULTS)
    assert list(key) == [1] and sorted(key[1].values()) == ["all", "retrieved"]                 # 缺一篇的不评
    assert "retrieved" not in sheet.replace("text of retrieved", "") and sheet.index(f"text of {key[1]['A']}") < sheet.index(f"text of {key[1]['B']}")
