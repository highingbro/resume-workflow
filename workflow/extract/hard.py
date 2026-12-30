"""漏斗第 4 阶段：JD 正文里的硬条件（§8）。只用正则，不花钱。

原则是宁放过不错杀：只认明确的句式；同一份 JD 里只要有一处条件符合就保留；信息不明就保留。
句式依据 2026-12-14 读到的 156 份真实 JD；测试里的例子是按这些写法改写的虚构句子。

- 毕业时间：解析「graduating between X and Y」「graduation date by X」「X or later」「class of YYYY」等窗口，
  用户的毕业年月落在所有窗口之外才过滤；提到了毕业时间却解析不出窗口的，保留并标记。
- 学位：写明只招 PhD（pursuing a PhD、PhD students only），且全文没提 Master 才过滤。
- 年级：写明只招大一、大二的过滤；要求是本科某个年级（如 rising senior）、全文没提研究生的也过滤。
  「更希望大二、大三」这类偏好不算。只写了在读本科、没写年级的保留并标记：不少公司只是习惯这么写，硕士也收。
- 学期：只在汇总表没给出学期时（N/A 或来自公司接口）才看 JD；毕业时间句子里的学期不算。

查的是全文（clean.rule_text），不是发给 LLM 的那部分：有公司把招哪个学期写在公司介绍段里。
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field

from workflow.filters import is_remote, region
from workflow.settings import JobCriteria

RULES_VERSION = "5"     # 规则改了就加 1，已检查过的岗位会按新规则重查


def check_version(criteria: JobCriteria) -> str:
    """规则版本加求职条件的摘要：规则或条件（毕业时间、学期）任何一个变了，岗位都要重查。"""
    digest = hashlib.sha256(criteria.model_dump_json().encode()).hexdigest()[:8]
    return f"{RULES_VERSION}-{digest}"


# ---------- 日期与窗口 ----------

_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}
# 学期对应的月份范围，故意取宽：窗口越宽越不容易误过滤
_SEASONS = {"spring": (1, 6), "summer": (5, 9), "fall": (8, 12), "autumn": (8, 12), "winter": (1, 15)}
_SEASON = r"(?:spring|summer|fall|autumn|winter)"
_MONTH = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sept?|oct|nov|dec)[a-z]*\.?"
DATE = (rf"(?:(?:{_MONTH}|{_SEASON}(?:\s*/\s*{_SEASON})*)\s*,?\s*(?:20\d\d|'\d\d)"
        rf"|(?:{_MONTH}|{_SEASON})\s+of\s+20\d\d|20\d\d)")


def _month_index(year: int, month: int) -> int:
    return year * 12 + month - 1


def date_window(text: str) -> tuple[int, int]:
    """「December 2027」「Spring 2028」「spring/summer 2028」「'27」「2028」→ (起, 止) 月序号。"""
    text = text.lower().replace(" of ", " ")
    year_text = re.search(r"(20\d\d|'\d\d)", text)[1]
    year = int(year_text) if len(year_text) == 4 else 2000 + int(year_text[1:])
    month = re.match(rf"\s*({_MONTH})", text)
    if month:
        m = _MONTHS[month[1][:3]]
        return _month_index(year, m), _month_index(year, m)
    seasons = re.findall(_SEASON, text)
    if seasons:
        spans = [_SEASONS[s] for s in seasons]
        return _month_index(year, min(a for a, _ in spans)), _month_index(year, max(b for _, b in spans))
    return _month_index(year, 1), _month_index(year, 12)


