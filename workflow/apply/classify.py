"""表单字段分类（§10）：规则 → 本机新增的预设 → 答案库 → LLM 兜底。拿不准的一律问我，不猜。

发给 LLM 的只有字段标签、类型和选项，没有任何个人资料和预设的值；它只回答类别和建议的预设键，不回答内容。
"""

from __future__ import annotations

import json
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from workflow import config
from workflow.llm import client
from workflow.tracker_bridge import company_core

COMPANY = "<company>"
CHOICE = frozenset({"select", "radio", "checkbox"})
TEXT = frozenset({"text"})

_SALARY = r"\b(salary|compensation expectations?|pay expectations?|(desired|expected) (hourly |annual )?(pay|wage)( rate)?|(desired|expected) (hourly )?rate)\b"
# 正则: (引用, 允许的字段类型)。敏感规则最先匹配。解析时 email、tel、url 都记成 text，多选下拉框记成 select
SENSITIVE = {
    r"\bgender\b": ("preset.eeo.gender", CHOICE),
    r"\b(race|racial|ethnicity|ethnic|hispanic|latino)\b": ("preset.eeo.race", CHOICE),
    r"\bveteran\b": ("preset.eeo.veteran", CHOICE),
    r"\bdisabilit(y|ies)\b": ("preset.eeo.disability", CHOICE),
    _SALARY: ("preset.salary", CHOICE | TEXT),
    r"\b(authori[sz]ed to work|work authori[sz]ation|legally (able|eligible) to work)\b": ("preset.work_auth", CHOICE),
    r"\b(sponsorship|visa|immigration)\b": ("preset.sponsorship", CHOICE),
}
BASIC = {
    r"^(legal )?first name\b": ("profile.first_name", TEXT),
    r"^(legal )?last name\b": ("profile.last_name", TEXT),
    r"^preferred (first )?name\b": ("profile.preferred_first_name", TEXT),
    r"^(full |legal )?name$": ("profile.full_name", TEXT),
    r"\be-?mail\b": ("profile.email", TEXT),
    r"\bphone\b": ("profile.phone", TEXT),
    r"\blinkedin\b": ("profile.linkedin", TEXT),
    r"\b(github|portfolio|website)\b": ("profile.github", TEXT),
    r"^country$": ("profile.country", CHOICE),
    r"^location \(?city\)?$": ("profile.location", CHOICE | TEXT),
    r"^start date month$": ("profile.enroll_date#month", CHOICE | TEXT),
    r"^start date year$": ("profile.enroll_date#year", CHOICE | TEXT),
    r"^end date month$": ("profile.grad_date#month", CHOICE | TEXT),
    r"^end date year$": ("profile.grad_date#year", CHOICE | TEXT),
    r"^(current|present)?\W*(or )?(most recent|last|latest|previous) (employer|company)( name)?$": ("profile.employment.0.company", TEXT),
    r"^(current|present)?\W*(or )?(most recent|last|latest|previous) (job )?(title|position|role)$": ("profile.employment.0.title", TEXT),
    r"^(discipline|major|field of study)$": ("profile.major", CHOICE | TEXT),
    r"\b(school|university)\b": ("profile.school", CHOICE | TEXT),
    r"(?<!what )\bdegree\b": ("profile.degree", CHOICE | TEXT),
    r"\b(resume|cv)\b": ("profile.resumes", frozenset({"file"})),
}
# 表单上「工作经历」那一段的字段 → profile.employment 里的键
EMPLOYMENT = {"company name": "company", "title": "title", "start date month": "start_date#month", "start date year": "start_date#year",
              "end date month": "end_date#month", "end date year": "end_date#year"}
_SECTION = re.compile(r"^(Employment|Education)(?: (\d+))?: (.*)$")
# 问我什么时候毕业，不管是「Expected graduation date」还是「When do you expect to graduate?」。问过去的（When did you…）不算
_GRADUATION = re.compile(r"\b(graduation (date|month|year|term|semester)|(expected|anticipated|estimated|projected) (date of )?graduation|date of graduation)\b|"
                         r"^when (do|will|are|is|would) your?\b.{0,40}\bgraduat(e|ing|ion)\b|^(in )?(what|which) (month|year|semester|term)\b.{0,40}\bgraduat(e|ing|ion)\b", re.I)
