import RFB from "/novnc/core/rfb.js";

const $ = (id) => document.getElementById(id);
const vmid = new URLSearchParams(location.search).get("vmid");
let rfb = null;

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
  setStatus("接続中…");
  const response = await fetch(`/api/vms/${vmid}/console`, { method: "POST" });
  if (!response.ok) {
    const messages = { 401: "ログインが必要です。", 404: "仮想マシンが見つかりません。", 409: "仮想マシンが起動していません。" };
    return disconnected(messages[response.status] || "接続できませんでした。");
  }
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

if (/^\d+$/.test(vmid || "")) {
  $("title").textContent = `コンソール（${vmid}）`;
  document.title = `コンソール（${vmid}）`;
  connect();
} else {
  disconnected("仮想マシンの指定が正しくありません。");
  $("reconnect").hidden = true;
}
