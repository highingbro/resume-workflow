"""给插件用的本机服务：谁能访问、存下什么。不开浏览器，数据是虚构的。"""

import base64
import http.client
import json
import threading
import time

import numpy as np
import pytest

from workflow import assist, config
from workflow.rag import embed

TOKEN = "test-token"
PROFILE = """profile:
  first_name: Jordan
  last_name: Quark
  email: jordan.quark@example.com
  phone: "+1 555 010 0142"
  linkedin: https://www.linkedin.com/in/jordan-quark
  github: https://github.com/jquark
  address_line1: 12 Elm Street
  city: Springfield
  state: IL
  zip: "62701"
  country: United States
  school: Springfield State University
  degree: Master's
  major: Statistics
  enroll_date: "2025-09"
  grad_date: "2027-05"
  previous_education:
    - {school: Shelbyville College, degree: Bachelor's Degree, major: Physics, enroll_date: "2021-08", grad_date: "2025-05"}
  employment:
    - {company: Globex LLC, title: Data Intern, start_date: "2026-06", end_date: "2026-07", location: "Ogdenville, IL", description: "• Built a robot.\\n• Fed the robot."}
    - {company: Initech, title: Clerk, start_date: "2024-03"}
  resumes:
    default: RESUME
preset:
  work_auth: "Yes"
  sponsorship: "No"
  salary: Open to discussion
  eeo: {gender: Nonbinary, race: White (Not Hispanic or Latino), veteran: I do not wish to self-identify}
  custom: {}
"""


@pytest.fixture
def service(tmp_path, monkeypatch):
    (tmp_path / "Quark.pdf").write_bytes(b"%PDF fake")
    (tmp_path / "profile.yaml").write_text(PROFILE.replace("RESUME", (tmp_path / "Quark.pdf").as_posix()), encoding="utf-8")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(embed, "embed", lambda texts: np.eye(len(texts)))      # 不加载真的向量模型：每道题都和别的不像
    monkeypatch.setattr(config, "PROFILE_PATH", tmp_path / "profile.yaml")
    monkeypatch.setattr(config, "LOCAL_DIR", tmp_path)
    server = assist.Server(0, TOKEN, assist.extension_origin())
    threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


def send(server, path="/hello", body=b"{}", method="POST", **changed):
    headers = {"Host": f"127.0.0.1:{server.server_port}", "Origin": server.origin, "Authorization": f"Bearer {TOKEN}"} | changed
    link = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
    link.request(method, path, body, {k: v for k, v in headers.items() if v is not None})
    answer = link.getresponse()
    result = answer.status, answer.read(), dict(answer.getheaders())
    link.close()
    return result


def ask(server, path, body):
    status, answer, _ = send(server, path, json.dumps(body).encode())
    assert status == 200
    return json.loads(answer)


def record(server, page):
    status, body, _ = send(server, "/record", json.dumps(page).encode())
    assert status == 200
    return (config.LOCAL_DIR / "workday" / json.loads(body)["saved"]).read_text(encoding="utf-8")


def test_the_extension_is_let_in(service):
    assert send(service)[0] == 200


@pytest.mark.parametrize("changed", [
    {"Authorization": None}, {"Authorization": "Bearer wrong"}, {"Authorization": TOKEN}, {"Authorization": "Bearer "},
    {"Origin": None}, {"Origin": "null"}, {"Origin": "https://acme.wd1.myworkdayjobs.com"}, {"Origin": "chrome-extension://" + "a" * 32},
    {"Host": "evil.example:8765"}, {"Host": "localhost:8765"}, {"Host": "127.0.0.1"}])
def test_anyone_else_is_refused_and_nothing_is_saved(service, changed):
    for path in assist.ANSWERS:
        status, body, headers = send(service, path, json.dumps({"outline": {}}).encode(), **changed)
        assert (status, body) == (403, b"{}")
        assert not any(name.lower().startswith("access-control") for name in headers)
    assert not (config.LOCAL_DIR / "workday").exists()


def test_other_methods_and_paths_do_nothing(service):
    assert send(service, method="GET", body=b"")[0] == send(service, method="OPTIONS", body=b"")[0] == 501
    assert send(service, "/profile")[0] == 404


