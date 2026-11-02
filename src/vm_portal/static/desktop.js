import RFB from "/novnc/core/rfb.js";

const $ = (id) => document.getElementById(id);
const START_RETRY_MS = 3000;
const START_WAIT_MS = 180000;
// 切断の後に接続し直す間隔と期間。ノードの切り替えと VM の再起動を待てる長さにする
const RETRY_DELAYS_MS = [1000, 2000, 4000, 8000, 15000, 30000];
const RETRY_WINDOW_MS = 300000;
// これより短い接続の切断は同じ障害として数える。監査ログを増やし続けないため
const STABLE_MS = 60000;
// 応答や接続が返らないまま止まらないようにする。打ち切っても再試行に戻る
const REQUEST_MS = 60000;
const CONNECT_MS = 60000;
const STOPPED = "デスクトップが動いていません。「再接続」で起動を依頼します。";
const RECONNECTING = "接続し直しています…";
const FAILED = "接続できませんでした。";
let rfb = null;
let startedWaiting = 0;
// 起動を依頼するのは、ページを開いたときと「再接続」を押したときの最初の要求だけ。
// 止められた VM を、開いたままのタブが起動しないようにする
let mayStart = true;
let retryStarted = 0;
let retries = 0;
let connectedAt = 0;
let socketOpen = false;
let timer = null;
let attempt = 0;
let leaving = false;
// 諦めた後は、利用者が押すまで要求しない
let finished = false;

function setStatus(text) {
  $("console-status").textContent = text;
}

function post(url) {
  return fetch(url, { method: "POST", signal: AbortSignal.timeout(REQUEST_MS) });
}

function disconnected(text) {
  finished = true;
  retryStarted = 0;
  retries = 0;
  startedWaiting = 0;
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
  clearTimeout(timer);
  timer = setTimeout(connect, RETRY_DELAYS_MS[Math.min(retries++, RETRY_DELAYS_MS.length - 1)]);
}

function waitForStart() {
  // VM の起動を待つ。ポータルが起動を依頼している
  startedWaiting = startedWaiting || Date.now();
  if (Date.now() - startedWaiting > START_WAIT_MS) {
    return disconnected("起動に時間がかかっています。もう一度お試しください。");
  }
  setStatus("デスクトップを起動しています…");
  timer = setTimeout(connect, START_RETRY_MS);
}

function openConsole(path) {
  const current = new RFB($("screen"), `wss://${location.host}${path}`, { wsProtocols: ["binary"] });
  rfb = current;
  socketOpen = true;
  const limit = setTimeout(() => current.disconnect(), CONNECT_MS);
  current.scaleViewport = true;
  current.addEventListener("connect", () => {
    clearTimeout(limit);
    connectedAt = Date.now();
    setStatus("接続しました");
    $("cad").disabled = false;
    current.focus();
  });
  current.addEventListener("disconnect", () => {
    clearTimeout(limit);
    const stable = connectedAt && Date.now() - connectedAt >= STABLE_MS;
    socketOpen = false;
    connectedAt = 0;
    $("cad").disabled = true;
    if (leaving) {
      return;
    }
    if (stable) {
      retryStarted = 0;
      retries = 0;
    }
    retry("切断されました。接続し直しています…", "切断されました");
  });
}

async function connect() {
  if (leaving) {
    return;
  }
  finished = false;
  $("reconnect").hidden = true;
  const mine = ++attempt;
  const start = mayStart;
  mayStart = false;
  let response, path;
  try {
    response = await post(`/api/desktop/console${start ? "" : "?start=false"}`);
    if (response.status === 201) {
      ({ path } = await response.json());
    }
  } catch {
    if (mine === attempt) {
      retry(RECONNECTING, FAILED);
    }
    return;
  }
  // ログアウトを始めたら、結果を使わない
  if (mine !== attempt) {
    return;
  }
  if (response.status === 401) {
    location.replace("/");
    return;
  }
  if (response.status === 202 || (response.status === 409 && startedWaiting)) {
    return waitForStart();
  }
  if (response.status === 409) {
    return retry(STOPPED, STOPPED);
  }
  if (response.status === 429 || response.status >= 500) {
    return retry(RECONNECTING, FAILED);
  }
  if (response.status !== 201) {
    const messages = { 404: "利用できるデスクトップがありません。管理者に連絡してください。" };
    return disconnected(messages[response.status] || FAILED);
  }
  startedWaiting = 0;
  setStatus("接続中…");
  openConsole(path);
}

$("cad").addEventListener("click", () => rfb && rfb.sendCtrlAltDel());
$("reconnect").addEventListener("click", () => {
  clearTimeout(timer);
  mayStart = true;
  retryStarted = 0;
  retries = 0;
  startedWaiting = 0;
  connect();
});
$("logout").addEventListener("click", async () => {
  leaving = true;
  attempt++;
  clearTimeout(timer);
  $("logout").disabled = true;
  let response = null;
  try {
    response = await post("/api/logout");
  } catch {
    // 下で失敗として扱う
  }
  // 401 はすでにログアウトしている
  if (response && (response.ok || response.status === 401)) {
    location.replace("/");
    return;
  }
  leaving = false;
  $("logout").disabled = false;
  if (!socketOpen && !finished) {
    retry(RECONNECTING, FAILED);
  }
  setStatus("ログアウトできませんでした。もう一度お試しください。");
});

connect();
