"""字段分类规则、选项匹配、本机预设、草稿的出处校验（§10）。不联网、不用数据库。资料都是虚构的。"""

import json

import pytest
import yaml

from workflow.apply import classify, drafting, options
from workflow.apply.classify import by_rule, question_norm
from workflow.apply.profile import Profile, ProfileError, custom_ref, save_custom
from workflow.jd import clean
from workflow.llm import client

# ---------- 规则 ----------

@pytest.mark.parametrize("label, kind, value", [
    ("When do you expect to graduate? Month and year", "text", "May 2030"), ("When do you expect to graduate?*", "textarea", "May 2030"),
    ("When will you graduate from your current program?", "text", "May 2030"), ("When is your expected graduation?", "text", "May 2030"),
    ("What is your expected graduation date (month and year)?", "text", "May 2030"), ("Expected graduation date", "text", "May 2030"),
    ("What is your expected graduation date?", "textarea", "May 2030"), ("Education: Graduation date", "text", "May 2030"),
    ("Graduation date (MM/YYYY)", "text", "05/2030"), ("Expected graduation (MM / YYYY)", "text", "05/2030"),
    ("What is your expected graduation date?", "select", "2030-05"), ("When do you expect to graduate?", "select", "2030-05"),
    ("Expected graduation year", "select", "2030"), ("What year do you expect to graduate?", "text", "2030"), ("Graduation month", "select", "05")])
def test_graduation_is_recognised_and_written_as_asked(label, kind, value):
    category, ref = by_rule(label, kind, "Acme")
    assert category == "basic" and Profile({"profile": {"grad_date": "2030-05"}}).value(ref) == value


@pytest.mark.parametrize("label", [
    "When did you graduate?", "Do you expect to graduate before June 2030?", "Will you graduate by summer?", "When did you graduate from high school?",
    "High school graduation date", "When do you graduate and when can you start full time?", "Graduation date (MM/DD/YYYY)",
    "If you have a graduation date, tell us what you will do after it", "Are you a new graduate?",
    "Do you have an undergraduate or graduate degree?", "When are you available to start?"])
def test_other_questions_about_graduating_are_asked(label):
    assert by_rule(label, "text", "Acme") is None


