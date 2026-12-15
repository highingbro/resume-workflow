# 来源：application-tracker 的 tracker/match.py（words、role_core、_REQ_ID、job_refs），commit ecc67de。
# 改动：无。只复制了这几个函数，没有复制对邮件的匹配。查重规则要和 tracker 的 add 命令一致（§5），
# tracker 那边改了规则，这里要手动同步。

"""链接、职位编号、公司名和职位名的规范化。"""

from __future__ import annotations

import re
from urllib.parse import parse_qsl, unquote, urlsplit


def words(text: str) -> list[str]:
    text = text.lower().replace("&", " and ").replace("’", "'").replace("'s ", " ")
    return re.findall(r"[a-z0-9+#]+", text)


_REQ_ID = re.compile(r"\b(?:JR|R|REQ|REF|RC)[-_ ]?\d{4,}\b", re.I)


def role_core(role: str) -> list[str]:
    """去掉括号、编号、年份和季节，只留职位名主体。"""
    text = _REQ_ID.sub(" ", re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", role))
    drop = {"summer", "fall", "winter", "spring", "2026", "2027", "2028"}
    core = [w for w in words(text) if w not in drop]
    return core if len(core) >= 2 else words(role)


def job_refs(url: str) -> set[str]:
    """网址里能唯一定位职位的编号。"""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    path = unquote(parts.path)
    refs = {m.upper().replace("_", "").replace("-", "").replace(" ", "") for m in re.findall(r"(?<![A-Za-z])(?:JR|REQ|R)[-_]?\d{4,}", path)}
    refs |= set(re.findall(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", path.lower()))
    site = ".".join(host.split(".")[-2:])
    refs |= {f"{site}:{n}" for n in re.findall(r"(?<=/)\d{5,}(?=/|$|-)", path)}
    refs |= {f"{site}:{v}" for k, v in parse_qsl(parts.query)
             if k.lower() in ("gh_jid", "jobid", "job_id", "pid", "positionid", "opportunityid") and len(v) >= 4}
    return refs