@pytest.mark.parametrize("body", [b"not json", b"[]", b"{}", b'{"outline": "x"}'])
def test_a_broken_record_is_refused(service, body):
    assert send(service, "/record", body)[0] == 400


def test_a_huge_body_is_refused_without_reading_it(service):
    assert send(service, "/record", b"", **{"Content-Length": str(assist.MAX_BODY + 1)})[0] == 413


def test_personal_details_are_removed_before_saving(service, capsys):
    saved = record(service, {"step": "My Information", "outline": {"children": [
        {"text": "Welcome, Jordan"}, {"text": "jordan.quark@example.com"}, {"text": "Signed in as someone.else@example.org"},
        {"text": "(555) 010-0142"}, {"text": "Springfield  State University"}, {"text": "First Name"}]}})
    texts = [c["text"] for c in json.loads(saved)["outline"]["children"]]
    assert texts == ["Welcome, <个人资料>", "<个人资料>", "Signed in as <个人资料>", "<个人资料>", "<个人资料>", "First Name"]
    assert "Jordan" not in capsys.readouterr().out


def test_removing_details_does_not_reveal_a_preset(service):
    """选项列表里单单少了我的那一项，等于说出了答案。"""
    options = ["Female", "Male", "Nonbinary"]
    assert json.loads(record(service, {"outline": {}, "lists": [{"options": options}]}))["lists"][0]["options"] == options


def test_the_step_name_cannot_choose_the_folder(service):
    status, body, _ = send(service, "/record", json.dumps({"step": "../../evil\\x", "outline": {}}).encode())
    assert status == 200 and json.loads(body)["saved"].endswith("_evil-x.json")
    assert len(list((config.LOCAL_DIR / "workday").iterdir())) == 1


def test_the_token_is_random_and_kept(service):
    first = assist.load_token()
    assert len(first) >= 40 and assist.load_token() == first
    assist.token_path().unlink()
    assert assist.load_token() != first


def test_two_services_cannot_share_a_port(service):
    with pytest.raises(OSError):
        assist.Server(service.server_port, TOKEN, "x")


def test_it_only_listens_on_this_computer(service):
    assert service.server_address[0] == "127.0.0.1"


# ---------- 填表要的值 ----------

def test_only_the_fields_on_the_page_are_given(service, capsys):
    ids = ["address--city", "address--countryRegion", "phoneNumber--phoneNumber", "phoneNumber--phoneType", "source--source", "personalInfoUS--gender"]
    assert ask(service, "/fill", {"fields": ids, "sections": []}) == {"sections": {}, "more": None, "fields": {
        "address--city": "Springfield", "address--countryRegion": "Illinois", "phoneNumber--phoneNumber": "5550100142", "phoneNumber--phoneType": "Mobile"}}
    assert ask(service, "/fill", {}) == {"fields": {}, "sections": {}, "more": None}
    printed = capsys.readouterr().out
    assert "4 个字段" in printed and "Springfield" not in printed and "555" not in printed


def test_jobs_and_schools_come_in_order(service):
    sections = ask(service, "/fill", {"sections": ["workExperience", "education", "websites", "skills"]})["sections"]
    assert sections == {
        "workExperience": [
            {"companyName": "Globex LLC", "jobTitle": "Data Intern", "location": "Ogdenville, IL", "currentlyWorkHere": False, "startDate": ["6", "2026"],
             "endDate": ["7", "2026"], "roleDescription": "• Built a robot.\n• Fed the robot."},
            {"companyName": "Initech", "jobTitle": "Clerk", "currentlyWorkHere": True, "startDate": ["3", "2024"]}],
        "education": [
            {"instead": {"school": [], "fieldOfStudy": []}, "schoolName": "Springfield State University", "school": "Springfield State University", "degree": "Master's", "fieldOfStudy": "Statistics",
             "firstYearAttended": ["2025"], "lastYearAttended": ["2027"]},
            {"instead": {"school": [], "fieldOfStudy": []}, "schoolName": "Shelbyville College", "school": "Shelbyville College", "degree": "Bachelor's Degree", "fieldOfStudy": "Physics",
             "firstYearAttended": ["2021"], "lastYearAttended": ["2025"]}],
        "websites": [{"url": "https://github.com/jquark"}]}


