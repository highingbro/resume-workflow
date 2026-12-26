"""漏斗第 1 阶段：元数据过滤（§8）。只看结构化字段和职位名，不读 JD，不花钱。

原则是宁放过不错杀：信息不明确就保留，交给后面的阶段处理。每次过滤都返回原因，写进 jobs.filter_reason。
"""

from __future__ import annotations

import re

from workflow.settings import JobCriteria
from workflow.sources.base import Posting

META_PREFIX = "meta:"   # 第 1 阶段的原因都带这个前缀，每次运行可以按最新的求职条件重算

# ---------- 类别 ----------

KEEP_CATEGORIES = {"ai/ml/data", "software"}
# 汇总表里同一类别的其他写法（2026-12-14 实测）
_CATEGORY_ALIASES = {
    "software engineering": "software",
    "data science, ai & machine learning": "ai/ml/data",
}
_KNOWN_CATEGORIES = KEEP_CATEGORIES | {"hardware", "product", "quant", "product management"}


def category_reason(category: str | None) -> str | None:
    if not category:
        return None
    name = _CATEGORY_ALIASES.get(category.strip().lower(), category.strip().lower())
    if name in KEEP_CATEGORIES or name not in _KNOWN_CATEGORIES:
        return None                       # 新出现的类别不认识，先保留
    return "category"


# ---------- 学位 ----------

def degree_reason(degrees: list[str]) -> str | None:
    """汇总表的 degrees 只有 PhD 时过滤（§8）；空列表是信息不明，保留。"""
    return "phd_only" if degrees and all(d.strip().lower() == "phd" for d in degrees) else None


# ---------- 职位名 ----------

_INTERN = re.compile(r"\b(intern|interns|internship|internships|co-?op)\b", re.I)
_NOT_INTERN = re.compile(r"\b(new grads?|new graduates?|full[- ]time)\b", re.I)


def title_reason(title: str) -> str | None:
    """写了 new grad 或 full-time、又没写实习的才过滤。汇总表本身是实习列表，没写 intern 也保留。"""
    return "not_internship" if _NOT_INTERN.search(title) and not _INTERN.search(title) else None


# ---------- 地点 ----------

_US_STATES = {
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA", "HI", "ID", "IL", "IN", "IA", "KS", "KY", "LA",
    "ME", "MD", "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ", "NM", "NY", "NC", "ND", "OH", "OK",
    "OR", "PA", "RI", "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY", "DC", "PR",
}
_US_STATE_NAMES = {
    "alabama", "alaska", "arizona", "arkansas", "california", "colorado", "connecticut", "delaware", "florida",
    "georgia", "hawaii", "idaho", "illinois", "indiana", "iowa", "kansas", "kentucky", "louisiana", "maine",
    "maryland", "massachusetts", "michigan", "minnesota", "mississippi", "missouri", "montana", "nebraska",
    "nevada", "new hampshire", "new jersey", "new mexico", "new york", "north carolina", "north dakota", "ohio",
    "oklahoma", "oregon", "pennsylvania", "rhode island", "south carolina", "south dakota", "tennessee", "texas",
    "utah", "vermont", "virginia", "washington", "west virginia", "wisconsin", "wyoming", "district of columbia",
    "puerto rico",
}
_US_NAMES = {"us", "usa", "u.s.", "u.s.a.", "united states", "united states of america", "america",
             "nyc", "sf", "la", "south sf", "bay area", "sf bay area"}
_CA_PROVINCES = {"AB", "BC", "MB", "NB", "NL", "NS", "NT", "NU", "ON", "PE", "QC", "SK", "YT"}
_COUNTRIES = {
    "canada", "uk", "united kingdom", "england", "scotland", "wales", "ireland", "france", "germany", "netherlands",
    "belgium", "switzerland", "austria", "spain", "portugal", "italy", "poland", "czech republic", "czechia",
    "sweden", "norway", "denmark", "finland", "estonia", "romania", "hungary", "greece", "turkey", "israel",
    "united arab emirates", "uae", "saudi arabia", "qatar", "india", "china", "hong kong", "taiwan", "japan",
    "korea", "south korea", "singapore", "malaysia", "indonesia", "philippines", "vietnam", "thailand",
    "australia", "new zealand", "mexico", "brazil", "argentina", "chile", "colombia", "costa rica", "egypt",
    "nigeria", "kenya", "south africa", "luxembourg", "serbia", "ukraine", "bulgaria", "croatia", "lithuania",
    "latvia", "cyprus", "malta", "iceland", "pakistan", "bangladesh", "sri lanka", "russia", "belarus", "slovakia",
    "slovenia", "moldova", "albania", "north macedonia", "montenegro", "bosnia and herzegovina", "kosovo", "monaco",
    "andorra", "san marino", "liechtenstein", "gibraltar", "guernsey", "jersey", "isle of man", "faroe islands", "åland islands",
    "svalbard and jan mayen", "holy see (vatican city state", "armenia", "azerbaijan", "kazakhstan", "peru", "ecuador",
    "uruguay", "panama", "guatemala", "dominican republic", "morocco", "ghana", "jordan", "lebanon", "kuwait", "bahrain",
    "nepal", "cambodia", "europe", "emea", "apac", "latam",
}
# 只写了城市、没写国家的（2026-12-26 实测有柏林、FI Tampere、Hybrid Paris 等）。和美国城市重名的不放进来，
# 如 Cambridge、Birmingham；Paris, TX 这类写了州的，前面已经认成美国
_FOREIGN_CITIES = re.compile(
    r"\b(?:london|berlin|munich|münchen|hamburg|frankfurt|cologne|stuttgart|paris|bordeaux|lyon|toulouse|amsterdam|rotterdam|"
    r"eindhoven|brussels|zurich|zürich|geneva|lausanne|vienna|madrid|barcelona|lisbon|milan|warsaw|krakow|kraków|wroclaw|"
    r"prague|budapest|bucharest|stockholm|gothenburg|copenhagen|oslo|helsinki|tampere|tallinn|vilnius|dublin|edinburgh|"
    r"tel aviv|dubai|abu dhabi|riyadh|istanbul|bangalore|bengaluru|hyderabad|mumbai|pune|chennai|new delhi|gurgaon|gurugram|"
    r"noida|jaipur|beijing|shanghai|shenzhen|hangzhou|guangzhou|hong kong|taipei|hsinchu|tokyo|osaka|seoul|singapore|"
    r"kuala lumpur|jakarta|manila|ho chi minh|hanoi|bangkok|sydney|auckland|toronto|montreal|ottawa|calgary|"
    r"mexico city|guadalajara|sao paulo|são paulo|nova lima|buenos aires|bogota|bogotá|cairo|nairobi|cape town|johannesburg)\b",
    re.I)
