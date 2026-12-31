"""给插件用的本机服务：谁能访问、存下什么。不开浏览器，数据是虚构的。"""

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
  school: Springfield State University
preset:
  gender: Nonbinary
"""


@pytest.fixture
def service(tmp_path, monkeypatch):
    (tmp_path / "profile.yaml").write_text(PROFILE, encoding="utf-8")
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
    for path in ("/hello", "/record"):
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
