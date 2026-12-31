// 页面右边的小面板。只在我点按钮时读和填（Review 页上是存一份内容）；不点「下一页」和「提交」，页面上有密码框时不工作。

(() => {
  const host = document.createElement("div");
  const root = host.attachShadow({ mode: "closed" }); // 和页面的样式互不影响
  root.innerHTML = `
    <style>
      div { position: fixed; right: 12px; top: 40%; z-index: 2147483647; width: 210px; max-height: 50vh; overflow: auto; padding: 10px;
            border-radius: 8px; font: 13px/1.5 system-ui, sans-serif; color: #1a1a1a; background: #fff; border: 1px solid #999; box-shadow: 0 2px 8px #0003; }
      button { width: 100%; padding: 6px; margin-bottom: 6px; font: inherit; cursor: pointer; }
      button[hidden] { display: none; }
      p { margin: 0; white-space: pre-line; }
    </style>
    <div><button id="fill">填这一页</button><button id="replace" hidden></button><button id="record">记住这一页</button><p role="status"></p></div>`;
  const [fill, replace, record] = root.querySelectorAll("button");
  const status = root.querySelector("p");
  const IDLE = "只填空着的，填完请逐项检查。自己补填的，点「记住这一页」，下次遇到同样的题就会自动填。";
  const PASSWORD = "这一页有密码框，插件不工作。";
  const MISSING = "这一页没有我能填的，请自己填。";

  let last = "";
  let busy = false;
  const where = () => location.pathname + document.querySelector(STEP)?.textContent;

  function refresh() {
    if (!host.isConnected) document.body.append(host);
    const locked = hasPassword();
    const page = locked ? PASSWORD : where();
    if (page !== last) {
      opened.clear(); // 换了一页，上一页打开过的列表不算
      status.textContent = locked ? PASSWORD : IDLE;
      replace.hidden = true;
      last = page;
    }
    record.hidden = Boolean(review());
    fill.textContent = review() ? "存一份这份申请" : "填这一页";
    for (const button of [fill, replace, record]) button.disabled = locked || busy;
    noteOpenLists();
  }

  async function ask(path, body) {
    try {
      return await chrome.runtime.sendMessage({ path, body });
    } catch {
      return { error: "插件刚更新过，这个页面要刷新后才能用（没保存的内容会丢，先点页面上的保存）。" };
    }
  }

  const listed = (title, items) => (items.length ? `\n${title}：${items.join("、")}` : "");

  const save = () => ask("/archive", pageContent());

  async function run(replacing) {
    const page = where();
    if (review()) {
      const { error } = await save();
      return error ?? "已存到本机的 local/submitted/。检查没问题后自己提交。";
    }
    const say = (text) => (status.textContent = text);
    const { error, results, left, note } = await fillPage(ask, { replace: replacing, say, stopped: () => hasPassword() || where() !== page });
    if (error) return error;
    if (where() !== page) return "翻页了，已经停下。";
    const of = (state) => results.filter((r) => r.state === state);
    const different = of("different");
    replace.hidden = !different.length;
    replace.textContent = `换成资料里的（${different.length} 处）`;
    if (results.length) {
      ask("/report", { host: location.hostname, step: clean(document.querySelector(STEP)?.textContent), results: results.map(({ id, state, why, seen }) => ({ id, state, why, seen })) });
    }
    if (results.length) save();
    return (results.length ? `填好 ${of("filled").length} 处，本来就对 ${of("same").length} 处。` : MISSING)
      + listed("请核对", of("check").map((r) => `${r.label}（${r.from}）`))
      + listed("和资料不一样，没动", different.map((r) => r.label))
      + listed("没填上", of("failed").map((r) => `${r.label}（${r.why}）`))
      + listed("还要你填", left.filter((label) => !of("failed").some((r) => r.label.replace(/^\d+\. /, "") === label)))
      + (note ? `\n${note}。` : "");
  }

  function onClick(button, waiting, work) {
    button.addEventListener("click", async (event) => {
      if (!event.isTrusted || busy || hasPassword()) return; // 只认我自己点的
      busy = true;
      status.textContent = waiting;
      refresh();
      let answer;
      try {
        answer = await work();
      } catch {
        answer = "出错了，已经停下。填好的内容还在，请检查后继续自己填。";
      }
      busy = false;
      last = hasPassword() ? PASSWORD : where();
      refresh();
      status.textContent = answer;
    });
  }

  onClick(fill, "正在填……", () => run(false));
  onClick(replace, "正在改……", () => run(true));
  onClick(record, "正在记……", async () => {
    host.remove(); // 面板不算页面的一部分
    const page = readPage();
    document.body.append(host);
    const { error, kept, skipped } = await ask("/remember", { url: location.origin + location.pathname, questions: answersOnPage() });
    if (error) return error;
    ask("/record", page); // 页面结构另外存，里面没有我填的内容
    save();
    return (kept ? `记住了 ${kept} 题，只存在本机。下次会自动填，标成橙色让你核对。` : "这一页没有要记的题。") + listed("没有记", skipped);
  });

  let timer;
  new MutationObserver(() => {
    clearTimeout(timer);
    timer = setTimeout(refresh, 200);
  }).observe(document.documentElement, { childList: true, subtree: true });
  refresh();
})();
