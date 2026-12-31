"""给浏览器插件用的本机服务（§20）。只监听 127.0.0.1，不连 Workday，不写数据库。

    python -m workflow.assist

现在是第 0 阶段：只把插件读到的字段结构存到 local/workday/，用来写填表代码。
插件只读标签、选项和元素结构，不读我填的内容；存盘前这里再用 profile.yaml 查一遍，碰到个人资料就替换掉。

以后这个服务会返回我的个人资料，所以现在就把门关好：Host、Origin 和随机口令都对才处理，也从不返回允许跨站读取的响应头。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import socket
import sys
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from workflow import config
from workflow.apply import private
from workflow.apply.profile import Profile, ProfileError

PORT = 8765
MAX_BODY = 5_000_000
MANIFEST = config.BASE_DIR / "extension" / "manifest.json"
_CONTACT = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+|(?:\+?1[\s.-]?)?\(?\d{3}\)?[\s.-]\d{3}[\s.-]\d{4}")
REMOVED = "<个人资料>"


def extension_origin(manifest: Path = MANIFEST) -> str:
    """插件的 Origin。编号由 manifest 里的公钥算出来，装在哪台电脑、哪个文件夹都一样。"""
    import base64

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


def _patterns(profile: Profile) -> list[re.Pattern]:
    """只查 profile 那一段。预设存的是选项原文：从选项列表里抠掉它，反而说明了我选的是哪个。"""
    # 邮箱和电话先查：邮箱里常带着名字，先换掉名字就认不出邮箱了
    return [_CONTACT] + [s.pattern for s in private.secrets(profile) if s.ref.startswith("profile.")]


def save_page(page: dict) -> str:
    """存一页的结构，返回文件名。"""
    folder = config.LOCAL_DIR / "workday"
    folder.mkdir(parents=True, exist_ok=True)
    page = scrub(page, _patterns(Profile.load()))
    step = re.sub(r"[^A-Za-z0-9]+", "-", str(page.get("step") or "page")).strip("-")[:50] or "page"
    path = folder / f"{datetime.now():%Y%m%d-%H%M%S-%f}_{step}.json"
    path.write_text(json.dumps(page, ensure_ascii=False, indent=1), encoding="utf-8")
    return path.name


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
        if self.path == "/hello":
            return self._answer(200, {"ok": True})
        if self.path != "/record":
            return self._answer(404, {})
        try:
            page = json.loads(body)
        except ValueError:
            page = None
        if not isinstance(page, dict) or not isinstance(page.get("outline"), dict):
            return self._answer(400, {})
        try:
            name = save_page(page)
        except (OSError, ProfileError) as exc:
            print(f"没有存下：{type(exc).__name__}", flush=True)
            return self._answer(500, {})
        print(f"[{datetime.now():%H:%M:%S}] 记录了一页：{name}", flush=True)
        self._answer(200, {"saved": name})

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
