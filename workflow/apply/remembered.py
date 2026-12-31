"""我在 Workday 页面上自己填的回答，点「记住这一页」记下来，下次遇到同样的题直接填（§20 第 3 阶段）。

存在本机 profile.yaml 末尾的 remembered 一段，带着题目原文，可以直接改、删；不进云端，也不给 LLM。
填的时候一律标成要我核对：同一道题，换一家公司答案可能就不一样。
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

import yaml

from workflow import config
from workflow.apply import answers, classify
from workflow.apply.profile import Profile, ProfileError
from workflow.rag import embed

_HEADER = "# 在 Workday 页面上点「记住这一页」记下的回答。可以改，也可以整条删掉。只存在本机。"
# 「我明白、我同意、我保证」：每次都要我自己看过再选
_PLEDGE = re.compile(r"^(by (clicking|checking|selecting|submitting|signing)\b|(yes, )?i\b.{0,60}\b(understand|agree|acknowledge|certify|consent|attest|confirm|"
                     r"authori[sz]e|affirm|declare|have read)\b)", re.I)
# 按资料推断的几项（questions._derived），每家公司、每一天都不一样
_NOT_KEPT = ("candidateIsPreviousWorker", "hispanicOrLatino", "dateSignedOn")
_MAX_CHARS = 300                                 # 再长的是专门写的文章，不是能重复用的回答


def load(profile: Profile) -> list[dict]:
    """每条有 question、answer、company，敏感的带 private: true。手改坏了的跳过。"""
    items = profile.data.get("remembered")
    return [i for i in items if isinstance(i, dict) and i.get("question") and i.get("answer")] if isinstance(items, list) else []


def _key(item: dict) -> str:
    return classify.question_norm(str(item["question"]), str(item.get("company") or ""))


def exact(items: list[dict], label: str, company: str) -> str | None:
    wanted = classify.question_norm(label, company)
    return next((str(i["answer"]) for i in items if _key(i) == wanted), None)


def similar(items: list[dict], labels: list[str], company: str) -> list[str | None]:
    """每道题最像的那条回答，不够像就是 None。在本机算，不联网。个人情况的不按相似来套：「已满 18 岁」和「未满 18 岁」也很像。"""
    items = [i for i in items if not i.get("private") and classify.FOLLOWS not in i["question"]]
    if not items or not labels:
        return [None] * len(labels)
    vectors = embed.embed([classify.question_norm(label, company) for label in labels] + [_key(i) for i in items])
    scores = vectors[:len(labels)] @ vectors[len(labels):].T
    return [str(items[int(row.argmax())]["answer"]) if row.max() >= config.ANSWER_SIMILARITY and classify.FOLLOWS not in label else None
            for label, row in zip(labels, scores)]


def why_not(field: dict, value: str, company: str, profile: Profile) -> str | None:
    """不该记的原因；None 是可以记。"""
    label, name = field["label"], field["field_id"].split("--")[-1]
    question = label.rsplit(classify.FOLLOWS, 1)[-1]
    category, ref = classify.by_rule(label, field["type"], company) or (None, None)
    if name in _NOT_KEPT or field["type"] == "date" or (ref and profile.value(ref)):
        return "资料里有"
    if _PLEDGE.search(question):
        return "要你自己确认"
    if category == "open" or classify.OPEN.search(question) or len(value) > _MAX_CHARS:
        return "开放题"
    # 提到这家公司、这个岗位的，别家不能用
    named = classify.COMPANY in classify.question_norm(label, company)
    return "只适合这家公司" if named or answers.scope_of(question, company) == "company" else None


def save(fields: list[dict], values: dict[str, str], company: str, path: Path | None = None) -> tuple[list[str], dict[str, str]]:
    """记下这一页我填的。返回（记住的题目，{没记的题目: 原因}）。同一道题以最后一次为准。"""
    path = path or config.PROFILE_PATH
    profile = Profile.load(path)
    items, kept, skipped = load(profile), [], {}
    for f in fields:
        value = values.get(f["field_id"], "").strip()
        if not value:
            continue
        if reason := why_not(f, value, company, profile):
            skipped[f["label"]] = reason
            continue
        item = {"question": f["label"], "answer": value, "company": company}
        rule = classify.by_rule(f["label"], f["type"], company)
        if rule and rule[0] in ("basic", "sensitive"):
            item["private"] = True
        items = [i for i in items if _key(i) != _key(item)] + [item]
        kept.append(f["label"])
    if kept:
        _write(path, items)
    return kept, skipped


def _write(path: Path, items: list[dict]) -> None:
    """只换 remembered 那一段，其他内容和注释一个字不动。写之前先解析一遍确认。"""
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    block = yaml.safe_dump({"remembered": items}, allow_unicode=True, sort_keys=False, width=10_000).splitlines()
    at = next((i for i, line in enumerate(lines) if re.match(r"[\"']?remembered[\"']?\s*:", line)), None)
    if at is None:
        lines += ["", _HEADER, *block]
    else:
        end = next((i for i in range(at + 1, len(lines)) if re.match(r"[^\s#-]", lines[i])), len(lines))
        while end > at + 1 and (not lines[end - 1].strip() or lines[end - 1].startswith("#")):
            end -= 1                             # 下一段前面的空行和注释是下一段的
        lines[at:end] = block
    result = "\n".join(lines) + "\n"
    expected = {**yaml.safe_load(text), "remembered": items}
    try:
        after = yaml.safe_load(result)
    except yaml.YAMLError:
        after = None
    if json.dumps(after, sort_keys=True, default=str) != json.dumps(expected, sort_keys=True, default=str):
        raise ProfileError("没有写入：改完之后其他内容会变，请手动编辑 profile.yaml")
    temporary = path.with_suffix(".tmp")
    temporary.write_text(result, encoding="utf-8")
    os.replace(temporary, path)
