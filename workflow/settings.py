"""求职条件（§7、§8）：学期、地点、毕业时间、岗位方向的偏好。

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
from workflow.extract import rules

CRITERIA_KEY = "job_criteria"
DIRECTIONS_KEY = "direction_weights"
SCOPE_KEY = "ranking_scope"
# 排名页看哪些平台的岗位，由界面切换。LLM 也只细看这个范围里的，额度不花在不看的岗位上。None 是全部
SCOPES: dict[str, tuple[str, ...] | None] = {"all": None, "auto": ("greenhouse", "ashby"), "assisted": ("greenhouse", "ashby", "workday")}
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


def load_directions(conn: psycopg.Connection) -> dict[str, float]:
    """岗位方向的权重，如 {"AI Engineering": 1, "Machine Learning": 0.7}。没设置就是空的，不影响排名。

    单独存一行，不放进 JobCriteria：它只影响排名，改了不用对全部 JD 重查硬条件；
    而且 JobCriteria 不接受多余的字段，放进去的话，云端还没更新的旧代码会读不了求职条件。
    """
    row = conn.execute("select value from settings where key = %s", (DIRECTIONS_KEY,)).fetchone()
    return row[0] if row else {}


def load_scope(conn: psycopg.Connection) -> str:
    row = conn.execute("select value from settings where key = %s", (SCOPE_KEY,)).fetchone()
    return row[0] if row and row[0] in SCOPES else "all"


def save_scope(conn: psycopg.Connection, scope: str) -> None:
    if scope not in SCOPES:
        raise ValueError(f"没有这个范围：{scope}")
    conn.execute(
        "insert into settings (key, value) values (%s, %s) "
        "on conflict (key) do update set value = excluded.value, updated_at = now()", (SCOPE_KEY, Jsonb(scope)))


def push_directions(conn: psycopg.Connection, weights: dict[str, float]) -> None:
    known = rules.load_taxonomy().directions
    for name, value in weights.items():
        if name not in known:
            raise ValueError(f"没有「{name}」这个方向，只能用：{'、'.join(known)}")
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value <= 1:
            raise ValueError(f"「{name}」的权重要在 0 到 1 之间")
    conn.execute(
        "insert into settings (key, value) values (%s, %s) "
        "on conflict (key) do update set value = excluded.value, updated_at = now()", (DIRECTIONS_KEY, Jsonb(weights)))


def main(argv: list[str]) -> int:
    from dotenv import load_dotenv

    from workflow import db

    if argv[1:] != ["push"]:
        print(__doc__)
        return 1
    load_dotenv(config.BASE_DIR / ".env")
    data = yaml.safe_load(Path(CRITERIA_PATH).read_text(encoding="utf-8"))
    weights = data.pop(DIRECTIONS_KEY, None) or {}
    criteria = JobCriteria.model_validate(data)
    with db.connect() as conn:
        push(conn, criteria)
        push_directions(conn, weights)
    print("已写入求职条件和方向权重")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
