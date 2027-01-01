"""本机的个人资料和预设（local/profile.yaml，§10）。

真实值只在这里读出来：审核页显示、填表时填写，用完即弃。流程状态、数据库和 LLM 里只有引用（如 profile.email）。
敏感问题的新回答由界面写进 preset.custom，成为一条新预设。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path

import yaml

from workflow import config
from workflow.apply.options import MONTHS

# 由几项拼出来的引用；#month、#year 取日期的一部分，#words、#numbers 是整个日期的两种写法：May 2030、05/2030
_COMBINED = {"profile.full_name": ("first_name", "last_name"), "profile.location": ("city", "state", "country")}


def children(node: object) -> list[tuple[str, object]]:
    """一段资料下面的各项。工作经历是列表，用序号当键：profile.employment.0 是最近的一段。"""
    items = node.items() if isinstance(node, dict) else enumerate(node) if isinstance(node, list) else ()
    return [(str(key), value) for key, value in items]


class ProfileError(RuntimeError):
    """profile.yaml 不在、格式不对，或写入后内容对不上。"""


class Profile:
    def __init__(self, data: dict):
        self.data = data

    @classmethod
    def load(cls, path: Path | None = None) -> Profile:
        path = path or config.PROFILE_PATH
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise ProfileError(f"没有 {path.name}") from exc
        except yaml.YAMLError:
            raise ProfileError(f"{path.name} 格式不对") from None      # 报错原文里会带内容，不往外传
        if not isinstance(data, dict) or not isinstance(data.get("profile"), dict):
            raise ProfileError(f"{path.name} 里没有 profile")
        return cls(data)

    def value(self, ref: str) -> str | None:
        """引用对应的值；没有或是空的返回 None。"""
        ref, _, part = ref.partition("#")
        if ref in _COMBINED:
            pieces = [self.value(f"profile.{name}") for name in _COMBINED[ref]]
            return (" " if ref == "profile.full_name" else ", ").join(p for p in pieces if p) or None
        node: object = self.data
        for key in ref.split("."):
            node = dict(children(node)).get(key)
        if node is None or isinstance(node, (dict, list)) or not str(node).strip():
            return None
        text = str(node).strip()
        if part:
            found = re.match(r"(\d{4})-(\d{2})", text)
            if not found:
                return None
            year, month = found.groups()
            return {"year": year, "month": month, "words": f"{MONTHS[int(month) - 1].title()} {year}", "numbers": f"{month}/{year}"}[part]
        return text

    def resume_ref(self, direction: str | None) -> str:
        """按岗位方向选简历，没有这个方向就用 default。"""
        ref = f"profile.resumes.{direction}"
        return ref if direction and self.value(ref) else "profile.resumes.default"

    def refs(self, section: str) -> list[str]:
        """某一段下面有值的全部引用（不含值），如 profile、preset、profile.resumes。"""
        def walk(node: dict | list, prefix: str) -> list[str]:
            return [ref for key, value in children(node)
                    for ref in (walk(value, f"{prefix}.{key}") if isinstance(value, (dict, list)) else [f"{prefix}.{key}"])]
        node = self.data
        for key in section.split("."):
            node = node.get(key) or {}
        return [ref for ref in walk(node, section) if self.value(ref)]

    def preset_refs(self) -> list[str]:
        """现有的全部预设键，供审核页换用和 LLM 建议。"""
        return self.refs("preset")


def custom_ref(question_norm: str) -> str:
    """敏感问题对应的预设键。同一个问题（规范化后）总是同一个键，下次遇到就能直接找到。"""
    slug = "_".join(re.findall(r"[a-z0-9]+", question_norm))[:40].strip("_") or "question"
    return f"preset.custom.{slug}_{hashlib.sha256(question_norm.encode()).hexdigest()[:6]}"


def save_custom(question_norm: str, value: str, path: Path | None = None) -> str:
    """把敏感问题的回答写进 profile.yaml 的 preset.custom，返回引用。

    只改 custom 下面那一行：整个文件重新导出会丢掉用户写的注释。写之前先解析一遍，确认其他内容一点没变。
    """
    path = path or config.PROFILE_PATH
    ref = custom_ref(question_norm)
    key = ref.rsplit(".", 1)[1]
    before = Profile.load(path)
    lines = path.read_text(encoding="utf-8").splitlines()
    at = next((i for i, line in enumerate(lines) if re.match(r"\s+custom\s*:", line)), None)
    if at is None:
        raise ProfileError("profile.yaml 的 preset 下面没有 custom")
    indent = re.match(r"\s+", lines[at])[0]
    lines[at] = re.sub(r"(custom\s*:)\s*\{\s*\}", r"\1", lines[at])
    lines = [line for i, line in enumerate(lines) if i <= at or not re.match(rf"{indent}\s+{re.escape(key)}\s*:", line)]
    lines.insert(at + 1, f"{indent}{indent}{key}: {json.dumps(value, ensure_ascii=False)}")
    text = "\n".join(lines) + "\n"

    expected = json.loads(json.dumps(before.data, default=str))
    expected["preset"]["custom"] = {**(expected["preset"].get("custom") or {}), key: value}
    try:
        after = json.loads(json.dumps(yaml.safe_load(text), default=str))
    except yaml.YAMLError:
        after = None
    if after != expected:
        raise ProfileError("没有写入：改完之后其他内容会变，请手动编辑 profile.yaml")
    temporary = path.with_suffix(".tmp")
    temporary.write_text(text, encoding="utf-8")
    os.replace(temporary, path)
    return ref
