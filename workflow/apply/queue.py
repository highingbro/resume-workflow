"""界面对申请的全部读写（§9、§12）。界面只改 apply_runs，流程由 worker 恢复；两边不直接通信。

resume_value 会被 LangGraph 存进云端，所以只放非敏感文字和引用：敏感回答先写进本机 profile.yaml，这里只传预设键。
"""

from __future__ import annotations

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from workflow import config
from workflow.apply import answers, drafting
from workflow.apply.profile import Profile

HEARTBEAT_KEY = "worker_heartbeat"
RETRY_FILL = {"action": "retry_fill"}
ENDED = ("submitted", "abandoned", "blocked", "closed", "rejected")      # 出错的（failed）要我处理，单独列出来

_RUNS = """
select r.id::text, r.job_id, r.status, r.attention, r.error, r.pending_questions, r.fill_started_at, r.user_marked_submitted_at, r.created_at,
  j.company, j.company_norm, j.title, j.url, j.platform, j.is_active
from apply_runs r join jobs j on j.id = r.job_id
"""


def online(conn: psycopg.Connection) -> bool:
    row = conn.execute("select now() - updated_at < make_interval(secs => %s) from settings where key = %s",
                       (config.WORKER_OFFLINE_SECONDS, HEARTBEAT_KEY)).fetchone()
    return bool(row and row[0])


def counts(conn: psycopg.Connection) -> dict[str, int]:
    return dict(conn.execute("select status, count(*) from apply_runs group by 1").fetchall())


def runs(conn: psycopg.Connection, *statuses: str) -> list[dict]:
    return conn.cursor(row_factory=dict_row).execute(_RUNS + " where r.status = any(%s) order by r.created_at", (list(statuses),)).fetchall()


def ended(conn: psycopg.Connection, limit: int = 10) -> list[dict]:
    return conn.cursor(row_factory=dict_row).execute(
        _RUNS + " where r.status = any(%s) order by coalesce(r.submitted_at, r.claimed_at, r.created_at) desc limit %s", (list(ENDED), limit)).fetchall()


# ---------- 审核 ----------

def load_state(conn: psycopg.Connection, run_id: str) -> dict:
    """流程暂停时存下的字段和填表计划。"""
    from langgraph.checkpoint.postgres import PostgresSaver      # 导入要一两秒，用到时才导入

    saved = PostgresSaver(conn).get_tuple({"configurable": {"thread_id": run_id}})
    return saved.checkpoint["channel_values"]


def rows(conn: psycopg.Connection, state: dict, profile: Profile) -> list[dict]:
    """审核页逐字段要显示的内容。profile.yaml 里的值由页面自己读，不放进来。

    kind：ref（个人资料或预设）、text（答案库里的回答）、draft（开放题）、empty（没有来源，会留空）。
    """
    result = []
    for f in state["fields"]:
        p = state["plan"][f["field_id"]]
        row = {**{k: f[k] for k in ("field_id", "label", "type", "required", "options", "multi", "max_chars")},
               "ref": p["value_ref"], "suggested": p["suggested"], "text": None, "draft": None}
        if p["answer_id"] is not None:
            row["text"] = answers.text(conn, p["answer_id"])
        if p["value_ref"]:
            row["kind"] = "ref"
        elif p["category"] == "open":
            row["kind"] = "draft"
            if p["draft_id"] is not None:
                row["draft"] = draft(conn, p["draft_id"])
                row["text"] = row["text"] or drafting.strip_citations(row["draft"]["text"])
        elif p["category"] == "known":
            row["kind"] = "text"
        elif p["category"] in ("basic", "sensitive") and f["type"] != "file":
            row["kind"] = "ref"
        else:
            row["kind"] = "empty"
        result.append(row)
    return result


def draft(conn: psycopg.Connection, draft_id: int) -> dict:
    return conn.cursor(row_factory=dict_row).execute(
        "select id, question, text, check_passed, coalesce(check_errors, '[]') as check_errors, "
        "coalesce(citations->'texts', '{}') as sources from drafts where id = %s", (draft_id,)).fetchone()


def open_review(conn: psycopg.Connection, run_id: str) -> None:
    """记下第一次打开的时间，到批准为止就是审核用时（§15）。"""
    conn.execute("update apply_runs set review_opened_at = coalesce(review_opened_at, now()) where id = %s::uuid", (run_id,))


