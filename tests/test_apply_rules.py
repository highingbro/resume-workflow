"""字段分类规则、选项匹配、本机预设、草稿的出处校验（§10）。不联网、不用数据库。资料都是虚构的。"""

import json

import pytest
import yaml

from workflow.apply import classify, drafting, options
from workflow.apply.classify import by_rule, question_norm
from workflow.apply.profile import Profile, ProfileError, custom_ref, save_custom
from workflow.llm import client

# ---------- 规则 ----------


@pytest.mark.parametrize("label, kind, expected", [
    ("First Name*", "text", ("basic", "profile.first_name")), ("Preferred First Name", "text", ("basic", "profile.preferred_first_name")),
    ("Email", "text", ("basic", "profile.email")), ("Resume/CV", "file", ("basic", "profile.resumes")),
    ("LinkedIn Profile", "text", ("basic", "profile.linkedin")), ("School*", "select", ("basic", "profile.school")),
    ("Degree", "select", ("basic", "profile.degree")), ("End date year*", "text", ("basic", "profile.grad_date#year")),
    ("What is your expected graduation date?", "select", ("basic", "profile.grad_date")),
    ("Location (City)*", "select", ("basic", "profile.location")), ("Country", "select", ("basic", "profile.country")),
    ("Gender", "select", ("sensitive", "preset.eeo.gender")), ("Are you Hispanic/Latino?", "select", ("sensitive", "preset.eeo.race")),
    ("Veteran Status", "select", ("sensitive", "preset.eeo.veteran")), ("Disability Status", "select", ("sensitive", "preset.eeo.disability")),
    ("Are you legally authorized to work in the United States?*", "select", ("sensitive", "preset.work_auth")),
    ("Will you now or in the future require sponsorship for employment visa status?", "select", ("sensitive", "preset.sponsorship")),
    ("What are your salary expectations?", "text", ("sensitive", "preset.salary")),
    ("By typing my name below, I confirm that the facts in this application are true to the best of my knowledge.", "text", ("basic", "profile.full_name")),
    ("Please sign by entering your full legal name", "text", ("basic", "profile.full_name")), ("Signature", "text", ("basic", "profile.full_name")),
    ("Education: End date year", "text", ("basic", "profile.grad_date#year")), ("Employment: End date year", "text", ("ask_user", None)),
    ("Education: School", "select", ("basic", "profile.school")), ("Physical Address", "text", ("basic", None)), ("Zip code", "text", ("basic", None)),
    ("Why Acme?", "textarea", ("open", None)), ("Describe a project you are proud of.", "textarea", ("open", None)),
])
def test_rules(label, kind, expected):
    assert by_rule(label, kind, "Acme") == expected


@pytest.mark.parametrize("label, kind, company", [
    ("Why do you want to work at Visa?", "text", "Visa"), ("Why do you want to work at Visa?", "select", "Visa Inc."),
    ("How do you embrace ambiguity?", "text", "Acme"), ("How do you embrace ambiguity?", "select", "Acme"),
    ("Describe your experience with CV (computer vision).", "text", "Acme"),
    ("To what degree are you familiar with Spark?", "select", "Acme"), ("To what degree are you familiar with Spark?", "text", "Acme"),
    ("Are you currently enrolled at a university?", "select", "Acme"),
    ('If you selected "other" in the school drop down, tell us where you go to school', "text", "Acme"),
    ("How did you hear about us (LinkedIn, website, other)?", "text", "Acme"), ("How did you hear about us? Please describe.", "textarea", "Acme"),
    ("If yes, please explain.", "textarea", "Acme"), ("Please enter your manager's name", "text", "Acme"),
    ("Education: Start date year", "text", "Acme"), ("How do you address feedback?", "text", "Acme"), ("Gender", "text", "Acme"), ("Anything else?", "textarea", "Acme"),
])
def test_not_guessed_by_rule(label, kind, company):
    """拿不准的不能被规则归成基本信息或敏感题（§10 的反例）。"""
    assert by_rule(label, kind, company) is None


