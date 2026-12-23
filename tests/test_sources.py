"""岗位来源（§6）。数据全是虚构的，不联网。"""

import pytest
import requests

from workflow import net
from workflow.sources import ashby, greenhouse, simplify, targets
from workflow.sources.base import external_id, is_internship, platform_of

UUID = "0a1b2c3d-1111-2222-3333-444455556666"


def listing(**overrides):
    record = {
        "id": "fake-1", "company_name": "Acme", "title": "Data Science Intern",
        "url": "https://job-boards.greenhouse.io/acme/jobs/4001234", "locations": ["San Diego, CA"],
        "terms": ["Summer 2027"], "category": "AI/ML/Data", "degrees": ["Master's"], "active": True,
        "is_visible": True, "date_posted": 1780000000, "date_updated": 1780000000,
        "sponsorship": "Other", "source": "Simplify", "company_url": "",
    }
    record.update(overrides)
    return record


# ---------- 汇总表 ----------

def test_parse_skips_and_counts_bad_records():
    records = [listing(id=str(i)) for i in range(9)] + [listing(title="  ")]
    good, bad = simplify.parse(records)
    assert (len(good), bad) == (9, 1)


@pytest.mark.parametrize("records", [
    {"not": "a list"}, [],
    [listing(id=str(i)) for i in range(7)] + [{"id": "x"}] * 3,   # 30% 不合格，超过 BAD_RATIO
])
def test_parse_rejects_changed_format(records):
    with pytest.raises(simplify.ListingsFormatChanged):
        simplify.parse(records)


def test_to_posting_keeps_structured_fields():
    good, _ = simplify.parse([listing(active=True, is_visible=False)])
    post = simplify.to_posting(good[0])
    assert (post.platform, post.external_id, post.active) == ("greenhouse", "4001234", False)
    assert post.date_posted.year == 2026 and post.degrees == ["Master's"] and post.terms == ["Summer 2027"]


# ---------- 平台、编号、实习 ----------

@pytest.mark.parametrize("url, platform, ref", [
    ("https://job-boards.greenhouse.io/acme/jobs/4001234", "greenhouse", "4001234"),
    ("https://job-boards.eu.greenhouse.io/acme/jobs/4001234?gh_src=x", "greenhouse", "4001234"),
    ("https://boards.greenhouse.io/embed/job_app?for=acme&token=4001234", "greenhouse", "4001234"),
    (f"https://jobs.lever.co/acme/{UUID}/apply", "lever", UUID),
    (f"https://jobs.ashbyhq.com/Acme/{UUID}/application", "ashby", UUID),
    ("https://acme.wd5.myworkdayjobs.com/en-US/Campus/job/Boston-MA/Data-Intern_JR12345/apply", "workday", "acme:JR12345"),
    ("https://acme.wd1.myworkdayjobs.com/External/job/Remote/ML_Intern_R-0001234", "workday", "acme:R-0001234"),
    ("https://careers.acme.com/jobs/123456?gh_jid=4001234", "other", None),
])
def test_platform_and_external_id(url, platform, ref):
    assert (platform_of(url), external_id(url)) == (platform, ref)


@pytest.mark.parametrize("title, expected", [
    ("Software Engineer Intern", True), ("Summer Internship - Data", True), ("ML Co-op (Fall 2027)", True),
    ("Machine Learning Engineer, Interns", True), ("Internal Tools Engineer", False),
    ("International Sales Analyst", False), ("Senior Data Scientist", False),
])
def test_is_internship(title, expected):
    assert is_internship(title) is expected


# ---------- 目标公司名单 ----------

@pytest.mark.parametrize("url, board", [
    ("https://job-boards.greenhouse.io/Acme/jobs/1", ("greenhouse", "acme")),
    ("https://job-boards.anz.greenhouse.io/acme/jobs/1", ("greenhouse", "acme")),
    ("https://boards.greenhouse.io/embed/job_app?for=acme&token=1", ("greenhouse", "acme")),
    ("https://boards.greenhouse.io/embed/job_app?token=1", None),      # 看不出 board token
    ("https://careers.acme.com/jobs?gh_jid=1", None),
    (f"https://jobs.ashbyhq.com/Acme%20AI/{UUID}/application", ("ashby", "Acme AI")),
    (f"https://jobs.lever.co/acme/{UUID}", None),                      # Lever 不进名单
])
def test_board_of(url, board):
    assert targets.board_of(url) == board


def test_targets_only_from_current_terms_first_name_wins():
    good, _ = simplify.parse([
        listing(id="1", terms=["Summer 2026"], url="https://job-boards.greenhouse.io/old/jobs/1"),
        listing(id="2", terms=["Fall 2027"], company_name="Acme Inc"),
        listing(id="3", terms=["Summer 2028"], company_name="Acme Duplicate"),
        listing(id="4", terms=["N/A"], url=f"https://jobs.ashbyhq.com/na/{UUID}"),
    ])
    assert targets.from_listings(good) == {("greenhouse", "acme"): "Acme Inc"}


