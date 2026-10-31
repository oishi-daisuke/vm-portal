const $ = (id) => document.getElementById(id);

const STATUS_LABELS = { running: "稼働中", stopped: "停止", paused: "一時停止", unknown: "不明" };
const POWER_ACTIONS = [
  { action: "start", label: "起動", when: ["stopped", "paused"] },
  { action: "shutdown", label: "シャットダウン", when: ["running"] },
  { action: "reboot", label: "再起動", when: ["running"] },
  { action: "stop", label: "強制停止", when: ["running", "paused"], danger: true, confirm: "強制停止します。保存していないデータは失われます。" },
  { action: "reset", label: "リセット", when: ["running"], danger: true, confirm: "リセットします。保存していないデータは失われます。" },
];

let capabilities = [];

async function api(path, options = {}) {
  const init = { method: options.method || "GET", headers: {} };
  if (options.body) {
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(options.body);
  }
  return fetch(path, init);
}

function showMessage(text) {
  $("message").textContent = text;
  $("message").hidden = !text;
}

function showLogin() {
  $("login").hidden = false;
  $("vms").hidden = true;
  $("account").hidden = true;
}

function actionButton(vm, spec) {
  const button = document.createElement("button");
  button.type = "button";
  button.textContent = spec.label;
  button.disabled = !spec.when.includes(vm.status);
  if (spec.danger) button.className = "danger";
  button.addEventListener("click", async () => {
    if (spec.confirm && !confirm(`${vm.name || vm.vmid}: ${spec.confirm}`)) return;
    const response = await api(`/api/vms/${vm.vmid}/power`, { method: "POST", body: { action: spec.action } });
    if (response.status === 401) return showLogin();
    showMessage(response.ok ? `${vm.vmid}: ${spec.label}を受け付けました。` : `${vm.vmid}: ${spec.label}に失敗しました。`);
    setTimeout(loadVms, 2000);
  });
  return button;
}

function vmRow(vm) {
  const row = document.createElement("tr");
  row.dataset.vmid = vm.vmid;

  const id = row.insertCell();
  id.className = "vm-id";
  id.textContent = vm.vmid;
  row.insertCell().textContent = vm.name;

  const status = row.insertCell();
  status.textContent = STATUS_LABELS[vm.status] || STATUS_LABELS.unknown;
  status.className = `status-${vm.status}`;

  const actions = document.createElement("div");
  actions.className = "actions";
  if (capabilities.includes("vm.power")) {
    POWER_ACTIONS.forEach((spec) => actions.append(actionButton(vm, spec)));
  }
  if (capabilities.includes("vm.console") && vm.status === "running") {
    const link = document.createElement("button");
    link.type = "button";
    link.textContent = "コンソール";
    link.addEventListener("click", () => window.open(`/console.html?vmid=${vm.vmid}`, `console-${vm.vmid}`));
    actions.append(link);
  }
  row.insertCell().append(actions);
  return row;
}

async function loadVms() {
  const response = await api("/api/vms");
  if (response.status === 401) return showLogin();
  if (!response.ok) return showMessage("仮想マシンの一覧を取得できませんでした。");
  const vms = await response.json();
  $("vm-rows").replaceChildren(...vms.map(vmRow));
  $("vm-table").hidden = vms.length === 0;
  $("empty").hidden = vms.length !== 0;
}

async function showPortal(me) {
  capabilities = me.capabilities;
  $("who").textContent = me.tenant ? `${me.username}（${me.tenant}）` : me.username;
  $("login").hidden = true;
  $("account").hidden = false;
  $("vms").hidden = false;
  showMessage("");
  await loadVms();
}

async function start() {
  const response = await api("/api/me");
  if (response.ok) return showPortal(await response.json());
  showLogin();
}

$("login").addEventListener("submit", async (event) => {
  event.preventDefault();
  $("login-error").hidden = true;
  const response = await api("/api/login", {
    method: "POST",
    body: { username: $("username").value, password: $("password").value },
  });
  $("password").value = "";
  if (!response.ok) {
    $("login-error").textContent = "ログインできませんでした。ユーザー名とパスワードを確認してください。";
    $("login-error").hidden = false;
    return;
  }
  await start();
});

$("logout").addEventListener("click", async () => {
  await api("/api/logout", { method: "POST" });
  showLogin();
});

$("refresh").addEventListener("click", () => {
  showMessage("");
  loadVms();
});

start();
