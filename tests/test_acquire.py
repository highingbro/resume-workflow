"""取 JD（§6）。不联网。"""

import pytest

from workflow.jd import acquire
from workflow.jd.fetch import JobGone, JobPage, JobPageError

LONG = "Build data pipelines in Python and SQL for the analytics team. " * 20


def test_api_page_is_not_compared_with_the_listing_title(monkeypatch):
    """按编号取到的就是这个岗位，职位名写法不同也收下（Engineer 和 Engineering）。"""
    page = JobPage("Software Engineering Intern (Summer 2027)", LONG, "api")
    monkeypatch.setattr(acquire.fetch, "read_api", lambda endpoint: page)
    assert acquire.get_jd("https://acme.com/x", "Software Engineer Intern", jd_endpoint="https://api/x") is page


def test_ashby_html_is_used_without_a_request(monkeypatch):
    monkeypatch.setattr(acquire.fetch.net, "get", lambda *a, **k: pytest.fail("不该发请求"))
    page = acquire.get_jd("https://jobs.ashbyhq.com/a/b", "ML Intern", jd_html=f"<p>{LONG}</p>")
    assert page.method == "api" and page.text.startswith("Build data pipelines")


@pytest.mark.parametrize("text, error", [("This position has been filled.", JobGone), ("Sign in", JobPageError)])
def test_short_or_closed_pages_are_rejected(text, error):
    with pytest.raises(error) as caught:
        acquire.get_jd("https://jobs.ashbyhq.com/a/b", "ML Intern", jd_html=f"<p>{text}</p>")
    assert caught.type is error


def test_unknown_site_is_left_for_local_fetch(monkeypatch):
    monkeypatch.setattr(acquire.fetch.net, "get", lambda *a, **k: pytest.fail("认不出平台就不该发请求"))
    with pytest.raises(JobPageError):
        acquire.get_jd("https://careers.globex.com/jobs/77", "ML Intern")


@pytest.mark.parametrize("text, gone", [
    ("This position has been filled.", True),
    ("The job you are looking for is no longer available.", True),
    ("Applications are accepted on an ongoing basis until the position is filled.", False),
    ("The posting stays open until it is removed. This position is no longer available.", True),
])
def test_open_until_filled_is_not_gone(text, gone):
    assert acquire.says_gone(text) is gone