_MONTH_AND_YEAR = re.compile(r"\bmonth( and | ?& ?| ?/ ?|, ?)year\b|\bmm ?/ ?yy(yy)?\b", re.I)
_GRADUATION_MAX_WORDS = 16
OPEN = re.compile(r"\b(why|describe|tell (us|me)|share|explain|elaborate|walk us through|what (excites|interests|motivates|draws|makes)|"
                  r"how (have|did|do|would|will) you|example of|in your own words)\b", re.I)
# 联系地址、生日这类个人信息：profile.yaml 里没有，由我回答，只存本机
_CONTACT = re.compile(r"^((your|home|physical|mailing|street|current|permanent|residential|full|postal) )*address( line)?( \d)?$|"
                      r"\b(zip|postal) code\b|\bdate of birth\b|\bbirth ?date\b|\bsocial security\b", re.I)
# 「输入姓名表示确认」：填姓名。声明的内容我在审核页看，批准之后才会填
_SIGNATURE = re.compile(r"\b(typ(e|ing)|enter(ing)?|sign(ing)?|print(ing)?)\b.{0,30}\b(my|your) (full |legal )*name\b|^(electronic |e-?)?signature\b", re.I)
SOURCE = re.compile(r"\b(how|where) did you (first )?(hear|find|learn)\b", re.I)     # 从哪里知道我们的：不是开放题
# 「如果上一题选了 X」：跟着别的题走，单看这一句不知道在问什么
_FOLLOW_UP = re.compile(r"^(if|other|please specify)\b|^(please )?(explain|elaborate)\W*$|\b(above|previous) question\b", re.I)
FOLLOWS = " → "                 # 跟随题的写法：「上一题 → 如果是，请说明」
_PREVIOUS_MAX = 200
# 预设是按「你需要担保吗」「你可以合法工作吗」来写的。反着问、有附加条件、问具体是哪种身份的，不能套用
_OTHER_WORDING = re.compile(r"\bwithout\b|\bnot\b|n['’]t\b|\bpermanent|\bunrestricted\b|\btemporar|^(if|what|which)\b", re.I)
# 「你需要担保或工作授权才能合法工作吗」：两个词都出现，但问的只是要不要担保
# 「……才能被授权工作」（in order to be authorized to work）也是；「或者你已经有工作授权吗」是另一个问题，不算
_NEEDS_SPONSORSHIP = re.compile(r"^(will|do|would) you\b(?!.*(?<!to be )(?<!to be legally )\b(authori[sz]ed|able|eligible) to work\b).{0,40}\b(require|need)\b.{0,40}\bsponsorship\b", re.I)
# 身份、法律状态这类个人信息：不管 LLM 用不用得了，都由我回答，只存本机。前一组任何题型都算；后一组在选择题里有预设，这里只管文本框
_STATUS = re.compile(r"\bcitizen(s|ship)?\b|\bnationalit(y|ies)\b|\bnational origin\b|\bforeign national\b|\bexport[- ]controls?\b|\bitar\b|"
                     r"\b(security|government|secret) clearances?\b|\bpronouns?\b|\bsexual orientation\b|\btransgender\b|\blgbt|"
                     r"\bconvict(ed|ions?)\b|\bcriminal\b|\bfelony\b|\b(visa|immigration|residency) (status|type|category)\b|\breligio(n|us)\b|"
                     r"\b(at least 18|18 years)\b|\bhow old are you\b|\byour age\b|\bage (range|group)\b|\bmarital status\b|\bpregnan", re.I)
_STATUS_IN_TEXT = re.compile(r"\b(sponsorship|visa|disabilit(y|ies)|accommodations?)\b", re.I)
_SOMEONE_ELSE = re.compile(r"\b(emergency|references?|referr(al|er|ed)|manager|supervisor|recruiter|parent|guardian|spouse|high school|gpa)\b", re.I)
_YES_NO = re.compile(r"^(are|do|does|did|have|has|will|would|can|could|is|may) ", re.I)      # 问是不是，不是问学校、学位本身
_BASIC_MAX_WORDS = 8            # 基本信息的标签都很短；整句的问题里提到 school、degree 不算


