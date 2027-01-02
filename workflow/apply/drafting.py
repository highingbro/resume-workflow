"""开放题草稿：检索事实、写草稿、逐句核对出处（§10、§11）。

LLM 只看到问题、检索出的几张事实卡片、JD 的句子和我批准过的相似答案。核对由代码做，是启发式的：
通过了不等于一定属实，审核才是最后一道关卡。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

import psycopg
from psycopg.types.json import Jsonb

from workflow import config
from workflow.apply import answers
from workflow.apply.classify import COMPANY, mask_company
from workflow.dedupe.normalize import words
from workflow.extract.rules import find, load_taxonomy
from workflow.jd import clean
from workflow.llm import client, usage
from workflow.rag import search
from workflow.rag.cards import Card

GENERIC_QUESTIONS = ("Why are you interested in this role?", "Why do you want to work at this company?")
_DEFAULT_LIMIT = 1200                      # 表单没写字数限制时用，单位是字符
_CITE = re.compile(r"\[([A-Z]\d{1,3}(?:\s*,\s*[A-Z]\d{1,3})*)\]")
_SENTENCE = re.compile(r"\S.*?(?:[.!?][\"')]*(?=\s|$|\[)(?:\s*\[[^\]]*\])*|\n|$)", re.S)
_ABBREVIATION = re.compile(r"\b(e\.g|i\.e|etc|vs|inc|u\.s|dr|mr|ms)\.$", re.I)
_NUMBER = re.compile(r"\d+(?:[.,]\d+)*%?")
# 说自己会、自己做过。「我想做这个岗位，因为团队用 Snowflake」「我还没用过 Power BI」不算，不用经历来证明
_CLAIM = re.compile(r"\bI(?:'ve| have| had| can| know|(?: \w+ly)? (?:built|used|developed|worked|designed|implemented|created|wrote|led|trained|automated)"
                    r"| am (?:\w+ly )?(?:fluent|proficient|experienced|skilled|familiar|comfortable|strong|versed))\b"
                    r"|\b[Mm]y (?:\w+ )?(?:experience|background|skills?|knowledge|expertise|work|projects?)\b")
_NO_CLAIM = re.compile(r"\b(not yet|have not|haven't|have never|do not have|don't have)\b", re.I)
_NOT_NAMES = {"ai", "it"}                  # 大写但不是专有名词：经历里写 LLM 工具，草稿说 AI 工具，不算编造
_ABOUT_COMPANY = re.compile(rf"{COMPANY}|\b(this|our|the) (company|organi[sz]ation|mission)\b|\b(join|work (at|for|with)) us\b", re.I)
_COMPANY_SENTENCES = 12
# 连着这么多个词和 JD 一样，就是照抄。2026 年的 74 篇旧草稿里有 58 篇这样，招聘的人一眼就看得出来
COPIED_WORDS = 7
# 题目里写的长度：「150 words max」「100-150 words」「up to 500 characters」。写着至少多少的不是上限
_STATED_LIMIT = re.compile(r"(?P<least>\b(?:at least|minimum(?: of)?|min\.?)\s+)?(?:\d{2,5}\s*(?:-|–|to)\s*)?(?P<n>\d{1,2},\d{3}|\d{2,5})[\s-]*(?P<unit>words?|characters?|chars?)\b"
                           r"(?P<after>\s*(?:minimum|min\b|or more))?", re.I)


# 退回重写时，光说「没有出处」LLM 常常改不对：告诉它该怎么改
_HOW_TO_FIX = {"no citation": "End the sentence with the id of the fact it rests on, or delete the sentence. This also applies to sentences about what the applicant wants.",
               "copies the job description": "Say it in different words, or delete it.",
               "mostly repeats the job description": "Replace job sentences with facts about the applicant."}


@dataclass
class Sources:
    """这次实际提供给 LLM 的内容，编号 → 原文。"""
    company: str
    texts: dict[str, str] = field(default_factory=dict)


@dataclass
class Checked:
    passed: bool
    errors: list[dict]                     # [{"sentence": …, "problem": …}]
    citations: list[str]


def split(text: str) -> list[str]:
    """切成句子，句末的引用编号跟着前一句；e.g. 这类缩写不算句末。"""
    result: list[str] = []
    for piece in (s.strip() for s in _SENTENCE.findall(text)):
        if piece and result and _ABBREVIATION.search(result[-1]):
            result[-1] += f" {piece}"
        elif piece:
            result.append(piece)
    return result


def cited(sentence: str) -> list[str]:
    return [c.strip() for group in _CITE.findall(sentence) for c in group.split(",")]


def strip_citations(text: str) -> str:
    """填进表单的文字：去掉引用编号。"""
    return re.sub(r"[ \t]+([.,!?;])", r"\1", re.sub(r"[ \t]{2,}", " ", _CITE.sub("", text))).replace(" \n", "\n").strip()


def stated_limit(question: str) -> tuple[int, str] | None:
    """题目里写明的长度上限：(150, "words") 或 (500, "characters")。写了几个的取最小的。"""
    found = [(int(m["n"].replace(",", "")), "words" if m["unit"].lower().startswith("word") else "characters")
             for m in _STATED_LIMIT.finditer(question) if not m["least"] and not m["after"]]
    return min(found) if found else None


def copied(sentence: str, source: str) -> str | None:
    """句子里和 JD 原句连着一样的那一段，不到 COPIED_WORDS 个词的不算。"""
    def split_words(text: str) -> list[str]:
        return re.findall(r"[a-z0-9']+", text.lower().replace("’", "'"))
    mine, theirs = split_words(strip_citations(sentence)), f" {' '.join(split_words(source))} "
    for start in range(len(mine) - COPIED_WORDS + 1):
        end = start + COPIED_WORDS
        if f" {' '.join(mine[start:end])} " in theirs:
            while end < len(mine) and f" {' '.join(mine[start:end + 1])} " in theirs:
                end += 1
            return " ".join(mine[start:end])
    return None


def check(text: str, sources: Sources, limit: int, max_words: int | None = None) -> Checked:
    errors, citations = [], []
    supported = only_from_job = 0
    taxonomy = load_taxonomy()
    allowed_names = set(words(sources.company)) | set(words(sources.texts.get("J0", ""))) | _NOT_NAMES      # J0 是职位名和公司名
    for sentence in split(text):
        ids, plain = cited(sentence), strip_citations(sentence)
        problems = []
        if not ids:
            problems.append("no citation")
        if unknown := [i for i in ids if i not in sources.texts]:
            problems.append(f"cites ids that were not given: {', '.join(unknown)}")
        citations += [i for i in ids if i in sources.texts and i not in citations]
        supported += bool(ids)
        only_from_job += bool(ids) and all(i.startswith("J") for i in ids)
        # 照抄 JD 的哪一句都算，不只看它引用的。J0 是职位名，可以原样写
        if same := next((c for i, t in sources.texts.items() if i.startswith("J") and i != "J0" and (c := copied(sentence, t))), None):
            problems.append(f"copies the job description: {same}")
        support = " ".join(sources.texts[i] for i in ids if i in sources.texts)
        if _CLAIM.search(plain) and not _NO_CLAIM.search(plain):      # 数字和技能要出自经历卡片，JD 里要求的不等于我有的
            mine = " ".join(sources.texts[i] for i in ids if i in sources.texts and not i.startswith("J"))
            only_job = [n for n in _NUMBER.findall(plain) if n in _NUMBER.findall(support) and n not in _NUMBER.findall(mine)] + \
                       [s for s in find(taxonomy.technical, plain) if s in find(taxonomy.technical, support) and s not in find(taxonomy.technical, mine)]
            if only_job:
                problems.append(f"said about the applicant but only in the job description: {', '.join(only_job)}")
        numbers = set(_NUMBER.findall(support))
        if missing := [n for n in _NUMBER.findall(plain) if n not in numbers]:
            problems.append(f"numbers not in the cited text: {', '.join(missing)}")
        if missing := [s for s in find(taxonomy.technical, plain) if s not in find(taxonomy.technical, support)]:
            problems.append(f"skills not in the cited text: {', '.join(missing)}")
        known = set(words(support)) | allowed_names
        # 句首的词总是大写，I 也是；其他大写的词按专有名词查
        names = [w for w in re.findall(r"(?<![\w'])[A-Z][\w+#]*", plain.split(" ", 1)[1] if " " in plain else "") if w != "I"]
        if missing := [n for n in names if not set(words(n)) <= known and not find(taxonomy.technical, n)]:
            problems.append(f"names not in the cited text: {', '.join(dict.fromkeys(missing))}")
        errors += [{"sentence": sentence, "problem": p} for p in problems]
    length = len(strip_citations(text))
    if not length:
        errors.append({"sentence": "", "problem": "empty answer"})
    if length > limit:
        errors.append({"sentence": "", "problem": f"too long: {length} characters, the limit is {limit}"})
    if max_words and (count := len(strip_citations(text).split())) > max_words:
        errors.append({"sentence": "", "problem": f"too long: {count} words, the limit is {max_words}"})
    if only_from_job > supported / 2:
        errors.append({"sentence": "", "problem": f"mostly repeats the job description: {only_from_job} of {supported} sentences cite only job sentences"})
    return Checked(not errors, errors, citations)


def jd_sentences(title: str, company: str, text: str, about_company: str = "") -> dict[str, str]:
    """编了号的 JD 句子。J0 是职位名和公司名本身；公司介绍（有的话）放在前面。"""
    def sentences(block: str) -> list[str]:
        return [s for s in (s.strip(" -•*·\t") for s in re.split(r"(?<=[.!?])\s+|\n", block)) if len(s) >= 25]
    chosen = list(dict.fromkeys(sentences(about_company)[:_COMPANY_SENTENCES] + sentences(text)))[:config.JD_SENTENCES_MAX]
    return {"J0": f"The job is {title} at {company}."} | {f"J{i}": s[:300] for i, s in enumerate(chosen, 1)}


def user_message(question: str, limit: int | str, facts: dict[str, str], jd: dict[str, str], earlier: list[dict],
                 previous: str | None, errors: list[dict] | None) -> str:
    parts = [f"Question: {question}", f"Length limit: {limit if isinstance(limit, str) else f'{limit} characters'}",
             "Facts about the applicant:\n" + "\n".join(f"[{i}] {t}" for i, t in facts.items()),
             "Job description sentences:\n" + "\n".join(f"[{i}] {t}" for i, t in jd.items())]
    if earlier:
        parts.append("Earlier answers to similar questions:\n" + "\n---\n".join(strip_citations(a["answer_text"]) for a in earlier))
    if previous and errors:
        problems = "\n".join(f"- {e['problem']}" + (f" | {e['sentence']}" if e["sentence"] else "") + (f" -> {how}" if (how := _HOW_TO_FIX.get(e["problem"].split(":")[0])) else "")
                             for e in errors)
        parts.append(f"Your previous answer:\n{previous}\n\nIt failed these checks. Rewrite it so that every check passes:\n{problems}")
    return "\n\n".join(parts)


_JOB = """
select j.title, j.company, coalesce(d.cleaned_text, ''), coalesce(d.sections, '[]'),
  coalesce((select array_agg(s) from (select distinct jsonb_array_elements_text(g) s from jd_extractions e, jsonb_array_elements(e.must_have) g
            where e.jd_hash = j.jd_hash) x), '{}'),
  coalesce(j.features->'rule_skills', '[]')
