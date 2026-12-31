"""Ashby 表单的解析、填写和提交结果：真实的无界面 Chromium，表单是虚构的，不联网。"""

from pathlib import Path

import pytest

from test_greenhouse_form import browser, closes                            # noqa: F401
from workflow.apply.fillers import ashby, base

pytestmark = pytest.mark.browser
FORM = (Path(__file__).parent / "fixtures" / "ashby_form.html").read_text(encoding="utf-8")
URL = "https://jobs.ashbyhq.com/acme/0a1b2c3d-1111-2222-3333-444455556666"


@pytest.fixture
def page(browser):                                                          # noqa: F811
    page = browser.new_page()
    page.route("**/*", lambda route: route.fulfill(status=200, body="{}") if route.request.method == "POST"
               else route.fulfill(status=200, content_type="text/html", body=FORM))
    yield page
    page.close()


def opened(page, query=""):
    """open_form 会去掉地址后面的参数，测试用的参数在打开之后再加上。"""
    status, frame = ashby.open_form(page, URL + "/application?utm_source=x")
    if query:
        page.goto(URL + "/application" + query)
        page.locator(ashby._FORM).first.wait_for()
    return status, frame


@pytest.fixture
def form(page):
    _, frame = opened(page)
    return page, frame, {f["field_id"]: f for f in ashby.parse(page, frame)}


def test_parse(form):
    page, frame, fields = form
    assert page.url == URL + "/application"
    assert [(f["field_id"], f["type"], f["label"], f["required"]) for f in fields.values()] == [
        ("_systemfield_name", "text", "Full name", True), ("_systemfield_email", "text", "Email", True), ("_systemfield_resume", "file", "Resume", True),
        ("_systemfield_location", "select", "Location (City)", True), ("p1", "text", "Phone", True),
        ("p1:consent", "select", "Receive text messages (SMS) about this application", True),
        ("q1", "textarea", "Why do you want to work at Acme?", True), ("q2", "select", "Are you legally authorized to work in the United States?", True),
        ("q3", "select", "Can you work on site?", True), ("q4", "checkbox", "Which tools do you use?", False),
        ("q5", "select", "How did you hear about us?", False), ("q6", "select", "Notice period", False), ("q7", "file", "Education", True),
        ("_systemfield_eeoc_gender", "select", "Gender", False)]
    assert fields["q5"]["options"] == ["LinkedIn", "Referral", "Job board"] and fields["q2"]["options"] == ["Yes", "No"]
    assert fields["q6"]["options"] == ["None", "Two weeks"] and fields["q4"]["multi"] and fields["q1"]["max_chars"] == 900
    assert fields["_systemfield_location"]["options"] == [] and fields["_systemfield_location"]["search"]
    assert page.locator("input:checked, [aria-pressed=true]").count() == 0 and page.locator("[role=combobox]").nth(1).input_value() == ""     # 只看不填
    assert ashby.same_form(list(fields.values()), ashby.parse(page, frame))


def test_fill(form, tmp_path):
    page, frame, fields = form
    resume = tmp_path / "resume.pdf"
    resume.write_bytes(b"%PDF")

    def fill(field_id, value):
        return ashby.fill(page, frame, fields[field_id], value)
    for field_id, value in {"_systemfield_name": "Alex Doe", "p1": "+1 555-010-0142", "q1": "Because.\nReally.", "_systemfield_resume": str(resume),
                            "_systemfield_location": "Springfield, IL, United States", "p1:consent": "No", "q3": "Yes", "q4": "Python\nExcel",
                            "q5": "Job board", "q6": "Two weeks", "_systemfield_eeoc_gender": "I don't wish to answer"}.items():
        assert fill(field_id, value) is True, field_id
    assert fill("q2", "Yes") and fill("q2", "Yes")                          # 已经选上的不会再点一次变成取消
    shown = page.evaluate("""() => ({checked: [...document.querySelectorAll('input:checked')].map(e => (e.closest('label') || document.querySelector(`label[for="${e.id}"]`)).innerText),
        boxes: [...document.querySelectorAll('[role=combobox]')].map(e => e.value), yes: document.querySelector('[aria-pressed=true]').innerText})""")
    assert shown == {"checked": ["No - I do not", "Yes, every day", "Python", "Excel", "Decline to self-identify"],
                     "boxes": ["Springfield, Illinois, United States", "Job board"], "yes": "Yes"}
    assert fill("q3", "Maybe") is None and fill("q5", "A friend") is None and fill("q4", "Python\nCOBOL") is None      # 对不上就不选
    assert page.locator("[role=combobox]").nth(1).input_value() == ""


