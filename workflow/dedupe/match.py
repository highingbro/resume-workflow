"""库内去重（§6）。按顺序匹配，命中任一条就算同一个岗位：

1. (platform, external_id) 相同；
2. 规范化链接相同：clean_job_url，并去掉 utm_*、ref 等追踪参数；
3. job_refs 提取的职位编号有交集，且公司相同、职位名至少一半的词相同；
4. 规范化后的公司名和职位名都相同。

规则 3 比文档多了两个条件（2026-12-14 用汇总表实测）：编号不分公司时，76 个编号被不同公司共用（如 R2026、
JR103632），会把不同公司的岗位合并；限定同公司后，规则 3 独有的约 147 次合并里仍有 53 次职位名完全不同，
因为有的网址里的 UUID 或数字是公司级编号。合并错了用户就看不到被合并掉的岗位，代价比多看一条重复大，
所以再要求职位名相近。年份形状的编号（R2026、JR2027）不算编号。

tracker 里已投递的岗位不在这里查：云端碰不到 tracker.db，由本机在显示时隐藏（§5）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from workflow.dedupe.normalize import job_refs, words
from workflow.jd.fetch import clean_job_url

_TRACKING = {"ref", "refs", "source", "src", "gh_src", "lever-source", "lever-origin", "ashby_jid_source",
             "trk", "trackingid", "jobsource", "codes", "mode", "iis", "iisn", "ccuid", "jobpipeline"}


_YEAR_REF = re.compile(r"^(?:JR|REQ|R)(?:19|20)\d\d$")


def refs(url: str) -> set[str]:
    return {r for r in job_refs(clean_job_url(url)) if not _YEAR_REF.match(r)}


def similar_titles(a: str, b: str) -> bool:
    """较短的职位名里至少一半的词出现在另一个里。"""
    x, y = set(words(a)), set(words(b))
    return bool(x and y) and len(x & y) / min(len(x), len(y)) >= 0.5


def url_norm(url: str) -> str:
    """去掉协议、www、追踪参数和末尾斜杠，只留能定位职位的部分。"""
    parts = urlsplit(clean_job_url(url.strip()))
    host = (parts.hostname or "").lower().removeprefix("www.")
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
             if not k.lower().startswith("utm_") and k.lower() not in _TRACKING]
    path = parts.path.rstrip("/")
    return urlunsplit(("", host, path, urlencode(sorted(query)), "")).lstrip("/")


def company_norm(company: str) -> str:
    return " ".join(words(company))


def title_norm(title: str) -> str:
    return " ".join(words(title))


@dataclass
class JobIndex:
    """已有岗位的四种键 → jobs.id，用来给新读到的岗位找已有记录。"""
    by_external: dict[tuple[str, str], int] = field(default_factory=dict)
    by_url: dict[str, int] = field(default_factory=dict)
    by_ref: dict[tuple[str, str], list[tuple[int, str]]] = field(default_factory=dict)  # (公司, 编号) → [(id, 职位名)]
    by_name: dict[tuple[str, str], int] = field(default_factory=dict)

    def add(self, job_id: int, platform: str, external_id: str | None, url: str, company: str, title: str) -> None:
        if external_id:
            self.by_external.setdefault((platform, external_id), job_id)
        self.by_url.setdefault(url_norm(url), job_id)
        for ref in refs(url):
            self.by_ref.setdefault((company_norm(company), ref), []).append((job_id, title))
        self.by_name.setdefault((company_norm(company), title_norm(title)), job_id)

    def find_exact(self, platform: str, external_id: str | None, url: str) -> int | None:
        """只用规则 1、2：编号或链接完全相同。下线判断只信这两条，避免把同名的新岗位标成下线。"""
        if external_id and (platform, external_id) in self.by_external:
            return self.by_external[(platform, external_id)]
        return self.by_url.get(url_norm(url))

    def find(self, platform: str, external_id: str | None, url: str, company: str, title: str) -> int | None:
        if (found := self.find_exact(platform, external_id, url)) is not None:
            return found
        for ref in refs(url):
            for job_id, known_title in self.by_ref.get((company_norm(company), ref), []):
                if similar_titles(title, known_title):
                    return job_id
        return self.by_name.get((company_norm(company), title_norm(title)))
