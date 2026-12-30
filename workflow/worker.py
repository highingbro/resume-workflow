"""本机 worker（§9）：处理申请队列、登记任务和手动岗位的草稿。和界面只通过数据库通信。

    python -m workflow.worker

启动时先处理上次中断的申请，并在后台补抓一轮 JD；之后循环：登记 → 认领一份申请 → 没有申请时给手动岗位写通用草稿。
一次只处理一份申请、只开一个申请页。按 Ctrl+C 停止；填表填到一半停掉的，下次启动后界面会问你有没有点过提交。
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from datetime import datetime

from dotenv import load_dotenv

from workflow import config

load_dotenv(config.BASE_DIR / ".env")                       # 要在导入 langgraph 之前

import psycopg  # noqa: E402
from langgraph.checkpoint.postgres import PostgresSaver  # noqa: E402
from langgraph.types import Command  # noqa: E402
from psycopg.rows import dict_row  # noqa: E402
from psycopg.types.json import Jsonb  # noqa: E402

from workflow import db, tracker_bridge  # noqa: E402
from workflow.apply import archive, drafting  # noqa: E402
from workflow.apply.graph import build  # noqa: E402
from workflow.apply.nodes import FILLERS, Nodes, SubmissionUnclear, initial_state  # noqa: E402
from workflow.apply.profile import ProfileError  # noqa: E402
from workflow.apply.queue import HEARTBEAT_KEY, RETRY_FILL  # noqa: E402
from workflow.llm import client, usage  # noqa: E402
from workflow.tools import backup  # noqa: E402

LOCK_KEY = 7_201_608                    # 只允许一个 worker：两个会同时打开申请页

# 认领并清空 resume_value：不清空的话，旧值会被下一个 interrupt 当成返回值（审查意见 E1）
_CLAIM = """
with c as (
  select r.id, r.status, r.resume_value from apply_runs r join jobs j on j.id = r.job_id
  where r.status in ('queued', 'answered', 'reviewed') and j.platform = any(%s)
  order by r.created_at limit 1
  for update of r skip locked
)
update apply_runs a set status = 'running', resume_value = null, claimed_at = now()
from c where a.id = c.id
returning a.id::text, a.job_id, c.status, c.resume_value
"""

# 流程结束时的状态 → apply_runs.status。tracker 里已经有的不算这次提交的
_FINAL = {"submitted": "submitted", "abandoned": "abandoned", "blocked": "blocked", "closed": "closed", "rejected": "rejected",
          "already_applied": "abandoned"}


def say(text: str) -> None:
    print(f"[{datetime.now():%H:%M:%S}] {text}", flush=True)


# ---------- 心跳 ----------

def beat(conn: psycopg.Connection) -> None:
    conn.execute("insert into settings (key, value, updated_at) values (%s, 'true', now()) "
                 "on conflict (key) do update set updated_at = now()", (HEARTBEAT_KEY,))


def _keep_beating(stop: threading.Event) -> None:
    """单独的线程和连接：等我点提交可能要半小时，这期间主循环停在 fill 里。"""
    conn = None
    while not stop.is_set():
        try:
            conn = conn or db.connect(autocommit=True)
            beat(conn)
        except psycopg.Error:
            conn = None
        stop.wait(config.WORKER_OFFLINE_SECONDS / 3)


# ---------- 申请 ----------

def thread(run_id: str) -> dict:
    return {"configurable": {"thread_id": run_id}}


def questions(state: dict) -> list[dict]:
    """「待回答问题」页要显示的内容。private 的回答由界面写进本机 profile.yaml，不经过数据库。"""
    by_id = {f["field_id"]: f for f in state["fields"]}
    return [{"field_id": i, "label": by_id[i]["label"], "type": by_id[i]["type"], "options": by_id[i]["options"], "multi": by_id[i]["multi"],
             "private": state["plan"][i]["category"] in ("basic", "sensitive")} for i in state["pending"]]


def write_back(conn: psycopg.Connection, run_id: str, result: dict) -> str:
    """把流程停下的位置写进 apply_runs，返回新状态。"""
    if waiting := result.get("__interrupt__"):
        asked = waiting[0].value["type"] == "ask_user"
        status = "waiting_answer" if asked else "waiting_review"
        note = result.get("error") if result.get("fill_outcome") == "not_submitted" else None
        conn.execute("update apply_runs set status = %s, pending_questions = %s, attention = %s, error = null where id = %s::uuid",
                     (status, Jsonb(questions(result)) if asked else None, f"上次没有提交：{note}" if note else None, run_id))
        return status
    status = _FINAL[result["status"]]
    error = "tracker 里已经有这份投递" if result["status"] == "already_applied" else result.get("error")
    conn.execute("update apply_runs set status = %(s)s, error = %(e)s, attention = null, pending_questions = null, "
                 "submitted_at = case when %(s)s = 'submitted' then now() end, "
                 "tracker_sync = case when %(s)s = 'submitted' then 'pending' end where id = %(id)s::uuid",
                 {"s": status, "e": error, "id": run_id})
    return status


def fail(conn: psycopg.Connection, graph, run_id: str, exc: Exception) -> None:
    """没料到的错误：只记类型和自己抛的说明，不记可能带有个人资料的原文。

    停在 fill 的当作中断处理：可能已经提交了，要先问我，不能直接重新排队。
    """
    status = "interrupted" if "fill" in graph.get_state(thread(run_id)).next else "failed"
    detail = str(exc) if isinstance(exc, (tracker_bridge.TrackerUnavailable, RuntimeError)) and len(str(exc)) < 200 else ""
    conn.execute("update apply_runs set status = %s, attention = %s, error = %s where id = %s::uuid",
                 (status, detail if isinstance(exc, SubmissionUnclear) else None,
                  f"{type(exc).__name__}：{detail}" if detail else type(exc).__name__, run_id))


def step(conn: psycopg.Connection, graph) -> bool:
    """处理一份申请，直到它停下来等我或者结束。没有可处理的返回 False。"""
    claimed = conn.execute(_CLAIM, (list(FILLERS),)).fetchone()
    if claimed is None:
        return False
    run_id, job_id, previous, resume_value = claimed
    platform, url, name = conn.execute("select platform, url, company || ' - ' || title from jobs where id = %s",
                                       (job_id,)).fetchone()
    say(f"处理：{name}")
    if previous == "queued":
        payload = initial_state(run_id, job_id, platform, url)
    elif resume_value == RETRY_FILL:
        payload = None                                       # 重跑中断的 fill
    else:
        payload = Command(resume=resume_value)
    _run(conn, graph, run_id, payload)
    return True


def _run(conn: psycopg.Connection, graph, run_id: str, payload) -> None:
    try:
        status = write_back(conn, run_id, graph.invoke(payload, thread(run_id)))
    except Exception as exc:  # noqa: BLE001  一份申请出错不能让 worker 停掉
        fail(conn, graph, run_id, exc)
        say(f"  出错：{type(exc).__name__}")
        return
    say({"waiting_answer": "  有问题要你回答，请看「待回答问题」页", "waiting_review": "  等你审核，请看「审核队列」页"}.get(status, f"  结束：{status}"))


def recover(conn: psycopg.Connection, graph) -> None:
    """上次崩溃留下的 running。停在 fill 的不能自动重跑（可能已经提交了），先查 tracker，再由界面问我；其他节点不碰表单，直接重跑。"""
    for run_id, job_id in conn.execute("select id::text, job_id from apply_runs where status = 'running' order by created_at").fetchall():
        snapshot = graph.get_state(thread(run_id))
        if not snapshot.values:                              # 还没开始就停了
            conn.execute("update apply_runs set status = 'queued' where id = %s::uuid", (run_id,))
        elif "fill" in snapshot.next:
            url, company, title = conn.execute("select url, company, title from jobs where id = %s", (job_id,)).fetchone()
            try:
                registered = tracker_bridge.Applied.load(config.TRACKER_DB_PATH).has(url, company, title)
            except tracker_bridge.TrackerUnavailable:
                registered = False                           # 读不到就查不了，照样问我点过没有，不能让 worker 启动不了
            if registered:
                write_back(conn, run_id, {**snapshot.values, "status": "submitted"})
            else:
                conn.execute("update apply_runs set status = 'interrupted', attention = null where id = %s::uuid", (run_id,))
        elif snapshot.next:
            _run(conn, graph, run_id, None)
        else:                                                # 流程走完了，只是没来得及写回
            write_back(conn, run_id, snapshot.values)


# ---------- 登记到 tracker（§5）----------

_TO_REGISTER = """
select 'run', r.id::text, j.url, j.company, j.title, j.locations, coalesce(r.submitted_at, now())
from apply_runs r join jobs j on j.id = r.job_id where r.tracker_sync = 'pending'
union all
select 'job', j.id::text, j.url, j.company, j.title, j.locations, coalesce(j.applied_at, now())
from jobs j where j.tracker_sync = 'pending'
"""


def sync_tracker(conn: psycopg.Connection, graph) -> None:
    """登记到 tracker。自动填表的先在本机存一份交了什么：不管是看到确认页，还是我在界面上确认的，都会经过这里。"""
    for kind, key, url, company, title, locations, at in conn.execute(_TO_REGISTER).fetchall():
        if kind == "run":
            try:
                archive.save(conn, key, graph.get_state(thread(key)).values)
            except (OSError, ProfileError) as exc:
                say(f"没能存下提交的内容：{company} - {title}（{type(exc).__name__}）")
        try:
            result = tracker_bridge.register(url, company, title, "; ".join(locations[:3]) or "Unknown", at.astimezone().date())
        except tracker_bridge.TrackerUnavailable:
            continue                                         # tracker 正在写或路径不对，下次再试
        if result == "retry":
            continue
        table, cast = ("apply_runs", "uuid") if kind == "run" else ("jobs", "bigint")
        conn.execute(f"update {table} set tracker_sync = %s where id = %s::{cast}", (result, key))
        say(f"登记到 tracker：{company} - {title}　{'成功' if result == 'done' else '失败，详情见 local/tracker_sync.log'}")


# ---------- 手动岗位的通用草稿（场景 3）----------

_NEEDS_DRAFTS = """
select j.id, j.company || ' - ' || j.title from jobs j
where j.user_status = 'manual_todo' and j.is_active and j.jd_hash is not null and not exists (select 1 from drafts d where d.job_id = j.id and d.run_id is null)
order by j.score desc nulls last limit 1
"""


def draft_manual(conn: psycopg.Connection) -> bool:
    """给一个手动投递的岗位写通用开放题的草稿。没有要写的，或者 LLM 用不了，返回 False。"""
    row = conn.execute(_NEEDS_DRAFTS).fetchone()
    if row is None or not (os.environ.get("DASHSCOPE_API_KEY") and config.LLM_MODEL):
        return False
    try:
        for question in drafting.GENERIC_QUESTIONS:
            drafting.write_checked(conn, row[0], question)
    except (usage.QuotaExhausted, client.LLMCallError) as exc:
        say(f"没能写草稿（{type(exc).__name__}）")
        return False
    say(f"写好通用草稿：{row[1]}")
    return True


# ---------- 主循环 ----------

def main() -> int:
    if not os.environ.get("DATABASE_URL"):
        print("没有设置 DATABASE_URL")
        return 1
    stop = threading.Event()
    # 等我点提交时，存流程状态的连接可能半小时不用，要靠 keepalive 保持
    with db.connect(autocommit=True, keepalives_idle=30) as conn, db.connect(autocommit=True, row_factory=dict_row, keepalives_idle=30) as saved:
        if not conn.execute("select pg_try_advisory_lock(%s)", (LOCK_KEY,)).fetchone()[0]:
            print("已经有一个 worker 在运行")
            return 1
        beat(conn)
        beating = threading.Thread(target=_keep_beating, args=(stop,), daemon=True)
        beating.start()
        graph = build(Nodes(conn), PostgresSaver(saved))
        with open(config.LOCAL_DIR / "fetch_pending_worker.log", "w", encoding="utf-8") as log:      # 界面启动的写另一个文件
            subprocess.Popen([sys.executable, "-m", "workflow.fetch_pending"], cwd=config.BASE_DIR, stdout=log, stderr=subprocess.STDOUT)
        if path := backup.weekly(conn):
            say(f"已把答案库、标注和经历库备份到 {path}")
        say("worker 已启动，按 Ctrl+C 停止")
        try:
            recover(conn, graph)
            drafts_from = 0.0
            while True:
                sync_tracker(conn, graph)
                if step(conn, graph):
                    continue
                if time.monotonic() >= drafts_from:
                    if draft_manual(conn):
                        continue
                    drafts_from = time.monotonic() + 600     # 没有要写的或额度用完：十分钟后再看
                time.sleep(config.POLL_SECONDS)
        except KeyboardInterrupt:
            say("worker 已停止")
        except psycopg.OperationalError as exc:              # 处理到一半的申请留在 running，下次启动时由 recover 接着做
            say(f"数据库连接断了（{type(exc).__name__}），请重新启动 worker")
            return 1
        finally:
            stop.set()
            beating.join(timeout=5)                          # 等它停下再删，不然它可能刚好又写一次，界面还以为在运行
            if not conn.broken:
                conn.execute("delete from settings where key = %s", (HEARTBEAT_KEY,))
    return 0


if __name__ == "__main__":
    sys.exit(main())
