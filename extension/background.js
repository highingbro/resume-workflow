// 代替页面向本机服务发请求（设计文档 §20）。
// Chrome 不让网页里的脚本访问本机地址，插件后台可以；口令也只有后台和设置页读得到，页面和 content.js 都接触不到。

const SERVICE = "http://127.0.0.1:8765";
const PATHS = ["/hello", "/fill", "/more", "/match", "/resume", "/archive", "/remember", "/record", "/report"];

chrome.storage.local.setAccessLevel({ accessLevel: "TRUSTED_CONTEXTS" });
chrome.action.onClicked.addListener(() => chrome.runtime.openOptionsPage());
chrome.runtime.onInstalled.addListener(({ reason }) => {
  if (reason === "install") chrome.runtime.openOptionsPage();
});

async function ask(path, body) {
  const { token } = await chrome.storage.local.get("token");
  if (!token) return { error: "还没有口令：点浏览器右上角的插件图标，把口令贴进去" };
  let response;
  try {
    response = await fetch(SERVICE + path, {
      method: "POST",
      headers: { "Content-Type": "application/json", Authorization: `Bearer ${token}` },
      body: JSON.stringify(body),
    });
  } catch {
    return { error: "连不上本机服务：先运行 python -m workflow.assist" };
  }
  if (response.status === 403) return { error: "口令不对：重新贴一次 local/assist/token.txt 里的内容" };
  if (!response.ok) return { error: `本机服务没有接受（${response.status}）` };
  return response.json();
}

chrome.runtime.onMessage.addListener((message, sender, reply) => {
  if (sender.id !== chrome.runtime.id || !PATHS.includes(message.path)) return false;
  ask(message.path, message.body ?? {}).then(reply);
  return true; // 晚一点再回复
});
