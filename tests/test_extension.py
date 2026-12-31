"""浏览器插件：真实的 Chromium 装上插件，打开虚构的 Workday 页面，记录发给真实的本机服务。不联网。"""

import json
import shutil

import pytest
from playwright.sync_api import sync_playwright

from test_assist import TOKEN, service                                       # noqa: F401
from workflow import assist, config

pytestmark = pytest.mark.browser
SITE = "https://acme.wd1.myworkdayjobs.com"
PAGE = (config.BASE_DIR / "tests" / "fixtures" / "workday_page.html").read_text(encoding="utf-8")
LOGIN = "<main><label>Password<input type=password></label><ul role=listbox><li role=option>a<li role=option>b</ul></main>"


@pytest.fixture
def chrome(tmp_path, service):                                               # noqa: F811
    """装的是插件的一份副本，只改两处：端口换成测试服务的，小面板的影子根改成测试看得到的。"""
    folder = tmp_path / "extension"
    shutil.copytree(assist.MANIFEST.parent, folder)
    for name, old, new in (("manifest.json", ":8765", f":{service.server_port}"), ("background.js", ":8765", f":{service.server_port}"),
                           ("content.js", '"closed"', '"open"')):
        text = (folder / name).read_text(encoding="utf-8")
        assert text.count(old) == 1
        (folder / name).write_text(text.replace(old, new), encoding="utf-8")
    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(tmp_path / "chrome", headless=True, channel="chromium", args=[
            f"--disable-extensions-except={folder}", f"--load-extension={folder}"])
        context.route(f"{SITE}/**", lambda r: r.fulfill(status=200, content_type="text/html", body=LOGIN if "login" in r.request.url else PAGE))
        yield context
        context.close()


def set_token(context, token):
    page = context.new_page()
    page.goto(assist.extension_origin() + "/options.html")
    page.fill("#token", token)
    page.click("#save")
    page.wait_for_function("() => !['', '正在连接……'].includes(document.getElementById('status').textContent)")
    answer = page.inner_text("#status")
    page.close()
    return answer


def visit(context, path="/en-US/Careers/job/Remote/Data-Intern_JR1/apply/applyManually?source=x"):
    page = context.new_page()
    page.goto(SITE + path)
    page.wait_for_selector("text=记录这一页")
    return page


def click_record(page):
    page.click("text=记录这一页")
    page.wait_for_function("() => [...document.querySelectorAll('*')].some(e => e.shadowRoot && !/记录……|只记/.test(e.shadowRoot.querySelector('p').textContent))")
    return page.locator("p[role=status]").inner_text()


def saved():
    return [json.loads(f.read_text(encoding="utf-8")) for f in sorted((config.LOCAL_DIR / "workday").glob("*.json"))]


def nodes(node):
    yield node
    for child in node.get("children", []):
        yield from nodes(child)


def test_a_page_is_recorded_without_what_i_entered(chrome):
    assert set_token(chrome, TOKEN).startswith("连上了")
    page = visit(chrome)
    before = page.evaluate("document.querySelector('main').outerHTML")
    page.click("#address--state")
    page.wait_for_timeout(400)                                               # 列表开着的时候被记下来，之后自己关上
    page.wait_for_function("() => !document.querySelector('body > ul')")
    assert click_record(page).startswith("已记录：My Information")

    [record] = saved()
    assert "SECRET" not in json.dumps(record)
    assert record["path"].endswith("/applyManually") and record["step"] == "My Information"
    assert record["legal"] == ["https://www.workday.com/en-us/legal/site-terms.html"]
    [states] = record["lists"]
    assert states["options"] == ["Alabama", "Illinois", "Ohio"] and states["opener"]["id"] == "address--state"

    found = list(nodes(record["outline"]))
    by_id = {n["id"]: n for n in found if "id" in n}
    assert by_id["name--first"] | {"tag": "input", "name": "firstName", "aria-required": "true", "filled": True} == by_id["name--first"]
    assert by_id["address--state"]["aria-label"] == "State <值> Required" and by_id["address--state"]["filled"] is True
    assert by_id["school"]["filled"] is False
    assert "filled" not in by_id["yes"]                                      # 选没选就是答案
    texts = [n["text"] for n in found if "text" in n]
    for expected in ("First Name*", "Have you worked here before?", "Yes", "No", "I have a preferred name", "Save and Continue"):
        assert expected in texts
    assert any(n.get("type") == "file" and n.get("hidden") for n in found)
    assert "记录这一页" not in texts                                          # 自己的面板不算页面的一部分

    # 页面没有被动过：只有我自己点的那一下
    assert page.evaluate("window.clicks") == ["address--state"]
    assert page.evaluate("document.querySelector('main').outerHTML") == before


def test_it_stays_out_of_pages_with_a_password(chrome):
    set_token(chrome, TOKEN)
    page = visit(chrome, "/login")
    assert page.locator("button:has-text('记录这一页')").is_disabled()
    assert "密码框" in page.locator("p[role=status]").inner_text()
    # 密码框是后来才出现的
    page = visit(chrome)
    page.evaluate("document.querySelector('main').insertAdjacentHTML('beforeend', '<input type=password>')")
    page.wait_for_selector("button:has-text('记录这一页'):disabled")
    assert not (config.LOCAL_DIR / "workday").exists()


def test_the_page_cannot_press_the_button(chrome):
    set_token(chrome, TOKEN)
    page = visit(chrome)
    page.evaluate("[...document.querySelectorAll('*')].find(e => e.shadowRoot).shadowRoot.querySelector('button').click()")
    page.wait_for_timeout(500)
    assert not (config.LOCAL_DIR / "workday").exists()


def test_problems_are_explained(chrome, service):                            # noqa: F811
    page = visit(chrome)
    assert "还没有口令" in click_record(page)
    assert "口令不对" in set_token(chrome, "wrong")
    service.shutdown()
    service.server_close()
    assert "连不上本机服务" in set_token(chrome, TOKEN)
    assert not (config.LOCAL_DIR / "workday").exists()


def test_the_extension_asks_for_nothing_more_than_it_needs():
    manifest = json.loads(assist.MANIFEST.read_text(encoding="utf-8"))
    assert manifest["permissions"] == ["storage"]
    assert manifest["host_permissions"] == [f"http://127.0.0.1:{assist.PORT}/*"]
    assert [c["matches"] for c in manifest["content_scripts"]] == [["https://*.myworkdayjobs.com/*"]]
    assert "externally_connectable" not in manifest and "web_accessible_resources" not in manifest
