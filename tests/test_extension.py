"""浏览器插件：真实的 Chromium 装上插件，打开虚构的 Workday 页面，记录发给真实的本机服务。不联网。"""

import json
import shutil
import time
from datetime import date
from urllib.parse import quote

import pytest
from playwright.sync_api import sync_playwright

from test_assist import TOKEN, service                                       # noqa: F401
from workflow import assist, config

pytestmark = pytest.mark.browser
SITE = "https://acme.wd1.myworkdayjobs.com"
PAGE, FORM = ((config.BASE_DIR / "tests" / "fixtures" / name).read_text(encoding="utf-8") for name in ("workday_page.html", "workday_form.html"))
JOB = "/en-US/Careers/job/Remote/Data-Intern_JR1/apply/form"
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
        context.route(f"{SITE}/**", lambda r: r.fulfill(status=200, content_type="text/html", body=LOGIN if "login" in r.request.url else FORM if "/form/" in r.request.url else PAGE))
        for _ in range(100):                                                 # 刚装上时插件会自己打开设置页：等它开完，免得和测试抢标签页
            if any(page.url.endswith("/options.html") for page in context.pages):
                break
            context.pages[0].wait_for_timeout(100)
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


def visit(context, path="/en-US/Careers/job/Remote/Data-Intern_JR1/apply/applyManually?source=x", button="记住这一页"):
    page = context.new_page()
    page.goto(SITE + path)
    page.wait_for_selector(f"text={button}")
    return page


def press(page, button="记住这一页"):
    page.click(f"text={button}")
    page.wait_for_function("() => [...document.querySelectorAll('*')].some(e => e.shadowRoot && !/正在|只填空着的/.test(e.shadowRoot.querySelector('p').textContent))")
    return page.locator("p[role=status]").inner_text()


def saved():
    for _ in range(100):                                                     # 页面结构在后台存
        if (config.LOCAL_DIR / "workday").exists() and any((config.LOCAL_DIR / "workday").glob("*.json")):
            break
        time.sleep(0.05)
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
    assert press(page).startswith("这一页没有要记的题")                       # 没有 data-fkit-id 的不算题目；页面结构照样存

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
    assert "记住这一页" not in texts                                          # 自己的面板不算页面的一部分

    # 页面没有被动过：只有我自己点的那一下
    assert page.evaluate("window.clicks") == ["address--state"]
    assert page.evaluate("document.querySelector('main').outerHTML") == before


def test_it_stays_out_of_pages_with_a_password(chrome):
    set_token(chrome, TOKEN)
    page = visit(chrome, "/login")
    assert page.locator("button:has-text('记住这一页')").is_disabled()
    assert "密码框" in page.locator("p[role=status]").inner_text()
    # 密码框是后来才出现的
    page = visit(chrome)
    page.evaluate("document.querySelector('main').insertAdjacentHTML('beforeend', '<input type=password>')")
    page.wait_for_selector("button:has-text('记住这一页'):disabled")
    assert not (config.LOCAL_DIR / "workday").exists()


def test_the_page_cannot_press_the_button(chrome, capsys):
    set_token(chrome, TOKEN)
    page = visit(chrome)
    said = page.locator("p[role=status]").inner_text()
    for button in ("fill", "replace", "record"):
        page.evaluate("id => [...document.querySelectorAll('*')].find(e => e.shadowRoot).shadowRoot.getElementById(id).click()", button)
        page.wait_for_timeout(300)
        assert page.locator("p[role=status]").inner_text() == said
    assert not (config.LOCAL_DIR / "workday").exists() and "填一页" not in capsys.readouterr().out


def test_problems_are_explained(chrome, service):                            # noqa: F811
    page = visit(chrome)
    assert "还没有口令" in press(page)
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


# ---------- 填表 ----------

def form(context, name, **have):
    set_token(context, TOKEN)
    return visit(context, f"{JOB}/{name}?have={quote(json.dumps(have))}")


def color(page, field):
    return page.evaluate("id => document.querySelector(`[data-fkit-id='${id}']`).style.outlineColor", field)


GREEN, ORANGE = "rgb(24, 128, 56)", "rgb(227, 116, 0)"


