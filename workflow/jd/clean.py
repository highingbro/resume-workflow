# 来源：application-tracker 的 tracker/jd.py（html_to_text、_TextExtractor），commit ecc67de。
# 改动：只复制了 HTML 转文本的部分，没有复制写 tracker.db 的 save_jd。
# 文件后半部分「按标题分段」是 workflow 新写的（§6「清洗」），不来自 tracker。

"""JD 正文的清洗：HTML 转纯文本，保留分段和列表；再按标题分段，只留职责和要求。"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from html.parser import HTMLParser

_BLOCK_TAGS = {"p", "div", "ul", "ol", "table", "tr", "section", "h1", "h2", "h3", "h4", "h5", "h6"}


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._skip += 1
        elif tag == "li":
            self.parts.append("\n- ")
        elif tag == "br" or tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self._skip = max(0, self._skip - 1)
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._skip:
            # 源码里的换行只是排版，真正的分行由标签决定
            self.parts.append(re.sub(r"\s+", " ", data))


def html_to_text(html: str) -> str:
    """转成纯文本，保留分段和列表，后面要靠它区分必须项和加分项。"""
    if "<" not in html:
        return html.strip()
    parser = _TextExtractor()
    parser.feed(html)
    parser.close()
    text = re.sub(r"\n- \s*\n+\s*", "\n- ", "".join(parser.parts))  # <li><p>…</p></li>
    lines = [re.sub(r"[ \t ]+", " ", line).strip() for line in text.split("\n")]
    lines = [line for line in lines if line != "-"]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


# ---------- 以下为 workflow 新写：按标题分段（§6「清洗」）----------

# 标题匹配这些词的段落保留；匹配下一组的丢掉；两组都不匹配的标题算「其他」
_KEEP = re.compile(
    r"responsibilit|what you(?:'|’)?ll do|what you will do|the role|about the role|your role|role overview|"
    r"summary|overview|description|the opportunity|the position|the job|position|internship|"
    r"about the team|about you|qualifications?|requirements?|what you(?:'|’)?ll bring|what you bring|"
    r"what we(?:'|’)?re looking for|who you are|minimum|basic|preferred|nice to have|nice-to-have|bonus|plus|"
    r"skills|experience|what you(?:'|’)?ll need|you have|you will|duties|day to day|key tasks", re.I)
_DROP = re.compile(
    r"^about\s+(?!(?:the|this|our)\s+(?:role|job|position|team|internship|opportunity|program)\b|you\b)|"
    r"about us|about the company|who we are|our company|our mission|benefits|perks|compensation|"
    r"pay range|salary|pay transparency|equal (?:employment )?opportunity|\beeo?\b|accommodation|privacy|"
    r"e-?verify|disclaimer|how to apply|application process|life at|why join|why work", re.I)
_COMPANY = re.compile(r"^about\b|who we are|our (company|mission|values|story)|life at|why (join|work)", re.I)
# 「保留」类里写任职要求的那些标题
NEEDS = re.compile(r"qualif|requirement|skills|minimum|preferred|basic|nice.to.have|you have|you bring|"
                   r"you(?:'|’)?ll (?:need|bring)|looking for|who you are|about you|experience", re.I)
_MIN_KEPT_CHARS = 300   # 保留下来的段落太短，多半是标题认错了，放宽范围
_THIN_CHARS = 1_000     # 不到这么长、又不到全文一半的，也当作认错了


@dataclass(frozen=True)
class CleanJD:
    text: str
    sections: list[dict]    # 全部段落 [{"heading", "kind": keep/drop/other, "text"}]，规则阶段查全文
    jd_hash: str


def _is_heading(line: str) -> bool:
    """短、不是列表项、不以句号结尾的行，才可能是标题。"""
    stripped = line.strip().rstrip(":：").strip()
    return (0 < len(stripped) <= 80 and not line.lstrip().startswith("- ")
            and not stripped.endswith((".", "!", "?", ",", ";")) and len(stripped.split()) <= 10)


def _kind(heading: str) -> str:
    if _DROP.search(heading):
        return "drop"       # 「About the role」先被 _KEEP 认出；「About us」两组都匹配时按丢弃处理
    if _KEEP.search(heading):
        return "keep"
    return "other"


def split_sections(text: str) -> list[tuple[str, str, str]]:
    """[(标题, 类别, 正文)]。第一个标题之前的文字归在标题为空、类别为 other 的段里。"""
    sections: list[tuple[str, str, list[str]]] = [("", "other", [])]
    for line in text.split("\n"):
        if _is_heading(line) and _kind(line) != "other":
            heading = line.strip().rstrip(":：").strip()
            sections.append((heading, _kind(heading), []))
        else:
            sections[-1][2].append(line)
    return [(h, k, "\n".join(body).strip()) for h, k, body in sections if h or "\n".join(body).strip()]


def clean_jd(text: str, max_chars: int) -> CleanJD:
    """发给 LLM 的文本：先只留「保留」类段落；剩得太少就改为去掉「丢弃」类段落；还是太少就用全文。后两种截断到 max_chars。

    最后一步是因为认不出的标题会并进前一段：实测有公司的岗位介绍跟在 Salary Range 后面，被整段当成薪资。
    全部段落都存进 sections（带类别）。规则阶段查全部段落：实测有公司把「招哪个学期」写在公司介绍段里。
    """
    sections = split_sections(text)
    kept = [(h, body) for h, kind, body in sections if kind == "keep" and body]
    joined = "\n\n".join(f"{h}\n{body}" for h, body in kept)
    total = sum(len(body) for _, _, body in sections)
    for kinds in (("keep", "other"), ("keep", "other", "drop")):
        if len(joined) >= _THIN_CHARS or (len(joined) >= _MIN_KEPT_CHARS and len(joined) * 2 >= total):
            break
        kept = [(h, body) for h, kind, body in sections if kind in kinds and body]
        joined = "\n\n".join(f"{h}\n{body}" if h else body for h, body in kept)[:max_chars]
    joined = joined.strip()
    return CleanJD(joined, [{"heading": h, "kind": kind, "text": body} for h, kind, body in sections],
                   hashlib.sha256(joined.encode("utf-8")).hexdigest())


def company_text(sections: list[dict]) -> str:
    """介绍公司的段落，写「为什么想来这家公司」时用：第一个标题之前的，和「About us」这类标题下面的。cleaned_text 里通常没有它们。"""
    return "\n".join(s["text"] for s in sections if s["kind"] != "keep" and (not s["heading"] or _COMPANY.search(s["heading"])))


def rule_text(sections: list[dict]) -> str:
    """规则阶段要查的文本：全部段落，包括「丢弃」类。

    2026-12-14 用 45 份真实 JD 实测：有公司把「招 Fall '26 和 Summer '27 实习生」写在 About 公司段里。
    规则只是正则匹配，不花 token，查全文的代价很小。
    """
    return "\n\n".join(f"{s['heading']}\n{s['text']}".strip() for s in sections)
