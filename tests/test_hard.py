"""第 4 阶段硬条件（§8）。每条规则都有应该过滤和不应该过滤的例子；句子是按真实 JD 写法改写的虚构句子，
求职条件也是虚构的（毕业 2028-03）。"""

import pytest

from workflow.extract import hard
from workflow.settings import JobCriteria

CRITERIA = JobCriteria(terms_any=["Summer 2027"], terms_remote_only=["Spring 2027"], graduation="2028-03")


def check(text, terms=(), locations=("NYC",), title=""):
    return hard.check(text, list(terms), list(locations), CRITERIA, title)


# ---------- 毕业时间 ----------

@pytest.mark.parametrize("text", [
    "Expected graduation date between December 2027 and August 2028.",
    "- Expected graduation date between December 2027-August 2028",
    "Students with graduation dates between December 2027 and May 2029.",
    "with the expectation of graduating in December 2027 or spring/summer 2028",
    "Master's students are also considered if graduation is August 2027 or later.",
    "Pursuing a degree in Computer Science and graduating by June 2028.",
    "- Class of 2028 pursuing a degree in Computer Science",
    "- Graduating in the Fall of 2027 or in the Spring of 2028",
    "- Graduating Spring 2028 or Fall 2027",
    "- Expected graduation date: 2027 or 2028",
    "Expected graduation date: May 2028",
    "Bachelor's students graduating in 2027. Master's students graduating in Winter 2028 are welcome.",
])
def test_graduation_window_includes_mine(text):
    assert check(text).reason is None


@pytest.mark.parametrize("text", [
    "- Must be planning on graduating in 2027.",
    "Junior or senior with an expected graduation between December 2026 and June 2027.",
    "Candidates must be graduating by May 2027.",
    "- Class of 2027",
    "Expected graduation date: December 2028 or later.",
    "Expected graduation date: December 2027",
    "Candidates graduating by January 2028.",
])
def test_graduation_window_excludes_mine(text):
    assert check(text).reason == "graduation"


@pytest.mark.parametrize("text", [
    "For a rising senior (graduating in 2027), the anticipated pay rate is $30 per hour.",   # 说薪资，不是要求
    "Interns may receive a full-time offer upon graduation.",
    "Anticipated graduation date (month and year) must be clearly indicated on your resume.",
    "Our founder graduated from MIT in 2015 and started the company in 2020.",
])
def test_graduation_mentions_that_are_not_requirements(text):
    result = check(text)
    assert result.reason is None and result.flags == []


def test_unparsed_graduation_requirement_is_kept_and_flagged():
    result = check("Graduation date for bachelors or masters of December 2027, May 2028, December 2028")
    assert result.reason is None and result.flags == ["graduation_unclear"]


# ---------- 学位 ----------

@pytest.mark.parametrize("text", [
    "- Currently pursuing a PhD in Machine Learning or a related field",
    "Current graduate student in a quantitative discipline, expecting to attain a Ph.D. in statistics.",
    "This internship is open to PhD students only.",
    "- PhD candidate in Computer Science or Electrical Engineering",
    "Currently has, or is in the process of obtaining, a Ph.D. degree in Computer Science",
    "Minimum Education Level: PhD",
    "We are looking for PhD research interns with expertise in optimization",
    "Preferred Qualifications\n- Published papers\nMinimum Qualifications\n- Currently pursuing a PhD in Physics",
])
def test_phd_only_is_filtered(text):
    assert check(text).reason == "phd_only"


@pytest.mark.parametrize("title, text, reason", [
    ("Research Scientist Intern - Ads - PhD", "Python required.", "phd_only"),
    ("PhD Intern, Security Engineer", "Python required.", "phd_only"),
    ("Software Engineer Intern - MS/PhD", "Python required.", None),
    ("BS/PhD Data Science Intern", "Python required.", None),
    ("Machine Learning PhD Intern", "Pursuing a Master's or PhD.", None),          # 正文说硕士也可以
])
def test_phd_in_the_title(title, text, reason):
    assert hard.check(text, ["Summer 2027"], ["NYC"], CRITERIA, title).reason == reason


