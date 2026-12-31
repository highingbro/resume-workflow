// 读当前页有哪些字段、长什么结构，给以后改填表代码用。不读我填了什么，也不改动页面。我填的回答由 fill.js 另外读，存在别的地方。
//
// 只记白名单里的东西：标签、标题、选项这些网站自己写的文字，和少数几个属性。
// 其余文字只记大约多长：下拉框按钮、已选的标签、上传的文件名和 Review 页都会显示我填的内容。

const ATTRIBUTES = ["id", "name", "type", "role", "for", "placeholder", "autocomplete", "accept", "multiple", "maxlength", "required", "disabled",
  "readonly", "contenteditable", "data-automation-id", "data-automation-widget", "data-fkit-id", "data-uxi-widget-type", "data-uxi-element-id",
  "aria-haspopup", "aria-expanded", "aria-required", "aria-invalid", "aria-controls", "aria-labelledby", "aria-describedby", "aria-multiselectable"];
const IGNORED = "script, style, svg, noscript, template, link, meta";
const TITLES = "label, legend, h1, h2, h3, h4, h5, h6, [role=heading]";
const CONTROLS = "input, textarea, select, button, [role=combobox], [role=spinbutton], [role=checkbox], [role=radio]";
const LISTS = "[role=listbox]";
const CHOSEN = "[data-automation-id*='selectedItem' i]"; // 多选框里已经选中的，不是可选项
const STEP = "[aria-current=step], [data-automation-id='progressBarActiveStep']";
// 按钮上的字可能就是我选的值，只有这些固定的说法才记
const BUTTON_WORDS = /^(add( another)?|delete|remove|back|next|continue|save|save and continue|submit|review|edit|cancel|select files?|upload( a file)?|apply|apply manually|autofill with resume|use my last application|select one)$/i;

const clean = (text) => (text ?? "").replace(/\s+/g, " ").trim();
const roughly = (text) => Math.ceil(text.length / 10) * 10;
const hasPassword = () => document.querySelector("input[type=password]") !== null;

function attributes(element) {
  const kept = {};
  for (const name of ATTRIBUTES) {
    if (element.hasAttribute(name)) kept[name] = element.getAttribute(name).slice(0, 200);
  }
  const label = clean(element.getAttribute("aria-label"));
  if (label) kept["aria-label"] = safeLabel(element, label);
  return kept;
}

// 下拉框按钮的 aria-label 常写成「标签 + 我选的值 + Required」：把值换掉；认不出哪一段是值的，不记
function safeLabel(element, label) {
  if (element.matches("input, textarea, select, [role=group], [role=listbox]") && !element.closest(CHOSEN)) return label.slice(0, 300);
  const shown = clean(element.textContent);
  if (BUTTON_WORDS.test(label)) return label;
  if (element.matches("button") && element.hasAttribute("aria-haspopup") && shown && label.includes(shown)) return label.replace(shown, "<值>").slice(0, 300);
  return { length: roughly(label) };
}

// 有没有填，不记填了什么。单选和勾选不记：选没选就是答案
function filled(element) {
  if (element.matches("input[type=radio], input[type=checkbox], input[type=hidden], [role=radio], [role=checkbox]")) return undefined;
  if (element.matches("input[type=file]")) return element.files.length > 0;
  if (element.matches("input, textarea, select")) return element.value !== "";
  if (element.matches("button[aria-haspopup]")) return !/^(select( one)?)?$/i.test(clean(element.textContent));
  return undefined;
}

function outline(element) {
  if (element.nodeType === Node.TEXT_NODE) {
    const text = clean(element.textContent);
    const around = element.parentElement;
    // 标签里包着勾选框的情况：标签自己的字照记，控件里的字不记
    const isTitle = around?.closest(TITLES) && !around.closest(CONTROLS) && !around.closest(CHOSEN);
    return !text ? null : isTitle ? { text: text.slice(0, 1000) } : { length: roughly(text) };
  }
  if (element.nodeType !== Node.ELEMENT_NODE || element.matches(IGNORED)) return null;
  const node = { tag: element.tagName.toLowerCase(), ...attributes(element) };
  if (element.matches(CONTROLS)) {
    node.filled = filled(element);
    if (!element.checkVisibility()) node.hidden = true;
  }
  const text = clean(element.textContent);
  if (element.matches(TITLES) && !element.querySelector(CONTROLS) && !element.closest(CHOSEN)) {
    node.text = text.slice(0, 1000);
    return node;
  }
  if (element.matches("button, a[role=button]") && BUTTON_WORDS.test(text)) {
    node.text = text;
    return node;
  }
  if (element.matches("select")) {
    node.options = [...element.options].map((o) => clean(o.textContent)).slice(0, 300);
    return node;
  }
  const children = [...element.childNodes].map(outline).filter(Boolean);
  // 只是一层套一层、自己什么都没有的 div 不占地方
  if (Object.keys(node).length === 1 && ["div", "span"].includes(node.tag) && children.length <= 1) return children[0] ?? null;
  if (children.length) node.children = children;
  return node;
}

// 下拉列表只有打开时才在页面上：我点开过的记下来，等我点「记录」时一起发
const opened = new Map();

function noteOpenLists() {
  if (hasPassword()) return;
  for (const list of document.querySelectorAll(LISTS)) {
    if (list.closest(CHOSEN) || list.querySelector(CHOSEN)) continue;
    const options = [...list.querySelectorAll("[role=option]")];
    if (options.length < 2) continue;
    const texts = options.map((o) => clean(o.textContent).slice(0, 200)).slice(0, 300);
    const opener = document.querySelector("[aria-haspopup][aria-expanded=true]") ?? document.activeElement;
    const key = `${opener?.id}|${texts.length}|${texts[0]}`;
    if (opened.size < 60) opened.set(key, { opener: opener ? attributes(opener) : null, options: texts, list: attributes(list), first: outline(options[0]) });
  }
}

function readPage() {
  const step = clean(document.querySelector(STEP)?.textContent).slice(0, 100);
  return {
    host: location.hostname,
    path: location.pathname,
    step,
    controls: document.querySelectorAll(CONTROLS).length,
    legal: [...document.querySelectorAll("a[href]")].map((a) => a.origin + a.pathname).filter((url) => /terms|legal|privacy/i.test(url)).slice(0, 20),
    lists: [...opened.values()],
    outline: outline(document.body),
  };
}
