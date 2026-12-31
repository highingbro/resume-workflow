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
            route.fulfill(status=428 if "after=code" in request.url else 422 if "after=invalid" in request.url else 200, body="{}")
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
        ("company-name-0", "text", "Employment: Company name", True), ("end-date-year-0", "text", "Employment: End date year", True), ("end-year--0", "text", "Education: End date year", True), ("gender", "select", "Gender", False)]
    by_id = {f["field_id"]: f for f in fields}
    assert by_id["question_1"]["options"] == ["Yes", "No"] and by_id["question_5[]"]["options"] == ["LinkedIn", "Job board", "Other"]
    assert by_id["country"]["options"] == [] and by_id["country"]["search"] and by_id["question_3"]["max_chars"] == 600
    assert page.locator(".select__single-value").count() == 0 and page.locator("#first_name").input_value() == ""      # 只看不填
    assert greenhouse.same_form(fields, greenhouse.parse(page, frame))
    _, frame = opened(page, "?jobs=1")
    assert [f["label"] for f in greenhouse.parse(page, frame) if "Company" in f["label"]] == ["Employment: Company name", "Employment 2: Company name"]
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


def test_slow_menus_are_waited_for(page):
    """菜单慢半拍才出来、第一下没点开，都要读到选项；不然同一张表读两次会不一样。"""
    _, frame = opened(page)
    planned = greenhouse.parse(page, frame)
    page.evaluate("""() => { let first = true; for (const id of ['question_1', 'gender']) {
        const e = document.getElementById(id), open = e.onclick;
        e.onclick = () => { if (id === 'gender' && first) { first = false; return } setTimeout(open, 900) } } }""")
    assert greenhouse.same_form(planned, greenhouse.parse(page, frame))


def test_school_is_found_with_a_shorter_search(page):
    """它的列表里写法不一样，用全名搜不到：去掉后面的词再搜，但仍然只选完全对得上的。"""
    _, frame = opened(page, "?edu=1")
    fields = {f["field_id"]: f for f in greenhouse.parse(page, frame)}
    assert fields["school--0"]["search"] and len(fields["discipline--0"]["options"]) == 72
    assert greenhouse.fill(page, frame, fields["school--0"], "Example University Springfield") is True
    assert page.locator(".select__single-value").all_inner_texts() == ["Example University - Springfield"]
    assert greenhouse.fill(page, frame, fields["school--0"], "Example University Capital City") is None
    assert greenhouse.fill(page, frame, fields["discipline--0"], "Robot Science") is None


def test_fill_checks_what_the_page_shows(page, tmp_path):
    """选了 Yes 页面却显示别的、文件被页面丢掉，都不能说成填好了。"""
    resume = tmp_path / "resume.pdf"
    resume.write_bytes(b"%PDF")
    _, frame = opened(page)
    fields = {f["field_id"]: f for f in greenhouse.parse(page, frame)}
    page.evaluate("""() => { document.getElementById('resume').addEventListener('change', e => { e.target.value = '' });
        document.getElementById('first_name').addEventListener('input', e => { e.target.value = 'x' });
        document.addEventListener('click', e => { if (e.target.getAttribute('role') === 'option')
            setTimeout(() => document.querySelectorAll('.select__single-value').forEach(v => { v.innerText = 'No' }), 10) }) }""")
    assert greenhouse.fill(page, frame, fields["question_1"], "Yes") is False and greenhouse.fill(page, frame, fields["question_1"], "No") is True
    assert greenhouse.fill(page, frame, fields["resume"], str(resume)) is False and greenhouse.fill(page, frame, fields["first_name"], "Alex") is False


@pytest.mark.parametrize("ending, expected", [
    ("<div class='file-upload__filename'><p>resume.pdf</p></div>", True), ("<input id='resume' type='file'>", False), (None, None)])
def test_upload_is_followed_to_the_end(page, tmp_path, monkeypatch, ending, expected):
    """照真实页面的脚本写的：上传时只有进度条，成功后显示文件名，失败换回空的文件框，也可能一直卡着。"""
    monkeypatch.setattr(greenhouse, "_UPLOAD_SECONDS", 2)
    resume = tmp_path / "resume.pdf"
    resume.write_bytes(b"%PDF")
    _, frame = opened(page)
    fields = {f["field_id"]: f for f in greenhouse.parse(page, frame)}
    page.evaluate("""ending => { const e = document.getElementById('resume'), group = e.closest('[role=group]');
        e.addEventListener('change', () => { e.outerHTML = "<div role='progressbar' style='width:9px;height:9px'></div>";
            if (ending) setTimeout(() => { group.querySelector('[role=progressbar]').outerHTML = ending }, 800) }) }""", ending)
    assert greenhouse.fill(page, frame, fields["resume"], str(resume)) is expected


def test_follow_up_questions_name_what_they_follow(page):
    _, frame = opened(page, "?follow=1")
    labels = [f["label"] for f in greenhouse.parse(page, frame) if f["type"] == "textarea"][1:]
    assert labels == ["Worked here before? → If yes, please explain", "Any relatives here? → If yes, please explain"]


@pytest.mark.parametrize("change", [{"label": "Other"}, {"required": False}, {"options": ["Yes"]}, {"type": "text"}, {"field_id": "x"}])
def test_same_form_looks_at_everything(change):
    planned = [{"field_id": "q", "label": "Q", "type": "select", "required": True, "options": ["Yes", "No"]}]
    assert greenhouse.same_form(planned, [dict(planned[0])]) and not greenhouse.same_form(planned, [planned[0] | change])