def test_my_information_is_filled_and_nothing_else_is_touched(chrome):
    page = form(chrome, "info")
    said = press(page, "填这一页")
    assert page.evaluate("state") == {
        "country--country": "United States of America", "name--legalName--firstName": "Jordan", "name--legalName--lastName": "Quark",
        "address--addressLine1": "12 Elm Street", "address--city": "Springfield", "address--countryRegion": "Illinois", "address--postalCode": "62701",
        "phoneNumber--phoneType": "Mobile", "phoneNumber--phoneNumber": "5550100142"}
    assert said.startswith("填好 9 处，本来就对 0 处。") and "还要你填：County" in said and "没填上" not in said
    assert "请核对：Have you worked here before?（按资料推断）" in said and page.is_checked("#w1")
    assert color(page, "address--city") == color(page, "country--country") == GREEN and not color(page, "phoneNumber--extension")
    assert page.evaluate("touched") == [] and not page.is_checked("[data-automation-id=phone-sms-opt-in]")
    [line] = fill_log()
    assert {r["state"] for r in json.loads(line)["results"]} == {"filled", "check"} and "Springfield" not in line


def test_what_i_entered_is_kept_until_i_say_so(chrome):
    page = form(chrome, "info", **{"address--city": "Shelbyville", "address--countryRegion": "Indiana", "name--legalName--firstName": "JORDAN",
                                   "phoneNumber--phoneNumber": "(555) 010-0142"})
    said = press(page, "填这一页")
    assert page.evaluate("[state['address--city'], state['address--countryRegion'], state['name--legalName--firstName']]") == ["Shelbyville", "Indiana", "JORDAN"]
    assert "本来就对 2 处" in said and "和资料不一样，没动：City、State" in said
    assert color(page, "address--city") == color(page, "address--countryRegion") == ORANGE

    press(page, "换成资料里的（2 处）")
    assert page.evaluate("[state['address--city'], state['address--countryRegion']]") == ["Springfield", "Illinois"]
    assert color(page, "address--city") == GREEN and page.locator("#replace").is_hidden()


def entries(page, name):
    return page.evaluate("""name => [...document.querySelectorAll(`[data-fkit-id^="${name}-"][data-fkit-id$="--null"]`)].map(panel => Object.fromEntries(
        [...panel.querySelectorAll('[data-fkit-id]')].map(box => [box.dataset.fkitId.split('--').pop(), box.querySelector('input[type=checkbox]')?.checked
            ?? ([...box.querySelectorAll('[role=spinbutton]')].map(i => i.value).join('/') || box.querySelector('button')?.innerText
            || (box.querySelector('ul') ? box.querySelector('ul').innerText : box.querySelector('input, textarea').value))])))""", name)


def test_jobs_schools_links_and_the_resume(chrome):
    page = form(chrome, "experience")
    said = press(page, "填这一页")
    assert entries(page, "workExperience") == [
        {"jobTitle": "Data Intern", "companyName": "Globex LLC", "location": "Ogdenville, IL", "currentlyWorkHere": False, "startDate": "6/2026",
         "endDate": "7/2026", "roleDescription": "• Built a robot.\n• Fed the robot."},
        {"jobTitle": "Clerk", "companyName": "Initech", "location": "", "currentlyWorkHere": True, "startDate": "3/2024", "roleDescription": ""}]
    assert entries(page, "education") == [
        {"schoolName": "Springfield State University", "degree": "Master's Degree", "fieldOfStudy": "Statistics", "gradeAverage": ""},
        {"schoolName": "Shelbyville College", "degree": "Bachelor's Degree", "fieldOfStudy": "Physics", "gradeAverage": ""}]
    assert entries(page, "websites") == [{"url": "https://github.com/jquark"}]
    assert page.evaluate("[uploaded, state['socialNetworkAccounts--linkedInAccount'], touched]") == ["Quark.pdf:9", "https://www.linkedin.com/in/jordan-quark", []]
    assert "没填上" not in said and "和资料不一样" not in said and "还要你填" not in said

    # 再点一次：什么都不重复
    again = press(page, "填这一页")
    assert again.startswith("填好 0 处") and len(entries(page, "workExperience")) == len(entries(page, "education")) == 2


