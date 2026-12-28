"""我对岗位的处理（§8、§12）：要投、不投、撤销、手动投完；以及手动投递计时。

点「要投」「不投」同时是一条标注，存下当时的特征快照：以后特征算法改了，也能复现当时的训练数据。
「资格不符」是 JD 写明我不能投（比如只收本科生），不代表不喜欢：记成不投，但标上 ineligible，不用来训练。
Greenhouse 和 Ashby 的「要投」进自动申请队列；其他平台进手动投递清单（Lever 提交有 hCaptcha，也走手动）。
"""

from __future__ import annotations

import csv
from datetime import datetime
from pathlib import Path

import psycopg

from workflow import config

AUTOMATED = ("greenhouse", "ashby")
TIMING_PATH = config.LOCAL_DIR / "manual_timing.csv"
_TIMING_FIELDS = ("job_id", "company", "title", "platform", "started", "finished", "minutes")


def decide(conn: psycopg.Connection, job_id: int, label: str, sample: str = "top", ineligible: bool = False) -> None:
    """label 是 apply 或 skip，sample 是 top（排名页）或 random（标注页）。重复点、点完再改都可以，以最后一次为准。"""
    with conn.transaction():
        platform = conn.execute("select platform from jobs where id = %s for update", (job_id,)).fetchone()[0]
        conn.execute(
            "insert into labels (job_id, label, features, sample_reason) "
            "select id, %s, coalesce(features, '{}'::jsonb) || jsonb_build_object('score', score, 'rough_score', rough_score, "
            "'ineligible', %s::boolean), %s from jobs where id = %s "
            "on conflict (job_id) do update set label = excluded.label, features = excluded.features, labeled_at = now()",
            (label, ineligible, sample, job_id))
        status, reason = "skip", None
        if label == "apply" and platform in AUTOMATED:
            status = "apply"
            conn.execute("insert into apply_runs (job_id) values (%s) on conflict do nothing", (job_id,))
        elif label == "apply":
            status, reason = "manual_todo", "workday" if platform == "workday" else "other"
        if status != "apply":
            _drop_queued(conn, job_id)
        conn.execute("update jobs set user_status = %s, manual_reason = %s where id = %s", (status, reason, job_id))


def undo(conn: psycopg.Connection, job_id: int) -> bool:
    """回到没标注的状态。申请已经开始处理或已经投完的不能撤销，返回 False。"""
    with conn.transaction():
        started = conn.execute(
            "select user_status = 'manual_applied' or exists (select 1 from apply_runs where job_id = %(id)s "
            "and status not in ('queued', 'abandoned')) from jobs where id = %(id)s for update", {"id": job_id}).fetchone()[0]
        if started:
            return False
        _drop_queued(conn, job_id)
        conn.execute("delete from labels where job_id = %s", (job_id,))
        conn.execute("update jobs set user_status = 'none', manual_reason = null where id = %s", (job_id,))
    return True


def mark_applied(conn: psycopg.Connection, job_id: int) -> None:
    """手动投完了。tracker 的登记由 worker 做，这里只标成待登记。"""
    with conn.transaction():
        # 自动申请还在等我的也一起结束，不然审核队列里会留着一份已经投过的
        conn.execute("update apply_runs set status = 'abandoned', pending_questions = null where job_id = %s "
                     "and status in ('queued', 'waiting_answer', 'answered', 'waiting_review', 'reviewed')", (job_id,))
        conn.execute("update jobs set user_status = 'manual_applied', tracker_sync = 'pending', applied_at = now() "
                     "where id = %s", (job_id,))


def _drop_queued(conn: psycopg.Connection, job_id: int) -> None:
    conn.execute("update apply_runs set status = 'abandoned' where job_id = %s and status = 'queued'", (job_id,))


# ---------- 手动投递计时：和自动填表的耗时作对比（§15），只存本机 ----------

def _read_timing(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def _write_timing(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as f:          # 带 BOM，Excel 打开中文不乱码
        writer = csv.DictWriter(f, _TIMING_FIELDS)
        writer.writeheader()
        writer.writerows(rows)


def started_at(job_id: int, path: Path = TIMING_PATH) -> datetime | None:
    """正在计时的开始时间；没在计时就是 None。"""
    return next((datetime.fromisoformat(r["started"]) for r in _read_timing(path)
                 if r["job_id"] == str(job_id) and not r["finished"]), None)


def start_timing(job: dict, path: Path = TIMING_PATH) -> None:
    """重新点「开始投」就从现在重新计时。"""
    rows = [r for r in _read_timing(path) if r["job_id"] != str(job["id"]) or r["finished"]]
    rows.append({"job_id": job["id"], "company": job["company"], "title": job["title"], "platform": job["platform"],
                 "started": datetime.now().isoformat(timespec="seconds"), "finished": "", "minutes": ""})
    _write_timing(path, rows)


def finish_timing(job_id: int, path: Path = TIMING_PATH) -> float | None:
    """记下结束时间，返回用了几分钟；没点过「开始投」就返回 None。"""
    rows, now = _read_timing(path), datetime.now()
    for row in rows:
        if row["job_id"] == str(job_id) and not row["finished"]:
            minutes = round((now - datetime.fromisoformat(row["started"])).total_seconds() / 60, 1)
            row.update(finished=now.isoformat(timespec="seconds"), minutes=minutes)
            _write_timing(path, rows)
            return minutes
    return None