def test_fill_checks_what_the_page_shows(form):
    page, frame, fields = form
    page.evaluate("""() => { for (const e of document.querySelectorAll('button, input')) e.addEventListener('click', x => { x.stopImmediatePropagation(); x.preventDefault() }, true);
        document.getElementById('n').addEventListener('input', e => { e.target.value = 'x' }) }""")
    assert ashby.fill(page, frame, fields["q2"], "Yes") is False and ashby.fill(page, frame, fields["_systemfield_name"], "Alex Doe") is False


@pytest.mark.parametrize("how, expected", [("fail", False), ("stuck", None)])
def test_unfinished_uploads(page, tmp_path, monkeypatch, how, expected):
    monkeypatch.setattr(ashby, "_UPLOAD_SECONDS", 2)
    resume = tmp_path / "resume.pdf"
    resume.write_bytes(b"%PDF")
    _, frame = opened(page, f"?upload={how}")
    field = {"locator": '[data-field-path="_systemfield_resume"]', "widget": "file", "multi": False}
    assert ashby.fill(page, frame, field, str(resume)) is expected


def test_closed_job_has_no_form(page, monkeypatch):
    page.unroute("**/*")
    page.route("**/*", lambda route: route.fulfill(status=200, content_type="text/html", body="<p>Job not found</p>"))
    real = page.locator
    monkeypatch.setattr(page, "locator", lambda s, **k: Quick(real(s, **k)))
    assert ashby.open_form(page, URL) == (200, None)


class Quick:
    """不真的等满 15 秒。"""
    def __init__(self, locator):
        self.first = self
        self.locator = locator

    def wait_for(self, timeout):
        self.locator.first.wait_for(timeout=300)


# ---------- 提交结果 ----------

def submit_and_wait(page, query, marked=None):
    marked = marked or closes(page, 5)                                      # 认不出结果时会一直等，过一会儿关掉窗口，让测试失败而不是卡住
    posts = base.Posts(ashby.is_submission)
    posts.watch(page)
    opened(page, query)
    page.evaluate("() => { document.getElementById('n').dispatchEvent(new Event('change', {bubbles: true})) }")          # 存一次内容，不算提交
    page.evaluate("() => setTimeout(() => document.querySelector('.ashby-application-form-submit-button').click(), 300)")
    return base.wait_for_submission(page, posts, remind_after=60, marked=marked, attention=lambda note: None,
                                    form_present=lambda: ashby.form_present(page), confirmed=lambda: ashby.confirmed(page), refused=lambda: ashby.refused(page))


def test_submitted_with_the_company_own_words(page):
    assert submit_and_wait(page, "?after=confirm").result == "submitted"


def test_refused_by_the_platform(page):
    outcome = submit_and_wait(page, "?after=refused")
    assert outcome.result == "rejected" and "couldn't submit" in outcome.reason


def test_corrections_are_not_a_refusal(page):
    assert submit_and_wait(page, "?after=corrections", marked=closes(page, 1)).result == "unclear"         # 分不清收没收下，问我


def test_which_requests_are_submissions():
    class Request:
        def __init__(self, op, method="POST", host="jobs.ashbyhq.com"):
            self.url, self.method = f"https://{host}/api/non-user-graphql?op={op}", method
    assert ashby.is_submission(Request("ApiSubmitSingleApplicationFormAction")) and ashby.is_submission(Request("ApiSubmitMultipleFormsAction"))
    for other in (Request("ApiSetFormValue"), Request("ApiSubmitCandidateTextingConsent"), Request("ApiSubmitMultipleFormsAction", "GET"),
                  Request("ApiSubmitMultipleFormsAction", host="evil.example")):
        assert not ashby.is_submission(other)