@pytest.mark.parametrize("query, reason", [("?status=403", "403"), ("?captcha=1", "reCAPTCHA"), ("?login=1", "登录"), ("", None)])
def test_signals_that_stop_the_worker(page, query, reason):
    status, _ = opened(page, query)
    found = base.blocked_reason(page, status)
    assert found is None if reason is None else reason in found


def closes(page, after=0):
    """界面上没有点「已提交」；第 after 次来问的时候，我把窗口关了。"""
    asked = []

    def marked():
        asked.append(1)
        if len(asked) > after and not page.is_closed():
            page.close()
        return False
    return marked


def submit_and_wait(page, query, *, after=lambda note: None, marked=None, remind_after=60):
    marked = marked or closes(page, 5)                                              # 认不出结果时会一直等，过一会儿关掉窗口，让测试失败而不是卡住
    posts, notes = base.Posts(greenhouse.is_submission), []
    posts.watch(page)
    opened(page, query)
    page.evaluate("() => document.querySelectorAll('[required]').forEach(e => { e.required = false })")
    page.evaluate("() => setTimeout(() => document.querySelector('button[type=submit]').click(), 300)")       # 测试里替我点提交

    def attention(note):
        notes.append(note)
        after(note)
    return base.wait_for_submission(page, posts, remind_after=remind_after, marked=marked, attention=attention,
                                    form_present=lambda: greenhouse.form_present(page)), notes


@pytest.mark.parametrize("query", ["", "?after=slow&jd=1", "?noid=1"])
def test_confirmation_page(page, query):
    """JD 里本来就有的 suspicious activity 不是拒收，确认页晚出来一会儿也认得。"""
    outcome, notes = submit_and_wait(page, query)
    assert outcome.result == "submitted" and notes == []


@pytest.mark.parametrize("query", ["?after=silent", "?after=stay&jd=1"])
def test_sent_but_not_confirmed_is_never_called_not_submitted(page, query):
    outcome, _ = submit_and_wait(page, query, marked=closes(page, 1))
    assert outcome.result == "unclear" and "没有看到确认页" in outcome.reason


@pytest.mark.parametrize("words", ["Thank you for applying.", "Your application was flagged as possible spam."])
def test_words_alone_mean_nothing_without_a_request(page, words):
    opened(page)
    page.evaluate("w => setTimeout(() => { document.body.innerText = w }, 300)", words)
    outcome = base.wait_for_submission(page, base.Posts(greenhouse.is_submission), remind_after=60, marked=closes(page, 1), attention=lambda note: None,
                                       form_present=lambda: greenhouse.form_present(page))
    assert outcome.result == "not_submitted"


def test_form_error_is_not_a_rejection_or_a_submission(page):
    outcome, _ = submit_and_wait(page, "?after=invalid&jd=1", marked=closes(page, 1))
    assert outcome.result == "not_submitted"


def test_form_without_an_id_is_still_there(page):
    opened(page, "?noid=1")
    assert greenhouse.form_present(page)
    page.evaluate("() => document.querySelector('form').remove()")
    assert not greenhouse.form_present(page)


def test_which_requests_count():
    class Request:
        def __init__(self, url, method="POST"):
            self.url, self.method = url, method

    class Response:
        def __init__(self, request, status):
            self.request, self.url, self.status = request, request.url, status

    def received(*statuses, url="https://boards.greenhouse.io/acme/jobs/1", method="POST"):
        posts = base.Posts(greenhouse.is_submission)
        for status in statuses:
            request = Request(url, method)
            posts._sent(request)
            if status:
                posts._add(Response(request, status))
        return posts.maybe_received(0)
    assert received(200) and received(302) and received(502) and received(None) and received(422, 200) and received(200, 422)
    assert not received() and not received(428) and not received(422)
    assert received(200, url="https://job-boards.greenhouse.io/acme/jobs/1") and received(200, url="https://job-boards.eu.greenhouse.io/acme/jobs/1")
    assert not received(200, url="https://c.spl.greenhouse.io/com.snowplowanalytics.snowplow/tp2")                  # 页面自己发的统计
    assert not received(200, method="GET") and not received(200, url="https://boards.greenhouse.io/cdn-cgi/x") and not received(200, url="https://s3.example/")
    late = base.Posts(greenhouse.is_submission, seen=[(1.0, 200, "/x")], sent=[1.0])
    assert not late.maybe_received(2.0) and late.statuses(2.0) == []               # 填表之前的请求不算


def test_email_code_waits_for_me(page):
    def type_code(note):
        if note:
            page.evaluate("() => { document.getElementById('code').value = '1'; document.querySelector('button[type=submit]').click() }")
    outcome, notes = submit_and_wait(page, "?after=code", after=type_code)
    assert outcome.result == "submitted" and notes[0] == base.VERIFY


def test_rejected_by_the_platform(page):
    outcome, _ = submit_and_wait(page, "?after=spam")
    assert outcome.result == "rejected" and "spam" in outcome.reason


def test_marked_closed_or_waiting_long(page):
    posts = base.Posts(greenhouse.is_submission)
    opened(page)
    args = {"attention": lambda note: None, "form_present": lambda: True}
    assert base.wait_for_submission(page, posts, remind_after=60, marked=lambda: True, **args).result == "submitted"
    notes = []
    args["attention"] = notes.append
    assert base.wait_for_submission(page, posts, remind_after=0.1, marked=closes(page, 1), **args).result == "not_submitted"
    assert notes == [base.STILL_OPEN]                                               # 等久了只提醒，窗口是我自己关的
    assert base.wait_for_submission(page, posts, remind_after=60, marked=lambda: False, **args).result == "not_submitted"
    assert base.wait_for_submission(page, posts, remind_after=60, marked=lambda: True, **args).result == "submitted"