_US_WORDS = re.compile(r"\b(?:usa?|united states)\b|u\.s\.", re.I)
# 单独的国家代码：Madrid, ESP；Auckland, NZ。和美国州代码相同的（CA、DE、IN…）不放进来
_COUNTRY_CODES = {"NZ", "AU", "GB", "FR", "ES", "PL", "FI", "DK", "CZ", "HU", "RO", "JP", "KR", "CN", "TW", "SG", "MX", "BR", "GBR", "FRA", "ESP", "DEU", "ITA", "POL", "NLD", "IRL",
                  "CAN", "MEX", "BRA", "IND", "CHN", "JPN", "KOR", "AUS", "NZL", "SGP", "ISR", "CHE", "SWE", "FIN"}


def region(location: str) -> str:
    """'us'、'non_us' 或 'unknown'。只看最后一段（国家或州），认不出就是 unknown。"""
    text = location.strip()
    remote = re.match(r"remote(?:\s+(?:in|-|–|—|:)\s*|\s*[-(,]\s*)(.+?)\)?$", text, re.I)
    if remote:
        text = remote[1]
    parts = [p.strip() for p in re.split(r",| - | – | — ", text) if p.strip()]
    if not parts:
        return "unknown"
    last = parts[-1]
    if (last.isupper() and last in _US_STATES and len(parts) >= 2) or last.lower() in _US_NAMES | _US_STATE_NAMES:
        return "us"
    if last.lower() in _COUNTRIES or (last.isupper() and last in _CA_PROVINCES and len(parts) >= 2):
        return "non_us"
    if last in _COUNTRY_CODES and len(parts) >= 2:
        return "non_us"
    # 看不出国家时再找国外的城市名；同时提到美国的（如 Dublin or US）信息不明，保留
    return "non_us" if _FOREIGN_CITIES.search(text) and not _US_WORDS.search(text) else "unknown"


def is_remote(location: str) -> bool:
    return bool(re.search(r"\bremote\b", location, re.I))


def location_reason(locations: list[str]) -> str | None:
    """只有全部地点都明确在美国以外才过滤；没有地点是信息不明，保留。"""
    if locations and all(region(loc) == "non_us" for loc in locations):
        return "outside_us"
    return None


# ---------- 学期 ----------

_TERM = re.compile(r"\b(spring|summer|fall|autumn|winter)\s+(20\d\d)\b", re.I)


def term_reason(terms: list[str], locations: list[str], criteria: JobCriteria) -> str | None:
    """Summer 2027 这类学期都保留；只限 remote 的学期要有 remote 地点；其他明确的学期过滤。

    terms 为空或 N/A 时保留；JD 正文里写的学期由规则硬过滤（第 4 阶段）再判断。
    """
    known = [t for t in terms if _TERM.search(t)]
    if not known:
        return None
    wanted = {t.lower() for t in criteria.terms_any}
    remote_only = {t.lower() for t in criteria.terms_remote_only}
    if any(t.lower() in wanted for t in known):
        return None
    if any(t.lower() in remote_only for t in known):
        remote_us = any(is_remote(loc) and region(loc) != "non_us" for loc in locations)
        return None if remote_us else "term_not_remote"
    return "term"


def meta_reason(posting: Posting, criteria: JobCriteria) -> str | None:
    """第 1 阶段的过滤原因；None 表示保留。"""
    for reason in (
        category_reason(posting.category),
        degree_reason(posting.degrees),
        title_reason(posting.title),
        term_reason(posting.terms, posting.locations, criteria),
        location_reason(posting.locations) if criteria.us_only else None,
    ):
        if reason:
            return META_PREFIX + reason
    return None