from jobs j left join jd_documents d on d.jd_hash = j.jd_hash where j.id = %s
"""
_LAST = """
select text, check_errors from drafts
where question = %(question)s and (run_id = %(run_id)s::uuid or (%(run_id)s::uuid is null and run_id is null and job_id = %(job_id)s))
order by id desc limit 1
"""


def fact_text(card: Card) -> str:
    where = f" ({card.org}{', ' + card.period if card.period else ''})" if card.org else ""
    return " ".join(filter(None, [f"{card.title}{where}:", card.statement]))


def sources_for(conn: psycopg.Connection, job_id: int, question: str) -> tuple[Sources, dict[str, str], dict[str, str]]:
    title, company, text, sections, must, rule_skills = conn.execute(_JOB, (job_id,)).fetchone()
    cards = search.facts(conn, question, must or rule_skills)
    facts = {c.id: fact_text(c) for c in cards}
    about_company = clean.company_text(sections) if _ABOUT_COMPANY.search(mask_company(question, company)) else ""
    jd = jd_sentences(title, company, text, about_company)
    return Sources(company, facts | jd), facts, jd


def write(conn: psycopg.Connection, job_id: int, question: str, *, run_id: str | None = None, attempt: int = 1,
          max_chars: int | None = None) -> int:
    """写一稿，存进 drafts，返回编号。不在这里核对。额度用完抛 QuotaExhausted，调用失败抛 LLMCallError。"""
    usage.ensure_budget(conn)
    limit, max_words = min(max_chars or _DEFAULT_LIMIT, _DEFAULT_LIMIT), None
    if stated := stated_limit(question):
        number, unit = stated
        limit, max_words = (limit, number) if unit == "words" else (min(limit, number), None)
    sources, facts, jd = sources_for(conn, job_id, question)
    previous = conn.execute(_LAST, {"question": question, "run_id": run_id, "job_id": job_id}).fetchone() if attempt > 1 else None
    earlier = answers.similar(conn, question, sources.company, source="approved_draft")
    prompt = config.DRAFT_PROMPT_PATH.read_text(encoding="utf-8")
    try:
        reply = client.chat(prompt, user_message(question, f"{max_words} words, and {limit} characters" if max_words else limit, facts, jd, earlier, *(previous or (None, None))))
    except client.LLMCallError:
        usage.record(conn, "draft", None, ok=False, job_id=job_id, run_id=run_id)
        raise
    usage.record(conn, "draft", reply, ok=True, job_id=job_id, run_id=run_id)
    # 存下这次给过的原文：核对和审核页都按它来，卡片以后改了也不影响
    return conn.execute("insert into drafts (run_id, job_id, question, attempt, text, citations) values (%s, %s, %s, %s, %s, %s) returning id",
                        (run_id, job_id, question, attempt, reply.text.strip(),
                         Jsonb({"company": sources.company, "limit": limit, "words": max_words, "texts": sources.texts}))).fetchone()[0]


def verify(conn: psycopg.Connection, draft_id: int) -> bool:
    """核对一稿，结果写回 drafts。citations 里只留被引用到的原文。"""
    text, given = conn.execute("select text, citations from drafts where id = %s", (draft_id,)).fetchone()
    result = check(text, Sources(given["company"], given["texts"]), given["limit"], given.get("words"))
    used = {i: given["texts"][i] for i in result.citations}
    conn.execute("update drafts set check_passed = %s, check_errors = %s, citations = %s where id = %s",
                 (result.passed, Jsonb(result.errors), Jsonb({**given, "texts": used}), draft_id))
    return result.passed


def write_checked(conn: psycopg.Connection, job_id: int, question: str, max_chars: int | None = None) -> int:
    """手动清单用：写到通过核对为止，最多 DRAFT_ATTEMPTS 次，返回最后一稿。"""
    for attempt in range(1, config.DRAFT_ATTEMPTS + 1):
        draft_id = write(conn, job_id, question, attempt=attempt, max_chars=max_chars)
        if verify(conn, draft_id):
            break
    return draft_id