@pytest.mark.parametrize("label, kind, expected", [
    ("First Name*", "text", ("basic", "profile.first_name")), ("Preferred First Name", "text", ("basic", "profile.preferred_first_name")),
    ("Email", "text", ("basic", "profile.email")), ("Resume/CV", "file", ("basic", "profile.resumes")),
    ("LinkedIn Profile", "text", ("basic", "profile.linkedin")), ("School*", "select", ("basic", "profile.school")),
    ("Degree", "select", ("basic", "profile.degree")),
    ("What is your expected graduation date?", "select", ("basic", "profile.grad_date")),
    ("Location (City)*", "select", ("basic", "profile.location")), ("Country", "select", ("basic", "profile.country")),
    ("Gender", "select", ("sensitive", "preset.eeo.gender")), ("Are you Hispanic/Latino?", "select", ("sensitive", "preset.eeo.race")),
    ("Veteran Status", "select", ("sensitive", "preset.eeo.veteran")), ("Disability Status", "select", ("sensitive", "preset.eeo.disability")),
    ("Are you legally authorized to work in the United States?*", "select", ("sensitive", "preset.work_auth")),
    ("Will you now or in the future require sponsorship for employment visa status?", "select", ("sensitive", "preset.sponsorship")),
    ("What are your salary expectations?", "text", ("sensitive", "preset.salary")),
    ("By typing my name below, I confirm that the facts in this application are true to the best of my knowledge.", "text", ("basic", "profile.full_name")),
    ("Please sign by entering your full legal name", "text", ("basic", "profile.full_name")), ("Signature", "text", ("basic", "profile.full_name")),
    ("Education: End date year", "text", ("basic", "profile.grad_date#year")), ("Education: Start date month", "select", ("basic", "profile.enroll_date#month")),
    ("Employment: Company name", "text", ("basic", "profile.employment.0.company")), ("Employment: Title", "text", ("basic", "profile.employment.0.title")),
    ("Employment: Start date month", "select", ("basic", "profile.employment.0.start_date#month")),
    ("Employment: End date year", "text", ("basic", "profile.employment.0.end_date#year")),
    ("Employment 2: Company name", "text", ("basic", "profile.employment.1.company")), ("Employment: Current role", "checkbox", ("ask_user", None)),
    ("Education 2: School", "select", ("ask_user", None)), ("Current/Most Recent Employer", "text", ("basic", "profile.employment.0.company")),
    ("Most Recent Job Title", "text", ("basic", "profile.employment.0.title")),
    ("Education: School", "select", ("basic", "profile.school")), ("Physical Address", "text", ("basic", None)), ("Zip code", "text", ("basic", None)),
    ("Why Acme?", "textarea", ("open", None)), ("Describe a project you are proud of.", "textarea", ("open", None)),
    # 问具体身份的：不管 LLM 用不用得了，都只存本机
    ("Are you a U.S. citizen?", "select", ("sensitive", None)), ("What are your pronouns?", "text", ("sensitive", None)),
    ("What is your current visa status?", "text", ("sensitive", None)), ("Please explain your visa sponsorship needs", "textarea", ("sensitive", None)),
    ("Are you 18 years of age or older?", "select", ("sensitive", None)), ("Have you been convicted of a felony?", "textarea", ("sensitive", None)),
    ("Do you hold a security clearance? → If yes, which level?", "text", ("sensitive", None)),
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
    ("Current company", "text", "Acme"), ("Start date year", "text", "Acme"), ("End date year*", "text", "Acme"), ("High school GPA", "text", "Acme"),
    ("Emergency contact phone", "text", "Acme"), ("Manager's email", "text", "Acme"), ("Do you like snacks? → If yes, please explain", "textarea", "Acme"),
    ("How will you reach us?", "select", "Acme"),
     ("How do you address feedback?", "text", "Acme"), ("Gender", "text", "Acme"), ("Anything else?", "textarea", "Acme"),
])
def test_not_guessed_by_rule(label, kind, company):
    """拿不准的不能被规则归成基本信息或敏感题（§10 的反例）。"""
    assert by_rule(label, kind, company) is None


@pytest.mark.parametrize("label", [
    "Are you authorized to work in the US without visa sponsorship?",                                      # 同时问两件事
    "Are you legally permitted to live and work in the US on a permanent basis without needing employer sponsorship?",
    "Are you authorized to work in the United States on a full time basis without restriction?",
    "Do you require sponsorship, or are you authorized to work in the US?", "Will you require sponsorship, and are you legally able to work here?",
    "What is your current work authorization status?", "Can you work here if we do not offer sponsorship?",
])
def test_presets_are_not_used_for_other_wordings(label):
    """反着问的，预设的 Yes 和 No 正好相反；由我回答，只存本机。"""
    assert by_rule(label, "select", "Acme") == ("sensitive", None)


@pytest.mark.parametrize("label, kind, ref", [
    ("What is your desired hourly pay rate?", "textarea", "preset.salary"), ("Expected wage", "text", "preset.salary"), ("Desired rate", "text", "preset.salary"),
    ("Is the desired rate of growth something that you would want to change here?", "textarea", None)])
def test_pay_questions_in_other_words(label, kind, ref):
    assert by_rule(label, kind, "Acme") == (("sensitive", ref) if ref else None)


@pytest.mark.parametrize("label", [
    "Will you now or in the future require sponsorship for employment visa status (e.g., H-1B visa status)?",
    "Will you now or in the future require visa sponsorship or work authorization to maintain legal employment authorized status?",
    "Will you now or in the future require sponsorship in order to be authorized to work in the country in which the job is located?",
    "Do you require employment authorization sponsorship now or in the future?", "Do you need immigration sponsorship?"])
def test_the_usual_sponsorship_question_uses_the_preset(label):
    assert by_rule(label, "select", "Acme") == ("sensitive", "preset.sponsorship")