def test_entries_read_from_the_resume_are_completed_not_duplicated(chrome):
    page = form(chrome, "experience", workExperience=[{"companyName": "Initech Inc.", "jobTitle": "Clerk II"}, {"companyName": "GLOBEX"}], education=[{}])
    said = press(page, "填这一页")
    jobs = entries(page, "workExperience")
    assert [(j["companyName"], j["jobTitle"], j["startDate"]) for j in jobs] == [("Initech Inc.", "Clerk II", "3/2024"), ("GLOBEX", "Data Intern", "6/2026")]
    assert "1. Company" in said and "2. Job Title" in said                   # 不一样的留给我看
    assert [s["schoolName"] for s in entries(page, "education")] == ["Springfield State University", "Shelbyville College"]


def test_an_unknown_entry_stops_new_ones_from_being_added(chrome):
    page = form(chrome, "experience", workExperience=[{"companyName": "Hooli"}])
    assert "没有新增" in press(page, "填这一页")
    assert [j["companyName"] for j in entries(page, "workExperience")] == ["Hooli"]


def test_a_choice_that_does_not_fit_is_left_empty(chrome):
    page = visit_with_choices(chrome, "['Select One', 'Mobile Home', 'Fax']")
    said = press(page, "填这一页")
    assert "Phone Device Type（选项里没有）" in said and "还要你填：County" in said
    assert page.evaluate("state['phoneNumber--phoneType']") is None and not page.query_selector("body > [role=listbox]")
    assert color(page, "phoneNumber--phoneType") == ORANGE
    assert failures() == [{"id": "phoneNumber--phoneType", "state": "failed", "why": "选项里没有", "seen": ["Select One", "Mobile Home", "Fax"]}]


def fill_log():
    """插件不等日志写完就显示结果，这里等一下。"""
    path = config.LOCAL_DIR / "workday" / "fills.jsonl"
    for _ in range(100):
        if path.exists() and path.read_text(encoding="utf-8").endswith("\n"):
            break
        time.sleep(0.05)
    return path.read_text(encoding="utf-8").splitlines()


def failures():
    return [r for r in json.loads(fill_log()[-1])["results"] if r["state"] == "failed"]


def test_websites_under_another_name(chrome):
    """网站那一段，各公司的编号不一样。"""
    page = form(chrome, "experience")
    page.evaluate("RENAME = 'webAddress'")
    assert "没填上" not in press(page, "填这一页")
    assert page.evaluate("Object.entries(state).filter(([id]) => id.startsWith('webAddress'))") == [[page.evaluate("lastPanel") + "--link", "https://github.com/jquark"]]


@pytest.mark.parametrize("change, why, seen", [
    ("RENAME = 'odd'", "加不了新的一段", ["odd", "odd--link"]),
    ("RENAME = 'webAddress'; EXTRA = true", "不认识这一段的字段", None)])       # 有两个输入框：分不清哪个是网址，不猜
def test_websites_i_cannot_recognise_are_reported(chrome, change, why, seen):
    page = form(chrome, "experience")
    page.evaluate(change)
    assert why in press(page, "填这一页")
    [failed] = failures()
    assert (failed["id"], failed["why"]) == ("websites", why) and (seen is None or failed["seen"] == seen)
    assert "https://github.com/jquark" not in page.evaluate("Object.values(state)")


def visit_with_choices(context, choices):
    page = form(context, "info")
    page.evaluate(f"CHOICES['phoneNumber--phoneType'] = {choices}")
    return page


def test_the_first_page_only_takes_the_resume(chrome):
    page = form(chrome, "upload")
    assert press(page, "填这一页").startswith("填好 1 处")
    assert page.evaluate("uploaded") == "Quark.pdf:9"


def test_filling_stops_when_the_page_changes(chrome):
    page = form(chrome, "info")
    page.evaluate("setTimeout(() => { document.querySelector('ol li').textContent = 'My Experience' }, 500)")
    assert press(page, "填这一页") == "翻页了，已经停下。"
    assert "phoneNumber--phoneNumber" not in page.evaluate("state")


def test_other_pages_are_left_to_me(chrome):
    set_token(chrome, TOKEN)
    page = visit(chrome)
    before = page.evaluate("document.querySelector('main').outerHTML")
    assert press(page, "填这一页").startswith("这一页没有我能填的")
    assert page.evaluate("document.querySelector('main').outerHTML") == before


