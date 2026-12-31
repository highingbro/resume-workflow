// 口令只存在本机浏览器的插件存储里，不同步到账号。
const status = document.getElementById("status");

document.getElementById("save").addEventListener("click", async () => {
  const token = document.getElementById("token").value.trim();
  if (token) await chrome.storage.local.set({ token });
  status.textContent = "正在连接……";
  const answer = await chrome.runtime.sendMessage({ path: "/hello" });
  status.textContent = answer.error ?? "连上了，可以关掉这一页。";
});