@pytest.mark.parametrize("value, choices, expected", [
    ("Master's", ["Select One", "Bachelor's Degree", "Master's Degree"], "Master's Degree"),
    ("United States", ["Canada (+1)", "United States of America (+1)"], "United States of America (+1)"),
    ("Statistics", ["Computer Science", "Mathematics and Statistics"], None),
    ("Bachelor of Science", ["Bachelor of Arts (B.A.)", "Bachelor of Science (B.S.)", "Master of Science (M.S.)"], "Bachelor of Science (B.S.)"),
    ("Master's", ["Bachelor of Science (B.S.)", "Master of Arts (M.A.)", "Master of Science (M.S.)"], "Master of Science (M.S.)"),
    ("Mobile", ["Home", "Home Cellular", "Work"], "Home Cellular"),
    ("White (Not Hispanic or Latino)", ["Hispanic or Latino (United States of America)", "White (Not Hispanic or Latino) (United States of America)"],
     "White (Not Hispanic or Latino) (United States of America)"),
    ("Mobile", ["Personal Cell", "Personal Mobile"], None),
    ("", ["Select One"], None)])
def test_choices_are_matched_or_left_alone(service, value, choices, expected):
    assert ask(service, "/match", {"value": value, "options": choices}) == {"option": expected}


def test_the_resume_is_given_even_without_the_database(service):
    answer = ask(service, "/resume", {"url": "https://acme.wd1.myworkdayjobs.com/en-US/x/job/NYC/Intern_JR1/apply/applyManually"})
    assert (answer["name"], answer["type"], base64.b64decode(answer["data"])) == ("Quark.pdf", "application/pdf", b"%PDF fake")
    (config.LOCAL_DIR / "Quark.pdf").unlink()
    assert send(service, "/resume")[0] == 500


def test_the_report_keeps_no_values(service):
    ask(service, "/report", {"host": "acme.example", "step": "My Information", "results": [
        {"id": "address--city", "state": "failed", "why": "选项里没有", "value": "12 Elm Street"}, {"id": "Jordan", "state": "filled"}, "x",
        {"id": "education--degree", "state": "failed", "seen": ["Master's (MA/MS)", "Jordan", 5]}]})
    saved = (config.LOCAL_DIR / "workday" / "fills.jsonl").read_text(encoding="utf-8")
    assert "Elm" not in saved and "Jordan" not in saved
    results = json.loads(saved)["results"]
    assert results[0] == {"id": "address--city", "state": "failed", "why": "选项里没有", "seen": []}
    assert results[2]["seen"] == ["Master's (MA/MS)", assist.REMOVED]           # 网站的选项要看得到原文，才知道怎么改


def test_the_street_address_counts_as_private(service):
    from workflow.apply import private
    from workflow.apply.profile import Profile
    assert private.contains("I live at 12 Elm Street", Profile.load())


# ---------- 公司自己出的问题（连不上数据库时只用本机的资料） ----------

QUESTIONS = [
    {"id": "previousWorker--candidateIsPreviousWorker", "label": "Have you previously worked at Acme?*", "kind": "radio", "options": ["Yes", "No"]},
    {"id": "q--1", "label": "Are you legally authorized to work in the country in which this position is located?*", "kind": "select"},
    {"id": "q--2", "label": "Can you juggle?*", "kind": "select"}, {"id": "q--3", "label": "Why this role?*", "kind": "textarea"},
    {"id": "personalInfoUS--hispanicOrLatino", "label": "Are you Hispanic or Latino?", "kind": "select"},
    {"id": "termsAndConditions--accept", "label": "I agree", "kind": None}, "x", {"id": 5}]
URL = "https://acme.wd1.myworkdayjobs.com/en-US/x/job/NYC/Data-Intern_JR1/apply/applyManually"


def wait_for(server, body):
    key = ask(server, "/fill", body)["more"]
    for _ in range(200):
        answer = ask(server, "/more", {"key": key})
        if answer["done"]:
            assert send(server, "/more", json.dumps({"key": key}).encode())[0] == 400       # 取完就丢
            return answer
        time.sleep(0.02)
    raise AssertionError("一直没有答完")