def _send(conn: psycopg.Connection, run_id: str, expected: str, status: str, value: dict, extra: str = "") -> bool:
    """写 resume_value 并改状态。状态已经不是预期的（比如在另一个标签页点过了）就不写，返回 False。"""
    return conn.execute(f"update apply_runs set status = %s, resume_value = %s, attention = null{extra} where id = %s::uuid and status = %s",
                        (status, Jsonb(value), run_id, expected)).rowcount == 1


def approve(conn: psycopg.Connection, run_id: str, edits: dict[str, str], presets: dict[str, str | None]) -> bool:
    return _send(conn, run_id, "waiting_review", "reviewed", {"action": "approve", "edits": edits, "presets": presets}, ", approved_at = now()")


def abandon(conn: psycopg.Connection, run_id: str) -> bool:
    return _send(conn, run_id, "waiting_review", "reviewed", {"action": "abandon"})


def abandon_unanswered(conn: psycopg.Connection, run_id: str) -> bool:
    """看到问题就不想投了：流程停在提问处，没有别的事要做，直接结束。"""
    return conn.execute("update apply_runs set status = 'abandoned', pending_questions = null, attention = null "
                        "where id = %s::uuid and status = 'waiting_answer'", (run_id,)).rowcount == 1


def to_manual(conn: psycopg.Connection, run_id: str) -> None:
    """自动填表一直出错的，改成自己投。"""
    with conn.transaction():
        row = conn.execute("update apply_runs set status = 'abandoned' where id = %s::uuid and status = 'failed' returning job_id",
                           (run_id,)).fetchone()
        if row:
            conn.execute("update jobs set user_status = 'manual_todo', manual_reason = 'other' where id = %s", (row[0],))


def answer(conn: psycopg.Connection, run_id: str, replies: dict[str, dict]) -> bool:
    return _send(conn, run_id, "waiting_answer", "answered", replies)


# ---------- 提交前后 ----------

def mark_submitted(conn: psycopg.Connection, run_id: str) -> None:
    """正在填写时点「已提交」：worker 看到后结束等待。"""
    conn.execute("update apply_runs set user_marked_submitted_at = now() where id = %s::uuid and status = 'running'", (run_id,))


def confirm_submitted(conn: psycopg.Connection, run_id: str) -> bool:
    """worker 已经不在等了，我确认提交过：直接记为已提交，并交给 worker 登记到 tracker。"""
    done = conn.execute("update apply_runs set status = 'submitted', submitted_at = now(), user_marked_submitted_at = now(), tracker_sync = 'pending', "
                        "attention = null, error = null where id = %s::uuid and status in ('interrupted', 'waiting_review')", (run_id,)).rowcount == 1
    if done:
        plan = load_state(conn, run_id).get("plan") or {}
        answers.mark_used(conn, [p["answer_id"] for p in plan.values() if p["answer_id"] is not None])
    return done


def retry_fill(conn: psycopg.Connection, run_id: str) -> bool:
    return _send(conn, run_id, "interrupted", "reviewed", RETRY_FILL, ", error = null")


def requeue(conn: psycopg.Connection, run_id: str) -> bool:
    """出错或放弃的重新排队，从头再来。同一岗位已经有别的申请在进行就不行。"""
    try:
        return conn.execute("update apply_runs set status = 'queued', error = null, attention = null, resume_value = null "
                            "where id = %s::uuid and status in ('failed', 'abandoned')", (run_id,)).rowcount == 1
    except psycopg.errors.UniqueViolation:
        return False


# ---------- 登记失败的 ----------

def unregistered(conn: psycopg.Connection) -> list[dict]:
    return conn.cursor(row_factory=dict_row).execute(
        "select 'run' as kind, r.id::text as key, j.company, j.title from apply_runs r join jobs j on j.id = r.job_id where r.tracker_sync = 'failed' "
        "union all select 'job', id::text, company, title from jobs where tracker_sync = 'failed' order by company, title").fetchall()


def retry_register(conn: psycopg.Connection, kind: str, key: str) -> None:
    if kind == "run":
        conn.execute("update apply_runs set tracker_sync = 'pending' where id = %s::uuid and tracker_sync = 'failed'", (key,))
    else:
        conn.execute("update jobs set tracker_sync = 'pending' where id = %s and tracker_sync = 'failed'", (key,))
