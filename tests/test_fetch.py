# 来源：application-tracker 的 tests/test_job_pages.py，commit ecc67de。
# 改动：去掉了浏览器兜底的两个测试，换成只走接口的行为；read_page 的 method 改为 playwright。

import json

import pytest

from workflow.jd import fetch as job_pages
from workflow.jd.fetch import JobBlocked, JobGone, JobPage, JobPageError, JobRefusedForNow

UUID = "0a1b2c3d-1111-2222-3333-444455556666"
LONG = "We build data pipelines in Python and SQL. " * 20


@pytest.mark.parametrize("url, expected", [
    ("https://acme.wd5.myworkdayjobs.com/en-US/Campus/job/Boston-MA/Data-Intern_JR12345/apply/applyManually",
     "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/Campus/job/Boston-MA/Data-Intern_JR12345"),
    ("https://boards.greenhouse.io/acme/jobs/4001234", "https://boards-api.greenhouse.io/v1/boards/acme/jobs/4001234"),
    ("https://boards.greenhouse.io/embed/job_app?for=acme&token=4001234",
     "https://boards-api.greenhouse.io/v1/boards/acme/jobs/4001234"),
    (f"https://jobs.lever.co/acme/{UUID}/apply", f"https://api.lever.co/v0/postings/acme/{UUID}"),
    (f"https://jobs.ashbyhq.com/Acme%20AI/{UUID}/application", f"https://api.ashbyhq.com/posting-api/job-board/Acme AI#{UUID}"),
    ("https://acme.eightfold.ai/careers/job/27490001", "https://acme.eightfold.ai/api/apply/v2/jobs/27490001"),
    ("https://acme.eightfold.ai/careers?pid=27490001", "https://acme.eightfold.ai/api/apply/v2/jobs/27490001"),
    ("https://acme.wd5.myworkdayjobs.com/Campus", None),
    ("https://careers.acme.com/jobs/123456", None),
])
def test_api_url(url, expected):
    assert job_pages.api_url(url) == expected


def test_clean_job_url_turns_apply_page_into_job_page():
    url = f"https://recruiting.ultipro.com/ACM1/JobBoard/{UUID}/OpportunityApply?opportunityId={UUID}"
    assert job_pages.clean_job_url(url) == url.replace("OpportunityApply", "OpportunityDetail")


@pytest.mark.parametrize("path", ["job/legacy/5000001", "legacy/job/5000001?reqId=5000001"])
def test_clean_job_url_uses_the_public_adp_page(path):
    assert (job_pages.clean_job_url(f"https://myjobs.adp.com/acme/{path}")
            == "https://myjobs.adp.com/acme/cx/job-details?reqId=5000001")


def parse(url, data):
    return job_pages.parse_api(job_pages.api_url(url), data)


def test_parse_workday():
    page = parse("https://acme.wd5.myworkdayjobs.com/Campus/job/Boston/Data-Intern_JR12345", {"jobPostingInfo": {
        "title": "Data Intern", "jobDescription": "<p>Use <b>Python</b></p><ul><li>SQL</li></ul>",
        "location": "Boston, MA", "additionalLocations": ["New York, NY"]}})
    assert page == JobPage("Data Intern", "Use Python\n\n- SQL", "api", "Boston, MA; New York, NY")


def test_parse_greenhouse_unescapes_content():
    page = parse("https://boards.greenhouse.io/acme/jobs/4001234",
                 {"title": "Data Intern", "content": "&lt;p&gt;Python &amp;amp; SQL&lt;/p&gt;", "location": {"name": "Remote"}})
    assert page == JobPage("Data Intern", "Python & SQL", "api", "Remote")


def test_parse_lever_keeps_requirement_lists():
    page = parse(f"https://jobs.lever.co/acme/{UUID}", {
        "text": "Data Intern", "description": "<div>Intro</div>", "categories": {"location": "Remote"},
        "lists": [{"text": "Requirements", "content": "<li>Python</li><li>SQL</li>"}], "additional": "<div>Benefits</div>"})
    assert page.text.split() == ["Intro", "Requirements", "-", "Python", "-", "SQL", "Benefits"]


def test_parse_ashby_picks_the_job_or_reports_gone():
    url = f"https://jobs.ashbyhq.com/acme/{UUID}"
    job = {"id": UUID, "title": "Data Intern", "descriptionHtml": "<p>Python</p>", "location": "SF"}
    assert parse(url, {"jobs": [{"id": "other"}, job]}) == JobPage("Data Intern", "Python", "api", "SF")
    with pytest.raises(JobGone):
        parse(url, {"jobs": [{"id": "other"}]})


def test_read_page_prefers_json_ld():
    script = json.dumps({"@graph": [{"@type": "Organization"},
                                    {"@type": "JobPosting", "title": "Data Intern", "description": f"<p>{LONG}</p>"}]})
    page = job_pages.read_page(200, "Acme careers", ["not json", script], ["menu " * 200], "body")
    assert (page.title, page.text) == ("Data Intern", LONG.strip())


def test_read_page_falls_back_to_main_then_body():
    assert job_pages.read_page(200, "t", [], ["short", LONG], "nav " + LONG).text == LONG.strip()
    assert job_pages.read_page(200, "t", [], ["short"], "body " + LONG).text.startswith("body We build")


