"""求职条件（§7、§8）：学期、地点、毕业时间。

不写在公开代码里：存在 settings 表的 job_criteria，本机从 local/job_criteria.yaml 写入，discover 运行时读取。

用法（本机）：python -m workflow.settings push   把 local/job_criteria.yaml 写进 settings 表
"""

from __future__ import annotations

import sys
from pathlib import Path

import psycopg
import yaml
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict

from workflow import config

CRITERIA_KEY = "job_criteria"
CRITERIA_PATH = config.LOCAL_DIR / "job_criteria.yaml"


class JobCriteria(BaseModel):
    model_config = ConfigDict(extra="forbid")

    terms_any: list[str]            # 这些学期在任何地点都保留，如 Summer 2027
    terms_remote_only: list[str]    # 这些学期只保留 remote
    graduation: str                 # 毕业年月 YYYY-MM，硬条件里比较「要求的毕业时间」用
    us_only: bool = True            # 只保留美国境内（含 remote）的岗位


def load(conn: psycopg.Connection) -> JobCriteria:
    row = conn.execute("select value from settings where key = %s", (CRITERIA_KEY,)).fetchone()
    if row is None:
        raise RuntimeError("settings 表里没有 job_criteria，先在本机运行 python -m workflow.settings push")
    return JobCriteria.model_validate(row[0])


def push(conn: psycopg.Connection, criteria: JobCriteria) -> None:
    conn.execute(
        "insert into settings (key, value) values (%s, %s) "
        "on conflict (key) do update set value = excluded.value, updated_at = now()",
        (CRITERIA_KEY, Jsonb(criteria.model_dump())))


def main(argv: list[str]) -> int:
    from dotenv import load_dotenv

    from workflow import db

    if argv[1:] != ["push"]:
        print(__doc__)
        return 1
    load_dotenv(config.BASE_DIR / ".env")
    criteria = JobCriteria.model_validate(yaml.safe_load(Path(CRITERIA_PATH).read_text(encoding="utf-8")))
    with db.connect() as conn:
        push(conn, criteria)
    print("已写入 settings.job_criteria")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