_GRAD = r"(?:graduat\w*|graduation)(?:\s+dates?)?(?:\s+(?:is|of|must\s+be|should\s+be))?"
_SLOT = rf"(?:the\s+)?({DATE})"                                  # 允许「in the Fall of 2027」
_OR = r"\s*(?:,|or|and)\s*(?:(?:in|by)\s+)?"                    # 「X or in the Y」「X, Y」
_WINDOW_PATTERNS = [
    # between X and Y / X - Y
    (re.compile(rf"{_GRAD}\s+(?:between|from)\s+{_SLOT}\s*(?:and|to|through|-|–|—)\s*{_SLOT}", re.I), "range"),
    (re.compile(rf"{_GRAD}\s*(?:(?:in|of)\b|:)?\s*{_SLOT}\s*(?:-|–|—|to|through)\s*{_SLOT}", re.I), "range"),
    # by / before / no later than X
    (re.compile(rf"{_GRAD}\s+(?:by|before|no\s+later\s+than|prior\s+to)\s+{_SLOT}", re.I), "by"),
    # X or later / after X
    (re.compile(rf"{_GRAD}\s*(?:(?:in|of)\b|:)?\s*{_SLOT}\s+or\s+(?:later|after)", re.I), "after"),
    (re.compile(rf"{_GRAD}\s+(?:after|no\s+earlier\s+than|on\s+or\s+after)\s+{_SLOT}", re.I), "after"),
    # (in) X (or Y)
    (re.compile(rf"{_GRAD}\s*(?:(?:in|of)\b|:)?\s*{_SLOT}(?:{_OR}{_SLOT})?", re.I), "in"),
    (re.compile(r"\bclass\s+of\s+(20\d\d)", re.I), "in"),
]
_ONE_MONTH_SLACK = 2
_GRAD_MENTION = re.compile(r"(?:expected|anticipated)\s+graduation|graduation\s+date|\bgraduating\b|\bclass of\b", re.I)
_PAY = re.compile(r"\$|\bpay\b|salary|compensation|hourly|per hour", re.I)


def _sentences(text: str) -> list[str]:
    text = re.sub(r"\bPh\.\s?D\.?", "PhD", text, flags=re.I)     # 不在 Ph.D. 的句点处断开
    return [s for s in re.split(r"(?<=[.!?])\s+|\n|;", text) if s.strip()]


def graduation_windows(text: str) -> tuple[list[tuple[int | None, int | None]], bool]:
    """返回 (窗口列表, 是否带年份地提到了毕业时间)。窗口两端为 None 表示不限。说薪资的句子不算。"""
    windows: list[tuple[int | None, int | None]] = []
    mentioned = False
    for sentence in _sentences(text):
        if _PAY.search(sentence):
            continue
        # 只有写了年份才算在限制毕业时间；「毕业时间请写在简历上」不算
        mentioned |= bool(_GRAD_MENTION.search(sentence) and re.search(r"20\d\d|'\d\d", sentence))
        taken: list[tuple[int, int]] = []          # 已被前面的句式用掉的位置，后面的句式不再重复解析
        for pattern, kind in _WINDOW_PATTERNS:
            for match in pattern.finditer(sentence):
                if any(a < match.end() and match.start() < b for a, b in taken):
                    continue
                taken.append(match.span())
                first = date_window(match[1])
                second = date_window(match[2]) if match.lastindex and match.lastindex >= 2 and match[2] else None
                if kind == "range":
                    windows.append((first[0], second[1]))
                elif kind == "by":
                    windows.append((None, first[1]))
                elif kind == "after":
                    windows.append((first[0], None))
                else:   # 「Spring 2028 or Fall 2027」：先写晚的也一样
                    lo, hi = min(first[0], (second or first)[0]), max(first[1], (second or first)[1])
                    # 只写一个月份的（graduation date: May 2028）指的是那一届，差一两个月的也算
                    slack = _ONE_MONTH_SLACK if lo == hi else 0
                    windows.append((lo - slack, hi + slack))
    return windows, mentioned


def graduation_check(text: str, graduation: str) -> tuple[str | None, bool]:
    """(过滤原因, 是否标记为毕业时间不明)。"""
    year, month = map(int, graduation.split("-"))
    mine = _month_index(year, month)
    windows, mentioned = graduation_windows(text)
    if not windows:
        return None, mentioned
    if any((lo is None or lo <= mine) and (hi is None or mine <= hi) for lo, hi in windows):
        return None, False
    return "graduation", False


# ---------- 学位 ----------

_PHD_REQUIRED = re.compile(
    r"\b(?:pursuing|enrolled\s+in(?:\s+or\s+have\s+completed)?|currently\s+in|candidate\s+for|working\s+towards?|attain|"
    r"obtain(?:ing)?|completing),?\s+(?:a\s+|an\s+|your\s+)?(?:final[- ]year\s+)?(?:ph\.?\s?d|doctoral|doctorate)"
    r"|\bminimum\s+education(?:\s+level)?\s*:\s*ph\.?\s?d"
    r"|\blooking\s+for\s+ph\.?\s?d\.?\s+(?:research\s+)?(?:interns?|students?|candidates?)"
    r"|\bph\.?\s?d\.?\s+(?:students?|candidates?)\s+only\b"
    r"|\bonly\s+(?:open\s+to\s+|accepting\s+)?ph\.?\s?d\.?\s+(?:students?|candidates?)"
    r"|^\W*(?:current\s+)?ph\.?\s?d\.?\s+(?:students?|candidates?)\b", re.I | re.M)
