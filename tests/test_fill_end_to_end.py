"""填表全程：真实的流程、真实的 Chromium 和 Greenhouse 填表代码，表单是虚构的，不联网；只有点提交是测试替我点的。"""

from contextlib import contextmanager

import pytest

from test_apply_flow import CLASSES, db_conn, graph, llm, queue, run, send  # noqa: F401
from test_ashby_form import FORM as ASHBY_FORM
from test_greenhouse_form import FORM, closes
from workflow import worker
from workflow.apply import nodes
from workflow.apply.profile import save_custom

pytestmark = pytest.mark.browser
URL = "https://job-boards.greenhouse.io/acme/jobs/1001"
GIVEN = {"country": "United States", "phone": "555-0142", "candidate-location": "Springfield, IL, United States", "question_1": "Yes", "question_2": "No",
         "question_3": "I like robots.", "question_5[]": "Job board", "end-date-year-0": "2025", "end-year--0": "2028", "last_name": "Quark"}


def gives_up(page, marked):
    """认不出结果时会一直等：问过几次还没有结果就关掉窗口，让测试失败而不是卡住。"""
    close = closes(page, 6)
    return lambda: marked() or close()


@pytest.fixture
def site(monkeypatch, db_conn):                                               # noqa: F811
    """真的打开浏览器，但所有请求都由测试回应。submit 决定填好之后在页面上做什么。"""
    seen = {"posts": 0, "values": {}, "submit": True, "query": ""}
    real_browser, real_wait = nodes.open_browser, nodes.base.wait_for_submission

    def answer(route):
        if "/submit" in route.request.url:
            seen["posts"] += 1
            route.fulfill(status=200, body="{}")
        else:
            route.fulfill(status=200, content_type="text/html", body=FORM)

    @contextmanager
    def browser(headless):
        with real_browser(True) as page:
            page.route("**/*", answer)
            yield page

    def wait(page, posts, **kwargs):
        seen["attention"] = db_conn.execute("select attention from apply_runs").fetchone()[0]
        seen["values"] = page.evaluate("""() => ({cv: document.getElementById('resume').files[0]?.name, first: document.getElementById('first_name').value,
            why: document.getElementById('question_3').value, left: document.getElementById('end-date-year-0').value, firm: document.getElementById('company-name-0').value,
            chosen: [...document.querySelectorAll('.select__single-value')].map(e => e.innerText),
            boxes: [...document.querySelectorAll('fieldset.checkbox input')].map(e => e.checked)})""")
        page.evaluate("() => document.querySelectorAll('[required]').forEach(e => { e.required = false })")
        if seen["submit"]:
            page.evaluate("() => setTimeout(() => document.querySelector('button[type=submit]').click(), 200)")
        else:
            page.close()
        return real_wait(page, posts, **kwargs | {"marked": gives_up(page, kwargs["marked"])})

    monkeypatch.setattr(nodes, "open_browser", browser)
    monkeypatch.setattr(nodes, "get_jd", lambda *a: None)
    monkeypatch.setattr(nodes.base, "wait_for_submission", wait)
    return seen


def approved(conn, graph):                                                    # noqa: F811
    CLASSES.update({"Can you work on site in Springfield five days a week?": "ask_user", "Where did you hear about us?": "ask_user", "Website": "ask_user"})
    job_id, run_id = queue(conn)
    conn.execute("update jobs set url = %s", (URL,))
    worker.step(conn, graph)
    asked = [q["field_id"] for q in run(conn, run_id)["pending_questions"]]
    send(conn, run_id, "answered", {i: {"value_ref": save_custom(f"q {i}", GIVEN[i])} for i in asked})
    worker.step(conn, graph)
    assert run(conn, run_id)["status"] == "waiting_review"
    return run_id


def test_filled_checked_and_submitted(db_conn, graph, llm, site):             # noqa: F811
    run_id = approved(db_conn, graph)
    assert site["posts"] == 0
    db_conn.execute("update apply_runs set user_marked_submitted_at = now()")       # 上次点过的「已提交」不能算到这次头上
    send(db_conn, run_id, "reviewed", {"action": "approve", "edits": {"question_3": "I like robots."}, "presets": {}})
    worker.step(db_conn, graph)
    r = run(db_conn, run_id)
    assert (r["status"], r["user_marked_submitted_at"], site["posts"]) == ("submitted", None, 1)
    shown = site["values"]
    assert (shown["cv"], shown["first"], shown["why"], shown["left"]) == ("resume_data.pdf", "Zebulon", "I like robots.", "2025")
    assert shown["firm"] == "Zeta Robotics"                                   # 从 profile.yaml 的工作经历来，没有问过我
    assert shown["boxes"] == [False, True, False] and {"Springfield, Illinois, United States", "Yes", "No"} <= set(shown["chosen"])
    # 预设对不上选项的（性别）没有填上，要提醒我；填上的不提醒
    assert "Gender" in site["attention"] and "Resume" not in site["attention"] and "First Name" not in site["attention"]
    fields = r["review_result"]["fields"]
    assert fields["resume"]["filled"] is True and fields["gender"]["filled"] is False


