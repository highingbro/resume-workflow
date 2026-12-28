"""隐私检查（§14）：profile.yaml 里的值不该出现在云端数据库和发给 LLM 的内容里。

    python -m workflow.tools.canary

搜两处：Supabase 的全部表（流程状态先解码），和本机 local/llm_requests/ 里存下的请求（.env 里 LOG_LLM_REQUESTS=true 才会存）。
内容都读到本机再比对，不把要找的值放进 SQL。只报告位置和是哪一项，不打印值。搜到就返回 1。

哪些值在哪里搜：
- 能认出我的（姓名、邮箱、电话、链接、简历路径）：到处都搜；
- 其他的（学校、城市、敏感题的预设等）：只搜程序自己写的内容。JD、表单的标签和选项是别人写的，本来就会出现同样的词。
  学校、专业这类在求职条件、经历卡片、草稿和答案里也是正常的（§14 的表）；
- Yes、No 这类太短的搜了没有意义，会列出跳过了哪几项。选了哪个选项有没有泄露，由 tests/test_apply_flow.py 用独特的假值检查。
"""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Iterator
from dataclasses import dataclass

import psycopg
from psycopg import sql

from workflow import config, db
from workflow.apply.profile import Profile

_THIRD_PARTY_TABLES = {"jobs", "jd_documents", "jd_chunks", "jd_extractions", "target_companies", "discovery_runs", "labels"}
_THIRD_PARTY_KEYS = {"label", "options", "question", "question_text", "question_norm", "citations", "apply_url", "url"}
_OWN_FACTS_TABLES = {"settings", "experience_items", "drafts", "answers"}
_NAMES = {"profile.first_name", "profile.last_name", "profile.preferred_first_name"}


@dataclass(frozen=True)
class Secret:
    ref: str
    pattern: re.Pattern
    identifying: bool


@dataclass(frozen=True)
class Hit:
    where: str                                   # 表名，或请求文件名
    ref: str                                     # 是哪一项，如 profile.email
    count: int


def _leaves(node: object, prefix: str = "") -> Iterator[tuple[str, str]]:
    if isinstance(node, dict):
        for key, value in node.items():
            yield from _leaves(value, f"{prefix}.{key}" if prefix else str(key))
    elif node is not None and str(node).strip():
        yield prefix, str(node).strip()


def _too_common(value: str) -> bool:
    return len(value) < 4


def secrets(profile: Profile | None = None) -> list[Secret]:
    profile = profile or Profile.load()
    items = dict(_leaves(profile.data))
    if full := profile.value("profile.full_name"):
        items["profile.full_name"] = full
    result = []
    for ref, value in items.items():
        if _too_common(value):
            continue
        digits = re.sub(r"\D", "", value)
        phone = len(digits) >= 10 and not re.search(r"[A-Za-z/@]", value)
        identifying = phone or "@" in value or "/" in value or "\\" in value or "linkedin" in value.lower() or ref == "profile.full_name"
        # 电话可能换了写法：只比后十位数字，中间允许有空格、括号和横线
        body = r"\D{0,3}".join(digits[-10:]) if phone else r"\s+".join(re.escape(w) for w in value.split())
        result.append(Secret(ref, re.compile(rf"(?<!\w){body}(?!\w)" if not phone else body, re.I), identifying))
    return result


def skipped(profile: Profile | None = None) -> list[str]:
    return [ref for ref, value in _leaves((profile or Profile.load()).data) if _too_common(value)]


def _strings(node: object, *, own: bool) -> Iterator[str]:
    """里面的全部文字。own=True 时不含别人写的部分。"""
    if isinstance(node, dict):
        for key, value in node.items():
            if own and key in _THIRD_PARTY_KEYS:
                continue
            yield str(key)
            yield from _strings(value, own=own)
    elif isinstance(node, (list, tuple, set)):
        for value in node:
            yield from _strings(value, own=own)
    elif isinstance(node, bytes):
        yield node.decode("utf-8", errors="replace")
    elif type(node).__name__ == "Interrupt":                 # 流程暂停时存的问题
        yield from _strings(node.value, own=own)
    elif node is not None:
        yield str(node)


