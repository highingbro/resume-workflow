"""Ashby 申请表的解析和填写（§9、§10）。2026-12-30 按 jobs.ashbyhq.com 的真实页面和页面脚本写成。

- 每道题是一个带 data-field-path 的区块，用 ashby- 开头的类名区分题型；这些类名是给公司定制样式用的，比较稳定；
- 自愿披露（性别、种族等）是另一张表，和申请表在同一页，一起提交；
- 每填一项，页面就把它存到 Ashby 的服务器（ApiSetFormValue），和我自己打字时一样。这不是提交。

字段类型和 Greenhouse 一样归为 text、textarea、select、checkbox、file 五种；具体是哪种控件记在 widget 里，填写时用。
"""

from __future__ import annotations

from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Frame, Locator, Page, Request

from workflow import config
from workflow.apply import classify, options
from workflow.apply.fillers import base

# 申请表带自愿披露时用后一个。都发往同一个地址，靠地址里的 op 区分
_SUBMIT_OPS = {"ApiSubmitSingleApplicationFormAction", "ApiSubmitMultipleFormsAction"}
_FORM = ".ashby-application-form-container [data-field-path]"
_SUBMIT = ".ashby-application-form-submit-button"
_SUCCESS = ".ashby-application-form-success-container"
_REFUSED = ".ashby-application-form-failure-container, .ashby-application-form-blocked-application-container"
_INPUT = ".ashby-application-form-input-"
_POPUP = f"{_INPUT}autocomplete-popup"
_FIELD_TIMEOUT_MS = 5_000
_UPLOAD_SECONDS = 20

_READ = """() => {
  const clean = t => (t || '').replace(/\\s+/g, ' ').replace(/\\*\\s*$/, '').trim();
  // Ashby 自带的几项，标签写法各家不同，统一成规则认得的
  const system = {_systemfield_name: 'Full name', _systemfield_email: 'Email', _systemfield_resume: 'Resume', _systemfield_location: 'Location (City)'};
  const fields = [];
  for (const e of document.querySelectorAll('.ashby-application-form-container [data-field-path]')) {
    const title = e.querySelector('.ashby-application-form-question-title'), path = e.getAttribute('data-field-path');
    const label = system[path] || clean(title && title.innerText);
    if (!label) continue;
    const has = name => e.querySelector('.ashby-application-form-input-' + name);
    const texts = s => [...e.querySelectorAll(s)].map(x => clean(x.innerText));
    const box = e.querySelector('input:not([type=radio]):not([type=checkbox]), textarea, select');
    const required = /(^|\\s)_required_/.test(title ? title.className : '') || !!(box && box.required);
    const add = (type, widget, more) => fields.push({field_id: path, label, required, type, widget, options: [], multi: false, max_chars: null, ...more});
    if (has('file')) add('file', 'file');
    else if (has('radio-group')) add('select', 'radio', {options: texts('.ashby-application-form-input-radio-group-option-label')});
    else if (has('checkbox-group')) {
      const found = texts('.ashby-application-form-input-checkbox-group-option-label');
      add('checkbox', 'checkboxes', {options: found, multi: found.length > 1});
    } else if (has('yesno')) add('select', 'yesno', {options: texts('.ashby-application-form-input-yesno-option')});
    else if (has('dropdown')) add('select', 'dropdown', {options: texts('option:not([hidden])')});
    else if (has('autocomplete')) add('select', 'autocomplete', {search: true});
    else if (has('textarea') || has('text') || has('date'))
      add(has('textarea') ? 'textarea' : 'text', 'text', {max_chars: box && box.maxLength > 0 ? box.maxLength : null});
    else add('file', 'other');             // 学历列表这类填不了的，按文件处理：不问我，填表时提醒我在浏览器里补
    // 电话下面可能要选同不同意收短信
    const consent = [...e.querySelectorAll('input[name=communicationConsent]')].map(i => clean(i.closest('label').innerText));
    if (consent.length) fields.push({field_id: path + ':consent', label: 'Receive text messages (SMS) about this application', required: true,
      type: 'select', widget: 'consent', options: consent, multi: false, max_chars: null});
  }
  return fields;
}"""

same_form = base.same_form


def is_submission(request: Request) -> bool:
    parts = urlsplit(request.url)
    return request.method == "POST" and (parts.hostname or "").endswith("ashbyhq.com") and bool(_SUBMIT_OPS & set(parse_qs(parts.query).get("op", [])))


def open_form(page: Page, url: str) -> tuple[int | None, Frame | None]:
    """打开申请页，返回 (HTTP 状态, 表单所在的 frame)。岗位关闭时页面照样返回 200，只是没有表单。"""
    address = url.split("?")[0].rstrip("/").removesuffix("/application") + "/application"
    response = page.goto(address, wait_until="domcontentloaded", timeout=base.GOTO_TIMEOUT_MS)
    status = response.status if response else None
    try:
        page.locator(_FORM).first.wait_for(timeout=15_000)
    except PlaywrightError:
        return status, None
    page.wait_for_timeout(1000)                      # 自愿披露那张表稍晚一点出来
    return status, page.main_frame


def parse(page: Page, frame: Frame) -> list[dict]:
    fields = frame.evaluate(_READ)
    for f in fields:
        f["locator"] = f'[data-field-path="{f["field_id"].removesuffix(":consent")}"]'
        f["label"] = f["label"][:500]
        if f["widget"] == "autocomplete":
            shown = _list(page, frame, frame.locator(f["locator"]).first)
            f["options"] = shown if len(shown) <= config.MAX_STORED_OPTIONS else []
            f["search"] = not f["options"]           # 地点这类要输入文字才有候选项，填的时候再搜
    return classify.name_questions(fields)


