"""数据库连接与迁移（§7、§13）。

用法（本机）：
  python -m workflow.db migrate             扩展、建表、检索函数、PostgresSaver.setup()、RLS、discover_role
  python -m workflow.db discover-password   给 discover_role 生成随机密码，连接串写进 .env 的 DISCOVER_DATABASE_URL
  python -m workflow.db check               验证：没有漏开 RLS 的表；discover_role 查 apply_runs 必须报权限错误

连接串和密码一律不打印。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
import secrets
import sys
from pathlib import Path
from urllib.parse import quote

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict

from workflow import config

MIGRATIONS_DIR = config.BASE_DIR / "db" / "migrations"
# 每次 migrate 都重新执行的脚本，放在 PostgresSaver.setup() 之后，这样也覆盖 LangGraph 建的表。
# 其余脚本各执行一次，记在 schema_migrations 表里。
EVERY_RUN = ("090_rls.sql", "095_discover_role.sql")
ENV_PATH = config.BASE_DIR / ".env"


def connect(url: str | None = None, **kwargs) -> psycopg.Connection:
    """默认连 DATABASE_URL（本机：postgres 角色；Actions：discover_role）。"""
    url = url or os.environ.get("DATABASE_URL")
    if not url:
        raise RuntimeError("没有设置 DATABASE_URL")
    kwargs.setdefault("connect_timeout", 15)
    return psycopg.connect(url, **kwargs)


def migrate(url: str | None = None) -> list[str]:
    """执行迁移，返回这次新执行的一次性脚本名。可以重复运行。"""
    once = [f for f in sorted(MIGRATIONS_DIR.glob("*.sql")) if f.name not in EVERY_RUN]
    applied: list[str] = []
    with connect(url, autocommit=True) as conn:
        conn.execute("create table if not exists schema_migrations ("
                     "filename text primary key, applied_at timestamptz not null default now())")
        done = {row[0] for row in conn.execute("select filename from schema_migrations")}
        for f in once:
            if f.name in done:
                continue
            with conn.transaction():
                conn.execute(f.read_text(encoding="utf-8"))
                conn.execute("insert into schema_migrations (filename) values (%s)", (f.name,))
            applied.append(f.name)

    _setup_checkpointer(url)

    with connect(url, autocommit=True) as conn, conn.transaction():
        for name in EVERY_RUN:
            conn.execute((MIGRATIONS_DIR / name).read_text(encoding="utf-8"))
    return applied


def _setup_checkpointer(url: str | None) -> None:
    os.environ.setdefault("LANGGRAPH_STRICT_MSGPACK", "true")  # langgraph 在导入时读取
    from langgraph.checkpoint.postgres import PostgresSaver  # 只在本机装，Actions 不需要
    from psycopg.rows import dict_row

    # setup() 里有 create index concurrently，必须用 autocommit
    with connect(url, autocommit=True, row_factory=dict_row) as conn:
        PostgresSaver(conn).setup()


# ---------- discover_role 的密码 ----------

def scram_sha256(password: str, iterations: int = 4096) -> str:
    """在本机算出 Postgres 的 SCRAM-SHA-256 口令摘要。

    alter role 发给服务器的是摘要而不是明文，即使服务器记录了这条语句，日志里也没有密码。
    """
    salt = secrets.token_bytes(16)
    salted = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
    client_key = hmac.new(salted, b"Client Key", "sha256").digest()
    server_key = hmac.new(salted, b"Server Key", "sha256").digest()
    stored_key = hashlib.sha256(client_key).digest()

    def b64(b: bytes) -> str:
        return base64.b64encode(b).decode()

    return f"SCRAM-SHA-256${iterations}:{b64(salt)}${b64(stored_key)}:{b64(server_key)}"


def discover_url(admin_url: str, password: str) -> str:
    """由 postgres 的连接串推出 discover_role 的连接串。

    Supabase pooler 的用户名是「角色名.项目 ref」，如 postgres.abcd → discover_role.abcd。
    """
    info = conninfo_to_dict(admin_url)
    user = info.get("user", "")
    ref = user.split(".", 1)[1] if "." in user else ""
    new_user = f"discover_role.{ref}" if ref else "discover_role"
    host, port, dbname = info.get("host"), info.get("port", "5432"), info.get("dbname", "postgres")
    return (f"postgresql://{quote(new_user, safe='')}:{quote(password, safe='')}"
            f"@{host}:{port}/{dbname}?sslmode=require")


def set_env_var(path: Path, key: str, value: str) -> None:
    """把 .env 里 key 那一行换成新值；没有就追加到末尾。其他行原样保留。"""
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    pattern = re.compile(rf"^\s*{re.escape(key)}\s*=")
    new_line = f"{key}={value}"
    for i, line in enumerate(lines):
        if pattern.match(line):
            lines[i] = new_line
            break
    else:
        lines += ["", "# Actions 的 discover 用这个连接（discover_role）；同一个值填进 GitHub Secrets", new_line]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def set_discover_password(admin_url: str) -> str:
    password = secrets.token_urlsafe(32)
    with connect(admin_url, autocommit=True) as conn:
        conn.execute(sql.SQL("alter role discover_role password {}").format(sql.Literal(scram_sha256(password))))
    return discover_url(admin_url, password)


# ---------- 验证 ----------

def tables_without_rls(conn: psycopg.Connection) -> list[str]:
    rows = conn.execute("select tablename from pg_tables "
                        "where schemaname = 'public' and not rowsecurity order by 1").fetchall()
    return [r[0] for r in rows]


def check(admin_url: str, disc_url: str | None) -> bool:
    ok = True
    with connect(admin_url) as conn:
        missing = tables_without_rls(conn)
        n_tables = conn.execute("select count(*) from pg_tables where schemaname = 'public'").fetchone()[0]
    if missing:
        ok = False
        print(f"[失败] 这些表没开 RLS：{', '.join(missing)}")
    else:
        print(f"[通过] public 里 {n_tables} 张表全部开了 RLS")

    if not disc_url:
        print("[跳过] .env 里没有 DISCOVER_DATABASE_URL，先运行 python -m workflow.db discover-password")
        return False
    try:
        with connect(disc_url) as conn:
            n_jobs = conn.execute("select count(*) from jobs").fetchone()[0]
            print(f"[通过] discover_role 经 pooler 登录成功，能读 jobs（{n_jobs} 行）")
            try:
                conn.execute("select 1 from apply_runs limit 1")
                ok = False
                print("[失败] discover_role 能读 apply_runs")
            except psycopg.errors.InsufficientPrivilege:
                print("[通过] discover_role 查 apply_runs 报权限错误")
    except psycopg.OperationalError as e:
        ok = False
        print(f"[失败] discover_role 连接失败：{type(e).__name__}")  # 不打印消息，里面可能带用户名和主机
    return ok


def main(argv: list[str]) -> int:
    from dotenv import load_dotenv

    load_dotenv(ENV_PATH)
    cmd = argv[1] if len(argv) > 1 else ""
    admin_url = os.environ.get("DATABASE_URL")
    if not admin_url:
        print("没有设置 DATABASE_URL")
        return 1

    if cmd == "migrate":
        applied = migrate(admin_url)
        print("新执行：" + (", ".join(applied) if applied else "无（一次性脚本都执行过了）"))
        print("已执行：PostgresSaver.setup()、" + "、".join(EVERY_RUN))
        return 0
    if cmd == "discover-password":
        url = set_discover_password(admin_url)
        set_env_var(ENV_PATH, "DISCOVER_DATABASE_URL", url)
        print("已给 discover_role 设置新密码，连接串写进了 .env 的 DISCOVER_DATABASE_URL（不打印）")
        return 0
    if cmd == "check":
        return 0 if check(admin_url, os.environ.get("DISCOVER_DATABASE_URL")) else 1
    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
