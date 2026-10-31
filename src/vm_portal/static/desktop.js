import RFB from "/novnc/core/rfb.js";

const $ = (id) => document.getElementById(id);
const START_RETRY_MS = 3000;
const START_WAIT_MS = 180000;
let rfb = null;
let startedWaiting = 0;

function setStatus(text) {
  $("console-status").textContent = text;
}

function disconnected(text) {
  setStatus(text);
  $("cad").disabled = true;
  $("reconnect").hidden = false;
}

async function connect() {
  $("reconnect").hidden = true;
  const response = await fetch("/api/desktop/console", { method: "POST" });
  if (response.status === 401) {
    location.replace("/");
    return;
  }
  if (response.status === 202) {
    // VM の起動を待つ。ポータルが起動を依頼している
    startedWaiting = startedWaiting || Date.now();
    if (Date.now() - startedWaiting > START_WAIT_MS) {
      startedWaiting = 0;
      return disconnected("起動に時間がかかっています。もう一度お試しください。");
    }
    setStatus("デスクトップを起動しています…");
    setTimeout(connect, START_RETRY_MS);
    return;
  }
  startedWaiting = 0;
  if (!response.ok) {
    const messages = { 404: "利用できるデスクトップがありません。管理者に連絡してください。" };
    return disconnected(messages[response.status] || "接続できませんでした。");
  }
  setStatus("接続中…");
  const { path } = await response.json();
  rfb = new RFB($("screen"), `wss://${location.host}${path}`, { wsProtocols: ["binary"] });
  rfb.scaleViewport = true;
  rfb.addEventListener("connect", () => {
    setStatus("接続しました");
    $("cad").disabled = false;
    rfb.focus();
  });
  rfb.addEventListener("disconnect", () => disconnected("切断されました"));
}

$("cad").addEventListener("click", () => rfb && rfb.sendCtrlAltDel());
$("reconnect").addEventListener("click", connect);
$("logout").addEventListener("click", async () => {
  await fetch("/api/logout", { method: "POST" });
  location.replace("/");
});

connect();
