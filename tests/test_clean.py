"""JD 按标题分段（§6「清洗」）。JD 片段是虚构的。"""

from workflow.jd.clean import clean_jd, rule_text, split_sections

FILLER = "You will design and ship data pipelines with the analytics team every week. " * 4
JD = f"""About Acme
Acme builds rockets. We are hiring Summer '27 interns.
Job Summary
{FILLER}
Responsibilities:
- Build ETL jobs in Python
What You'll Bring
- SQL and Spark
- Pursuing a Master's degree, graduating 2028
Nice to have
- Airflow
Benefits
- Free lunch
Equal Opportunity Employer
We do not discriminate."""


def test_sections_are_classified():
    kinds = {h: k for h, k, _ in split_sections(JD)}
    assert kinds["About Acme"] == "drop"
    assert kinds["Job Summary"] == "keep"
    assert kinds["Responsibilities"] == "keep" and kinds["What You'll Bring"] == "keep"
    assert kinds["Benefits"] == "drop" and kinds["Equal Opportunity Employer"] == "drop"


def test_llm_text_keeps_role_and_requirements_only():
    cleaned = clean_jd(JD, 8000)
    assert "SQL and Spark" in cleaned.text and "Airflow" in cleaned.text and "ship data pipelines" in cleaned.text
    assert "Free lunch" not in cleaned.text and "rockets" not in cleaned.text and "discriminate" not in cleaned.text
    assert len(cleaned.jd_hash) == 64


def test_rule_text_keeps_everything():
    """有公司把「招哪个学期」写在公司介绍段里，规则阶段要能查到。"""
    assert "Summer '27" in rule_text(clean_jd(JD, 8000).sections)


def test_without_headings_keeps_full_text_truncated():
    text = "We need a Python intern. " * 100
    cleaned = clean_jd(text, 500)
    assert len(cleaned.text) <= 500 and cleaned.text.startswith("We need a Python intern")


def test_short_keep_sections_fall_back_to_full_text():
    text = "Some intro about the internship and what the team does day to day for customers.\nRequirements\n- Python"
    assert "intro" in clean_jd(text, 8000).text


def test_list_items_are_not_headings():
    kinds = [k for h, k, _ in split_sections("Requirements\n- Experience with Python\n- Benefits of testing")]
    assert kinds == ["keep"]


def test_role_text_after_a_dropped_heading_is_recovered():
    """认不出的标题会并进前一段：岗位介绍跟在 Salary Range 后面时不能整段丢掉。"""
    text = f"Job Category\nData\nSalary Range\n$28\nWhat Is the Opportunity?\n{FILLER}\n{FILLER}\nPython and SQL."
    assert "Python and SQL" in clean_jd(text, 8000).text