def test_a_double_click_fills_once(chrome):
    page = form(chrome, "experience")
    page.dblclick("text=填这一页")
    page.wait_for_function("() => [...document.querySelectorAll('*')].some(e => e.shadowRoot && /^填好/.test(e.shadowRoot.querySelector('p').textContent))")
    assert len(entries(page, "workExperience")) == len(entries(page, "education")) == 2 and len(entries(page, "websites")) == 1


# ---------- 公司自己出的问题 ----------

def test_questions_are_filled_from_local_details(chrome):
    page = form(chrome, "questions")
    said = press(page, "填这一页")
    assert page.evaluate("state") == {
        "primaryQuestionnaire--a1": "Yes", "primaryQuestionnaire--a2": "No", "primaryQuestionnaire--a3": "Open to discussion",
        "personalInfoUS--ethnicity": "White (Not Hispanic or Latino) (United States of America)", "personalInfoUS--hispanicOrLatino": "No",
        "personalInfoUS--veteranStatus": "I do not wish to self-identify",
        **dict(zip(("signed-Month", "signed-Day", "signed-Year"), map(str, (date.today().month, date.today().day, date.today().year))))}
    assert page.is_checked("#w1") and not page.is_checked("#w0")         # 以前没在这里工作过
    assert not page.is_checked("#terms") and not page.is_checked("#certify")   # 条款和保证从不替我勾
    assert color(page, "previousWorker--candidateIsPreviousWorker") == color(page, "personalInfoUS--hispanicOrLatino") == ORANGE
    assert color(page, "primaryQuestionnaire--a1") == GREEN and not color(page, "primaryQuestionnaire--a5")
    assert "请核对：Have you previously worked at Acme?（按资料推断）" in said and "连不上数据库" in said
    for left in ("How Did You Hear About Us?", "Why do you want this role?", "Can you juggle?", "Which robots do you like?", "Yes, I have read and consent"):
        assert left in said.split("还要你填：")[1]
    assert page.evaluate("touched") == []


@pytest.fixture
def slow_answers(monkeypatch):
    """服务慢慢地给：草稿晚一点才来。"""
    seen = {}

    def answer(conn, profile, asking, job, give):
        seen["asked"] = {q["id"]: q for q in asking}
        give("source--source", "LinkedIn", "按资料推断", True)
        give("primaryQuestionnaire--a6", "Small ones", "本机资料", False)
        time.sleep(seen.get("delay", 1.5))
        give("primaryQuestionnaire--a4", "I like robots.\n\nA lot.", "草稿", True)
        give("primaryQuestionnaire--a5", "Maybe", "答过的原题", False)

    monkeypatch.setattr(assist.questions, "answer", answer)
    return seen


def test_answers_are_filled_as_they_come(chrome, slow_answers):
    page = form(chrome, "questions")
    page.click("text=填这一页")
    page.wait_for_function("() => document.querySelector('[data-automation-id=selectedItem]')?.innerText === 'LinkedIn'")
    assert page.input_value("#primaryQuestionnaire--a4") == ""                 # 草稿还没来，先来的已经填了
    page.wait_for_function("() => state['primaryQuestionnaire--a4']")
    page.wait_for_function("() => /^填好/.test([...document.querySelectorAll('*')].find(e => e.shadowRoot).shadowRoot.querySelector('p').textContent)")
    said = page.locator("p[role=status]").inner_text()
    assert page.evaluate("state['primaryQuestionnaire--a4']") == "I like robots.\n\nA lot."
    assert "请核对：How Did You Hear About Us?（按资料推断）、Why do you want this role?（草稿）" in said and "Can you juggle?（选项里没有）" in said
    assert page.is_checked("text=Small ones") and not page.is_checked("text=Big ones")

    asked = slow_answers["asked"]
    assert (asked["primaryQuestionnaire--a4"]["kind"], asked["primaryQuestionnaire--a4"]["limit"]) == ("textarea", 500)
    assert asked["primaryQuestionnaire--a6"]["options"] == ["Big ones", "Small ones"]
    assert not any(i.startswith("terms") or i.endswith("a7") for i in asked)


