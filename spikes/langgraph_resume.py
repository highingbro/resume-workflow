"""开工前验证第 2 项（§18）：LangGraph + Supabase session pooler 能否跨进程暂停与恢复；
checkpoint 里能否保证搜不到个人资料（§7、§9、审查意见 E1）。

用法：python -m spikes.langgraph_resume all
  all 依次用 4 个独立进程跑 start → answer → approve → scan，相当于每次暂停后关掉程序再重开。

只用虚构资料（local/spike_fake_profile.yaml，值都是一眼能认出的 canary 字符串）。
scan 另外拿真实 local/profile.yaml 的值去搜，只报告命中数，不打印任何值。
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from typing import TypedDict

import yaml
from dotenv import load_dotenv

load_dotenv()
os.environ.setdefault("LANGGRAPH_STRICT_MSGPACK", "true")  # 必须在导入 langgraph 之前，它在导入时读取

from langgraph.checkpoint.postgres import PostgresSaver  # noqa: E402
from langgraph.graph import END, START, StateGraph  # noqa: E402
from langgraph.types import Command, interrupt  # noqa: E402
from psycopg import Connection  # noqa: E402
from psycopg.rows import dict_row  # noqa: E402

from workflow import config  # noqa: E402

FAKE_PROFILE = config.LOCAL_DIR / "spike_fake_profile.yaml"
CANARY = {
    "profile": {"first_name": "Zyxquar", "last_name": "Plomberton", "email": "canary-7f3a@example.invalid",
                "phone": "555-0142-9931"},
    "preset": {"sponsorship": "CANARY-SPONSOR-91c2", "eeo": {"gender": "CANARY-GENDER-55ab"}, "custom": {}},
}
SENSITIVE_ANSWER = "CANARY-CITIZENSHIP-a8d0"            # 敏感回答：只能进本机文件，不能进数据库
NONSENSITIVE_ANSWER = "CANARY-NONSENSITIVE-START-0614"  # 非敏感回答：按设计会进数据库，用作扫描的对照组


class FieldPlan(TypedDict):
    category: str
    value_ref: str | None
    answer: str | None


class State(TypedDict):
    run_id: str
    plan: dict[str, FieldPlan]
    pending: list[str]
    review: dict | None
    filled: list[str]


def plan(state: State) -> dict:
    return {
        "plan": {
            "email": {"category": "basic", "value_ref": "profile.email", "answer": None},
            "phone": {"category": "basic", "value_ref": "profile.phone", "answer": None},
            "sponsorship": {"category": "sensitive", "value_ref": "preset.sponsorship", "answer": None},
            "start_date": {"category": "ask_user", "value_ref": None, "answer": None},
            "citizenship": {"category": "ask_user", "value_ref": None, "answer": None},
        },
        "pending": ["start_date", "citizenship"],
    }


def ask_user(state: State) -> dict:
    answers = interrupt({"type": "ask_user", "fields": state["pending"]})  # 第一句：恢复时节点会从头重跑
    new_plan = dict(state["plan"])
    for field, reply in answers.items():
        if reply.get("value_ref"):  # 敏感：界面已写进本机文件，这里只拿预设键
            new_plan[field] = {"category": "sensitive", "value_ref": reply["value_ref"], "answer": None}
        else:
            new_plan[field] = {"category": "known", "value_ref": None, "answer": reply["text"]}
    return {"plan": new_plan, "pending": []}


def review(state: State) -> dict:
    decision = interrupt({"type": "review", "run_id": state["run_id"]})
    return {"review": decision}


def resolve(ref: str, profile: dict) -> str:
    node: object = profile
    for part in ref.split("."):
        node = node[part]  # type: ignore[index]
    return str(node)


def fill(state: State) -> dict:
    """真实值只在这里、只在本机读出来，用完即弃，不进返回的 state。"""
    profile = yaml.safe_load(FAKE_PROFILE.read_text(encoding="utf-8"))
    filled = []
    for field, p in state["plan"].items():
        value = resolve(p["value_ref"], profile) if p["value_ref"] else p["answer"]
        if value:
            filled.append(field)
    return {"filled": filled}


def build(checkpointer: PostgresSaver):
    g = StateGraph(State)
    for name, fn in (("plan", plan), ("ask_user", ask_user), ("review", review), ("fill", fill)):
        g.add_node(name, fn)
    g.add_edge(START, "plan")
    g.add_edge("plan", "ask_user")
    g.add_edge("ask_user", "review")
    g.add_conditional_edges("review", lambda s: END if s["review"]["action"] == "abandon" else "fill")
    g.add_edge("fill", END)
    return g.compile(checkpointer=checkpointer)


def connect() -> Connection:
    return Connection.connect(os.environ["DATABASE_URL"], autocommit=True, row_factory=dict_row, connect_timeout=15)


def report(graph, cfg: dict, label: str) -> None:
    snap = graph.get_state(cfg)
    waiting = [i.value.get("type") for t in snap.tasks for i in t.interrupts]
    print(f"[{label}] pid={os.getpid()} 下一步={list(snap.next) or '结束'} 等待={waiting or '无'}"
          f" filled={snap.values.get('filled', [])}")


def phase(name: str, thread: str) -> None:
    with connect() as conn:
        saver = PostgresSaver(conn)
        graph = build(saver)
        cfg = {"configurable": {"thread_id": thread}}
        if name == "start":
            saver.setup()
            FAKE_PROFILE.write_text(yaml.safe_dump(CANARY, allow_unicode=True), encoding="utf-8")
            graph.invoke({"run_id": thread, "plan": {}, "pending": [], "review": None, "filled": []}, cfg)
        elif name == "answer":
            # 模拟 Streamlit：敏感回答写进本机文件成为新预设，resume 只传预设键
            profile = yaml.safe_load(FAKE_PROFILE.read_text(encoding="utf-8"))
            profile["preset"]["custom"]["citizenship"] = SENSITIVE_ANSWER
            FAKE_PROFILE.write_text(yaml.safe_dump(profile, allow_unicode=True), encoding="utf-8")
            graph.invoke(Command(resume={
                "start_date": {"text": NONSENSITIVE_ANSWER},
                "citizenship": {"answered": True, "value_ref": "preset.custom.citizenship"},
            }), cfg)
        elif name == "approve":
            graph.invoke(Command(resume={"action": "approve", "edits": {}}), cfg)
        report(graph, cfg, name)


def needles_from(data: object, prefix: str = "") -> dict[str, str]:
    out = {}
    if isinstance(data, dict):
        for k, v in data.items():
            out |= needles_from(v, f"{prefix}{k}.")
    elif isinstance(data, (str, int, float)) and data != "":
        out[prefix.rstrip(".")] = str(data)
    return out


GENERIC = {"yes", "no", "male", "female", "united states", "data science", "master of science", "san diego", "ca", "david"}


def scan(thread: str, cleanup: bool) -> int:
    fake = needles_from(CANARY) | {"preset.custom.citizenship": SENSITIVE_ANSWER}
    real_all = needles_from(yaml.safe_load(config.PROFILE_PATH.read_text(encoding="utf-8"))) if config.PROFILE_PATH.exists() else {}
    real = {k: v for k, v in real_all.items() if len(v) >= 5 and v.strip().lower() not in GENERIC and not k.startswith("profile.resumes")}
    with connect() as conn:
        saver = PostgresSaver(conn)
        texts: list[tuple[str, str]] = []
        for row in conn.execute("select checkpoint_id, checkpoint::text as c, metadata::text as m from checkpoints where thread_id = %s", (thread,)):
            texts.append((f"checkpoints/{row['checkpoint_id']}", row["c"] + row["m"]))
        for table, cols in (("checkpoint_blobs", "channel, version"), ("checkpoint_writes", "checkpoint_id, task_path, idx, channel")):
            for row in conn.execute(f"select {cols}, type, blob from {table} where thread_id = %s", (thread,)):
                raw = bytes(row["blob"]) if row["blob"] is not None else b""
                decoded = repr(saver.serde.loads_typed((row["type"], raw))) if row["type"] and raw else ""
                texts.append((f"{table}/{row['channel']}", decoded + raw.decode("latin-1")))
        rls = conn.execute("select tablename, rowsecurity from pg_tables where schemaname='public' and tablename like 'checkpoint%%'").fetchall()
        tables = {r["tablename"]: r["rowsecurity"] for r in rls}

        def hits(needles: dict[str, str]) -> dict[str, list[str]]:
            found: dict[str, list[str]] = {}
            for key, value in needles.items():
                where = sorted({loc for loc, text in texts if value.lower() in text.lower()})
                if where:
                    found[key] = where
            return found

        fake_hits = hits(fake)
        control = hits({"nonsensitive_answer": NONSENSITIVE_ANSWER})
        real_hits = hits(real)
        print(f"[scan] 扫了 {len(texts)} 条存档记录；checkpoint 表 RLS：{tables}")
        print(f"[scan] 对照组（非敏感回答，应能找到）：{'找到 ' + str(control['nonsensitive_answer']) if control else '没找到——扫描本身有问题'}")
        print(f"[scan] 虚构资料与敏感回答（{len(fake)} 个值，应为 0）：{fake_hits or '0 处'}")
        print(f"[scan] 真实 profile.yaml（搜了 {len(real)} 个值，跳过 {len(real_all) - len(real)} 个过短或太常见的，应为 0）："
              f"{ {k: len(v) for k, v in real_hits.items()} or '0 处'}")
        if cleanup:
            saver.delete_thread(thread)
            FAKE_PROFILE.unlink(missing_ok=True)
            print("[scan] 已删除这条测试流程的存档和虚构资料文件")
    return 0 if control and not fake_hits and not real_hits else 1


def main() -> int:
    cmd = sys.argv[1] if len(sys.argv) > 1 else "all"
    if cmd == "all":
        thread = f"spike-{uuid.uuid4()}"
        for step in ("start", "answer", "approve"):
            subprocess.run([sys.executable, "-X", "utf8", "-m", "spikes.langgraph_resume", step, thread], check=True)
        return subprocess.run([sys.executable, "-X", "utf8", "-m", "spikes.langgraph_resume", "scan", thread, "--cleanup"]).returncode
    if cmd == "scan":
        return scan(sys.argv[2], "--cleanup" in sys.argv)
    phase(cmd, sys.argv[2])
    return 0


if __name__ == "__main__":
    sys.exit(main())
