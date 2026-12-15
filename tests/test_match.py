"""库内去重（§6）。"""

from workflow.dedupe.match import JobIndex, refs, similar_titles, url_norm


def test_url_norm_drops_tracking_but_keeps_job_params():
    a = url_norm("https://www.acme.com/careers/?gh_jid=4001&utm_source=x&ref=simplify")
    b = url_norm("http://acme.com/careers?gh_jid=4001")
    assert a == b == "acme.com/careers?gh_jid=4001"
    assert url_norm("https://acme.com/careers?gh_jid=4002") != a


def test_year_like_refs_are_ignored():
    assert refs("https://acme.wd1.myworkdayjobs.com/x/job/Remote/Intern-R2026") == set()
    assert "R123456" in refs("https://acme.wd1.myworkdayjobs.com/x/job/Remote/Intern_R123456")


def test_similar_titles():
    assert similar_titles("Software Engineering Intern", "Software Engineer Intern")
    assert not similar_titles("Fraud and Risk Intern", "Software Developer Co-op")


def index_with(job_id=1, url="https://careers.acme.com/job/R123456", company="Acme", title="Data Engineer Intern"):
    index = JobIndex()
    index.add(job_id, "other", None, url, company, title)
    return index


def test_rule3_needs_same_company_and_similar_title():
    index = index_with()
    other_url = "https://careers.acme.com/apply/R123456?step=1"
    assert index.find("other", None, other_url, "Acme", "Data Engineer Intern (CDO)") == 1
    assert index.find("other", None, other_url, "Globex", "Data Engineer Intern (CDO)") is None    # 别家公司撞号
    assert index.find("other", None, other_url, "Acme", "Product Manager Intern") is None         # 同公司不同岗位


def test_rule4_company_and_title():
    index = index_with()
    assert index.find("greenhouse", "9", "https://elsewhere.example/9", "ACME", "data engineer intern") == 1


def test_find_exact_ignores_name_matches():
    index = index_with()
    assert index.find_exact("other", None, "https://elsewhere.example/9") is None
    assert index.find_exact("other", None, "https://careers.acme.com/job/R123456/") == 1