def test_my_own_words_are_not_replaced_by_a_draft(chrome, slow_answers):
    slow_answers["delay"] = 0
    page = form(chrome, "questions", **{"primaryQuestionnaire--a4": "My words."})
    said = press_all(page)
    assert page.evaluate("state['primaryQuestionnaire--a4']") == "My words." and "Why do you want this role?（草稿）" not in said
    assert page.locator("#replace").is_hidden()


def press_all(page):
    page.click("text=填这一页")
    page.wait_for_function("() => /^填好/.test([...document.querySelectorAll('*')].find(e => e.shadowRoot).shadowRoot.querySelector('p').textContent)")
    return page.locator("p[role=status]").inner_text()


def test_turning_the_page_stops_waiting_for_answers(chrome, slow_answers):
    page = form(chrome, "questions")
    page.click("text=填这一页")
    page.wait_for_function("() => document.querySelector('[data-automation-id=selectedItem]')")
    page.evaluate("document.querySelector('ol li').textContent = 'Voluntary Disclosures'")
    page.wait_for_function("() => [...document.querySelectorAll('*')].find(e => e.shadowRoot).shadowRoot.querySelector('p').textContent === '翻页了，已经停下。'")
    page.wait_for_timeout(1800)
    assert "primaryQuestionnaire--a4" not in page.evaluate("state")


def test_my_alternative_major_is_used_and_marked(chrome):
    path = config.PROFILE_PATH
    path.write_text(path.read_text(encoding="utf-8").replace("  major: Statistics\n", "  major: Astrology\n  major_alternatives: [Alchemy, Physics]\n"), encoding="utf-8")
    page = form(chrome, "experience")
    assert "1. Field of Study（没有 Astrology，选了 Physics）" in press(page, "填这一页")
    assert [s["fieldOfStudy"] for s in entries(page, "education")] == ["Physics", "Physics"]


def test_the_review_page_is_saved_for_later(chrome):
    page = form(chrome, "info")
    press(page, "填这一页")
    for _ in range(100):                                                     # 上一页的存档在后台写
        if (config.LOCAL_DIR / "submitted").exists():
            break
        time.sleep(0.05)
    page = visit(chrome, f"{JOB}/review", button="存一份这份申请")
    assert press(page, "存一份这份申请").startswith("已存到本机")
    [path] = (config.LOCAL_DIR / "submitted").iterdir()
    text = path.read_text(encoding="utf-8")
    assert "acme-JR1" in path.name and "My final words." in text and "12 Elm Street" in text and "存一份" not in text
    assert page.evaluate("touched") == []


# ---------- 记住这一页 ----------

def test_what_i_typed_is_filled_next_time(chrome):
    page = form(chrome, "questions")
    press(page, "填这一页")
    page.click("#primaryQuestionnaire--a5")
    page.click("body > [role=listbox] >> text=Yes")
    page.check("#r1")
    page.fill("#primaryQuestionnaire--a4", "Because of the robots.")
    page.check("#certify")
    page.wait_for_function("() => document.getElementById('primaryQuestionnaire--a5').textContent === 'Yes'")
    said = press(page)
    assert said.startswith("记住了 2 题，只存在本机") and "没有记：Why do you want this role?（开放题）" in said
    remembered = config.PROFILE_PATH.read_text(encoding="utf-8").split("remembered:")[1]
    assert "Can you juggle?" in remembered and "Small ones" in remembered
    assert not any(word in remembered for word in ("robots.", "certify", "authorized", "Hispanic"))

    page = visit(chrome, f"{JOB.replace('JR1', 'JR2')}/questions")           # 另一个岗位
    said = press(page, "填这一页")
    assert page.evaluate("state['primaryQuestionnaire--a5']") == "Yes" and page.is_checked("#r1") and not page.is_checked("#certify")
    assert "Can you juggle?（你以前填的）" in said and color(page, "primaryQuestionnaire--a5") == ORANGE

    # 存档里有我手填的
    texts = [p.read_text(encoding="utf-8") for p in (config.LOCAL_DIR / "submitted").iterdir()]
    assert any("Because of the robots." in text for text in texts)


def test_there_is_nothing_to_remember_on_the_review_page(chrome):
    set_token(chrome, TOKEN)
    page = visit(chrome, f"{JOB}/review", button="存一份这份申请")
    assert page.locator("#record").is_hidden()