def test_questions_are_answered_from_local_details_alone(service, capsys):
    answer = wait_for(service, {"url": URL, "questions": QUESTIONS})
    assert answer["fields"] == {
        "previousWorker--candidateIsPreviousWorker": {"value": "No", "from": "按资料推断", "check": True},
        "q--1": {"value": "Yes", "from": "本机资料", "check": False},
        "personalInfoUS--hispanicOrLatino": {"value": "No", "from": "按资料推断", "check": True}}
    assert "连不上数据库" in answer["note"]
    assert "Hispanic" not in (printed := capsys.readouterr().out) and "答了 3 道题" in printed


def test_a_former_employer_is_recognised(service):
    globex = {"url": URL.replace("acme", "globex"), "questions": QUESTIONS[:1]}
    assert wait_for(service, globex)["fields"]["previousWorker--candidateIsPreviousWorker"]["value"] == "Yes"


def test_a_crash_while_answering_does_not_leave_the_page_waiting(service, monkeypatch):
    monkeypatch.setattr(assist.questions, "answer", lambda *a: 1 / 0)
    assert "出错" in wait_for(service, {"url": URL, "questions": QUESTIONS})["note"]


def test_pages_are_kept_for_the_interview(service):
    def keep(step, *items):
        return ask(service, "/archive", {"url": URL, "title": "Data Intern", "step": step, "items": [list(i) for i in items]})["saved"]

    keep("current step 2 of 5My Information", ("First Name*", "Jordan"), ("Phone Extension", ""))
    keep("current step 3 of 5Application Questions", ("Why?", "First draft."))
    keep("current step 3 of 5Application Questions", ("Why?", "Better words."))
    name = keep("current step 5 of 5Review", ("", "Why?"), ("", "My final words."))
    [path] = (config.LOCAL_DIR / "submitted").iterdir()
    text = path.read_text(encoding="utf-8")
    assert path.name == name and "Data-Intern" in name and "acme-JR1" in name
    assert "First draft." not in text and "Better words." in text and "**First Name***\n\nJordan" in text and "（空）" in text
    assert text.index("My final words.") < text.index("Jordan")              # 最终内容放最前面


def test_pages_arriving_together_are_all_kept(service):
    steps = [f"Page {n}" for n in range(8)]
    threads = [threading.Thread(target=ask, args=(service, "/archive", {"url": URL, "step": s, "items": [[s, "x"]]})) for s in steps]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    [path] = (config.LOCAL_DIR / "submitted").iterdir()
    text = path.read_text(encoding="utf-8")
    assert all(f"## {s}" in text for s in steps)


def test_other_ways_to_write_a_school_and_a_major(service):
    path = config.PROFILE_PATH
    text = path.read_text(encoding="utf-8").replace("  major: Statistics\n", "  major: Statistics\n  major_alternatives: [Mathematics, Other]\n")
    path.write_text(text.replace("school: Shelbyville College", "school: The Shelbyville College"), encoding="utf-8")
    now, before = ask(service, "/fill", {"sections": ["education"]})["sections"]["education"]
    assert now["instead"] == {"school": [], "fieldOfStudy": ["Mathematics", "Other"]}
    assert before["instead"]["school"] == ["Shelbyville College"] and before["school"] == "The Shelbyville College"      # 只给这一段用


def test_an_email_field_is_filled_where_there_is_one(service):
    assert ask(service, "/fill", {"fields": ["emailAddress--emailAddress"]})["fields"] == {"emailAddress--emailAddress": "jordan.quark@example.com"}

# ---------- 记住我填的 ----------

def test_remembered_answers_come_back_marked_for_checking(service, capsys):
    typed = [{"id": "q--7", "label": "Can you juggle?*", "kind": "select", "value": "Yes"}, {"id": "q--8", "label": "Left empty?*", "kind": "text", "value": " "},
             {"id": "q--9", "label": "I understand that offers depend on a screening.*", "kind": "select", "value": "Yes"}]
    assert ask(service, "/remember", {"url": URL, "questions": typed}) == {
        "kept": 1, "skipped": ["I understand that offers depend on a screening.（要你自己确认）"]}
    other = URL.replace("acme", "globex")
    assert wait_for(service, {"url": other, "questions": QUESTIONS})["fields"]["q--2"] == {"value": "Yes", "from": "你以前填的", "check": True}
    assert "juggle" not in capsys.readouterr().out
