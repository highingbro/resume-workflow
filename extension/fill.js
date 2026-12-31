// 第 1 阶段：把本机服务给的值填进当前页（设计文档 §20）。
//
// - 只填空着的。已经有内容、和资料不一样的不动，标成橙色，由我点「换成资料里的」才改。
// - 每填一项都读回来核对，对上了才算填好。
// - 只点三种东西：下拉框和它的选项、勾选框、增加一段经历的「Add」。从不碰页面底部的按钮。

const GREEN = "#188038";
const ORANGE = "#e37400";
const TEXT = "input[type=text], input[type=url], input:not([type]), textarea";
const SECTION_TITLES = { workExperience: /work.?experience/i, education: /education/i, websites: /website/i };

const sleep = (ms) => new Promise((done) => setTimeout(done, ms));
const compact = (text) => clean(text).toLowerCase().replace(/^https?:\/\/(www\.)?|^www\./, "").replace(/[^\p{L}\p{N}+#]+/gu, "");
const same = (a, b) => compact(a) === compact(b);
const field = (id) => document.querySelector(`[data-fkit-id="${CSS.escape(id)}"]`);

// 等到有结果为止，不用固定的等待时间；到时间还没有就返回 null
async function until(look, ms = 4000) {
  for (const end = Date.now() + ms; ; await sleep(50)) {
    const found = look();
    if (found) return found;
    if (Date.now() > end) return null;
  }
}

// message 是固定的几种说法，会记到本机日志里。seen 是网站给的选项或编号，下次照着改
class Failed extends Error {
  constructor(message, seen = []) {
    super(message);
    this.seen = seen;
  }
}

function mark(box, state) {
  const color = { filled: GREEN, same: GREEN, different: ORANGE, failed: ORANGE }[state];
  if (color) Object.assign(box.style, { outline: `2px solid ${color}`, outlineOffset: "3px" });
}

// ---------- 各种控件 ----------

function press(element) {
  const options = { bubbles: true, cancelable: true, view: window };
  for (const type of ["pointerdown", "mousedown", "pointerup", "mouseup"]) {
    element.dispatchEvent(new (type.startsWith("pointer") ? PointerEvent : MouseEvent)(type, options));
  }
  element.click();
}

// 页面由 React 管理：直接改 value 它不知道，要用原生 setter 写入，再告诉它「有人输入了」
function type(input, value) {
  const setter = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(input), "value").set;
  input.focus();
  setter.call(input, value);
  input.dispatchEvent(new Event("input", { bubbles: true }));
  input.dispatchEvent(new Event("change", { bubbles: true }));
}

async function writeText(find, value) {
  type(find(), value);
  find().blur();
  await sleep(150); // 失去焦点后页面可能把内容改回去，等它改完再看
  if (same(find().value, value)) return;
  // 有的输入框只认真正的键盘输入：选中原来的内容，像粘贴一样换掉
  find().focus();
  find().select();
  document.execCommand("insertText", false, value);
  find().blur();
  await sleep(150);
  if (!same(find().value, value)) throw new Failed("写进去又被改回来");
}

async function pick(box, value, ask) {
  const button = () => box().querySelector("button[aria-haspopup=listbox]");
  const listOf = () => {
    const id = button().getAttribute("aria-controls");
    const list = id && document.getElementById(id);
    return list?.querySelector("[role=option]") ? list : null;
  };
  press(button());
  const list = await until(listOf);
  if (!list) throw new Failed("下拉框没有打开");
  const choices = [...list.querySelectorAll("[role=option]")];
  const wanted = await matching(value, choices.map((o) => clean(o.textContent)), ask);
  if (wanted === null) {
    press(button()); // 收起来
    throw new Failed("选项里没有", choices.map((o) => clean(o.textContent)));
  }
  press(choices.find((o) => clean(o.textContent) === wanted));
  if (!(await until(() => clean(button()?.textContent) === wanted))) throw new Failed("选了没有反应");
}

async function search(box, value, ask) {
  const input = () => box().querySelector("[data-uxi-widget-type=selectinput]");
  const results = () => [...document.querySelectorAll("[data-automation-id=activeListContainer] [role=option]")];
  type(input(), value);
  const enter = { key: "Enter", code: "Enter", keyCode: 13, which: 13, bubbles: true, cancelable: true };
  for (const name of ["keydown", "keypress", "keyup"]) input().dispatchEvent(new KeyboardEvent(name, enter));
  // 列表里可能还是搜索前的内容，也可能分几次出来：每次变了都看一遍有没有想要的
  let seen = "";
  let wanted = null;
  await untilAsync(async () => {
    if (pills(box()).length) return true; // 只有一个结果时页面会直接选上
    const texts = results().map((o) => clean(o.textContent));
    if (!texts.length || texts.join("|") === seen) return false;
    seen = texts.join("|");
    wanted = await matching(value, texts, ask);
    return wanted !== null;
  });
  if (!pills(box()).length) {
    if (wanted === null) {
      type(input(), "");
      input().dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", code: "Escape", keyCode: 27, bubbles: true }));
      input().blur();
      throw new Failed(seen ? "选项里没有" : "没有搜到", seen ? seen.split("|") : []);
    }
    const option = results().find((o) => clean(o.textContent) === wanted);
    // 点最里面的：点击会往外传，不管页面在哪一层等着都收得到
    press(option.querySelector("input") ?? option.querySelector("[data-automation-id=promptLeafNode]") ?? option);
  }
  const chosen = await until(() => pills(box())[0]);
  if (!chosen) throw new Failed("选了没有反应");
  if ((await matching(value, [chosen], ask)) === null) throw new Failed("选上的不是想要的");
}

async function untilAsync(look, ms = 5000) {
  for (const end = Date.now() + ms; Date.now() < end; await sleep(100)) if (await look()) return;
}

const pills = (box) => [...box.querySelectorAll("[data-automation-id=selectedItem]")].map((p) => clean(p.textContent));

async function matching(value, options, ask) {
  const answer = await ask("/match", { value, options });
  if (answer.error) throw new Failed("本机服务断开了");
  return answer.option;
}

const datePart = (box, part) => box.querySelector(`[data-automation-id=dateSection${part}-input]`);

async function writeDate(box, value) {
  const parts = value.length === 2 ? ["Month", "Year"] : ["Year"];
  for (const [i, part] of parts.entries()) {
    const wanted = value[i];
    const shown = () => clean(box().querySelector(`[data-automation-id=dateSection${part}-display]`)?.textContent ?? datePart(box(), part).value);
    const done = () => Number(datePart(box(), part).value) === Number(wanted) && Number(shown()) === Number(wanted);
    type(datePart(box(), part), wanted);
    if (await until(done, 400)) continue;
    datePart(box(), part).focus();
    datePart(box(), part).select();
    document.execCommand("insertText", false, wanted);
    if (!(await until(done, 400))) throw new Failed("日期没有写进去");
  }
  document.activeElement?.blur();
}

// 现在是什么内容。空的返回 ""，认不出控件返回 null
function current(box) {
  if (box.querySelector("[data-automation-id=dateInputWrapper]")) {
    return ["Month", "Year"].map((part) => datePart(box, part)).filter(Boolean).map((input) => input.value).filter(Boolean).join(" ");
  }
  if (box.querySelector("[data-uxi-widget-type=selectinput]")) return pills(box).join(" | ");
  const button = box.querySelector("button[aria-haspopup=listbox]");
  if (button) return filled(button) ? clean(button.textContent) : "";
  const text = box.querySelector(TEXT);
  return text ? text.value : null;
}

async function agrees(box, now, value, ask) {
  if (Array.isArray(value)) return now.split(" ").map(Number).join() === value.map(Number).join();
  if (box.querySelector("button[aria-haspopup=listbox], [data-uxi-widget-type=selectinput]")) return (await matching(value, [now], ask)) !== null;
  return same(now, value);
}

// 填一项，返回 filled（刚填好）、same（本来就对）、different（和资料不一样，没动）、failed
async function setField(id, value, ask, replace) {
  const box = () => field(id);
  if (!box()) return null; // 这家公司没有这一栏
  let outcome;
  try {
    const checkbox = box().querySelector("input[type=checkbox]");
    if (typeof value === "boolean") {
      if (!checkbox) return null;
      if (checkbox.checked === value) return null;
      if (!value && !replace) outcome = { state: "different" };
      else {
        checkbox.click();
        outcome = (await until(() => box().querySelector("input[type=checkbox]").checked === value, 1000)) ? { state: "filled" } : { state: "failed", why: "勾不上" };
      }
    } else {
      const now = current(box());
      if (now === null) outcome = { state: "failed", why: "不认识这种控件" };
      else if (now && (await agrees(box(), now, value, ask))) outcome = { state: "same" };
      else if (now && !replace) outcome = { state: "different" };
      else {
        if (Array.isArray(value)) await writeDate(box, value);
        else if (box().querySelector("button[aria-haspopup=listbox]")) await pick(box, value, ask);
        else if (box().querySelector("[data-uxi-widget-type=selectinput]")) {
          if (now) throw new Failed("已经选了别的，要自己先删掉");
          await search(box, value, ask);
        } else await writeText(() => box().querySelector(TEXT), value);
        outcome = { state: "filled" };
      }
    }
  } catch (error) {
    outcome = { state: "failed", why: error instanceof Failed ? error.message : "程序出错", seen: error.seen };
  }
  if (box()) mark(box(), outcome.state);
  return { id: id.replace(/-\d+--/, "--"), label: labelOf(box()), ...outcome };
}

function labelOf(box) {
  return clean(box?.querySelector("label, legend")?.textContent).replace(/\*$/, "").slice(0, 60);
}

// ---------- 工作经历、学历、网站：每段一个小面板 ----------

// 每段的编号像 workExperience-214。网站那一段各公司的叫法不同，所以按「在哪个大段里」找，不认前缀
const panels = (name) => idsIn(sectionOf(name)).filter((id) => /-\d+--null$/.test(id)).map((id) => id.replace(/--null$/, ""));
const idsIn = (section) => [...(section?.querySelectorAll("[data-fkit-id]") ?? [])].map((e) => e.dataset.fkitId);

function sectionOf(name) {
  return [...document.querySelectorAll("[role=group][aria-labelledby$='-section']")].find((s) => SECTION_TITLES[name].test(s.getAttribute("aria-labelledby")));
}

const KEY = { workExperience: ["companyName"], education: ["schoolName", "school"], websites: ["url"] };
const nameIn = (panel, name) => keysOf(panel, name).map((key) => field(`${panel}--${key}`)).filter(Boolean).map(current)[0] ?? "";

// 网站那一段只有一个输入框，编号没有就用它
function keysOf(panel, name) {
  if (name !== "websites" || field(`${panel}--url`)) return KEY[name];
  const only = idsIn(sectionOf(name)).filter((id) => id.startsWith(`${panel}--`) && !id.endsWith("--null") && field(id).querySelector("input[type=text], input[type=url]"));
  return only.length === 1 ? [only[0].slice(panel.length + 2)] : [];
}

// 页面上已有的和资料里的对上号。公司名可能多一截「, Ltd」，一个包含另一个就算
function sameEntry(a, b) {
  const [x, y] = [compact(a), compact(b)];
  return x !== "" && y !== "" && (x.includes(y) || y.includes(x));
}

async function fillSection(name, entries, ask, replace, stopped) {
  const results = [];
  const used = new Set();
  const places = entries.map((entry) => {
    const found = panels(name).find((p) => !used.has(p) && sameEntry(nameIn(p, name), entry[KEY[name][0]]));
    if (found) used.add(found);
    return found;
  });
  for (const [i, entry] of entries.entries()) {
    if (stopped()) break;
    let panel = places[i] ?? panels(name).find((p) => !used.has(p) && nameIn(p, name) === "");
    if (!panel && panels(name).some((p) => !used.has(p))) {
      // 有一段认不出是哪家：再加一段可能就重复了，留给我看
      results.push({ id: name, label: entry[KEY[name][0]], state: "failed", why: "页面上有一段对不上资料，没有新增" });
      continue;
    }
    if (!panel) {
      const before = panels(name);
      const known = idsIn(sectionOf(name));
      const add = sectionOf(name)?.querySelector("[data-automation-id=add-button]");
      if (add) press(add);
      panel = add && (await until(() => panels(name).find((p) => !before.includes(p))));
      if (!panel) {
        results.push({ id: name, label: entry[KEY[name][0]], state: "failed", why: "加不了新的一段", seen: idsIn(sectionOf(name)).filter((id) => !known.includes(id)) });
        continue;
      }
    }
    used.add(panel);
    if (!keysOf(panel, name).length) {
      results.push({ id: name, label: entry[KEY[name][0]], state: "failed", why: "不认识这一段的字段", seen: idsIn(sectionOf(name)) });
      continue;
    }
    for (const [given, value] of Object.entries(entry)) {
      const key = name === "websites" ? keysOf(panel, name)[0] : given;
      if (stopped()) break;
      const result = await setField(`${panel}--${key}`, value, ask, replace);
      if (result) results.push({ ...result, label: `${i + 1}. ${result.label}` });
    }
  }
  return results;
}

// ---------- 简历 ----------

function resumeBox() {
  const boxes = [...document.querySelectorAll("[data-automation-id=applyFlowAutoFillPage], [data-fkit-id='resumeAttachments--attachments']")];
  return boxes.find((box) => box.querySelector("input[type=file], [data-automation-id=file-upload-item]"));
}

async function uploadResume(ask) {
  const box = resumeBox();
  if (!box) return null;
  const result = { id: "resume", label: "简历" };
  if (box.querySelector("[data-automation-id=file-upload-item]")) return { ...result, state: "same" };
  const file = await ask("/resume", { url: location.origin + location.pathname });
  if (file.error) return { ...result, state: "failed", why: "本机服务没有给出简历" };
  const bytes = Uint8Array.from(atob(file.data), (c) => c.charCodeAt(0));
  const transfer = new DataTransfer();
  transfer.items.add(new File([bytes], file.name, { type: file.type }));
  const input = box.querySelector("input[type=file]");
  input.files = transfer.files;
  input.dispatchEvent(new Event("change", { bubbles: true }));
  // 页面显示「上传成功」才算
  const done = await until(() => resumeBox()?.querySelector("[data-automation-id=file-upload-successful]"), 30000);
  mark(resumeBox() ?? box, done ? "filled" : "failed");
  return { ...result, state: done ? "filled" : "failed", why: done ? "" : "没有等到上传成功" };
}

// ---------- 整页 ----------

async function fillPage(ask, { replace, stopped }) {
  const ids = [...document.querySelectorAll("[data-automation-id^=formField][data-fkit-id]")].map((e) => e.dataset.fkitId);
  const sections = Object.keys(SECTION_TITLES).filter((name) => sectionOf(name));
  const wanted = await ask("/fill", { fields: ids.filter((id) => !/-\d+--/.test(id)), sections });
  if (wanted.error) return wanted;
  const results = [];
  // 国家先填：换国家会让地址那几栏重新出现
  const order = Object.keys(wanted.fields).sort((a, b) => b.startsWith("country--") - a.startsWith("country--"));
  for (const id of order) {
    if (stopped()) break;
    results.push(await setField(id, wanted.fields[id], ask, replace));
  }
  for (const [name, entries] of Object.entries(wanted.sections)) {
    if (!stopped()) results.push(...(await fillSection(name, entries, ask, replace, stopped)));
  }
  if (!stopped()) results.push(await uploadResume(ask));
  return { results: results.filter(Boolean), left: stopped() ? [] : stillEmpty() };
}

// 必填、还空着的，列出来提醒我
function stillEmpty() {
  return [...document.querySelectorAll("[data-automation-id^=formField][data-fkit-id]")]
    .filter((box) => {
      if (!/\*$/.test(clean(box.querySelector("label, legend")?.textContent))) return false;
      const radios = [...box.querySelectorAll("input[type=radio]")];
      if (radios.length) return !radios.some((r) => r.checked);
      const checkbox = box.querySelector("input[type=checkbox]");
      if (checkbox) return !checkbox.checked;
      return current(box) === "";
    })
    .map(labelOf);
}
