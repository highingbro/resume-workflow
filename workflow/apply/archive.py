"""提交之后在本机存一份当时交了什么（local/submitted/），面试前可以翻出来看。

云端没有这些内容：个人资料和预设只有引用，答案库里的文字以后会改。文件里全是个人资料，只存本机，不上传。
"""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

from workflow import config
from workflow.apply import answers
from workflow.apply.profile import Profile
from workflow.jd.clean import rule_text

_RUN = """
select r.submitted_at, r.review_result, j.company, j.title, j.url, d.sections, d.cleaned_text
from apply_runs r join jobs j on j.id = r.job_id left join jd_documents d on d.jd_hash = j.jd_hash where r.id = %s::uuid
"""


def folder() -> Path:
    return config.LOCAL_DIR / "submitted"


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
    name = re.sub(r"[^\w-]+", "-", f"{run['company']}_{run['title']}").strip("-")[:80]
    path = folder() / f"{at:%Y-%m-%d}_{name}_{run_id[:8]}.md"
    folder().mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8")
    return path
