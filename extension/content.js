// 页面右边的小面板。只在我点按钮时读页面；不点「下一页」和「提交」，页面上有密码框时不工作。

(() => {
  const host = document.createElement("div");
  const root = host.attachShadow({ mode: "closed" }); // 和页面的样式互不影响
  root.innerHTML = `
    <style>
      div { position: fixed; right: 12px; top: 40%; z-index: 2147483647; width: 190px; padding: 10px; border-radius: 8px;
            font: 13px/1.5 system-ui, sans-serif; color: #1a1a1a; background: #fff; border: 1px solid #999; box-shadow: 0 2px 8px #0003; }
      button { width: 100%; padding: 6px; font: inherit; cursor: pointer; }
      p { margin: 6px 0 0; }
    </style>
    <div><button>记录这一页</button><p role="status"></p></div>`;
  const button = root.querySelector("button");
  const status = root.querySelector("p");
  const IDLE = "填完这一页、点下一页之前，点一下。只记字段结构，不记内容。";
  const PASSWORD = "这一页有密码框，插件不工作。";

  let last = "";
  function refresh() {
    if (!host.isConnected) document.body.append(host);
    const locked = hasPassword();
    const page = locked ? PASSWORD : location.pathname + document.querySelector(STEP)?.textContent;
    if (page !== last) {
      opened.clear(); // 换了一页，上一页打开过的列表不算
      status.textContent = locked ? PASSWORD : IDLE;
      button.disabled = locked;
      last = page;
    }
    noteOpenLists();
  }

  button.addEventListener("click", async (event) => {
    if (!event.isTrusted || hasPassword()) return; // 只认我自己点的
    host.remove(); // 面板不算页面的一部分
    const page = readPage();
    document.body.append(host);
    status.textContent = "正在记录……";
    let answer;
    try {
      answer = await chrome.runtime.sendMessage({ path: "/record", body: page });
    } catch {
      answer = { error: "插件刚更新过，这个页面要刷新后才能用（没保存的内容会丢，先点页面上的保存）。" };
    }
    status.textContent = answer.error ?? `已记录：${page.step || "这一页"}，${page.controls} 个控件，${page.lists.length} 个下拉列表。`;
  });

  let timer;
  new MutationObserver(() => {
    clearTimeout(timer);
    timer = setTimeout(refresh, 200);
  }).observe(document.documentElement, { childList: true, subtree: true });
  refresh();
})();
