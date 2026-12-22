# 来源：application-tracker 的 tracker/extract.py（Requirements、build_prompt、parse_reply），commit ecc67de。
# 提示词 prompts/extract_jd.md 也复制自同一 commit。
# 改动：
# - build_prompt 去掉提示词开头的来源注释（<!-- -->），不把它发给 LLM；
# - 没有复制读写 tracker.db 的 pending 和 extract；文件后半部分（Pydantic 模型、PROMPT_VERSION、evidence、
#   extract_jd 的重试）是 workflow 新写的（§8「LLM 抽取」）。

"""让 LLM 区分必须项和加分项、判断岗位方向，并核对回复。

LLM 给出的技能必须能在 JD 原文里找到，否则丢弃。没有 LLM 时，词表匹配的结果照常可用。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from workflow import config
from workflow.extract.rules import Taxonomy, _pattern, find
from workflow.jd.clean import NEEDS, split_sections
from workflow.llm import client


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


# ---------- 以下为 workflow 新写（§8「LLM 抽取」）----------

PROMPT_VERSION = 1      # 改了提示词就加 1，同一份 JD 会按新版本重新抽取

# 方向沿用 tracker 词表的 9 个名称（用户决定，替代文档 §8 的 7 个 snake_case 名称）；测试保证和词表一致
Direction = Literal["AI Engineering", "Machine Learning", "Data Science", "Data Analytics", "Data Engineering",
                    "Backend", "Full-Stack / Frontend", "Software Engineering", "Other"]


class JDExtraction(BaseModel):
    """LLM 回复的结构校验。之后 parse_reply 再核对技能是否在原文里。"""
    model_config = ConfigDict(extra="ignore")

    direction: Direction
    must_have: list[list[str] | str] = Field(max_length=15)
    nice_to_have: list[list[str] | str] = Field(max_length=15)


@dataclass
class Extraction:
    requirements: Requirements
    evidence: dict[str, str]                         # 技能 → JD 原句
    replies: list[client.LLMReply] = field(default_factory=list)


class ExtractionFailed(Exception):
    """重试后回复仍不合格。replies 里是这几次的用量，调用方要记账。"""

    def __init__(self, message: str, replies: list[client.LLMReply]):
        super().__init__(message)
        self.replies = replies


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+|\n", text) if s.strip()]


def evidence(requirements: Requirements, text: str, taxonomy: Taxonomy) -> dict[str, str]:
    """每个技能所在的 JD 原句，用于匹配理由（§8）。先找要求段落：职责里提到的语言不一定是要求。"""
    found: dict[str, str] = {}
    needs = [f"{heading}\n{body}" for heading, kind, body in split_sections(text) if kind == "keep" and NEEDS.search(heading)]
    sentences = _sentences("\n".join(needs)) + _sentences(text)
    for group in requirements.must_have + requirements.nice_to_have:
        for name in group:
            pattern = taxonomy.technical.get(name) or _pattern(name, None)
            sentence = next((s for s in sentences if pattern.search(s)), None)
            if sentence:
                found[name] = sentence[:300]
    return found


def user_message(title: str, text: str) -> str:
    return f"Job title: {title}\n\nJob description:\n{text}"


def extract_jd(title: str, text: str, taxonomy: Taxonomy, *, prompt: str | None = None) -> Extraction:
    """调 LLM 抽取一份 JD。回复格式不对时重试 MAX_RETRIES 次，仍不对抛 ExtractionFailed；
    网络或 HTTP 错误抛 client.LLMCallError，之前格式不对的那几次回复挂在它的 replies 上，调用方要记账。"""
    prompt = prompt or build_prompt(taxonomy)
    replies: list[client.LLMReply] = []
    problem = ""
    for _ in range(config.MAX_RETRIES + 1):
        try:
            reply = client.chat(prompt, user_message(title, text), max_tokens=config.LLM_MAX_TOKENS,
                                json_mode=config.LLM_JSON_MODE)
        except client.LLMCallError as exc:
            exc.replies = replies          # 前几次格式不对的回复也要记账
            raise
        replies.append(reply)
        try:
            raw = reply.text
            JDExtraction.model_validate(json.loads(raw[raw.find("{"):raw.rfind("}") + 1], strict=False))
            requirements = parse_reply(raw, text, taxonomy)
        except (ValueError, ValidationError) as exc:
            problem = type(exc).__name__
            continue
        return Extraction(requirements, evidence(requirements, text, taxonomy), replies)
    raise ExtractionFailed(f"回复格式不对（{problem}）", replies)