def mask_company(label: str, company: str) -> str:
    """把公司名换成 <company>，免得「Why do you want to work at Visa?」命中 visa。"""
    core = company_core(company)
    for name in sorted({company.strip(), core}, key=len, reverse=True):
        if len(name) < 2:
            continue
        pattern = r"(?<!\w)" + r"[\W_]+".join(map(re.escape, re.findall(r"\w+", name))) + r"(?!\w)"
        # 公司名可能是普通词（Scale、Ramp），只认大写开头的写法
        label = re.sub(pattern, lambda m: COMPANY if not m[0][:1].islower() or company[:1].islower() else m[0], label, flags=re.I)
    return label


def question_norm(label: str, company: str) -> str:
    """答案库和预设键用的写法：换掉公司名、小写、去标点。"""
    masked = mask_company(label, company).lower().replace("’", "'")
    return " ".join(re.findall(r"<company>|[a-z0-9+#']+", masked))


def name_questions(fields: list[dict]) -> list[dict]:
    """让每道题单看标签就分得清，答案才不会用错地方：跟随题前面加上它跟着的那道题；同名的文本框编上号。

    同名的选择题不用管：那是同一道题出现了两次（比如自愿披露的那一段），用的是同一个预设。
    """
    previous, seen = "", set()
    for f in fields:
        if _FOLLOW_UP.search(f["label"]) and previous:
            f["label"] = f"{previous[:_PREVIOUS_MAX]}{FOLLOWS}{f['label']}"
        else:
            previous = f["label"]
        if f["type"] in TEXT | {"textarea"}:
            label, n = f["label"], 1
            while (key := question_norm(f["label"], "")) in seen:
                n += 1
                f["label"] = f"{label} ({n})"
            seen.add(key)
    return fields


def _graduation(text: str, kind: str) -> str | None:
    """问毕业时间的题填哪种写法。同时还问别的（能不能开始工作）、要具体到哪一天的，答不了。"""
    both = _MONTH_AND_YEAR.search(text)
    rest = _MONTH_AND_YEAR.sub(" ", text)
    if not _GRADUATION.search(text) or len(text.split()) > _GRADUATION_MAX_WORDS or re.search(r"\b(and|or)\b|\bdd\b|\bday\b", rest, re.I) or \
            any(p.search(text) for p in (_FOLLOW_UP, _YES_NO, _SOMEONE_ELSE)):
        return None
    if not both and re.search(r"\byear\b", text, re.I) and not re.search(r"\b(date|month)\b", text, re.I):
        return "profile.grad_date#year"
    if not both and re.search(r"\bmonth\b", text, re.I):
        return "profile.grad_date#month"
    if kind in CHOICE:
        return "profile.grad_date"
    return "profile.grad_date#numbers" if re.search(r"\bmm ?/", text, re.I) else "profile.grad_date#words"


