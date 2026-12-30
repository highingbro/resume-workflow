"""把只存在云端、丢了就没有的内容备份到本机：答案库、标注和经历库。

岗位和 JD 可以重新抓，这三样是我自己写的、标的，云端的免费数据库里只有一份。
打开界面或启动 worker 时，离上次备份满一周就自动存一份到 local/backup/data/，也可以手动运行：
    python -m workflow.tools.backup
"""

from __future__ import annotations

import json
import os
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

from workflow import config, db

KEEP = 8                         # 只留最近几份
EVERY_DAYS = 7
# 向量可以重算，不存；标注带上岗位的链接，换了数据库也能对上
_QUERIES = {
    "answers": "select question_text, question_norm, category, answer_text, scope, company_norm, source, citations, use_count, created_at, updated_at "
               "from answers order by id",
    "labels": "select j.url, j.company, j.title, l.label, l.features, l.sample_reason, l.labeled_at from labels l join jobs j on j.id = l.job_id "
              "order by l.labeled_at",
    "experience_items": "select id, kind, title, org, period, statement, skills from experience_items order by id",
}


def folder() -> Path:
    return config.LOCAL_DIR / "backup" / "data"


def save(conn: psycopg.Connection) -> Path:
    cursor = conn.cursor(row_factory=dict_row)
    data = {name: cursor.execute(query).fetchall() for name, query in _QUERIES.items()}
    folder().mkdir(parents=True, exist_ok=True)
    path = folder() / f"{date.today():%Y-%m-%d}.json"
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    for old in sorted(folder().glob("????-??-??.json"))[:-KEEP]:
        old.unlink()
    return path


def weekly(conn: psycopg.Connection) -> Path | None:
    """离上次备份不到一周就不做，返回 None。写不了文件也不影响使用。"""
    last = max((datetime.strptime(p.stem, "%Y-%m-%d").date() for p in folder().glob("????-??-??.json")), default=None)
    if last and date.today() - last < timedelta(days=EVERY_DAYS):
        return None
    try:
        return save(conn)
    except OSError:
        return None


def main() -> int:
    from dotenv import load_dotenv

    load_dotenv(config.BASE_DIR / ".env")
    if not os.environ.get("DATABASE_URL"):
        print("没有设置 DATABASE_URL")
        return 1
    with db.connect(autocommit=True) as conn:
        path = save(conn)
    counts = {name: len(rows) for name, rows in json.loads(path.read_text(encoding="utf-8")).items()}
    print(f"已备份到 {path}：{counts}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
