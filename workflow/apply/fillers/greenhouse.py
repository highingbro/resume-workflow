"""Greenhouse 申请表的解析和填写（§9、§10）。2026-12-27 按 job-boards.greenhouse.io 的真实页面写成。

- 下拉框是 react-select：选项点开才有；国家、学校、城市这类很长或要联网搜索的，输入文字后再从候选项里选；
- 简历是藏起来的文件框，直接设置文件；
- 复选框一组一个 fieldset，标签在 legend 里；
- 工作经历和教育经历两段里有同名的字段（End date year），标签前面加上 Employment: 或 Education: 来区分，第二段是 Employment 2:；
- 「如果是，请说明」这类跟着上一题走的，标签前面加上那道题。

解析时只点开下拉框看选项，不填任何内容。所有字段 type 归为 text、textarea、select、checkbox、file 五种。
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Frame, Locator, Page, Request

from workflow import config
from workflow.apply import classify, options
from workflow.apply.fillers import base
from workflow.jd.fetch import api_url

HOSTS = ("greenhouse.io",)
# 提交发往这几个域名（2026-12-13 真实提交过一次）。同一个页面还会往 c.spl.greenhouse.io 发统计请求，简历传到 S3，都不是提交
_SUBMIT_HOSTS = ("boards.greenhouse.io", "boards.eu.greenhouse.io", "boards.anz.greenhouse.io")
FORM = "form#application-form, form.application--form"
_MENU = ".select__menu"
_FIELD_TIMEOUT_MS = 5_000
_UPLOAD_SECONDS = 20

_READ = """form => {
  const clean = t => (t || '').replace(/\\s+/g, ' ').replace(/\\*\\s*$/, '').trim();
  const text = id => { const e = id && document.getElementById(id); return e ? clean(e.innerText) : ''; };
  const section = e => {      // 同一段里点过「再加一段」的，编号在 id 末尾：company-name-1 是第二段
    const name = e.closest('.employment--container') ? 'Employment' : e.closest('.education--container') ? 'Education' : '';
    const n = Number((e.id.match(/-(\\d+)(?:_\\d+)?$/) || [0, 0])[1]);
    return name && (n ? `${name} ${n + 1}: ` : `${name}: `);
  };
  const fields = [];
  for (const e of form.querySelectorAll('input, textarea, fieldset.checkbox')) {
    if (e.tagName === 'FIELDSET') {
      const boxes = [...e.querySelectorAll('input[type=checkbox], input[type=radio]')];
      fields.push({field_id: e.id, type: 'checkbox', label: clean((e.querySelector('legend') || e).innerText),
        required: e.getAttribute('aria-required') === 'true' || boxes.some(b => b.required),
        options: boxes.map(b => clean((form.querySelector(`label[for="${CSS.escape(b.id)}"]`) || {}).innerText)),
        multi: boxes.length > 1 && boxes[0].type === 'checkbox', max_chars: null});
      continue;
    }
    if (!e.id || e.closest('fieldset.checkbox') || e.closest('.iti__dropdown-content, .iti__country-container')) continue;
    if (['hidden', 'search', 'submit', 'button'].includes(e.type)) continue;
    const required = e.required || e.getAttribute('aria-required') === 'true';
    if (e.type === 'file') {
      const group = e.closest('[role=group]');
      fields.push({field_id: e.id, type: 'file', label: text('upload-label-' + e.id) || text(e.getAttribute('aria-labelledby')) || e.id,
        required: required || (group && group.getAttribute('aria-required') === 'true') || false, options: [], multi: false, max_chars: null});
      continue;
    }
    const name = clean(e.labels && e.labels[0] ? e.labels[0].innerText : '') || text(e.getAttribute('aria-labelledby')) || clean(e.getAttribute('aria-label'));
    if (!name) continue;
    const label = section(e) + name;
    if (e.type === 'checkbox' || e.type === 'radio') {
      fields.push({field_id: e.id, type: 'checkbox', label, required, options: [label], multi: false, max_chars: null});
    } else if (e.getAttribute('role') === 'combobox') {
      fields.push({field_id: e.id, type: 'select', label, required, options: [], max_chars: null,
        multi: !!e.closest('.select__value-container--is-multi')});
    } else {
      // 单行输入框默认的 255 是数据库上限，也照样算字数限制
      fields.push({field_id: e.id, type: e.tagName === 'TEXTAREA' ? 'textarea' : 'text', label, required, options: [], multi: false,
        max_chars: e.maxLength > 0 ? e.maxLength : null});
    }
  }
  return fields;
}"""


def is_submission(request: Request) -> bool:
    parts = urlsplit(request.url)
    # cdn-cgi 是 Cloudflare 的检测请求
    return request.method == "POST" and (parts.hostname or "").endswith(_SUBMIT_HOSTS) and "/cdn-cgi/" not in parts.path


def _locator(field_id: str) -> str:
    return f'[id="{field_id}"]'


def open_form(page: Page, url: str) -> tuple[int | None, Frame | None]:
    """打开申请页，返回 (HTTP 状态, 表单所在的 frame)。有的公司把职位页跳转到自己的官网，那里没有表单就打开
    Greenhouse 提供给官网嵌入的那个申请页。"""
    response = page.goto(url, wait_until="domcontentloaded", timeout=base.GOTO_TIMEOUT_MS)
    status = response.status if response else None
    frame = _wait_form(page)
    if frame is None and status and status < 400 and not (urlsplit(page.url).hostname or "").endswith(HOSTS) and (api := api_url(url)):
        board, job = re.search(r"/boards/([^/]+)/jobs/(\d+)", api).groups()
        response = page.goto(f"https://job-boards.greenhouse.io/embed/job_app?for={board}&token={job}",
                             wait_until="domcontentloaded", timeout=base.GOTO_TIMEOUT_MS)
        status, frame = response.status if response else None, _wait_form(page)
    return status, frame


def _wait_form(page: Page, seconds: float = 10) -> Frame | None:
    for _ in range(int(seconds * 4)):
        if frame := base.frames_with(page, FORM):
            page.wait_for_timeout(1500)              # 表单由 React 接管之后，下拉框才点得开
            return frame
        page.wait_for_timeout(250)
    return None


def parse(page: Page, frame: Frame) -> list[dict]:
    fields = frame.locator(FORM).first.evaluate(_READ)
    for f in fields:
        f["locator"] = _locator(f["field_id"])
        f["label"] = f["label"][:500]
        if f["type"] == "select":
            shown = _open_menu(page, frame, f["locator"])
            page.keyboard.press("Escape")
            # 很长的，或者要输入才有候选项的，不存选项，填的时候再搜
            f["options"] = shown if len(shown) <= config.MAX_STORED_OPTIONS else []
            f["search"] = not f["options"]
    return classify.name_questions(fields)


def _open_menu(page: Page, frame: Frame, locator: str) -> list[str]:
    """点开下拉框，等选项出来。菜单有时慢半拍，有的还要联网加载：等得不够会读成没有选项，被当成「表单变了」。"""
    if frame.locator(_MENU).count():
        page.keyboard.press("Escape")                # 上一个还没收起来，免得读到它的选项
    for _ in range(2):
        frame.locator(locator).click(force=True, timeout=_FIELD_TIMEOUT_MS)
        page.wait_for_timeout(150)
        for _ in range(20):
            if (shown := _shown_options(frame)) or frame.locator(f"{_MENU}-notice--no-options").count():
                return shown
            page.wait_for_timeout(100)
        if frame.locator(_MENU).count():
            break                                    # 开了，只是要输入文字才有选项
    return []


def _shown_options(frame: Frame) -> list[str]:
    return [" ".join(t.split()) for t in frame.locator(f"{_MENU} [role=option]").all_inner_texts()]


def same_form(planned: list[dict], current: list[dict]) -> bool:
    """字段、标签、类型、是否必填和选项都没变才算同一张表。"""
    def key(fields: list[dict]) -> list[tuple]:
        return sorted((f["field_id"], f["label"], f["type"], bool(f["required"]), tuple(f["options"])) for f in fields)
    return key(planned) == key(current)


# ---------- 填写 ----------

def fill(page: Page, frame: Frame, field: dict, value: str) -> bool | None:
    """填一个字段，填完读回来确认。True 填上了，False 没填上可以重试，None 选项里没有这一项，重试也没用，留给我选。"""
    target = frame.locator(field["locator"])
    if field["type"] in ("text", "textarea"):
        target.fill(value, timeout=_FIELD_TIMEOUT_MS)
        # 电话会被自动加上空格和括号，只比数字和字母
        return re.sub(r"\W", "", target.input_value()).endswith(re.sub(r"\W", "", value)[-10:])
    if field["type"] == "file":
        target.set_input_files(value, timeout=_FIELD_TIMEOUT_MS)
        return _uploaded(page, frame, field)
    if field["type"] == "checkbox":
        return _check(frame, field, value)
    results = [_select(page, frame, field, v) for v in (value.split("\n") if field["multi"] else [value])]
    return None if None in results else all(results)


def _uploaded(page: Page, frame: Frame, field: dict) -> bool | None:
    """等文件传完。页面在上传时把文件框换成进度条，成功后换成文件名，失败就换回空的文件框。一直没传完返回 None，由我处理。"""
    group = frame.locator(f'[role=group][aria-labelledby="upload-label-{field["field_id"]}"]')
    for _ in range(_UPLOAD_SECONDS * 2):
        page.wait_for_timeout(500)
        if group.locator(".file-upload__filename").count():
            return True
        if not group.get_by_role("progressbar").count():
            box = frame.locator(field["locator"])
            return bool(box.count() and box.evaluate("e => e.files.length"))
    return None


def _check(frame: Frame, field: dict, value: str) -> bool | None:
    chosen_options = [options.match(wanted, field["options"]) for wanted in value.split("\n")]
    if None in chosen_options:
        return None
    ok = True
    for chosen in chosen_options:
        if len(field["options"]) == 1:
            box = frame.locator(f'{field["locator"]} input, input{field["locator"]}').first
        else:
            box = frame.locator(f'{field["locator"]} input').nth(field["options"].index(chosen))
        box.check(force=True, timeout=_FIELD_TIMEOUT_MS)
        ok = ok and box.is_checked()
    return ok


def _selected(frame: Frame, field: dict, chosen: str) -> bool:
    """下拉框里显示的是不是要选的那一项。国家选完只显示国旗和区号，读不到名字，有显示就算。"""
    control = frame.locator(".select__control").filter(has=frame.locator(field["locator"]))
    try:
        shown = [options.norm(t) for t in control.locator(".select__single-value, .select__multi-value").all_inner_texts()]
    except PlaywrightError:
        return False
    return any(t == options.norm(chosen) or not re.search("[a-z]", t) for t in shown)


def _search(page: Page, frame: Frame, field: dict, value: str) -> str | None:
    """在要搜索的下拉框里找。地点按城市名搜，其他按全名搜；没有结果就逐步去掉后面的词：
    「Example University Springfield」在它的列表里是「Example University - Springfield」，用全名搜不到。"""
    words = value.split(",")[0].split()
    for n in range(len(words), max(0, min(len(words), 2) - 1), -1):
        frame.locator(field["locator"]).fill(" ".join(words[:n]), timeout=_FIELD_TIMEOUT_MS)
        for tick in range(12):
            page.wait_for_timeout(300)
            shown = _shown_options(frame)
            if (chosen := options.match(value, shown)) is not None:
                return chosen
            loading = frame.locator(f"{_MENU}-notice--loading").count()
            if frame.locator(f"{_MENU}-notice--no-options").count() or (shown and not loading and tick >= 4):
                break
    return None


def _select(page: Page, frame: Frame, field: dict, value: str) -> bool | None:
    if field["multi"] and (done := options.match(value, field["options"])) and _selected(frame, field, done):
        return True                                  # 重试时，选过的那几项已经不在菜单里了
    shown = _open_menu(page, frame, field["locator"])
    chosen = options.match(value, shown)
    if chosen is None and field.get("search"):
        chosen = _search(page, frame, field, value)
    if chosen is None:
        frame.locator(field["locator"]).fill("", timeout=_FIELD_TIMEOUT_MS)
        page.keyboard.press("Escape")
        return None
    option: Locator = frame.locator(f"{_MENU} [role=option]").nth(_shown_options(frame).index(chosen))
    option.click(timeout=_FIELD_TIMEOUT_MS)
    for _ in range(10):
        page.wait_for_timeout(100)
        if _selected(frame, field, chosen):
            return True
    return False


def form_present(page: Page) -> bool:
    return base.frames_with(page, ", ".join(f"{form} button[type=submit]" for form in FORM.split(", "))) is not None