def test_questions_about_two_presets_are_asked():
    label = "Are you authorized to work in the US without visa sponsorship?"
    assert by_rule(label, "select", "Acme") == ("ask_user", None)


def test_question_norm():
    assert question_norm("Why do you want to work at Visa, Inc.?", "Visa") == "why do you want to work at <company> inc"
    assert question_norm("Why Planet?*", "Planet Labs") == question_norm("Why Acme?", "Acme Corp") == "why <company>"
    assert question_norm("Do you work at scale at Scale?", "Scale") == "do you work at scale at <company>"


# ---------- LLM 兜底 ----------

def test_llm_only_sees_labels_and_only_suggests_known_presets(monkeypatch):
    fields = [{"field_id": f"q{i}", "label": label, "type": kind, "options": opts} for i, (label, kind, opts) in enumerate([
        ("Will CLEAR need to sponsor you?", "select", ["Yes", "No"]), ("Your pronouns", "text", []), ("Biggest win", "text", []),
        ("Pick one", "select", ["A"]), ("Forgotten", "text", [])])]
    sent = []
    answers = [{"id": 0, "category": "sensitive", "preset": "preset.sponsorship"}, {"id": 1, "category": "sensitive", "preset": "preset.sponsorship"},
               {"id": 2, "category": "open"}, {"id": 3, "category": "open"}, {"id": 9, "category": "open"}]
    replies = iter(["not json", json.dumps({"fields": answers})])
    monkeypatch.setattr(client, "chat", lambda system, user, **k: sent.append(user) or client.LLMReply(next(replies), "m", 1, 1, 1))
    result, used = classify.by_llm(fields, ["preset.sponsorship", "preset.eeo.gender"])
    assert result == {"q0": ("sensitive", "preset.sponsorship"), "q1": ("sensitive", None), "q2": ("open", None), "q3": ("ask_user", None)}
    assert len(used) == 2 and "preset.sponsorship" in sent[0] and "Will CLEAR" in sent[0]
    monkeypatch.setattr(client, "chat", lambda *a, **k: client.LLMReply('{"fields": [{"id": 0, "category": "magic"}]}', "m", 1, 1, 1))
    with pytest.raises(classify.ClassifyFailed) as failed:
        classify.by_llm(fields, [])
    assert len(failed.value.replies) == 2


# ---------- 选项 ----------

@pytest.mark.parametrize("value, choices, expected", [
    ("Decline to self-identify", ["Male", "Female", "I don't wish to answer"], "I don't wish to answer"),
    ("Yes", ["Yes, I am authorized", "No"], "Yes, I am authorized"), ("Yes", ["Yes, with a visa", "Yes, as a citizen", "No"], None),
    ("No", ["Not sure", "Yes"], None), ("United States", ["United Kingdom +44", "United States +1"], "United States +1"),
    ("Master of Science", ["Bachelor's Degree", "Master's Degree"], "Master's Degree"), ("2028-03", ["March 2028", "June 2028"], "March 2028"),
    ("03", ["February", "March"], "March"), ("Springfield, IL, United States", ["Springfield, Ohio, United States", "Springfield, Illinois, USA"], "Springfield, Illinois, USA"),
    ("Example University, Springfield", ["Example University - Springfield"], "Example University - Springfield"),
    ("Example University", ["Example University - Springfield", "Example College"], None),        # 不选最接近的
])
def test_option_matching(value, choices, expected):
    assert options.match(value, choices) == expected


# ---------- 本机预设 ----------

PROFILE = """# 我的资料
profile:
  first_name: Alex
  last_name: Doe
  city: Springfield
  state: IL
  country: United States
  grad_date: "2028-03"          # 年-月
  resumes:
    default: C:/r.pdf
    AI Engineering: C:/ai.pdf
preset:
  work_auth: "Yes"
  salary: ""
  eeo:
    gender: Decline to self-identify
  custom: {}                    # 自动写入
"""


