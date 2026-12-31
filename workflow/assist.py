"""给浏览器插件用的本机服务（§20）。只监听 127.0.0.1，不连 Workday，不写数据库。

    python -m workflow.assist

- /fill、/match、/resume：当前这一页要填的值、下拉框该选哪一项、简历文件。
- /more：公司自己出的问题和自愿披露。要查答案库、问 LLM、写草稿，可能要一两分钟，所以在后台做，插件隔一会儿来取一次。
- /archive：把这一页最后填的内容存到本机的 local/submitted/，面试前翻看。
- /remember：我自己填的题目和回答，点「记住这一页」才发来，只存进本机的 profile.yaml。
- /record：页面有哪些字段、长什么结构，存到 local/workday/，用来写和改填表代码。里面没有我填的内容。
- /report：哪个字段没填上、卡在哪一步，也存在那里。只有字段编号，没有内容。

它会返回我的个人资料，所以 Host、Origin 和随机口令都对才处理，也从不返回允许跨站读取的响应头。终端里只打印数量，不打印值。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import mimetypes
import re
import secrets
import socket
import sys
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import psycopg
from dotenv import load_dotenv

from workflow import config, db
from workflow.apply import archive, options, private, questions, remembered, workday
from workflow.apply.profile import Profile, ProfileError
from workflow.sources.base import external_id

PORT = 8765
MAX_BODY = 5_000_000
MANIFEST = config.BASE_DIR / "extension" / "manifest.json"
_CONTACT = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+|(?:\+?1[\s.-]?)?\(?\d{3}\)?[\s.-]\d{3}[\s.-]\d{4}")
REMOVED = "<个人资料>"


def extension_origin(manifest: Path = MANIFEST) -> str:
    """插件的 Origin。编号由 manifest 里的公钥算出来，装在哪台电脑、哪个文件夹都一样。"""
    key = base64.b64decode(json.loads(manifest.read_text(encoding="utf-8"))["key"])
    return "chrome-extension://" + "".join(chr(ord("a") + int(c, 16)) for c in hashlib.sha256(key).hexdigest()[:32])


def token_path() -> Path:
    return config.LOCAL_DIR / "assist" / "token.txt"


def load_token() -> str:
    """第一次运行时生成。想换口令就删掉这个文件。"""
    path = token_path()
    if not path.exists() or not path.read_text(encoding="utf-8").strip():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(secrets.token_urlsafe(32), encoding="utf-8")
    return path.read_text(encoding="utf-8").strip()


def scrub(node: object, patterns: list[re.Pattern]) -> object:
    """把文字里的个人资料换掉。键是插件自己写的，不用查。"""
    if isinstance(node, dict):
        return {key: scrub(value, patterns) for key, value in node.items()}
    if isinstance(node, list):
        return [scrub(value, patterns) for value in node]
    if isinstance(node, str):
        for pattern in patterns:
            node = pattern.sub(REMOVED, node)
    return node


def _patterns(profile: Profile, common: bool = True) -> list[re.Pattern]:
    """只查 profile 那一段。预设存的是选项原文：从选项列表里抠掉它，反而说明了我选的是哪个。

    common=False 时不查学校、学位这类：网站的选项里本来就有，换掉就看不出原来怎么写的。
    """
    # 长的先查：邮箱里带着名字，学校名里带着城市，先换掉短的，长的就认不全了
    found = [s.pattern for s in private.secrets(profile) if s.ref.startswith("profile.") and (common or s.level != "common")]
    return [_CONTACT] + sorted(found, key=lambda p: len(p.pattern), reverse=True)


def save_page(page: dict) -> str:
    """存一页的结构，返回文件名。"""
    folder = config.LOCAL_DIR / "workday"
    folder.mkdir(parents=True, exist_ok=True)
    page = scrub(page, _patterns(Profile.load()))
    step = re.sub(r"[^A-Za-z0-9]+", "-", str(page.get("step") or "page")).strip("-")[:50] or "page"
    path = folder / f"{datetime.now():%Y%m%d-%H%M%S-%f}_{step}.json"
    path.write_text(json.dumps(page, ensure_ascii=False, indent=1), encoding="utf-8")
    return path.name


def fill(asked: dict) -> dict:
    """基本资料马上给；页面上的问题交给后台，返回取答案用的编号 more。"""
    result = workday.page(Profile.load(), _texts(asked.get("fields")), _texts(asked.get("sections")))
    asking = asked.get("questions") if isinstance(asked.get("questions"), list) else []
    say(f"填一页：{len(result['fields'])} 个字段，{sum(map(len, result['sections'].values()))} 段经历和链接，{len(asking)} 道题")
    return {**result, "more": Answers.start(asking, str(asked.get("url") or "")) if asking else None}


class Answers:
    """后台答一页的题。答案只在内存里，插件取完就丢。"""

    _open: dict[str, Answers] = {}

    def __init__(self) -> None:
        self.found: dict[str, dict] = {}
        self.note, self.done = "", False

    @classmethod
    def start(cls, asking: list[dict], url: str) -> str:
        cls._open.clear()                                   # 一次只填一页，上一页没取的不要了
        key, work = secrets.token_urlsafe(8), cls()
        cls._open[key] = work
        threading.Thread(target=work.run, args=(asking, url), daemon=True).start()
        return key

    @classmethod
    def more(cls, asked: dict) -> dict | None:
        work = cls._open.get(str(asked.get("key")))
        if work is None:
            return None
        done = work.done                                    # 先看完没完再取，不会漏掉最后一个
        if done:
            cls._open.pop(str(asked.get("key")), None)
        return {"fields": dict(work.found), "note": work.note, "done": done}

    def give(self, field_id: str, value: str | list[str], source: str, check: bool) -> None:
        self.found[field_id] = {"value": value, "from": source, "check": check}

    def run(self, asking: list[dict], url: str) -> None:
        try:
            profile = Profile.load()
            try:
                with db.connect(connect_timeout=5, autocommit=True) as conn:
                    job = questions.find_job(conn, url)
                    if job["id"] is None:
                        self.note = "岗位库里没有这个岗位，不写草稿"
                    questions.answer(conn, profile, asking, job, self.give)
            except (psycopg.OperationalError, RuntimeError) as exc:
                self.note = "连不上数据库，只用了本机的资料"
                say(f"答题时连不上数据库：{type(exc).__name__}")
                questions.answer(None, profile, asking, questions.find_job(None, url), self.give)
        except Exception as exc:                            # 后台线程：不接住的话，插件会一直等
            self.note = "找答案时出错了，剩下的请自己填"
            say(f"答题出错：{type(exc).__name__}")
        finally:
            self.done = True
            say(f"答了 {len(self.found)} 道题")


_saving = threading.Lock()


def remember(asked: dict) -> dict:
    """记下这一页我填的回答。题目的写法和 /fill 用同一套整理办法，下次才对得上。"""
    given = [q for q in asked.get("questions") or [] if isinstance(q, dict)]
    fields, url = questions.fields_of(given), str(asked.get("url") or "")
    try:
        with db.connect(connect_timeout=5) as conn:
            company = questions.find_job(conn, url)["company"]
    except (psycopg.Error, RuntimeError):
        company = questions.find_job(None, url)["company"]
    values = {q["id"]: q["value"] for q in given if isinstance(q.get("id"), str) and isinstance(q.get("value"), str)}
    with _saving:
        kept, skipped = remembered.save(fields, values, company)
    say(f"记住了 {len(kept)} 道题")
    return {"kept": len(kept), "skipped": [f"{label[:60]}（{why}）" for label, why in skipped.items() if why != "资料里有"]}


def save_answers(asked: dict) -> dict:
    """插件把这一页最后的内容发来存档。文件里全是个人资料，只存本机。"""
    items = [(str(i[0])[:1000], str(i[1])[:20_000]) for i in asked.get("items") or [] if isinstance(i, list) and len(i) == 2]
    url, step = str(asked.get("url") or ""), str(asked.get("step") or "")
    try:
        with db.connect(connect_timeout=5) as conn:
            job = questions.find_job(conn, url)
            jd = archive.jd_text(conn, job["id"])
    except (psycopg.Error, RuntimeError):
        job, jd = questions.find_job(None, url), None
    with _saving:                                           # 前后两页可能同时到，各写各的会丢一页
        path = archive.save_page(url, {**job, "title": job["title"] or str(asked.get("title") or "")[:200]}, step, items, jd)
    say(f"存档：{step}")
    return {"saved": path.name}


def match(asked: dict) -> dict:
    """下拉框的选项打开后才看得到，所以单独问一次。对不上返回 None，不选最接近的。"""
    return {"option": options.match(str(asked.get("value") or ""), _texts(asked.get("options")))}


def resume(asked: dict) -> dict:
    profile = Profile.load()
    path = Path(profile.value(profile.resume_ref(_direction(str(asked.get("url") or "")))) or "")
    if not path.is_file():
        raise ProfileError("profile.yaml 里的简历路径不对")
    say("给出简历")
    return {"name": path.name, "type": mimetypes.guess_type(path.name)[0] or "application/octet-stream",
            "data": base64.b64encode(path.read_bytes()).decode()}


def _direction(url: str) -> str | None:
    """这个岗位的方向，用来选简历。库里没有这个岗位，或者连不上数据库，就用默认的简历。"""
    if not (job := external_id(url)):
        return None
    try:
        with db.connect(connect_timeout=5) as conn:
            row = conn.execute("select features->>'direction' from jobs where platform = 'workday' and external_id = %s", (job,)).fetchone()
    except (psycopg.Error, RuntimeError, KeyError):
        say("连不上数据库，用默认的简历")
        return None
    return row[0] if row else None


def report(asked: dict) -> dict:
    """每个字段填得怎么样。只收编号、固定的几种结果，和没匹配上时网站给的选项，别的一概不存。"""
    results = [{"id": str(r.get("id"))[:120], "state": str(r.get("state"))[:20], "why": str(r.get("why") or "")[:60],
                "seen": [text[:100] for text in _texts(r.get("seen"))[:300]]} for r in asked.get("results") or [] if isinstance(r, dict)]
    folder = config.LOCAL_DIR / "workday"
    folder.mkdir(parents=True, exist_ok=True)
    line = {"at": f"{datetime.now():%Y-%m-%d %H:%M:%S}", "host": str(asked.get("host"))[:100], "step": str(asked.get("step"))[:100], "results": results}
    with (folder / "fills.jsonl").open("a", encoding="utf-8") as file:
        file.write(json.dumps(scrub(line, _patterns(Profile.load(), common=False)), ensure_ascii=False) + "\n")
    return {"ok": True}


def record(page: dict) -> dict | None:
    if not isinstance(page.get("outline"), dict):
        return None
    name = save_page(page)
    say(f"记录了一页：{name}")
    return {"saved": name}


def _texts(node: object) -> list[str]:
    return [item for item in node if isinstance(item, str)] if isinstance(node, list) else []


def say(text: str) -> None:
    print(f"[{datetime.now():%H:%M:%S}] {text}", flush=True)


ANSWERS = {"/hello": lambda asked: {"ok": True}, "/fill": fill, "/more": Answers.more, "/match": match, "/resume": resume, "/archive": save_answers, "/remember": remember,
            "/record": record, "/report": report}


class Handler(BaseHTTPRequestHandler):
    server: Server
    timeout = 10

    def do_POST(self) -> None:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if not 0 <= length <= MAX_BODY:
            return self._answer(413, {})
        body = self.rfile.read(length)                      # 先读完再拒绝：不读就断开，对方看到的是连接错误而不是 403
        if not self._allowed():
            return self._answer(403, {})
        if self.path not in ANSWERS:
            return self._answer(404, {})
        try:
            asked = json.loads(body)
        except ValueError:
            asked = None
        if not isinstance(asked, dict):
            return self._answer(400, {})
        try:
            result = ANSWERS[self.path](asked)
        except (OSError, ProfileError) as exc:              # 只说是哪一类错误：原文里可能带有路径和内容
            say(f"{self.path} 没有做成：{type(exc).__name__}")
            return self._answer(500, {})
        self._answer(200 if result is not None else 400, result or {})

    def _allowed(self) -> bool:
        """三样都要对。Host 挡住解析到本机的恶意域名，Origin 挡住别的网页和插件，口令挡住本机上其他用户的程序。"""
        given = (self.headers.get("Authorization") or "").encode("utf-8", "replace")
        return (self.headers.get("Host") == f"127.0.0.1:{self.server.server_port}"
                and self.headers.get("Origin") == self.server.origin
                and hmac.compare_digest(given, f"Bearer {self.server.token}".encode()))

    def _answer(self, status: int, body: dict) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args) -> None:
        """默认会把每个请求打印出来；这里只打印自己写的那几句。"""


class Server(ThreadingHTTPServer):
    allow_reuse_address = False                             # Windows 上设成 True 的话，别的程序能抢占同一个端口
    daemon_threads = True

    def __init__(self, port: int, token: str, origin: str):
        self.token, self.origin = token, origin
        super().__init__(("127.0.0.1", port), Handler)

    def server_bind(self) -> None:
        if exclusive := getattr(socket, "SO_EXCLUSIVEADDRUSE", None):
            self.socket.setsockopt(socket.SOL_SOCKET, exclusive, 1)
        super().server_bind()


def main() -> int:
    load_dotenv(config.BASE_DIR / ".env")
    try:
        Profile.load()                                      # 没有它就查不出个人资料，不如不启动
        token = load_token()
        server = Server(PORT, token, extension_origin())
    except ProfileError as exc:
        print(exc)
        return 1
    except OSError as exc:
        print(f"启动不了，{PORT} 端口可能已经被占用（是不是已经开着一个？）：{type(exc).__name__}")
        return 1
    print(f"本机服务已启动：127.0.0.1:{PORT}，按 Ctrl+C 停止")
    print(f"第一次用：把 {token_path().relative_to(config.BASE_DIR).as_posix()} 里的口令贴到插件的设置页", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("已停止")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