def test_questions_get_distinct_names():
    def f(label, kind="text"):
        return {"label": label, "type": kind}
    fields = classify.name_questions([
        f("If you like, say hi"), f("Worked here before?", "select"), f("If yes, please explain", "textarea"), f("If yes, where?"),
        f("Any relatives here?", "select"), f("If yes, please explain", "textarea"), f("Summary"), f("summary*"),
        f("Veteran Status", "select"), f("Veteran Status", "select")])
    assert [x["label"] for x in fields] == [
        "If you like, say hi", "Worked here before?", "Worked here before? → If yes, please explain", "Worked here before? → If yes, where?",
        "Any relatives here?", "Any relatives here? → If yes, please explain", "Summary", "summary* (2)", "Veteran Status", "Veteran Status"]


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
    ("Master of Science", ["Bachelor's Degree", "Master's Degree"], "Master's Degree"), ("2028-06", ["March 2028", "June 2028"], "June 2028"),
    ("06", ["May", "June"], "June"), ("Springfield, IL, United States", ["Springfield, Ohio, United States", "Springfield, Illinois, USA"], "Springfield, Illinois, USA"),
    ("Example University, Springfield", ["Example University - Springfield"], "Example University - Springfield"),
    ("Example University", ["Example University - Springfield", "Example College"], None),        # 不选最接近的
])
def test_option_matching(value, choices, expected):
    assert options.match(value, choices) == expected


def test_fits():
    assert options.fits("Yes", ["Yes", "No"]) and not options.fits("Robot Science", ["Statistics"])
    assert options.fits("anything", []) and options.fits("A\nB", ["A", "B", "C"], multi=True) and not options.fits("A\nZ", ["A", "B"], multi=True)


# ---------- 本机预设 ----------

