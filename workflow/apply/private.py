"""哪些文字含有个人资料（§14）。界面用它拦住不该上传的回答，canary 用它检查已经存下的内容，两边是同一个标准。

- 姓名、邮箱、电话、链接、简历路径和敏感题的预设：不能进云端，也不能给 LLM；
- 学校、专业、城市、实习公司这类：本来就在云端的经历卡片和求职条件里，不算泄露，canary 只列出来；
- Yes、No 这类太短的，和单独的年份、月份（工作经历的起止时间），到处都有，分辨不了。
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass

from workflow.apply import options
from workflow.apply.profile import Profile, children

# 学历和工作经历那两段里答过的（比如专业选了哪一项），和学校、公司一样是普通内容
_ABOUT_BACKGROUND = re.compile(r"preset\.custom\.(education|employment)_")
_NAMES = {"profile.first_name", "profile.last_name", "profile.preferred_first_name"}
_IDENTIFYING = {"profile.full_name", "profile.address_line1"}


@dataclass(frozen=True)
class Secret:
    ref: str
    pattern: re.Pattern
    level: str                       # identifying：单凭它就能认出我；private：姓名和预设；common：学校、城市这类


def _leaves(node: object, prefix: str = "") -> Iterator[tuple[str, str]]:
    if isinstance(node, (dict, list)):
        for key, value in children(node):
            yield from _leaves(value, f"{prefix}.{key}" if prefix else str(key))
    elif node is not None and str(node).strip():
        yield prefix, str(node).strip()


def _too_common(value: str) -> bool:
    return len(value) < 4 or bool(re.fullmatch(r"(19|20)\d\d", value)) or value.lower() in options.MONTHS


def secrets(profile: Profile) -> list[Secret]:
    # remembered 里标了 private 的回答才算；其他是「从哪知道的」这类普通回答，题目原文也不是我的资料
    kept = {f"preset.remembered.{n}": str(i["answer"]) for n, i in enumerate(profile.data.get("remembered") or [])
            if isinstance(i, dict) and i.get("private") and i.get("answer")}
    items = dict(_leaves({k: v for k, v in profile.data.items() if k != "remembered"})) | kept
    if full := profile.value("profile.full_name"):
        items["profile.full_name"] = full
    result = []
    for ref, value in items.items():
        if _too_common(value):
            continue
        digits = re.sub(r"\D", "", value)
        phone = len(digits) >= 10 and not re.search(r"[A-Za-z/@]", value)
        # 电话可能换了写法：只比后十位数字，中间允许有空格、括号和横线
        body = r"\D{0,3}".join(digits[-10:]) if phone else _words(value)
        identifying = phone or ref in _IDENTIFYING or any(mark in value for mark in "@/\\")
        private = ref in _NAMES or (ref.startswith("preset.") and not _ABOUT_BACKGROUND.match(ref))
        level = "identifying" if identifying else "private" if private else "common"
        result.append(Secret(ref, re.compile(body, re.I), level))
    return result


def _words(value: str) -> str:
    return r"(?<!\w)" + r"\s+".join(re.escape(w) for w in value.split()) + r"(?!\w)"


def skipped(profile: Profile) -> list[str]:
    return [ref for ref, value in _leaves({k: v for k, v in profile.data.items() if k != "remembered"}) if _too_common(value)]


def contains(text: str, profile: Profile) -> bool:
    """这段文字里有没有不能上传的个人资料。"""
    return any(s.pattern.search(text) for s in secrets(profile) if s.level != "common")
