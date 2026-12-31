// 把本机服务给的值填进当前页（设计文档 §20）。基本资料马上填；公司自己出的问题要等服务找答案、写草稿，来一个填一个。
//
// - 只填空着的。已经有内容、和资料不一样的不动，标成橙色，由我点「换成资料里的」才改。
// - 每填一项都读回来核对，对上了才算填好。
// - 拿不准的（推断的、相似问题的回答、草稿）填了也标成橙色，提醒我核对。
// - 只点三种东西：下拉框和它的选项、单选和勾选、增加一段经历的「Add」。从不碰页面底部的按钮，也从不替我勾「同意条款」。

const GREEN = "#188038";
const ORANGE = "#e37400";
const TEXT = "input[type=text], input[type=url], input:not([type]), textarea";
const SECTION_TITLES = { workExperience: /work.?experience/i, education: /education/i, websites: /website/i };

const sleep = (ms) => new Promise((done) => setTimeout(done, ms));
const compact = (text) => clean(text).toLowerCase().replace(/^https?:\/\/(www\.)?|^www\./, "").replace(/[^\p{L}\p{N}+#]+/gu, "");
const same = (a, b) => compact(a) === compact(b);
const formFields = () => [...document.querySelectorAll("[data-automation-id^=formField][data-fkit-id]")];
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
  const color = { filled: GREEN, same: GREEN, check: ORANGE, different: ORANGE, failed: ORANGE }[state];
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

// 一组单选，或者两个以上的勾选框。单独一个勾选框多半是「我同意」，不算
function group(box) {
  const inputs = [...box.querySelectorAll("input[type=radio], input[type=checkbox]")];
  return inputs.length > 1 || inputs[0]?.type === "radio" ? inputs : [];
}
const textBy = (input) => clean((document.querySelector(`label[for="${CSS.escape(input.id)}"]`) ?? input.closest("label"))?.textContent);

async function choose(box, value, ask) {
  const inputs = group(box());
  const wanted = await matching(value, inputs.map(textBy), ask);
  if (wanted === null) throw new Failed("选项里没有", inputs.map(textBy));
  inputs.find((input) => textBy(input) === wanted).click();
  if (!(await until(() => group(box()).some((input) => input.checked && textBy(input) === wanted), 1500))) throw new Failed("选了没有反应");
}

const pills = (box) => [...box.querySelectorAll("[data-automation-id=selectedItem]")].map((p) => clean(p.textContent));

async function matching(value, options, ask) {
  const answer = await ask("/match", { value, options });
  if (answer.error) throw new Failed("本机服务断开了");
  return answer.option;
}

const datePart = (box, part) => box.querySelector(`[data-automation-id=dateSection${part}-input]`);
const DATE_PARTS = { 1: ["Year"], 2: ["Month", "Year"], 3: ["Month", "Day", "Year"] };

async function writeDate(box, value) {
  const parts = DATE_PARTS[value.length];
  if (!parts.every((part) => datePart(box(), part))) throw new Failed("日期的格数对不上");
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
    return DATE_PARTS[3].map((part) => datePart(box, part)).filter(Boolean).map((input) => input.value).filter(Boolean).join(" ");
  }
  if (box.querySelector("[data-uxi-widget-type=selectinput]")) return pills(box).join(" | ");
  const button = box.querySelector("button[aria-haspopup=listbox]");
  if (button) return filled(button) ? clean(button.textContent) : "";
  if (group(box).length) return group(box).filter((input) => input.checked).map(textBy).join(" | ");
  const text = box.querySelector(TEXT);
  return text ? text.value : null;
}

async function agrees(box, now, value, ask) {
  if (Array.isArray(value)) return now.split(" ").map(Number).join() === value.map(Number).join();
  if (group(box).length || box.querySelector("button[aria-haspopup=listbox], [data-uxi-widget-type=selectinput]")) return (await matching(value, [now], ask)) !== null;
  return same(now, value);
}

async function write(box, value, ask) {
  if (Array.isArray(value)) await writeDate(box, value);
  else if (group(box()).length) await choose(box, value, ask);
  else if (box().querySelector("button[aria-haspopup=listbox]")) await pick(box, value, ask);
  else if (box().querySelector("[data-uxi-widget-type=selectinput]")) {
    if (pills(box()).length) throw new Failed("已经选了别的，要自己先删掉");
    await search(box, value, ask);
  } else await writeText(() => box().querySelector(TEXT), value);
}

// 选项里没有第一个，就按我定好的顺序试备选的。别的原因没填上的不试
async function writeFirst(box, values, ask) {
  let problem;
  for (const value of values) {
    try {
      await write(box, value, ask);
      return value;
    } catch (error) {
      if (!(error instanceof Failed) || !["选项里没有", "没有搜到"].includes(error.message)) throw error;
      problem ??= error;
    }
  }
  throw problem;
}

async function agreesAny(box, now, values, ask) {
  for (const value of values) if (await agrees(box, now, value, ask)) return true;
  return false;
}

// 填一项，返回 filled（刚填好）、check（填了，要我核对）、same（本来就对）、different（和资料不一样，没动）、failed
async function setField(id, wanted, ask, replace) {
  const { value, check, from, instead = [] } = wanted?.value === undefined ? { value: wanted } : wanted;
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
      else if (now && (await agreesAny(box(), now, [value, ...instead], ask))) outcome = check ? { state: "check", from } : { state: "same" };
      // 草稿和推断的答案，我改过就是我的了，不算「和资料不一样」
      else if (now && check) outcome = { state: "same" };
      else if (now && !replace) outcome = { state: "different" };
      else {
        const used = await writeFirst(box, [value, ...instead], ask);
        outcome = check || used !== value ? { state: "check", from: used === value ? from : `没有 ${value}，选了 ${used}` } : { state: "filled" };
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
    const { instead = {}, ...values } = entry; // instead：选项里没有时换着试的
    for (const [given, value] of Object.entries(values)) {
      const key = name === "websites" ? keysOf(panel, name)[0] : given;
      if (stopped()) break;
      const result = await setField(`${panel}--${key}`, instead[key]?.length ? { value, instead: instead[key] } : value, ask, replace);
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

// 不是问题的字段：基本资料由 /fill 按编号给，条款要我自己看过再勾
const NOT_A_QUESTION = /^(country|name|address|phoneNumber|emailAddress|skills|resumeAttachments|socialNetworkAccounts|websites|termsAndConditions)--|-\d+--/;

function kindOf(box) {
  if (box.querySelector("[data-automation-id=dateInputWrapper]")) return "date";
  if (group(box).length) return group(box)[0].type;
  if (box.querySelector("button[aria-haspopup=listbox], [data-uxi-widget-type=selectinput]")) return "select";
  if (box.querySelector("input[type=checkbox], input[type=file]")) return null;
  if (box.querySelector("textarea")) return "textarea";
  return box.querySelector(TEXT) ? "text" : null;
}

function questionsOnPage() {
  return formFields()
    .filter((box) => !NOT_A_QUESTION.test(box.dataset.fkitId) && !box.dataset.fkitId.endsWith("--null") && kindOf(box))
    .map((box) => ({
      id: box.dataset.fkitId,
      label: clean(box.querySelector("legend, label")?.textContent).slice(0, 2000),
      kind: kindOf(box),
      options: group(box).map(textBy),
      limit: Number(box.querySelector(TEXT)?.getAttribute("maxlength")) || null,
    }));
}

// 「记住这一页」：我填好的题目和回答。基本资料、工作经历和「我同意」这类勾选框不在里面
function answersOnPage() {
  return questionsOnPage().map((question) => ({ ...question, value: current(field(question.id)) ?? "" })).filter((question) => question.kind !== "date");
}

// 答案一个一个来，来一个填一个。写草稿可能要一两分钟
async function fillAnswers(key, ask, { replace, stopped, say }) {
  const results = [];
  const tried = new Set();
  const start = Date.now();
  while (!stopped()) {
    const { error, fields = {}, note, done } = await ask("/more", { key });
    if (error) return { results, note: "本机服务断开了，剩下的请自己填" };
    for (const [id, wanted] of Object.entries(fields)) {
      if (tried.has(id) || stopped()) continue;
      tried.add(id);
      results.push(await setField(id, wanted, ask, replace));
    }
    if (done) return { results, note };
    const seconds = Math.round((Date.now() - start) / 1000);
    if (seconds > 300) return { results, note: "等得太久，不等了" };
    say(`正在找答案、写草稿……${seconds} 秒。可以先检查已经填好的。`);
    await sleep(1000);
  }
  return { results };
}

// ---------- 存档 ----------

const review = () => document.querySelector("[data-automation-id=applyFlowReviewPage]");

function pageContent() {
  const title = clean(document.querySelector("[data-automation-id=jobTitleHeading]")?.textContent);
  const step = clean(document.querySelector(STEP)?.textContent);
  const items = review()
    ? review().innerText.split("\n").map((line) => ["", line.trim()]).filter(([, line]) => line)
    : formFields().filter((box) => !box.dataset.fkitId.endsWith("--null") && current(box) !== null)
        .map((box) => [clean(box.querySelector("legend, label")?.textContent), current(box)]);
  return { url: location.origin + location.pathname, title, step, items };
}

async function fillPage(ask, { replace, stopped, say }) {
  const ids = formFields().map((e) => e.dataset.fkitId);
  const sections = Object.keys(SECTION_TITLES).filter((name) => sectionOf(name));
  const asking = questionsOnPage();
  const wanted = await ask("/fill", { url: location.origin + location.pathname, fields: ids.filter((id) => !/-\d+--/.test(id)), sections, questions: asking });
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
  let note = "";
  if (wanted.more && !stopped()) {
    const answered = await fillAnswers(wanted.more, ask, { replace, stopped, say });
    results.push(...answered.results);
    note = answered.note;
  }
  return { results: results.filter(Boolean), left: stopped() ? [] : stillEmpty(), note };
}

// 必填、还空着的，列出来提醒我
function stillEmpty() {
  return formFields()
    .filter((box) => {
      if (!/\*$/.test(clean(box.querySelector("label, legend")?.textContent))) return false;
      if (group(box).length) return current(box) === "";
      const checkbox = box.querySelector("input[type=checkbox]");
      if (checkbox) return !checkbox.checked;
      return current(box) === "";
    })
    .map(labelOf);
}
