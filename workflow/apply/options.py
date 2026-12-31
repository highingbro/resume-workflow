"""把预设或回答对应到表单上的某个选项（§10）。只在本机的 fill 节点和审核页用，结果不进流程状态。

只做规范化和同义词匹配。对不上就返回 None，由我在浏览器里自己选；不按字面相似度选最接近的。
"""

from __future__ import annotations

import re

# 同一行里的说法视为同一项（都是规范化之后的写法）
_SYNONYMS = [
    ["decline to self identify", "i don t wish to answer", "i do not wish to answer", "prefer not to say", "prefer not to answer",
     "i prefer not to say", "i prefer not to answer", "decline to answer", "decline to state", "i do not want to answer",
     "i don t want to answer", "i decline to self identify", "choose not to disclose", "i choose not to disclose",
     "prefer not to disclose", "i prefer not to disclose", "i do not wish to self identify", "i don t wish to self identify",
     "i decline to answer", "decline", "decline to identify", "i do not wish to disclose"],
    ["united states", "united states of america", "usa", "us", "u s", "u s a"],
    ["master s degree", "masters degree", "master s", "masters", "master of science", "ms", "m s", "msc", "graduate degree master s",
     "master of science m s", "master of science ms", "master s degree or equivalent"],
    ["bachelor s degree", "bachelors degree", "bachelor s", "bachelors", "bachelor of science", "bs", "b s", "bsc",
     "bachelor of science b s", "bachelor of science bs", "bachelor s degree or equivalent"],
    ["mobile", "mobile phone", "mobile device", "cell", "cell phone", "cellular", "cellular phone", "personal mobile", "personal mobile phone",
     "personal cell", "personal cell phone", "home cellular", "home mobile"],
    ["male", "man"], ["female", "woman"],
    ["i am not a protected veteran", "i am not a veteran", "not a veteran", "no i am not a veteran", "no i am not a protected veteran"],
    ["no i do not have a disability", "no i don t have a disability", "i do not have a disability", "i don t have a disability",
     "no i do not have a disability and have not had one in the past", "no i don t have a disability or a history record of having a disability",
     "no i do not have a disability or history record of having a disability"],
]
STATES = dict(pair.split(" ", 1) for pair in (
    "AL Alabama,AK Alaska,AZ Arizona,AR Arkansas,CA California,CO Colorado,CT Connecticut,DE Delaware,"
    "DC District of Columbia,FL Florida,GA Georgia,HI Hawaii,ID Idaho,IL Illinois,IN Indiana,IA Iowa,"
    "KS Kansas,KY Kentucky,LA Louisiana,ME Maine,MD Maryland,MA Massachusetts,MI Michigan,MN Minnesota,"
    "MS Mississippi,MO Missouri,MT Montana,NE Nebraska,NV Nevada,NH New Hampshire,NJ New Jersey,"
    "NM New Mexico,NY New York,NC North Carolina,ND North Dakota,OH Ohio,OK Oklahoma,OR Oregon,"
    "PA Pennsylvania,RI Rhode Island,SC South Carolina,SD South Dakota,TN Tennessee,TX Texas,UT Utah,"
    "VT Vermont,VA Virginia,WA Washington,WV West Virginia,WI Wisconsin,WY Wyoming").split(","))
_GROUP = {name: i for i, group in enumerate(_SYNONYMS) for name in group}
MONTHS = ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november", "december"]


# 选项后面的附注：电话区号「United States of America (+1)」；Workday 的族裔选项后面都带「(United States of America)」
_SUFFIX = re.compile(r"\s*\(?\+\d[\d\s-]*\)?$|(?<=\S)\s*\((United States( of America)?|USA?)\)$", re.I)


def norm(text: str) -> str:
    text = text.lower().replace("’", "'").replace("&", " and ")
    return " ".join(re.findall(r"[a-z0-9+#]+", text))


def _dates(value: str) -> set[str]:
    """2028-06 的其他写法。单独的 06 也可能是月份下拉框里的 June。"""
    if found := re.fullmatch(r"(\d{4})-(\d{2})(?:-\d{2})?", value.strip()):
        year, month = found[1], int(found[2])
        name = MONTHS[month - 1]
        return {f"{name} {year}", f"{name[:3]} {year}", f"{month:02d} {year}", f"{month} {year}", f"{year} {month:02d}"}
    if re.fullmatch(r"(0[1-9]|1[0-2])", value.strip()):
        name = MONTHS[int(value) - 1]
        return {name, name[:3], str(int(value))}
    return set()


def _place(value: str, options: list[str]) -> str | None:
    """「城市, 州, 国家」对应到「San Diego, California, United States」这类候选项。城市、州、国家都要对上，且只有一项。"""
    parts = [p.strip() for p in value.split(",")]
    if len(parts) != 3:
        return None
    city, state, country = parts
    state_names = {norm(state), norm(STATES.get(state.upper(), state))}
    found = []
    for option in options:
        pieces = [norm(p) for p in option.split(",")]
        if pieces[0] == norm(city) and state_names & set(pieces[1:]) and \
                (len(pieces) == 2 or any(_GROUP.get(p, p) == _GROUP.get(norm(country), norm(country)) for p in pieces[1:])):
            found.append(option)
    return found[0] if len(found) == 1 else None


def fits(value: str, options: list[str], multi: bool = False) -> bool:
    """这个值能不能在选项里选出来。没有选项的（文本框，或者要搜索的下拉框）事先看不出来，算能。"""
    return not options or all(match(v, options) is not None for v in (value.split("\n") if multi else [value]))


def match(value: str, options: list[str]) -> str | None:
    """返回对应的那个选项的原文；没有、或者分不清是哪个，返回 None。"""
    wanted, names = norm(value), {o: norm(_SUFFIX.sub("", o)) for o in options}
    accepted = [{wanted}, {norm(d) for d in _dates(value)}]
    if wanted in _GROUP:
        accepted.append(set(_SYNONYMS[_GROUP[wanted]]))
    for group in accepted:
        found = [o for o, name in names.items() if name in group]
        if len(found) == 1:
            return found[0]
        if found:
            return None
    if wanted in ("yes", "no"):                  # 「Yes, I am authorized to work」：只有一项以它开头才算
        found = [o for o, name in names.items() if name.split(" ", 1)[0] == wanted]
        return found[0] if len(found) == 1 else None
    return _place(value, options)
