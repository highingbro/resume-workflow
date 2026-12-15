"""SimplifyJobs 汇总表：读 dev 分支的 .github/scripts/listings.json，不解析 README（§6）。

逐条用 Pydantic 校验：不合格的记录跳过并计数；不合格比例超过 BAD_RATIO 才判定为「结构变了」，
让这次运行失败，靠 GitHub 的失败通知提醒。
"""

from __future__ import annotations

from datetime import datetime, timezone

from pydantic import BaseModel, ConfigDict, ValidationError, field_validator

from workflow import config, net
from workflow.sources.base import Posting, external_id, platform_of

LISTINGS_URL = ("https://raw.githubusercontent.com/SimplifyJobs/Summer2027-Internships/"
                "dev/.github/scripts/listings.json")


class ListingsFormatChanged(Exception):
    """汇总表整体不合格，多半是上游改了格式。"""


class Listing(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str
    company_name: str
    title: str
    url: str
    locations: list[str]
    terms: list[str]
    category: str
    degrees: list[str]
    active: bool
    is_visible: bool
    date_posted: int          # Unix 秒
    date_updated: int

    @field_validator("company_name", "title")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("不能为空")
        return value.strip()

    @field_validator("url")
    @classmethod
    def _http(cls, value: str) -> str:
        if not value.startswith(("http://", "https://")):
            raise ValueError("不是网址")
        return value.strip()


def parse(records: object) -> tuple[list[Listing], int]:
    """返回 (合格记录, 不合格条数)。整体不合格时抛 ListingsFormatChanged。"""
    if not isinstance(records, list) or not records:
        raise ListingsFormatChanged("顶层不是非空列表")
    good: list[Listing] = []
    for record in records:
        try:
            good.append(Listing.model_validate(record))
        except ValidationError:
            pass
    bad = len(records) - len(good)
    if bad / len(records) > config.BAD_RATIO:
        raise ListingsFormatChanged(f"{bad}/{len(records)} 条不合格")
    return good, bad


def download() -> tuple[list[Listing], int]:
    response = net.get(LISTINGS_URL, timeout=60)
    response.raise_for_status()
    try:
        records = response.json()
    except ValueError as exc:
        raise ListingsFormatChanged("不是 JSON") from exc
    return parse(records)


def to_posting(listing: Listing) -> Posting:
    return Posting(
        source="simplify",
        platform=platform_of(listing.url),
        external_id=external_id(listing.url),
        company=listing.company_name,
        title=listing.title,
        url=listing.url,
        locations=listing.locations,
        date_posted=datetime.fromtimestamp(listing.date_posted, tz=timezone.utc),
        active=listing.active and listing.is_visible,
        terms=listing.terms,
        category=listing.category,
        degrees=listing.degrees,
    )
