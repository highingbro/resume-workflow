"""在本机存一份当时交了什么（local/submitted/），面试前可以翻出来看。

自动申请在提交之后存；Workday 在每次「填这一页」和最后的 Review 页存，一页一页攒起来。

云端没有这些内容：个人资料和预设只有引用，答案库里的文字以后会改。文件里全是个人资料，只存本机，不上传。
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

from workflow import config
from workflow.apply import answers
from workflow.apply.profile import Profile
from workflow.jd.clean import rule_text
from workflow.sources.base import external_id

_RUN = """
select r.submitted_at, r.review_result, j.company, j.title, j.url, d.sections, d.cleaned_text
from apply_runs r join jobs j on j.id = r.job_id left join jd_documents d on d.jd_hash = j.jd_hash where r.id = %s::uuid
"""


def folder() -> Path:
    return config.LOCAL_DIR / "submitted"


def _name(company: str, title: str) -> str:
    return re.sub(r"[^\w-]+", "-", f"{company}_{title}").strip("-")[:80]


def values(conn: psycopg.Connection, plan: dict[str, dict]) -> dict[str, str]:
    """每个字段要填的真实值：个人资料和预设从本机读，其他从答案库读。用完即弃，不进流程状态。"""
    profile = Profile.load()
    found = {field_id: profile.value(p["value_ref"]) if p["value_ref"] else answers.text(conn, p["answer_id"]) if p["answer_id"] is not None else None
             for field_id, p in plan.items()}
    return {field_id: value for field_id, value in found.items() if value}


def save(conn: psycopg.Connection, run_id: str, state: dict) -> Path:
    """存成一个 Markdown 文件。已经存过就不再写：登记到 tracker 可能要重试几次。"""
    if existing := next(folder().glob(f"*_{run_id[:8]}.md"), None):
        return existing
    run = conn.cursor(row_factory=dict_row).execute(_RUN, (run_id,)).fetchone()
    at = (run["submitted_at"] or datetime.now().astimezone()).astimezone()
    filled = {k: v["filled"] for k, v in ((run["review_result"] or {}).get("fields") or {}).items()}
    given = values(conn, state.get("plan") or {})
    lines = [f"# {run['company']} - {run['title']}", "", f"- 提交时间：{at:%Y-%m-%d %H:%M}", f"- 链接：{run['url']}", "",
             "下面是程序填进去的内容。在浏览器里改过或补上的，这里看不到。", "", "## 填写的内容", ""]
    for f in state.get("fields") or []:
        value = given.get(f["field_id"])
        lines += [f"**{f['label']}**", "", value if value and filled.get(f["field_id"]) else "（程序没有填）", ""]
    lines += ["## 职位描述", "", rule_text(run["sections"]) if run["sections"] else run["cleaned_text"] or "（没有）", ""]
    path = folder() / f"{at:%Y-%m-%d}_{_name(run['company'], run['title'])}_{run_id[:8]}.md"
    folder().mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


# ---------- Workday：一页一页存 ----------

def jd_text(conn: psycopg.Connection, job_id: int | None) -> str | None:
    row = conn.execute("select d.sections, d.cleaned_text from jobs j join jd_documents d on d.jd_hash = j.jd_hash where j.id = %s", (job_id,)).fetchone()
    return (rule_text(row[0]) if row[0] else row[1]) if row else None


def save_page(url: str, job: dict, step: str, items: list[tuple[str, str]], jd: str | None) -> Path:
    """存这一页的内容，重复存的以最后一次为准。各页先攒在一个 JSON 里，再写成一个 Markdown。"""
    key = re.sub(r"[^\w-]+", "-", external_id(url) or "workday")
    store = config.LOCAL_DIR / "workday" / "filled" / f"{key}.json"
    kept = json.loads(store.read_text(encoding="utf-8")) if store.exists() else {"date": f"{datetime.now():%Y-%m-%d}", "steps": {}, "jd": None}
    step = re.sub(r"^\s*(current|completed)?\s*step \d+ of \d+\s*", "", step, flags=re.I).strip() or "其他"
    kept["steps"][step] = items
    kept["jd"] = jd or kept["jd"]
    store.parent.mkdir(parents=True, exist_ok=True)
    store.write_text(json.dumps(kept, ensure_ascii=False, indent=1), encoding="utf-8")

    lines = [f"# {job['company']} - {job['title']}", "", f"- 填写日期：{kept['date']}", f"- 链接：{url}", "",
             "Review 页是提交前的最终内容；没有存 Review 的，看下面各页，之后在浏览器里改过的看不到。", ""]
    for name, given in sorted(kept["steps"].items(), key=lambda pair: pair[0] != "Review"):
        lines += [f"## {name}", ""]
        for label, value in given:
            lines += [f"**{label}**", "", value or "（空）", ""] if label else [value, ""]
    lines += ["## 职位描述", "", kept["jd"] or "（没有）", ""]
    folder().mkdir(parents=True, exist_ok=True)
    path = next(folder().glob(f"*_{key}.md"), folder() / f"{kept['date']}_{_name(job['company'], job['title'])}_{key}.md")
    path.write_text("\n".join(lines), encoding="utf-8")
    return path