def _rows(conn: psycopg.Connection, table: str) -> Iterator[object]:
    """一张表的每一行，流程状态解码成 Python 对象；向量不读。"""
    if table in ("checkpoint_blobs", "checkpoint_writes"):
        from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
        serde = JsonPlusSerializer()
        for channel, kind, blob in conn.execute(f"select channel, type, blob from {table}"):
            yield {channel: serde.loads_typed((kind, bytes(blob))) if kind and blob is not None else None}
        return
    columns = [r[0] for r in conn.execute("select column_name from information_schema.columns where table_schema = 'public' and table_name = %s "
                                          "and udt_name not in ('vector', 'tsvector') order by ordinal_position", (table,))]
    for row in conn.execute(sql.SQL("select {} from {}").format(
            sql.SQL(", ").join(map(sql.Identifier, columns)), sql.Identifier(table))):
        yield dict(zip(columns, row))


def _count(found: dict[tuple[str, str], int], where: str, wanted: list[Secret], node: object, skip_facts: bool, third_party: bool) -> None:
    everything = "\n".join(_strings(node, own=False))
    own = "" if third_party else "\n".join(_strings(node, own=True))
    for s in wanted:
        if s.identifying:
            text = everything
        elif skip_facts and s.ref.startswith("profile.") and s.ref not in _NAMES:
            continue
        else:
            text = own
        if s.pattern.search(text):
            found[where, s.ref] = found.get((where, s.ref), 0) + 1


def _hits(found: dict[tuple[str, str], int]) -> list[Hit]:
    return [Hit(where, ref, n) for (where, ref), n in sorted(found.items())]


def tables(conn: psycopg.Connection) -> list[str]:
    return [r[0] for r in conn.execute("select tablename from pg_tables where schemaname = 'public' order by 1")]


def scan_database(conn: psycopg.Connection, wanted: list[Secret]) -> list[Hit]:
    found: dict[tuple[str, str], int] = {}
    for table in tables(conn):
        for row in _rows(conn, table):
            _count(found, table, wanted, row, table in _OWN_FACTS_TABLES, table in _THIRD_PARTY_TABLES)
    return _hits(found)


def scan_requests(wanted: list[Secret]) -> tuple[list[Hit], int]:
    """返回搜到的位置和看过的请求数。"""
    found: dict[tuple[str, str], int] = {}
    files = sorted((config.LOCAL_DIR / "llm_requests").glob("*.json"))
    for path in files:
        body = json.loads(path.read_text(encoding="utf-8"))
        # 分类请求里，表单字段之前的部分是程序自己写的（预设键清单），全部值都搜；其他请求主要是 JD 和经历卡片
        ours = [text.split("\n\nFields:\n")[0] for text in _strings(body, own=False) if "\n\nFields:\n" in text]
        _count(found, path.name, wanted, body, False, True)
        _count(found, path.name, [s for s in wanted if not s.identifying], ours, False, False)
    return _hits(found), len(files)


def main() -> int:
    from dotenv import load_dotenv

    load_dotenv(config.BASE_DIR / ".env")
    if not os.environ.get("DATABASE_URL"):
        print("没有设置 DATABASE_URL")
        return 1
    wanted = secrets()
    with db.connect(autocommit=True) as conn:
        names, hits = tables(conn), scan_database(conn, wanted)
    requests, n_requests = scan_requests(wanted)
    print(f"搜了 {len(wanted)} 个值；{len(names)} 张表，{n_requests} 个 LLM 请求")
    print(f"太短、没有搜的：{'、'.join(skipped()) or '无'}")
    if not n_requests:
        print("没有存下的 LLM 请求：先在 .env 里设 LOG_LLM_REQUESTS=true，再跑一份申请")
    for hit in hits + requests:
        print(f"[搜到] {hit.where}　{hit.ref}　{hit.count} 处")
    print("没有通过" if hits or requests else "通过：没有搜到")
    return 1 if hits or requests else 0


if __name__ == "__main__":
    sys.exit(main())
