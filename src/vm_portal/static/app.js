import { initProtection, protectButton, updateProtection } from "/protection.js";

const $ = (id) => document.getElementById(id);

const STATUS_LABELS = { running: "稼働中", stopped: "停止", paused: "一時停止", unknown: "不明", creating: "作成中", deleting: "削除中", restoring: "リストア中", restore_failed: "復旧待ち" };
const CREATE_ERRORS = {
  vmid_in_use: "この VM ID はすでに使われています。",
  invalid_request: "入力内容を確認してください。",
  not_configured: "作成の設定が完了していません。管理者に連絡してください。",
};
const DELETE_ERRORS = {
  not_deletable: "この仮想マシンは削除できません。",
  must_be_stopped: "停止してから削除してください。",
  busy: "別の処理を実行中です。終わってから削除してください。",
  needs_admin: "確認が必要なディスクがあるため削除できません。管理者に連絡してください。",
  backups_forbidden: "バックアップがあるため削除できません。バックアップを管理できる利用者に依頼してください。",
};
const POWER_ACTIONS = [
  { action: "start", label: "起動", when: ["stopped", "paused"] },
  { action: "shutdown", label: "シャットダウン", when: ["running"] },
  { action: "reboot", label: "再起動", when: ["running"] },
  { action: "stop", label: "強制停止", when: ["running", "paused"], danger: true, confirm: "強制停止します。保存していないデータは失われます。" },
  { action: "reset", label: "リセット", when: ["running"], danger: true, confirm: "リセットします。保存していないデータは失われます。" },
];

let capabilities = [];
let refreshTimer = null;
let limits = null;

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
  $("affinity").hidden = true;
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

function rangeText() {
  return limits.vmid_min === null ? "未設定" : `${limits.vmid_min}〜${limits.vmid_max}`;
}

function remaining(item) {
  return Math.max(item.limit - item.used, 0);
}

function renderLimits() {
  $("limits").hidden = !limits;
  if (!limits) return;
  const items = [
    ["VM ID の範囲", rangeText()],
    ["VM 数", `${limits.vms.used} / ${limits.vms.limit} 台`],
    ["メモリ", `${limits.memory_mb.used} / ${limits.memory_mb.limit} MB`],
    ["ディスク", `${limits.disk_gb.used} / ${limits.disk_gb.limit} GB`],
  ];
  $("limits").replaceChildren(...items.map(([label, value]) => {
    const item = document.createElement("div");
    const term = document.createElement("dt");
    const detail = document.createElement("dd");
    term.textContent = label;
    detail.textContent = value;
    item.append(term, detail);
    return item;
  }));
}

// サーバーは上限超過だけを返すため、最新の使用量と比べて、どの上限かを示す
function quotaMessage(body) {
  const diskGb = body.disks.reduce((total, disk) => total + disk.size_gb, 0);
  const problems = [];
  if (limits.vms.used + 1 > limits.vms.limit) {
    problems.push(`VM 数の上限に達しています（上限 ${limits.vms.limit} 台、使用中 ${limits.vms.used} 台）。`);
  }
  if (limits.memory_mb.used + body.memory_mb > limits.memory_mb.limit) {
    problems.push(`メモリの上限を超えます（上限 ${limits.memory_mb.limit} MB、使用中 ${limits.memory_mb.used} MB、今回の指定 ${body.memory_mb} MB）。`);
  }
  if (limits.disk_gb.used + diskGb > limits.disk_gb.limit) {
    problems.push(`ディスクの上限を超えます（上限 ${limits.disk_gb.limit} GB、使用中 ${limits.disk_gb.used} GB、今回の指定 ${diskGb} GB）。`);
  }
  return problems.join(" ") || "利用できる上限を超えています。";
}

async function createErrorMessage(code, body) {
  if (code === "vmid_out_of_range" || code === "quota_exceeded") {
    await refreshAccount();
    if (limits && code === "vmid_out_of_range") return `この VM ID は利用できません。利用できる範囲は ${rangeText()} です。`;
    if (limits) return quotaMessage(body);
  }
  return CREATE_ERRORS[code] || "作成に失敗しました。";
}

function deleteButton(vm) {
  const button = document.createElement("button");
  button.type = "button";
  button.textContent = "削除";
  button.className = "danger";
  button.disabled = vm.status !== "stopped";
  button.addEventListener("click", async () => {
    if (!confirm(`${vm.name || vm.vmid}: 仮想マシンとディスクを削除します。元に戻せません。`)) return;
    let response = await api(`/api/vms/${vm.vmid}`, { method: "DELETE" });
    let error = response.ok ? {} : await response.json().catch(() => ({}));
    if (error.error === "has_backups") {
      if (!confirm(`${vm.name || vm.vmid}: バックアップも一緒に削除します。元に戻せません。`)) return;
      response = await api(`/api/vms/${vm.vmid}?delete_backups=true`, { method: "DELETE" });
      error = response.ok ? {} : await response.json().catch(() => ({}));
    }
    if (response.status === 401) return showLogin();
    showMessage(response.ok ? `${vm.vmid}: 削除を受け付けました。` : `${vm.vmid}: ${DELETE_ERRORS[error.error] || "削除に失敗しました。"}`);
    loadVms();
  });
  return button;
}

