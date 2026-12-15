# 来源：application-tracker 的 tracker/jd.py（html_to_text、_TextExtractor），commit ecc67de。
# 改动：只复制了 HTML 转文本的部分，没有复制写 tracker.db 的 save_jd。

"""JD 正文的清洗：HTML 转纯文本，保留分段和列表，后面要靠它区分必须项和加分项。"""

from __future__ import annotations

import re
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
