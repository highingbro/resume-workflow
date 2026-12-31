"""给插件用的本机服务：谁能访问、存下什么。不开浏览器，数据是虚构的。"""

import base64
import http.client
import json
import threading

import pytest

from workflow import assist, config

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
  gender: Nonbinary
"""


@pytest.fixture
def service(tmp_path, monkeypatch):
    (tmp_path / "Quark.pdf").write_bytes(b"%PDF fake")
    (tmp_path / "profile.yaml").write_text(PROFILE.replace("RESUME", (tmp_path / "Quark.pdf").as_posix()), encoding="utf-8")
    monkeypatch.delenv("DATABASE_URL", raising=False)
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
    assert send(service, method="GET")[0] == send(service, method="OPTIONS")[0] == 501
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
    assert ask(service, "/fill", {"fields": ids, "sections": []}) == {"sections": {}, "fields": {
        "address--city": "Springfield", "address--countryRegion": "Illinois", "phoneNumber--phoneNumber": "5550100142", "phoneNumber--phoneType": "Mobile"}}
    assert ask(service, "/fill", {}) == {"fields": {}, "sections": {}}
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
            {"schoolName": "Springfield State University", "school": "Springfield State University", "degree": "Master's", "fieldOfStudy": "Statistics",
             "firstYearAttended": ["2025"], "lastYearAttended": ["2027"]},
            {"schoolName": "Shelbyville College", "school": "Shelbyville College", "degree": "Bachelor's Degree", "fieldOfStudy": "Physics",
             "firstYearAttended": ["2021"], "lastYearAttended": ["2025"]}],
        "websites": [{"url": "https://github.com/jquark"}]}


@pytest.mark.parametrize("value, choices, expected", [
    ("Master's", ["Select One", "Bachelor's Degree", "Master's Degree"], "Master's Degree"),
    ("United States", ["Canada (+1)", "United States of America (+1)"], "United States of America (+1)"),
    ("Statistics", ["Computer Science", "Mathematics and Statistics"], None),
    ("Mobile", ["Home", "Home Cellular", "Work"], "Home Cellular"),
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
