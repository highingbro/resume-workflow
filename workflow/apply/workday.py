"""Workday 申请页上每个字段填什么（§20）。

页面自带的字段编号（data-fkit-id）在各公司的招聘站上是一样的，所以按编号取值，不看标签、不用 LLM。
认不出的编号不返回值，留给我自己填。公司自己出的问题和自愿披露是第 2 阶段的事。
"""

from __future__ import annotations

import re

from workflow.apply import options
from workflow.apply.profile import Profile

_SINGLE = {
    "country--country": "profile.country",
    "name--legalName--firstName": "profile.first_name",
    "name--legalName--lastName": "profile.last_name",
    "address--addressLine1": "profile.address_line1",
    "address--city": "profile.city",
    "address--countryRegion": "profile.state",
    "address--postalCode": "profile.zip",
    "phoneNumber--phoneNumber": "profile.phone",
    "socialNetworkAccounts--linkedInAccount": "profile.linkedin",
}
_PHONE_TYPE = "phoneNumber--phoneType"           # 页面要求选一种，资料里的号码是手机


def _digits(phone: str) -> str:
    """区号在另一个字段里，这里只要后十位。"""
    digits = re.sub(r"\D", "", phone)
    return digits[-10:] if len(digits) in (10, 11) else phone


def fields(profile: Profile, ids: list[str]) -> dict[str, str]:
    """当前页这些字段的值。没有值、认不出的都不在结果里。"""
    found = {i: profile.value(_SINGLE[i]) for i in ids if i in _SINGLE}
    found |= {i: profile.value("profile.email") for i in ids if i.startswith("emailAddress--")}      # 多数公司直接用账号的邮箱，没有这一栏
    if state := found.get("address--countryRegion"):
        found["address--countryRegion"] = options.STATES.get(state.upper(), state)
    if phone := found.get("phoneNumber--phoneNumber"):
        found["phoneNumber--phoneNumber"] = _digits(phone)
        if _PHONE_TYPE in ids:
            found[_PHONE_TYPE] = "Mobile"
    elif _PHONE_TYPE in ids and profile.value("profile.phone"):
        found[_PHONE_TYPE] = "Mobile"
    return {i: value for i, value in found.items() if value}


def _month(value: str | None) -> list[str] | None:
    """2025-06 → ["6", "2025"]，对应页面上的月和年两格。"""
    found = re.match(r"(\d{4})-(\d{2})", value or "")
    return [str(int(found[2])), found[1]] if found else None


def _present(item: dict) -> dict:
    return {key: value for key, value in item.items() if value not in (None, "")}


def work(profile: Profile) -> list[dict]:
    """工作经历，最近的在前面。没有结束时间的算在职。"""
    result = []
    for i in range(len(profile.data["profile"].get("employment") or [])):
        value = lambda key: profile.value(f"profile.employment.{i}.{key}")       # noqa: B023, E731
        end = _month(value("end_date"))
        result.append(_present({"companyName": value("company"), "jobTitle": value("title"), "location": value("location"),
                                "currentlyWorkHere": end is None, "startDate": _month(value("start_date")), "endDate": end,
                                "roleDescription": value("description")}))
    return [item for item in result if item.get("companyName")]


def education(profile: Profile) -> list[dict]:
    """学历，现在的学校在前面。学校这一栏有的公司是文本框，有的要搜索，两种编号都给。

    instead 是选项里没有时换着试的：学校去掉开头的 The；专业用我自己定的备选（major_alternatives），不是程序猜的。
    """
    others = profile.data["profile"].get("major_alternatives")
    majors = [str(o) for o in others if str(o).strip()] if isinstance(others, list) else []
    result = []
    for prefix in ["profile", *(f"profile.previous_education.{i}" for i in range(len(profile.data["profile"].get("previous_education") or [])))]:
        value = lambda key: profile.value(f"{prefix}.{key}")                     # noqa: B023, E731
        school, start, end = value("school"), _month(value("enroll_date")), _month(value("grad_date"))
        shorter = [school[4:]] if school and school.lower().startswith("the ") else []
        result.append(_present({"instead": {"school": shorter, "fieldOfStudy": majors}, "schoolName": school, "school": school, "degree": value("degree"), "fieldOfStudy": value("major"),
                                "gradeAverage": value("gpa"), "firstYearAttended": start and start[1:], "lastYearAttended": end and end[1:]}))
    return [item for item in result if item.get("schoolName")]


SECTIONS = {
    "workExperience": work,
    "education": education,
    "websites": lambda profile: [{"url": url}] if (url := profile.value("profile.github")) else [],
}


def page(profile: Profile, ids: list[str], sections: list[str]) -> dict:
    """插件要的这一页的全部内容。只返回页面上真有的字段和段落。"""
    return {"fields": fields(profile, ids), "sections": {name: SECTIONS[name](profile) for name in sections if name in SECTIONS}}