PROFILE = """# 我的资料
profile:
  first_name: Alex
  last_name: Doe
  city: Springfield
  state: IL
  country: United States
  grad_date: "2028-06"          # 年-月
  employment:
    - {company: Zeta Robotics, title: Zeta Intern, start_date: "2025-06", end_date: ""}
    - {company: Quark Labs, end_date: "2023-09"}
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
    assert (p.value("profile.grad_date#month"), p.value("profile.grad_date#year")) == ("06", "2028")
    assert (p.value("profile.employment.0.company"), p.value("profile.employment.0.start_date#month"), p.value("profile.employment.1.end_date#year")) == \
        ("Zeta Robotics", "06", "2023")
    assert p.value("profile.employment.0.end_date#year") is None and p.value("profile.employment.2.company") is None and p.value("profile.employment") is None
    assert p.refs("profile.employment") == ["profile.employment.0.company", "profile.employment.0.title", "profile.employment.0.start_date",
                                            "profile.employment.1.company", "profile.employment.1.end_date"]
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


@pytest.mark.parametrize("text, only_job", [
    ("I have 3 years of experience with Spark. [J7]", "3, Spark"), ("My background is in Spark. [F12][J7]", "Spark"),
    ("The role asks for 3 years of Spark. [J7]", None), ("I built it in Python, and the role uses Spark. [F12][J7]", "Spark"),
    ("I built it in Python over 40 PDFs. [F12]", None), ("The role uses Spark, which is the work I have been doing. [J7]", "Spark"),
    # 没有说自己会：想做、想学、还没用过，都不用经历来证明
    ("I want this role because the team builds on Spark. [J7]", None), ("I'm interested in Spark and want to learn it. [J7]", None),
    ("I have not yet worked with Spark, but I want to. [J7]", None), ("The role asks for Spark, and my interest is in ranking. [J7][J3]", None)])
def test_job_requirements_are_not_my_experience(text, only_job):
    sources = drafting.Sources("Acme", SOURCES.texts | {"J7": "You have 3+ years of experience with Spark."})
    errors = [e["problem"] for e in drafting.check(text, sources, 500).errors if e["problem"].startswith("said about")]
    assert errors == ([f"said about the applicant but only in the job description: {only_job}"] if only_job else [])


def test_ordinary_words_and_the_job_title_are_not_names():
    assert drafting.check("I built an AI tool in Python over 40 PDFs. [F12]", SOURCES, 500).passed
    assert drafting.check("The Data Intern work on ranking quality fits. [J3] [F12]", SOURCES, 500).passed    # 职位名


def test_company_introduction_comes_first():
    sections = [{"heading": "", "kind": "other", "text": "Acme makes tiny robots for schools."}, {"heading": "What you will do", "kind": "keep", "text": "x"},
                {"heading": "About Acme", "kind": "drop", "text": "We were founded by two teachers in 2011."},
                {"heading": "Benefits", "kind": "drop", "text": "Free lunch every day of the week."}]
    about = clean.company_text(sections)
    assert "robots" in about and "teachers" in about and "lunch" not in about
    numbered = drafting.jd_sentences("Data Intern", "Acme", "You will build dashboards for schools.", about)
    assert numbered["J1"].startswith("Acme makes") and numbered["J3"] == "You will build dashboards for schools."


JOB = drafting.Sources("Acme", {"J0": "The job is Data Engineering Intern for the Portfolio Team at Acme.",
                                "J1": "You will split your time between supporting day-to-day feed maintenance and working on tooling.", "J2": "We care about ranking.",
                                "F12": "Parser fix: Found that a file parser was skipping rows and rewrote it."})


def troubles(text, **limits):
    return [e["problem"].split(":")[0] for e in drafting.check(text, JOB, 500, **limits).errors]


def test_copying_the_job_description_is_caught():
    copy = "I found a parser skipping rows. [F12] I want to split my time between supporting day-to-day feed maintenance and tooling. [J1]"
    result = drafting.check(copy, JOB, 500)
    assert [e["problem"] for e in result.errors] == ["copies the job description: time between supporting day to day feed maintenance and"]
    assert troubles(copy.replace("[J1]", "[F12] [J2]")) == ["copies the job description"]          # 引用写成别的也照样查
    assert troubles("I found a parser skipping rows. [F12] Supporting feed maintenance needs the same care. [F12] [J1]") == []
    assert troubles("I rewrote a parser. [F12] The Data Engineering Intern for the Portfolio Team at Acme fits. [J0]") == []       # 职位名可以原样写


def test_a_draft_must_be_mostly_about_the_applicant():
    mine, job = "I rewrote a parser. [F12]", "The team cares about ranking. [J2]"
    assert troubles(f"{mine} {job}") == [] == troubles(f"{mine} {mine} {job} {job}")
    assert troubles(f"{mine} {job} {job}") == ["mostly repeats the job description"]
    assert troubles(f"{mine} The team cares about ranking, and I rewrote a parser. [J2] [F12] {job}") == []


@pytest.mark.parametrize("question, limit", [
    ("What do you want to get out of the program? (150 words max)", (150, "words")), ("Why us? 100-150 words", (150, "words")),
    ("In 200 words or less, tell us why.", (200, "words")), ("Why Acme? Max 1,000 characters.", (1000, "characters")), ("Limit: 250-word answer", (250, "words")),
    ("Why us? (300 words, 1500 characters)", (300, "words")), ("Write at least 50 words, 200 words max", (200, "words")),
    ("Write at least 100 words about robots", None), ("Describe it (minimum 50 words)", None), ("Describe 3 projects from the last 12 months", None)])
def test_length_written_in_the_question(question, limit):
    assert drafting.stated_limit(question) == limit


def test_a_rejected_draft_is_told_how_to_fix_it():
    errors = drafting.check("I want to learn. I rewrote a parser. [F12]", JOB, 500).errors
    message = drafting.user_message("Why?", 500, {"F12": "x"}, {}, [], "I want to learn.", errors)
    assert "- no citation | I want to learn. -> End the sentence with the id" in message and "Length limit: 500 characters" in message


def test_word_limit_is_checked():
    assert troubles("I rewrote a parser. [F12]", max_words=4) == [] and troubles("I rewrote a file parser. [F12]", max_words=4) == ["too long"]


def test_length_limit_ignores_citations():
    assert problems("I built it. [F12]", limit=11) == [] and problems("I built it. [F12]", limit=10) == ["too long"]


def test_prompt_contains_only_the_given_sources():
    message = drafting.user_message("Why Acme?", 600, {"F12": "Built it."}, {"J3": "We search."}, [{"answer_text": "Old one. [F1]"}],
                                    "Bad. [F9]", [{"sentence": "Bad. [F9]", "problem": "no citation"}])
    assert "[F12] Built it." in message and "[J3] We search." in message and "Old one." in message and "[F1]" not in message
    assert "no citation | Bad. [F9]" in message and "600" in message