_MASTER = re.compile(r"\bmaster'?s?\b|\bmasters\b|\bm\.s\.|\bmsc?\b(?!\s+(?:office|excel|word|sql|teams))|\bm\.eng\b",
                     re.I)


_PHD_TITLE = re.compile(r"\bph\.?\s?d\b", re.I)
_LOWER_DEGREE = re.compile(r"\b(?:b\.?s\.?|bsc|bachelor'?s?|undergrad\w*|graduate)\b", re.I)


# 要求类的小标题；PhD 写在 Preferred Qualifications 这类标题下面，就只是优先条件
_NEEDS_HEADING = re.compile(r"^\W*(?=.{0,60}$).*\b(?:qualifications?|requirements?|required|minimum|nice\s+to\s+have|bonus)\b.*$",
                            re.I | re.M)
_SOFT_HEADING = re.compile(r"\b(?:preferred|desired|nice\s+to\s+have|bonus)\b", re.I)


def _only_preferred(text: str, position: int) -> bool:
    """这个位置上方最近的要求类小标题，是不是 Preferred Qualifications 这一类。"""
    headings = [h[0] for h in _NEEDS_HEADING.finditer(text, 0, position)]
    return bool(headings and _SOFT_HEADING.search(headings[-1]))


def _requires_phd(text: str) -> bool:
    return any(not _only_preferred(text, found.start()) for found in _PHD_REQUIRED.finditer(text))


def degree_reason(text: str, title: str = "") -> str | None:
    """正文明确要求 PhD，或职位名写着 PhD；正文或职位名提到硕士的都保留。"""
    if _MASTER.search(text) or _MASTER.search(title):
        return None
    named = _PHD_TITLE.search(title) and not _LOWER_DEGREE.search(title)
    return "phd_only" if named or _requires_phd(text) else None


# ---------- 年级 ----------

_LOWER_YEARS_ONLY = re.compile(
    r"\b(?:only\s+(?:open\s+)?(?:to|for)\s+|must\s+be\s+(?:a\s+)?|exclusively\s+for\s+)"
    r"(?:current\s+)?(?:freshm[ae]n|sophomores?|first[- ]year|second[- ]year|first[- ]\s*(?:and|or)\s*second[- ]year)"
    r"|\b(?:freshm[ae]n|sophomores?|first[- ]year|second[- ]year)(?:\s+(?:and|or)\s+(?:freshm[ae]n|sophomores?|"
    r"second[- ]year))?\s+(?:undergraduate\s+)?(?:students?\s+)?only\b", re.I)


_YEAR = r"(?:sophomores?|juniors?|seniors?)"
_STAFF = r"(?!\s+(?:[\w-]+\s+)?(?:engineer|developer|analyst|scientist|staff|team|leader|manag|level\b|colleague|member|consultant))"
_CLASS_YEAR = re.compile(
    rf"\b(?:rising|college|university|undergraduate|incoming)\s+(?:college\s+)?{_YEAR}\b"
    rf"|\b{_YEAR}(?:\s*(?:,|/|or|and|,\s*or|,\s*and)\s*(?:an?\s+)?(?:rising\s+)?{_YEAR})+\b{_STAFF}"
    rf"|\b(?:junior|senior|sophomore)[- ](?:year|standing|status|level\s+student)\b"
    rf"|\bmust\s+be\s+(?:an?\s+)?(?:current\s+)?{_YEAR}\b{_STAFF}", re.I)
_BACHELOR = re.compile(
    r"\b(?:pursuing|enrolled|working\s+towards?|completing|candidate|attending|student)\b[^\n]{0,80}?"
    r"\b(?:bachelor|undergraduate|b\.?s\.?\b|b\.?a\.?\b)|\bundergraduate\s+students?\b", re.I)
# 提到这些就说明不只招本科生
_BEYOND_BACHELOR = re.compile(
    r"\bmaster|\bm\.?s\.?c?\b(?!\s+(?:office|excel|word|sql|teams|project))|\bm\.?eng\b|\bmba\b|\bph\.?\s?d|\bdoctora"
    r"|(?<!recent )(?<!new )\bgraduate[-\s]+(?:student|degree|program|level|school|stud|standing)|\bgraduate\s+(?:or|and|/)\s*undergraduate"
    r"|\bundergraduate\s+students\s+must\b"
    r"|\bundergraduate\s*(?:/|,|or|and)\s*(?:a\s+)?graduate|\bgrad\s+students?|\badvanced\s+degree|\bpost-?graduate"
    r"|\b(?:or|and)\s+(?:higher|above|beyond|greater)\b|\bbachelor\S*\s+or\s+better|\ball\s+(?:degree\s+)?levels", re.I)
