import RFB from "/novnc/core/rfb.js";

const $ = (id) => document.getElementById(id);
const START_RETRY_MS = 3000;
const START_WAIT_MS = 180000;
// 切断の後に接続し直す間隔と期間。ノードの切り替えと VM の再起動を待てる長さにする
const RETRY_DELAYS_MS = [1000, 2000, 4000, 8000, 15000, 30000];
const RETRY_WINDOW_MS = 300000;
// これより短い接続の切断は同じ障害として数える。監査ログを増やし続けないため
const STABLE_MS = 60000;
const STOPPED = "デスクトップが停止しています。「再接続」で起動します。";
const FAILED = "接続できませんでした。";
let rfb = null;
let startedWaiting = 0;
// 起動を依頼するのは、ページを開いたときと「再接続」を押したときだけ。接続に成功したら依頼しない
let mayStart = true;
let retryStarted = 0;
let retries = 0;
let connectedAt = 0;
let timer = null;
let leaving = false;

function setStatus(text) {
  $("console-status").textContent = text;
}

function disconnected(text) {
  retryStarted = 0;
  retries = 0;
  setStatus(text);
  $("cad").disabled = true;
  $("reconnect").hidden = false;
}

function retry(waiting, finished) {
  retryStarted = retryStarted || Date.now();
  if (Date.now() - retryStarted >= RETRY_WINDOW_MS) {
    return disconnected(finished);
  }
  setStatus(waiting);
  $("cad").disabled = true;
  $("reconnect").hidden = false;
  timer = setTimeout(connect, RETRY_DELAYS_MS[Math.min(retries++, RETRY_DELAYS_MS.length - 1)]);
}

function openConsole(path) {
  const current = new RFB($("screen"), `wss://${location.host}${path}`, { wsProtocols: ["binary"] });
  rfb = current;
  current.scaleViewport = true;
  current.addEventListener("connect", () => {
    connectedAt = Date.now();
    mayStart = false;
    setStatus("接続しました");
    $("cad").disabled = false;
    current.focus();
  });
  current.addEventListener("disconnect", () => {
    if (leaving) {
      return;
    }
    if (connectedAt && Date.now() - connectedAt >= STABLE_MS) {
      retryStarted = 0;
      retries = 0;
    }
    connectedAt = 0;
    retry("切断されました。接続し直しています…", "切断されました");
  });
}

async function connect() {
  $("reconnect").hidden = true;
  let response, path;
  try {
    response = await fetch(`/api/desktop/console${mayStart ? "" : "?start=false"}`, { method: "POST" });
    if (response.ok && response.status !== 202) {
      ({ path } = await response.json());
    }
  } catch {
    if (!leaving) {
      retry("接続し直しています…", FAILED);
    }
    return;
  }
  if (leaving) {
    return;
  }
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
    timer = setTimeout(connect, START_RETRY_MS);
    return;
  }
  startedWaiting = 0;
  if (response.status === 409) {
    return retry(STOPPED, STOPPED);
  }
  if (response.status === 429 || response.status >= 500) {
    return retry("接続し直しています…", FAILED);
  }
  if (!response.ok) {
    const messages = { 404: "利用できるデスクトップがありません。管理者に連絡してください。" };
    return disconnected(messages[response.status] || FAILED);
  }
  setStatus("接続中…");
  openConsole(path);
}

$("cad").addEventListener("click", () => rfb && rfb.sendCtrlAltDel());
$("reconnect").addEventListener("click", () => {
  clearTimeout(timer);
  mayStart = true;
  retryStarted = 0;
  retries = 0;
  connect();
});
$("logout").addEventListener("click", async () => {
  leaving = true;
  clearTimeout(timer);
  try {
    await fetch("/api/logout", { method: "POST" });
  } catch {
    leaving = false;
    setStatus("ログアウトできませんでした。もう一度お試しください。");
    $("reconnect").hidden = Boolean(connectedAt);
    return;
  }
  location.replace("/");
});

connect();