def test_changed_form_is_not_filled(db_conn, graph, llm, site):               # noqa: F811
    run_id = approved(db_conn, graph)
    state = graph.get_state(worker.thread(run_id))
    changed = [dict(f) for f in state.values["fields"]]
    changed[0]["label"] = "Given name"                                        # 计划是照旧表单做的
    graph.update_state(state.config, {"fields": changed}, as_node="pre_fill_check")
    db_conn.execute("update apply_runs set status = 'reviewed', resume_value = %s", ('{"action": "retry_fill"}',))
    worker.step(db_conn, graph)
    assert run(db_conn, run_id)["status"] != "submitted" and site["values"] == {} and site["posts"] == 0


def test_window_closed_without_submitting(db_conn, graph, llm, site):         # noqa: F811
    run_id = approved(db_conn, graph)
    site["submit"] = False
    send(db_conn, run_id, "reviewed", {"action": "approve"})
    worker.step(db_conn, graph)
    r = run(db_conn, run_id)
    assert r["status"] == "waiting_review" and "浏览器窗口关掉了" in r["attention"] and r["submitted_at"] is None


# ---------- Ashby ----------

ASHBY_URL = "https://jobs.ashbyhq.com/acme/0a1b2c3d-1111-2222-3333-444455556666"
ASHBY_GIVEN = {"_systemfield_location": "Springfield, IL, United States", "p1:consent": "No", "q1": "I like robots.", "q2": "Yes", "q3": "No"}


def test_ashby_application(db_conn, graph, llm, monkeypatch, tmp_path):       # noqa: F811
    """同一套流程换成 Ashby：解析、提问、审核、填写、我点提交、识别成功、登记前存档。"""
    real_browser, real_wait, seen = nodes.open_browser, nodes.base.wait_for_submission, {"ops": []}

    def answer(route):
        if route.request.method == "POST":
            seen["ops"].append(route.request.url.split("op=")[-1])
            route.fulfill(status=200, body="{}")
        else:
            route.fulfill(status=200, content_type="text/html", body=ASHBY_FORM)

    @contextmanager
    def browser(headless):
        with real_browser(True) as page:
            page.route("**/*", answer)
            yield page

    def wait(page, posts, **kwargs):
        seen["attention"] = db_conn.execute("select attention from apply_runs").fetchone()[0]
        seen["name"], seen["cv"] = page.locator("#n").input_value(), page.locator(".ashby-application-form-input-file-item").inner_text()
        page.evaluate("() => setTimeout(() => document.querySelector('.ashby-application-form-submit-button').click(), 200)")
        return real_wait(page, posts, **kwargs | {"marked": gives_up(page, kwargs["marked"])})
    monkeypatch.setattr(nodes, "open_browser", browser)
    monkeypatch.setattr(nodes, "get_jd", lambda *a: None)
    monkeypatch.setattr(nodes.base, "wait_for_submission", wait)
    CLASSES.update(dict.fromkeys(("Receive text messages (SMS) about this application", "Can you work on site?", "Which tools do you use?",
                                  "How did you hear about us?", "Notice period"), "ask_user"))

    _, run_id = queue(db_conn, platform="ashby")
    db_conn.execute("update jobs set url = %s", (ASHBY_URL,))
    worker.step(db_conn, graph)
    asked = [q["field_id"] for q in run(db_conn, run_id)["pending_questions"]]
    assert set(asked) == {"_systemfield_location", "p1:consent", "q2", "q3"}                        # 填不了的学历列表不问，只提醒
    send(db_conn, run_id, "answered", {i: {"value_ref": save_custom(f"q {i}", ASHBY_GIVEN[i])} for i in asked})
    worker.step(db_conn, graph)
    assert run(db_conn, run_id)["status"] == "waiting_review" and seen["ops"] == []                 # 审核之前只看，什么都没发
    send(db_conn, run_id, "reviewed", {"action": "approve", "edits": {"q1": "I like robots."}, "presets": {}})
    worker.step(db_conn, graph)
    r = run(db_conn, run_id)
    assert (r["status"], r["tracker_sync"], seen["ops"][-1]) == ("submitted", "pending", "ApiSubmitMultipleFormsAction")
    assert seen["name"] == "Zebulon Quark" and "resume_data.pdf" in seen["cv"] and "Education" in seen["attention"] and "Full name" not in seen["attention"]