function fillSelect(select, items) {
  select.replaceChildren(...items.map((item) => {
    const option = document.createElement("option");
    option.value = item.id;
    option.textContent = item.name;
    return option;
  }));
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
  if (["creating", "deleting", "restoring", "restore_failed"].includes(vm.status)) {
    row.insertCell().append(actions);
    return row;
  }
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
  if (vm.protectable) actions.append(protectButton(vm));
  if (capabilities.includes("vm.delete")) actions.append(deleteButton(vm));
  row.insertCell().append(actions);
  return row;
}

function applyAccount(me) {
  capabilities = me.capabilities;
  limits = me.limits || null;
  $("who").textContent = me.tenant ? `${me.username}（${me.tenant}）` : me.username;
  $("create").hidden = !capabilities.includes("vm.create");
  renderLimits();
}

async function refreshAccount() {
  const response = await api("/api/me");
  if (response.ok) applyAccount(await response.json());
}

async function loadVms() {
  await refreshAccount();
  const response = await api("/api/vms");
  if (response.status === 401) return showLogin();
  if (!response.ok) return showMessage("仮想マシンの一覧を取得できませんでした。");
  const vms = await response.json();
  $("vm-rows").replaceChildren(...vms.map(vmRow));
  $("vm-table").hidden = vms.length === 0;
  $("empty").hidden = vms.length !== 0;
  updateProtection(capabilities, vms);
  // 作成中、削除中、状態が不明の VM があれば、確定するまで一覧を更新する
  clearTimeout(refreshTimer);
  if (vms.some((vm) => ["creating", "deleting", "restoring", "unknown"].includes(vm.status))) {
    refreshTimer = setTimeout(loadVms, 3000);
  }
}

async function showPortal(me) {
  // デスクトップだけを使う利用者は、一覧を経由しない
  if (!me.capabilities.includes("vm.list") && me.capabilities.includes("desktop.console")) {
    location.replace("/desktop.html");
    return;
  }
  applyAccount(me);
  $("login").hidden = true;
  $("account").hidden = false;
  $("vms").hidden = false;
  showMessage("");
  if (!capabilities.includes("vm.list")) return showMessage("利用できる機能がありません。管理者に連絡してください。");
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

$("create").addEventListener("click", async () => {
  $("create-error").hidden = true;
  const [isos, networks] = await Promise.all([api("/api/catalog/isos"), api("/api/catalog/networks")]);
  if (!isos.ok || !networks.ok) return showMessage("作成に必要な情報を取得できませんでした。");
  fillSelect($("vm-iso"), await isos.json());
  fillSelect($("vm-network"), await networks.json());
  await refreshAccount();
  if (limits) {
    const memory = remaining(limits.memory_mb);
    const disk = remaining(limits.disk_gb);
    $("create-hint").textContent = `VM ID: ${rangeText()}。残り: ${remaining(limits.vms)} 台、メモリ ${memory} MB、ディスク ${disk} GB`;
    // 初期値が残りの上限を超えないようにする
    $("vm-memory").value = Math.max(Math.min(2048, Math.floor(memory / 256) * 256), 256);
    $("vm-disks").value = Math.max(Math.min(32, disk), 1);
  }
  $("create-dialog").showModal();
});

$("create-cancel").addEventListener("click", () => $("create-dialog").close());

$("create-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const body = {
    vmid: Number($("vm-id").value),
    name: $("vm-name").value,
    iso_id: $("vm-iso").value,
    disks: $("vm-disks").value.split(",").map((size) => ({ size_gb: Number(size) })),
    memory_mb: Number($("vm-memory").value),
    network_id: $("vm-network").value,
  };
  const response = await api("/api/vms", { method: "POST", body });
  if (response.status === 401) return showLogin();
  if (!response.ok) {
    const error = await response.json().catch(() => ({}));
    $("create-error").textContent = await createErrorMessage(error.error, body);
    $("create-error").hidden = false;
    return;
  }
  $("create-dialog").close();
  showMessage(`${body.vmid}: 作成を受け付けました。`);
  loadVms();
});

$("refresh").addEventListener("click", () => {
  showMessage("");
  loadVms();
});

initProtection({ api, showLogin, showMessage, loadVms });
start();
