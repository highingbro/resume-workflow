# 来源：application-tracker 的 tracker/extract.py（Requirements、build_prompt、parse_reply），commit ecc67de。
# 提示词 prompts/extract_jd.md 也复制自同一 commit。
# 改动：
# - build_prompt 去掉提示词开头的来源注释（<!-- -->），不把它发给 LLM；
# - 没有复制读写 tracker.db 的 pending 和 extract。调用 LLM、记 usage、改用 Pydantic 模型和 prompt_version
#   在 LLM 抽取那一步（第 1 周第 6 项）再加。

"""让 LLM 区分必须项和加分项、判断岗位方向，并核对回复。

LLM 给出的技能必须能在 JD 原文里找到，否则丢弃。没有 LLM 时，词表匹配的结果照常可用。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from workflow import config
from workflow.extract.rules import Taxonomy, _pattern, find


@dataclass(frozen=True)
class Requirements:
    direction: str
    must_have: list[list[str]]     # 每个内层列表是一项要求；同一列表里的任选其一
    nice_to_have: list[list[str]]
    dropped: list[str]             # 原文里找不到的


def build_prompt(taxonomy: Taxonomy) -> str:
    template = config.EXTRACT_PROMPT_PATH.read_text(encoding="utf-8")
    template = re.sub(r"<!--.*?-->\s*", "", template, flags=re.S)
    directions = "\n".join(f"- {name}: {meaning}" for name, meaning in taxonomy.directions.items())
    return template.replace("{{skills}}", ", ".join(taxonomy.technical)).replace("{{directions}}", directions)


def parse_reply(reply: str, text: str, taxonomy: Taxonomy) -> Requirements:
    """解析并核对 LLM 的回复。格式不对抛 ValueError。"""
    # 只取最外层的花括号，前后的代码围栏和多余的话都不要；strict=False 容许字符串里有裸换行
    data = json.loads(reply[reply.find("{"):reply.rfind("}") + 1], strict=False)
    if data.get("direction") not in list(taxonomy.directions):
        raise ValueError(f"没有这个岗位方向：{data.get('direction')}")
    mentioned = set(find(taxonomy.technical, text))
    dropped: list[str] = []

    def read(key: str, exclude: set[str]) -> list[list[str]]:
        groups: list[list[str]] = []
        if not isinstance(data.get(key), list):
            raise ValueError(f"{key} 不是列表")
        for item in data[key]:
            names = [item] if isinstance(item, str) else item
            if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
                raise ValueError(f"{key} 的格式不对")
            group: list[str] = []
            for raw in filter(None, map(str.strip, names)):
                name = taxonomy.canonical(raw)
                if name in taxonomy.soft or name in exclude or name in group:
                    continue
                if name in mentioned or (name not in taxonomy.technical and _pattern(name, None).search(text)):
                    group.append(name)
                else:
                    dropped.append(raw)
            if group and group not in groups:
                groups.append(group)
        return groups

    must = read("must_have", set())
    nice = read("nice_to_have", {name for group in must for name in group})
    return Requirements(data["direction"], must, nice, dropped)