# 这一句只是偏好，或者说的是最低要求、也收应届毕业生：硕士可能也行，不过滤，只标记
_WISH = re.compile(r"\bdesired|\b(?:recent|new)\s+(?:college\s+)?grad|\bor\s+graduates?\b|\bor\s+graduated\b"
                   r"|\bcompleted\s+(?:at\s+least\s+)?(?:their\s+|the\s+|your\s+|an?\s+)?(?:sophomore|junior)|\bprefer|\bideal|\bwelcome|\bencourag|\ba\s+plus\b|\bpriorit|\btypically|\bsuch\s+as\b", re.I)


def _line(text: str, found: re.Match) -> str:
    end = text.find("\n", found.end())
    return text[text.rfind("\n", 0, found.start()) + 1:end if end >= 0 else len(text)]


def undergraduate_only(text: str, title: str = "") -> str | None:
    """'year'：要求是本科某个年级，或职位名写明招本科生；'bachelor'：只写了在读本科；None：提到了研究生，或没写学历。"""
    if _BEYOND_BACHELOR.search(f"{title}\n{text}"):
        return None
    years = [y for y in _CLASS_YEAR.finditer(text) if not re.search(r"\$\s?\d", _line(text, y))]     # 各年级的工资不是要求
    if _CLASS_YEAR.search(title) or re.search(r"\bundergrad", title, re.I) or any(not _WISH.search(_line(text, y)) and not _only_preferred(text, y.start()) for y in years):
        return "year"
    return "bachelor" if years or _BACHELOR.search(text) else None


def year_level_reason(text: str, title: str = "") -> str | None:
    return "year_level" if _LOWER_YEARS_ONLY.search(text) or undergraduate_only(text, title) == "year" else None


# ---------- 学期 ----------

_TERM = re.compile(rf"\b({_SEASON}(?:\s*/\s*{_SEASON})*)\s*(20\d\d|'\d\d)\b", re.I)
_NOT_ABOUT_INTERNSHIP = re.compile(r"graduat|degree|class of|return(?:ing)? to school|complete your", re.I)


def jd_terms(text: str) -> set[str]:
    """JD 里提到的学期，如 {'Summer 2027'}；毕业时间、学位句子里的不算。"""
    terms = set()
    for sentence in _sentences(text):
        if _NOT_ABOUT_INTERNSHIP.search(sentence):
            continue
        for seasons, year in _TERM.findall(sentence):
            full_year = year if len(year) == 4 else f"20{year[1:]}"
            for season in re.findall(_SEASON, seasons, re.I):
                terms.add(f"{season.capitalize().replace('Autumn', 'Fall')} {full_year}")
    return terms


def jd_term_reason(text: str, locations: list[str], criteria: JobCriteria, title: str = "") -> str | None:
    """职位名也算：实测有 JD 正文还写着 Summer 2026，职位名已改成 Summer 2027。"""
    found = jd_terms(f"{title}\n{text}")
    if not found:
        return None
    wanted = {t.lower() for t in criteria.terms_any}
    remote_only = {t.lower() for t in criteria.terms_remote_only}
    if any(t.lower() in wanted for t in found):
        return None
    if any(t.lower() in remote_only for t in found):
        return None if any(is_remote(loc) and region(loc) != "non_us" for loc in locations) else "term_not_remote"
    return "term"


# ---------- 合起来 ----------

@dataclass
class RuleResult:
    reason: str | None                 # 过滤原因（不带前缀）；None 表示保留
    flags: list[str] = field(default_factory=list)


def check(text: str, listing_terms: list[str], locations: list[str], criteria: JobCriteria,
          title: str = "") -> RuleResult:
    grad_reason, grad_unclear = graduation_check(text, criteria.graduation)
    known_terms = [t for t in listing_terms if re.search(rf"{_SEASON}\s+20\d\d", t, re.I)]
    for reason in (
        grad_reason,
        degree_reason(text, title),
        year_level_reason(text, title),
        None if known_terms else jd_term_reason(text, locations, criteria, title),   # 汇总表给了学期就以它为准
    ):
        if reason:
            return RuleResult(reason)
    flags = {"graduation_unclear": grad_unclear, "bachelor_only": undergraduate_only(text, title) == "bachelor"}
    return RuleResult(None, [name for name, on in flags.items() if on])