def test_save_keeps_manual_edits(conn):
    conn.execute("insert into target_companies (platform, board_token, company, active) "
                 "values ('greenhouse', 'acme', 'Acme (renamed by hand)', false)")
    added = targets.save(conn, {("greenhouse", "acme"): "Acme", ("ashby", "Beta"): "Beta"})
    assert added == 1
    assert targets.load(conn) == [("ashby", "Beta", "Beta")]


# ---------- Greenhouse 与 Ashby ----------

def test_greenhouse_keeps_interns_and_points_to_detail_api():
    jobs = [
        {"id": 11, "title": "Data Science Intern", "absolute_url": "https://acme.com/careers?gh_jid=11",
         "location": {"name": "Remote"}, "first_published": "2026-11-01T09:00:00-05:00", "updated_at": None},
        {"id": 12, "title": "Senior Data Scientist", "absolute_url": "x", "location": {"name": "NY"}},
        {"id": 13, "title": "Internal Audit Lead", "absolute_url": "x"},
    ]
    posts = greenhouse.to_postings("acme", "Acme", jobs)
    assert [p.external_id for p in posts] == ["11"]
    post = posts[0]
    assert post.jd_endpoint == "https://boards-api.greenhouse.io/v1/boards/acme/jobs/11"
    assert post.locations == ["Remote"] and post.date_posted.isoformat() == "2026-11-01T09:00:00-05:00"


def test_ashby_uses_employment_type_and_skips_unlisted():
    jobs = [
        {"id": "a", "title": "Research Engineer", "employmentType": "Intern", "isListed": True,
         "location": "SF", "secondaryLocations": [{"location": "NYC"}], "publishedAt": "2026-11-01T00:00:00+00:00",
         "jobUrl": "https://jobs.ashbyhq.com/acme/a", "descriptionHtml": "<p>Python</p>"},
        {"id": "b", "title": "ML Intern", "employmentType": "Intern", "isListed": False},
        {"id": "c", "title": "Software Engineer", "employmentType": "FullTime", "isListed": True},
    ]
    posts = ashby.to_postings("acme", "Acme", jobs)
    assert [p.external_id for p in posts] == ["a"]
    assert posts[0].locations == ["SF", "NYC"] and posts[0].jd_html == "<p>Python</p>"


class FakeResponse:
    def __init__(self, status, data=None, headers=None):
        self.status_code, self._data, self.headers = status, data, headers or {}

    def json(self):
        return self._data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(str(self.status_code))


@pytest.mark.parametrize("module", [greenhouse, ashby])
def test_missing_board_is_reported(monkeypatch, module):
    monkeypatch.setattr(requests, "get", lambda *a, **k: FakeResponse(404))
    with pytest.raises(module.BoardGone):
        module.list_jobs("gone")


# ---------- 限速与重试 ----------

def queue(monkeypatch, *answers):
    calls = []

    def get(url, **kwargs):
        calls.append(url)
        answer = answers[len(calls) - 1]
        if isinstance(answer, Exception):
            raise answer
        return answer
    monkeypatch.setattr(requests, "get", get)
    return calls


def test_same_host_is_spaced_out(monkeypatch, no_real_waiting):
    queue(monkeypatch, FakeResponse(200), FakeResponse(200), FakeResponse(200))
    net.get("https://a.example/1")
    net.get("https://b.example/1")      # 另一个 host 不用等
    assert no_real_waiting == []
    net.get("https://a.example/2")
    assert len(no_real_waiting) == 1 and 0 < no_real_waiting[0] <= 1.0


def test_workday_companies_on_the_same_servers_share_the_limit(monkeypatch, no_real_waiting):
    queue(monkeypatch, FakeResponse(200), FakeResponse(200), FakeResponse(200))
    net.get("https://acme.wd1.myworkdayjobs.com/x")
    net.get("https://globex.wd5.myworkdayjobs.com/x")
    assert no_real_waiting == []
    net.get("https://initech.wd1.myworkdayjobs.com/x")
    assert len(no_real_waiting) == 1


def test_rate_limit_waits_for_retry_after_then_retries_once(monkeypatch, no_real_waiting):
    calls = queue(monkeypatch, FakeResponse(429, headers={"Retry-After": "7"}), FakeResponse(200))
    assert net.get("https://a.example/x").status_code == 200
    assert len(calls) == 2 and 7 in no_real_waiting


def test_gives_back_the_last_error_response_after_one_retry(monkeypatch):
    calls = queue(monkeypatch, FakeResponse(503), FakeResponse(502), FakeResponse(200))
    assert net.get("https://a.example/x").status_code == 502 and len(calls) == 2


def test_connection_problem_raises_after_one_retry(monkeypatch):
    calls = queue(monkeypatch, requests.ConnectionError(), requests.Timeout())
    with pytest.raises(requests.Timeout):
        net.get("https://a.example/x")
    assert len(calls) == 2


def test_client_errors_are_not_retried(monkeypatch):
    calls = queue(monkeypatch, FakeResponse(404))
    assert net.get("https://a.example/x").status_code == 404 and len(calls) == 1
