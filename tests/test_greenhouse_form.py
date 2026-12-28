"""Greenhouse 表单的解析和填写：真实的无界面 Chromium，表单是虚构的，不联网。"""

from pathlib import Path

import pytest

from workflow.apply.fillers import base, greenhouse

pytestmark = pytest.mark.browser
sync_api = pytest.importorskip("playwright.sync_api")
FORM = (Path(__file__).parent / "fixtures" / "greenhouse_form.html").read_text(encoding="utf-8")
URL = "https://job-boards.greenhouse.io/acme/jobs/1001"


@pytest.fixture(scope="module")
def browser():
    with sync_api.sync_playwright() as p:
        browser = p.chromium.launch()
        yield browser
        browser.close()


@pytest.fixture
def page(browser):
    page = browser.new_page()

    def answer(route):
        request = route.request
        if "greenhouse.io/submit" in request.url:
            route.fulfill(status=428 if "after=code" in request.url else 200, body="{}")
        elif "greenhouse.io" in request.url:
            route.fulfill(status=403 if "status=403" in request.url else 200, content_type="text/html", body=FORM)
        else:
            route.fulfill(status=200, content_type="text/html", body="<p>challenge</p>")
    page.route("**/*", answer)
    yield page
    page.close()


def opened(page, query=""):
    status, frame = greenhouse.open_form(page, URL + query)
    return status, frame


def test_parse(page):
    _, frame = opened(page)
    fields = greenhouse.parse(page, frame)
    assert [(f["field_id"], f["type"], f["label"], f["required"]) for f in fields] == [
        ("first_name", "text", "First Name", True), ("last_name", "text", "Last Name", True), ("email", "text", "Email", True),
        ("country", "select", "Country", True), ("phone", "text", "Phone", True), ("candidate-location", "select", "Location (City)", True),
        ("resume", "file", "Resume/CV", True), ("cover_letter", "file", "Cover Letter", False),
        ("question_1", "select", "Are you legally authorized to work in the United States?", True),
        ("question_2", "select", "Can you work on site in Springfield five days a week?", True),
        ("question_3", "textarea", "Why do you want to work at Acme?", True), ("question_4", "text", "Website", False),
        ("question_5[]", "checkbox", "Where did you hear about us?", True),
        ("end-date-year-0", "text", "Employment: End date year", True), ("end-year--0", "text", "Education: End date year", True), ("gender", "select", "Gender", False)]
    by_id = {f["field_id"]: f for f in fields}
    assert by_id["question_1"]["options"] == ["Yes", "No"] and by_id["question_5[]"]["options"] == ["LinkedIn", "Job board", "Other"]
    assert by_id["country"]["options"] == [] and by_id["country"]["search"] and by_id["question_3"]["max_chars"] == 600
    assert page.locator(".select__single-value").count() == 0 and page.locator("#first_name").input_value() == ""      # 只看不填
    assert greenhouse.same_form(fields, greenhouse.parse(page, frame))
    _, frame = opened(page, "?extra=1")
    assert not greenhouse.same_form(fields, greenhouse.parse(page, frame))


def test_fill(page, tmp_path):
    resume = tmp_path / "resume.pdf"
    resume.write_bytes(b"%PDF")
    _, frame = opened(page)
    fields = {f["field_id"]: f for f in greenhouse.parse(page, frame)}

    def fill(field_id, value):
        return greenhouse.fill(page, frame, fields[field_id], value)
    assert fill("first_name", "Alex") and fill("phone", "555-0142") and fill("resume", str(resume)) and fill("question_3", "Because.\nReally.")
    assert fill("country", "United States") and fill("candidate-location", "Springfield, IL, United States")
    assert fill("question_1", "Yes") and fill("question_5[]", "Job board\nOther") and fill("gender", "I don't wish to answer")
    shown = page.locator(".select__single-value").all_inner_texts()
    assert shown == ["United States +1", "Springfield, Illinois, United States", "Yes", "Decline To Self Identify"]
    assert [page.locator(f"[id='question_5[]_{i}']").is_checked() for i in (1, 2, 3)] == [False, True, True]
    assert fill("question_2", "Maybe") is None and fill("question_5[]", "A friend") is None             # 对不上就不选
    assert page.locator(".select__single-value").count() == 4


@pytest.mark.parametrize("query, reason", [("?status=403", "403"), ("?captcha=1", "reCAPTCHA"), ("?login=1", "登录"), ("", None)])
def test_signals_that_stop_the_worker(page, query, reason):
    status, _ = opened(page, query)
    found = base.blocked_reason(page, status)
    assert found is None if reason is None else reason in found


def submit_and_wait(page, query, *, after=lambda note: None, marked=lambda: False, seconds=6):
    posts, notes = base.Posts(("greenhouse.io",)), []
    posts.watch(page)
    opened(page, query)
    page.evaluate("() => document.querySelectorAll('[required]').forEach(e => { e.required = false })")
    page.evaluate("() => setTimeout(() => document.querySelector('button[type=submit]').click(), 300)")       # 测试里替我点提交

    def attention(note):
        notes.append(note)
        after(note)
    return base.wait_for_submission(page, posts, seconds=seconds, marked=marked, attention=attention,
                                    form_present=lambda: greenhouse.form_present(page)), notes


def test_confirmation_page(page):
    outcome, notes = submit_and_wait(page, "")
    assert outcome.result == "submitted" and notes == []


def test_email_code_waits_for_me(page):
    def type_code(note):
        if note:
            page.evaluate("() => { document.getElementById('code').value = '1'; document.querySelector('button[type=submit]').click() }")
    outcome, notes = submit_and_wait(page, "?after=code", after=type_code)
    assert outcome.result == "submitted" and notes[0] == base.VERIFY


def test_rejected_by_the_platform(page):
    outcome, _ = submit_and_wait(page, "?after=spam")
    assert outcome.result == "rejected" and "spam" in outcome.reason


def test_marked_closed_or_timed_out(page):
    posts = base.Posts(("greenhouse.io",))
    opened(page)
    args = {"attention": lambda note: None, "form_present": lambda: True}
    assert base.wait_for_submission(page, posts, seconds=5, marked=lambda: True, **args).result == "submitted"
    assert base.wait_for_submission(page, posts, seconds=0.1, marked=lambda: False, **args).result == "not_submitted"
    page.close()
    assert base.wait_for_submission(page, posts, seconds=5, marked=lambda: False, **args).result == "not_submitted"
