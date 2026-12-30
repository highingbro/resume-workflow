# 来源：application-tracker 的 tracker/extract.py（_GAP、Taxonomy、_plain、_pattern、load_taxonomy、find），
# commit ecc67de。
# 改动：只复制了词表匹配的部分；读写 tracker.db 的 update_keywords 没有复制。词表在 data/skill_taxonomy.yaml。

"""用技能词表在 JD 全文里找提到过的技能。不花钱，每次都可以全部重算。

词表格式是「标准名: [别名]」，不区分大小写；R、Go、C 这类容易误判的词用区分大小写的正则（写成 /正则/）。
同义词在这一步归一到标准名（§8）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import yaml

from workflow import config

_GAP = r"(?:[^\S\n]|[-‐-–])+"  # 空格或连字符，不跨行


@dataclass(frozen=True)
class Taxonomy:
    technical: dict[str, re.Pattern]
    soft: dict[str, re.Pattern]
    directions: dict[str, str]

    def canonical(self, name: str) -> str:
        """换成标准名；表里没有的原样返回。"""
        for known, pattern in (self.technical | self.soft).items():
            if name.casefold() == known.casefold() or pattern.fullmatch(name):
                return known
        return name


def _plain(name: str) -> str:
    return f"(?i:{_GAP.join(map(re.escape, name.split()))}s?)"


def _pattern(name: str, aliases: list[str] | None) -> re.Pattern:
    regexes = [a[1:-1] for a in aliases or [] if a.startswith("/") and a.endswith("/")]
    words = [a for a in aliases or [] if not a.startswith("/")]
    options = regexes + [_plain(w) for w in ([] if regexes else [name]) + words]
    return re.compile(rf"(?<!\w)(?:{'|'.join(options)})(?!\w)")


@lru_cache                                          # 导入卡片时每个技能都要查一次词表，不用每次重读文件
def load_taxonomy(path: Path | None = None) -> Taxonomy:
    data = yaml.safe_load(Path(path or config.TAXONOMY_PATH).read_text(encoding="utf-8"))
    return Taxonomy(
        technical={name: _pattern(name, aliases) for group in data["technical"].values() for name, aliases in group.items()},
        soft={name: _pattern(name, aliases) for name, aliases in data["soft"].items()},
        directions=data["directions"],
    )


def find(skills: dict[str, re.Pattern], text: str) -> list[str]:
    return [name for name, pattern in skills.items() if pattern.search(text)]