def _list(page: Page, frame: Frame, entry: Locator) -> list[str]:
    """点开下拉框看有哪些选项，不选。"""
    entry.locator("button").first.click(timeout=_FIELD_TIMEOUT_MS)
    shown: list[str] = []
    for _ in range(20):
        page.wait_for_timeout(100)
        shown = _results(frame)
        if shown or frame.locator(f"{_POPUP}-empty").count():
            break
    page.keyboard.press("Escape")
    _becomes(page, lambda: not frame.locator(f"{_POPUP}-result, {_POPUP}-empty").count())       # 等它收起来，免得下一个读到它的选项
    return shown


def _results(frame: Frame) -> list[str]:
    return [" ".join(t.split()) for t in frame.locator(f"{_POPUP}-result").all_inner_texts()]


# ---------- 填写 ----------

def fill(page: Page, frame: Frame, field: dict, value: str) -> bool | None:
    """填一个字段，填完读回来确认。True 填上了，False 没填上可以重试，None 选项里没有这一项，留给我选。"""
    entry = frame.locator(field["locator"]).first
    widget = field["widget"]
    if widget == "text":
        box = entry.locator("input:not([type=radio]):not([type=checkbox]), textarea").first
        box.fill(value, timeout=_FIELD_TIMEOUT_MS)
        box.blur()
        return base.same_text(value, box.input_value())
    if widget == "file":
        entry.locator("input[type=file]").first.set_input_files(value, timeout=_FIELD_TIMEOUT_MS)
        return _uploaded(page, entry)
    if widget == "autocomplete":
        return _search(page, frame, entry, value)
    wanted = value.split("\n") if field["multi"] else [value]
    chosen = [options.match(v, field["options"]) for v in wanted]
    if None in chosen:
        return None
    return all([_choose(page, entry, widget, field["options"].index(c), c) for c in chosen])


def _choose(page: Page, entry: Locator, widget: str, n: int, text: str) -> bool:
    if widget == "dropdown":
        select = entry.locator("select").first
        select.select_option(label=text, timeout=_FIELD_TIMEOUT_MS)
        return options.norm(select.evaluate("e => e.selectedOptions[0].innerText")) == options.norm(text)
    if widget == "yesno":
        button = entry.locator(f"{_INPUT}yesno-option").nth(n)
        if button.get_attribute("aria-pressed") != "true":       # 再点一次会取消
            button.click(timeout=_FIELD_TIMEOUT_MS)
        return _becomes(page, lambda: button.get_attribute("aria-pressed") == "true")
    box = entry.locator({"radio": f"{_INPUT}radio-group-option input", "checkboxes": f"{_INPUT}checkbox-group-option input",
                         "consent": "input[name=communicationConsent]"}[widget]).nth(n)
    box.check(force=True, timeout=_FIELD_TIMEOUT_MS)
    return _becomes(page, box.is_checked)


def _becomes(page: Page, check) -> bool:
    for _ in range(10):
        if check():
            return True
        page.wait_for_timeout(100)
    return False


def _uploaded(page: Page, entry: Locator) -> bool | None:
    """传完之后文件名旁边才有删除按钮；没有文件名就是没收下。一直没传完返回 None，由我处理。"""
    for _ in range(_UPLOAD_SECONDS * 2):
        page.wait_for_timeout(500)
        if entry.locator(f"{_INPUT}file-item-delete").count():
            return True
        if not entry.locator(f"{_INPUT}file-item").count():
            return False
    return None


def _search(page: Page, frame: Frame, entry: Locator, value: str) -> bool | None:
    """输入文字后从候选项里选。地点按城市名搜，其他按全名搜；对不上就清空，留给我选。"""
    box = entry.locator("input[role=combobox]").first
    box.click(timeout=_FIELD_TIMEOUT_MS)
    box.fill(value.split(",")[0], timeout=_FIELD_TIMEOUT_MS)
    for tick in range(20):
        page.wait_for_timeout(300)
        shown = _results(frame)
        if (chosen := options.match(value, shown)) is not None:
            frame.locator(f"{_POPUP}-result").nth(shown.index(chosen)).click(timeout=_FIELD_TIMEOUT_MS)
            return _becomes(page, lambda: options.norm(box.input_value()) == options.norm(chosen))
        if frame.locator(f"{_POPUP}-empty").count() or (shown and tick >= 5 and not frame.locator(f"{_POPUP}-loading").count()):
            break
    box.fill("", timeout=_FIELD_TIMEOUT_MS)
    page.keyboard.press("Escape")
    return None


# ---------- 提交结果 ----------

def form_present(page: Page) -> bool:
    return page.locator(_SUBMIT).count() > 0


def confirmed(page: Page) -> bool:
    """成功的提示有专门的区块，文字可能是公司自己写的。"""
    return page.locator(_SUCCESS).count() > 0


def refused(page: Page) -> str | None:
    """平台没有收下时显示的原因。填错了要改的（needs corrections）不在这里，那时表单还在，我改完可以再提交。"""
    box = page.locator(_REFUSED)
    return " ".join(box.first.inner_text().split())[:200] or "平台没有收下这次提交" if box.count() else None