@pytest.mark.parametrize("text", [
    "- Currently pursuing a BS, MS, or PhD in Computer Science",
    "Current university student pursuing a PhD or Master's degree in Machine Learning.",
    "Pursuing a PhD (preferred). Pay: $53/hr for Masters, $70/hr for PhD students.",
    "Preferred Qualifications\n- Currently enrolled in or have completed a Ph.D. program in Physics",      # 只是优先
    "You are an undergraduate, graduate or PhD student pursuing a degree in Mechanical Engineering",
    "Our CEO earned his Ph.D. at Stanford.",                           # 提到 PhD，但不是要求
    "Pursuing a Bachelor's degree in Computer Science.",               # 只招本科的不过滤
    "PhD students and M.S. students are both welcome to apply.",
])
def test_phd_mentions_that_keep_the_job(text):
    assert check(text).reason is None


# ---------- 年级 ----------

@pytest.mark.parametrize("text", [
    "This program is only open to first-year and second-year students.",
    "Freshmen and sophomores only.",
    "Applicants must be a sophomore at an accredited university.",
    # 要求是本科某个年级，全文没提研究生
    "Must be a Junior, or Senior in college, with at least 6 months until graduation.",
    "- A rising junior or senior in a bachelor's degree program",
    "This internship is designed for rising college seniors.",
    "Junior or senior standing in a 4-year degree program.",
])
def test_lower_years_only_is_filtered(text):
    assert check(text).reason == "year_level"


@pytest.mark.parametrize("text", [
    "We prefer sophomores and juniors but are open to frosh.",
    "You will work closely with junior and senior engineers.",
    "The ideal candidate is a junior, senior, or master's student.",
    "Intern pay: Freshman/Sophomore $30, Junior/Senior $34.",
])
def test_year_mentions_that_keep_the_job(text):
    assert check(text).reason is None


@pytest.mark.parametrize("text", [
    "Junior, senior, or graduate standing in an engineering program.",
    "Undergraduate (Junior/Senior) or Graduate\u00a0student",
    "Undergraduate students must have junior or senior standing.",
    "Rising seniors.\nAlso open to Master's students.",
    "Work with a senior engineer and junior analysts across the team.",
    "Pursuing a Bachelor's degree or higher in Computer Science.",
    "You will report to the Senior Manager. Must be a senior engineer's right hand.",
])
def test_open_to_graduate_students(text):
    result = check(text)
    assert result.reason is None and "bachelor_only" not in result.flags


@pytest.mark.parametrize("text", [
    "Currently pursuing a Bachelor's degree in Computer Science.",
    "Rising junior and senior students preferred.",
    "Preferred Qualifications\n- Rising senior",
    "Rising senior or recent graduate in Computer Science.",
    "Must have completed junior year of a Bachelor's program.",
])
def test_bachelor_wording_is_kept_and_flagged(text):
    result = check(text)
    assert result.reason is None and "bachelor_only" in result.flags


def test_class_year_in_the_title():
    assert check("Strong Python skills.", title="Undergraduate Research Assistant Intern").reason == "year_level"
    assert check("Currently a senior-year undergraduate (or graduate student).", title="Undergraduate Intern").reason is None
    assert check("Strong Python skills.", title="Software Engineer Intern - Rising Senior Undergraduate").reason == "year_level"


# ---------- 学期 ----------

def test_jd_terms_ignore_graduation_sentences():
    text = "We are hiring Summer 2027 interns. Candidates graduating in Spring 2028 are preferred."
    assert hard.jd_terms(text) == {"Summer 2027"}


def test_short_year_and_slashes():
    assert hard.jd_terms("We are looking for Fall '26, and Summer '27 interns.") == {"Fall 2026", "Summer 2027"}


@pytest.mark.parametrize("text, title, locations, reason", [
    ("Internships for our Fall 2026, Spring 2027, and Summer 2027 cohorts.", "", ["NYC"], None),
    ("This is a Fall 2027 co-op.", "", ["NYC"], "term"),
    ("This is a Spring 2027 internship.", "", ["NYC"], "term_not_remote"),
    ("This is a Spring 2027 internship.", "", ["Remote in USA"], None),
    ("Join our Summer 2026 cohort.", "Software Engineer Intern - Summer 2027", ["NYC"], None),   # 正文没更新
    ("No dates mentioned here.", "", ["NYC"], None),
])
def test_term_from_jd(text, title, locations, reason):
    assert check(text, title=title, locations=locations).reason == reason


def test_listing_terms_win_over_jd():
    assert check("This is a Fall 2027 co-op.", terms=["Summer 2027"]).reason is None
    assert check("This is a Fall 2027 co-op.", terms=["N/A"]).reason == "term"