def test_references(tmp_path):
    path = tmp_path / "profile.yaml"
    path.write_text(PROFILE, encoding="utf-8")
    p = Profile.load(path)
    assert (p.value("profile.full_name"), p.value("profile.location")) == ("Alex Doe", "Springfield, IL, United States")
    assert (p.value("profile.grad_date#month"), p.value("profile.grad_date#year")) == ("03", "2028")
    assert p.value("preset.salary") is None and p.value("profile.nothing.here") is None and p.value("preset.eeo") is None
    assert p.resume_ref("AI Engineering") == "profile.resumes.AI Engineering" and p.resume_ref("Backend") == p.resume_ref(None) == "profile.resumes.default"
    assert p.preset_refs() == ["preset.work_auth", "preset.eeo.gender"]
    assert p.refs("profile.resumes") == ["profile.resumes.default", "profile.resumes.AI Engineering"] and p.refs("profile.nothing") == []


def test_sensitive_answer_is_added_without_touching_the_rest(tmp_path):
    path = tmp_path / "profile.yaml"
    path.write_text(PROFILE, encoding="utf-8")
    first = save_custom("are you a us citizen", 'Yes: "born" here', path)
    second = save_custom("what are your pronouns", "they/them", path)
    save_custom("are you a us citizen", "No", path)                       # 改主意：同一个键换成新值
    p = Profile.load(path)
    assert (p.value(first), p.value(second)) == ("No", "they/them") and first == custom_ref("are you a us citizen")
    text = path.read_text(encoding="utf-8")
    assert "# 我的资料" in text and "# 年-月" in text and "# 自动写入" in text
    data = yaml.safe_load(text)
    data["preset"]["custom"] = {}
    assert data == yaml.safe_load(PROFILE)


def test_unusual_profile_is_not_overwritten(tmp_path):
    path = tmp_path / "profile.yaml"
    path.write_text("profile: {first_name: Alex}\npreset: {custom: {}}\n", encoding="utf-8")
    with pytest.raises(ProfileError):
        save_custom("q", "a", path)
    assert path.read_text(encoding="utf-8").startswith("profile: {first_name")
    path.write_text("profile: [secret", encoding="utf-8")
    with pytest.raises(ProfileError) as error:
        Profile.load(path)
    assert "secret" not in str(error.value)


# ---------- 出处校验 ----------

SOURCES = drafting.Sources("Acme", {"F12": "Course project (Example University): Built a question answering system in Python over 40 PDFs.",
                                    "J3": "Our Search team cares about ranking quality.", "J0": "The job is Data Intern at Acme."})


def problems(text, limit=500):
    return [e["problem"].split(":")[0] for e in drafting.check(text, SOURCES, limit).errors]


def test_supported_answer_passes():
    text = "I built a question answering system in Python over 40 PDFs. [F12]\nThe Search team's focus on ranking at Acme, e.g. quality, fits this. [J3][F12]"
    result = drafting.check(text, SOURCES, 500)
    assert result.passed and result.citations == ["F12", "J3"]
    assert drafting.strip_citations(text) == "I built a question answering system in Python over 40 PDFs.\nThe Search team's focus on ranking at Acme, e.g. quality, fits this."


@pytest.mark.parametrize("text, problem", [
    ("I built a system.", "no citation"), ("I built a system. [F99]", "cites ids that were not given"),
    ("It covered 400 PDFs. [F12]", "numbers not in the cited text"), ("I used Kafka for it. [F12]", "skills not in the cited text"),
    ("I built it at Globex. [F12]", "names not in the cited text"), ("The Search team is great. [F12]", "names not in the cited text"), ("", "empty answer"),
])
def test_unsupported_sentences_are_caught(text, problem):
    assert problem in problems(text)


def test_length_limit_ignores_citations():
    assert problems("I built it. [F12]", limit=11) == [] and problems("I built it. [F12]", limit=10) == ["too long"]


def test_prompt_contains_only_the_given_sources():
    message = drafting.user_message("Why Acme?", 600, {"F12": "Built it."}, {"J3": "We search."}, [{"answer_text": "Old one. [F1]"}],
                                    "Bad. [F9]", [{"sentence": "Bad. [F9]", "problem": "no citation"}])
    assert "[F12] Built it." in message and "[J3] We search." in message and "Old one." in message and "[F1]" not in message
    assert "no citation | Bad. [F9]" in message and "600" in message
