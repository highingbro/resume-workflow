"""检索 8 张经历卡片，和把全部卡片都放进提示词，草稿有没有差别（§15 的对比实验）。

    python -m workflow.tools.compare_rag [--jobs 6]

同样的题目、岗位和提示词，只有给 LLM 的经历不同；每篇只写一稿，不重写。结果存在本机 local/rag_compare/：
- result.json：每篇的核对结果和 token 数；
- 盲评.md：两篇草稿随机打乱成 A、B，由我选更愿意用哪篇；答案在 答案.json 里，评完再看。
约用 token：每个岗位 3 道题 × 2 种做法，共约 1.4 万。
"""

from __future__ import annotations

import argparse
import json
import os
import random
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

import psycopg

from workflow import config, db
from workflow.apply import drafting
from workflow.llm import client, usage
from workflow.rag import cards

QUESTIONS = ("Why are you interested in this role?", "Describe a project you are proud of and what you learned from it.",
             "What experience do you have that is relevant to this role?")
MODES = ("retrieved", "all")
LIMIT = 1200


def build(conn: psycopg.Connection, job_id: int, question: str) -> dict[str, tuple[drafting.Sources, str]]:
    """两种做法各自的出处和提示词内容。只列技能名的卡片没有事实可引用，两边都不放。"""
    sources, retrieved, jd = drafting.sources_for(conn, job_id, question)
    everything = {c.id: drafting.fact_text(c) for c in cards.load_all(conn) if c.kind != cards.SKILLS_ONLY}
    return {mode: (drafting.Sources(sources.company, facts | jd), drafting.user_message(question, LIMIT, facts, jd, [], None, None))
            for mode, facts in (("retrieved", retrieved), ("all", everything))}


def summary(results: list[dict]) -> dict:
    """每种做法：一次通过的比例、有问题的句子比例、平均 token 数、问题类型。"""
    table = {}
    for mode in MODES:
        rows = [r for r in results if r["mode"] == mode]
        sentences = sum(r["sentences"] for r in rows)
        table[mode] = {"drafts": len(rows), "passed": sum(r["passed"] for r in rows), "sentences": sentences,
                       "bad_sentences": sum(r["bad_sentences"] for r in rows),
                       "tokens_per_draft": round(sum(r["tokens"] for r in rows) / max(len(rows), 1)),
                       "problems": dict(Counter(p.split(":")[0] for r in rows for p in r["problems"]).most_common())}
    # 全部塞进去时引用了、但检索没选出来的卡片：检索漏掉的
    missed = [r for r in results if r["mode"] == "all"]
    table["all"]["cited_cards"] = sum(len(r["cited_cards"]) for r in missed)
    table["all"]["cited_but_not_retrieved"] = sum(len(set(r["cited_cards"]) - set(r["retrieved_cards"])) for r in missed)
    return table


def blind_sheet(results: list[dict], seed: int = 1) -> tuple[str, dict]:
    pairs: dict[tuple, dict] = {}
    for r in results:
        pairs.setdefault((r["job_id"], r["question"]), {})[r["mode"]] = r
    shuffled, key, parts = random.Random(seed), {}, ["# 盲评：更愿意直接用哪一篇？\n\n每题在「选择」后面写 A、B 或 一样。评完再看 答案.json。\n"]
    for n, ((_, question), pair) in enumerate(((k, p) for k, p in pairs.items() if len(p) == 2), 1):
        order = shuffled.sample(MODES, 2)
        key[n] = dict(zip("AB", order))
        first = pair[order[0]]
        parts.append(f"## {n}. {first['job']}\n\n**{question}**\n")
        parts += [f"### {letter}\n\n{pair[mode]['text']}\n" for letter, mode in zip("AB", order)]
        parts.append("选择：\n")
    return "\n".join(parts), key


def run(conn: psycopg.Connection, job_ids: list[int]) -> list[dict]:
    usage.ensure_budget(conn)
    prompt = config.DRAFT_PROMPT_PATH.read_text(encoding="utf-8")
    work = []
    for job_id in job_ids:
        name = " - ".join(conn.execute("select company, title from jobs where id = %s", (job_id,)).fetchone())
        for question in QUESTIONS:
            built = build(conn, job_id, question)
            retrieved = [i for i in built["retrieved"][0].texts if not i.startswith("J")]
            work += [(job_id, name, question, mode, retrieved, *built[mode]) for mode in MODES]

    def write(item: tuple) -> tuple[tuple, client.LLMReply | None]:
        try:
            return item, client.chat(prompt, item[-1])
        except client.LLMCallError:
            return item, None

    results = []
    with ThreadPoolExecutor(4) as pool:
        for (job_id, name, question, mode, retrieved, sources, _), reply in pool.map(write, work):
            usage.record(conn, "draft", reply, ok=reply is not None, job_id=job_id)
            if reply is None:
                continue
            text = reply.text.strip()
            checked = drafting.check(text, sources, LIMIT)
            results.append({"job_id": job_id, "job": name, "question": question, "mode": mode, "passed": checked.passed,
                            "sentences": len(drafting.split(text)), "bad_sentences": len({e["sentence"] for e in checked.errors}),
                            "problems": [e["problem"] for e in checked.errors], "tokens": reply.prompt_tokens + reply.completion_tokens,
                            "cited_cards": [c for c in checked.citations if not c.startswith("J")], "retrieved_cards": retrieved,
                            "raw": text, "text": drafting.strip_citations(text)})
    return results


def main(argv: list[str]) -> int:
    from dotenv import load_dotenv

    parser = argparse.ArgumentParser(prog="python -m workflow.tools.compare_rag")
    parser.add_argument("--jobs", type=int, default=6)
    count = parser.parse_args(argv[1:]).jobs
    load_dotenv(config.BASE_DIR / ".env")
    folder = config.LOCAL_DIR / "rag_compare"
    with db.connect(os.environ.get("DATABASE_URL"), autocommit=True) as conn:
        job_ids = [row[0] for row in conn.execute("select id from jobs where user_status in ('apply', 'manual_todo') and jd_hash is not null "
                                                  "order by md5(jd_hash) limit %s", (count,))]
        results = run(conn, job_ids)
    sheet, key = blind_sheet(results)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "result.json").write_text(json.dumps({"summary": summary(results), "drafts": results}, ensure_ascii=False, indent=1), encoding="utf-8")
    (folder / "盲评.md").write_text(sheet, encoding="utf-8")
    (folder / "答案.json").write_text(json.dumps(key, indent=1), encoding="utf-8")
    print(json.dumps(summary(results), ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