@pytest.mark.parametrize("status, body, error", [
    (404, "", JobGone), (410, "", JobGone), (403, "", JobBlocked), (429, "", JobBlocked),
    (200, "Please verify you are human", JobBlocked),
])
def test_read_page_stops_on_removed_or_restricted(status, body, error):
    with pytest.raises(error):
        job_pages.read_page(status, "", [], [], body)


@pytest.mark.parametrize("text, error", [
    ("This opportunity is currently not available.", JobGone),
    ("We're sorry, the job you are trying to apply for has been filled.", JobGone),
    ("Sign in to continue", JobPageError),
    ("Marketing Manager. " * 60, JobPageError),
])
def test_check_rejects_pages_without_the_jd(text, error):
    with pytest.raises(error) as caught:
        job_pages.check(JobPage("", text, "playwright"), "Data Engineer Intern (Summer 2027)")
    assert caught.type is error


def test_check_keeps_a_jd_that_only_mentions_closing():
    text = "Data Engineer Intern. " + LONG * 2 + "The posting is open until the position is filled."
    page = JobPage("", text, "playwright")
    assert job_pages.check(page, "Data Engineer Intern (Summer 2027)") is page


class FakeResponse:
    def __init__(self, status, data=None, headers=None):
        self.status_code, self._data, self.headers = status, data, headers or {}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise job_pages.requests.HTTPError(str(self.status_code))

    def json(self):
        return self._data


WORKDAY = "https://acme.wd5.myworkdayjobs.com/Campus/job/Boston/Data-Intern_JR12345"


@pytest.mark.parametrize("status, error", [(429, JobRefusedForNow), (403, JobBlocked), (404, JobGone), (500, JobPageError)])
def test_fetch_reports_restriction_removal_or_failure(monkeypatch, status, error):
    monkeypatch.setattr(job_pages.requests, "get", lambda *a, **k: FakeResponse(status))
    with pytest.raises(error) as caught:
        job_pages.fetch(WORKDAY, "Data Intern")
    assert caught.type is error


def test_human_check_is_not_retried_and_the_server_group_rests(monkeypatch):
    calls = []
    monkeypatch.setattr(job_pages.requests, "get", lambda url, **k: calls.append(url) or FakeResponse(
        429, headers={"Cf-Mitigated": "challenge"}))
    for company in "abcdefgh":                               # 同一组服务器上的不同公司
        with pytest.raises(JobRefusedForNow, match="人机验证"):
            job_pages.fetch(WORKDAY.replace("acme", company), "Data Intern")
    assert len(calls) == job_pages.net.CHALLENGE_LIMIT       # 每个只请求一次，连续 5 次后不再请求
    assert not job_pages.net.resting(WORKDAY.replace("wd5", "wd1"))


def test_a_normal_reply_resets_the_challenge_count(monkeypatch):
    replies = [FakeResponse(429, headers={"Cf-Mitigated": "challenge"})] * 4 + [FakeResponse(404)] \
        + [FakeResponse(429, headers={"Cf-Mitigated": "challenge"})] * 4
    monkeypatch.setattr(job_pages.requests, "get", lambda *a, **k: replies.pop(0))
    while replies:
        with pytest.raises((JobRefusedForNow, JobGone)):
            job_pages.fetch(WORKDAY, "Data Intern")
    assert not job_pages.net.resting(WORKDAY)


def test_fetch_without_public_api_is_left_for_local_fetch(monkeypatch):
    monkeypatch.setattr(job_pages.requests, "get", lambda *a, **k: pytest.fail("认不出平台就不该发请求"))
    with pytest.raises(JobPageError) as caught:
        job_pages.fetch("https://careers.acme.com/jobs/123456", "Data Intern")
    assert caught.type is JobPageError


def test_fetch_returns_the_api_page(monkeypatch):
    data = {"jobPostingInfo": {"title": "Data Intern", "jobDescription": f"<p>Data Intern. {LONG}</p>"}}
    monkeypatch.setattr(job_pages.requests, "get", lambda *a, **k: FakeResponse(200, data))
    assert job_pages.fetch(WORKDAY + "/apply", "Data Intern").method == "api"


def test_tidy_removes_zero_width_characters():
    assert job_pages.tidy("a​\n \n\n\nb﻿ ") == "a\n\nb"


def test_html_to_text_collapses_non_breaking_spaces():
    from workflow.jd.clean import html_to_text
    assert html_to_text("<p>Python  and SQL</p>") == "Python and SQL"


def test_posting_text_joins_fields_kept_outside_description():
    text = job_pages.posting_text({"description": f"<p>{LONG}</p>", "responsibilities": "Train ranking models",
                                   "qualifications": ["Pursuing a Master's degree", "Python"],
                                   "skills": LONG.strip()[:30], "educationRequirements": {"@type": "Thing"}})
    assert "Responsibilities\nTrain ranking models" in text
    assert "Qualifications\nPursuing a Master's degree\nPython" in text
    assert "Skills" not in text and "Education" not in text      # description 里已有的不重复；结构化对象跳过