def by_rule(label: str, kind: str, company: str) -> tuple[str, str | None] | None:
    """返回 (类别, 引用)；规则认不出返回 None。(basic, None) 和 (sensitive, None) 是没有现成答案的个人信息：问我，只存本机。"""
    whole = " ".join(mask_company(label, company).replace("*", " ").split())
    text = whole.rsplit(FOLLOWS, 1)[-1].strip(" :?")
    section, number = None, 1
    if found := _SECTION.match(text):
        section, number, text = found[1], int(found[2] or 1), found[3]
    if section == "Employment":                  # 第几段就用第几段经历；认不出的项（比如「目前在职」）不猜
        key = EMPLOYMENT.get(text.lower())
        return ("basic", f"profile.employment.{number - 1}.{key}") if key else ("ask_user", None)
    if section == "Education" and number > 1:    # profile.yaml 里只有现在的学校
        return "ask_user", None
    if kind in TEXT | {"textarea"}:
        if _CONTACT.search(text):
            return "basic", None
        if _STATUS.search(whole) or _STATUS_IN_TEXT.search(whole):
            return "sensitive", None
    if kind != "file" and (ref := _graduation(text, kind)):
        return "basic", ref
    if kind == "textarea" and len(text.split()) <= _BASIC_MAX_WORDS and re.search(_SALARY, text, re.I):
        return "sensitive", "preset.salary"
    if kind == "textarea":                       # 其他大段文本框不会是基本信息或敏感题
        return ("open", None) if OPEN.search(text) and not _FOLLOW_UP.search(text) and not SOURCE.search(text) else None
    hits = [ref for pattern, (ref, kinds) in SENSITIVE.items() if kind in kinds and re.search(pattern, text, re.I)]
    if hits:                                     # 「不需要担保就能合法工作吗」同时问两件事，不能套用其中一个预设
        if set(hits) == {"preset.work_auth", "preset.sponsorship"} and _NEEDS_SPONSORSHIP.search(text):
            hits = ["preset.sponsorship"]
        about_work = hits[0] in ("preset.work_auth", "preset.sponsorship")
        return "sensitive", hits[0] if len(hits) == 1 and not (about_work and _OTHER_WORDING.search(text)) else None
    if _STATUS.search(whole):
        return "sensitive", None
    if kind in TEXT and _SIGNATURE.search(text):
        return "basic", "profile.full_name"
    if len(text.split()) > _BASIC_MAX_WORDS or any(p.search(text) for p in (_FOLLOW_UP, SOURCE, _YES_NO, _SOMEONE_ELSE)):
        return None
    if not section and re.search(r"^(start|end) date\b", text, re.I):      # 认不出在哪一段里：可能是工作的，也可能是学校的
        return None
    for pattern, (ref, kinds) in BASIC.items():
        if kind in kinds and re.search(pattern, text, re.I):
            return "basic", ref
    return None


# ---------- LLM 兜底 ----------

class _Item(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: int
    category: Literal["sensitive", "open", "ask_user"]
    preset: str | None = None


class _Reply(BaseModel):
    model_config = ConfigDict(extra="ignore")
    fields: list[_Item]


class ClassifyFailed(Exception):
    """重试后回复仍不合格。replies 里是这几次的用量，调用方要记账。"""

    def __init__(self, replies: list[client.LLMReply]):
        super().__init__("LLM 分类的回复不合格")
        self.replies = replies


def user_message(fields: list[dict], preset_refs: list[str]) -> str:
    listing = [{"id": i, "label": f["label"], "type": f["type"], **({"options": f["options"][:12]} if f["options"] else {})}
               for i, f in enumerate(fields)]
    return f"Preset keys: {', '.join(preset_refs) or 'none'}\n\nFields:\n{json.dumps(listing, ensure_ascii=False, indent=1)}"


def by_llm(fields: list[dict], preset_refs: list[str]) -> tuple[dict[str, tuple[str, str | None]], list[client.LLMReply]]:
    """一张表剩下的字段合并成一次调用。返回 {field_id: (类别, 建议的预设键)} 和每次回复。

    LLM 没提到的字段不在结果里，由调用方问我。网络错误抛 LLMCallError，已有的回复挂在 replies 上。"""
    prompt = config.CLASSIFY_PROMPT_PATH.read_text(encoding="utf-8")
    replies: list[client.LLMReply] = []
    for _ in range(config.MAX_RETRIES + 1):
        try:
            reply = client.chat(prompt, user_message(fields, preset_refs), json_mode=config.LLM_JSON_MODE)
        except client.LLMCallError as exc:
            exc.replies = replies
            raise
        replies.append(reply)
        try:
            parsed = _Reply.model_validate(json.loads(reply.text[reply.text.find("{"):reply.text.rfind("}") + 1], strict=False))
        except (ValueError, ValidationError):
            continue
        result: dict[str, tuple[str, str | None]] = {}
        for item in parsed.fields:
            if not 0 <= item.id < len(fields):
                continue
            field, category, preset = fields[item.id], item.category, None
            if category == "open" and field["type"] not in ("text", "textarea"):
                category = "ask_user"            # 选择题不能写草稿
            if category == "sensitive":
                kinds = next((kinds for ref, kinds in SENSITIVE.values() if ref == item.preset), CHOICE | TEXT)
                preset = item.preset if item.preset in preset_refs and field["type"] in kinds else None
            result[field["field_id"]] = (category, preset)
        return result, replies
    raise ClassifyFailed(replies)
