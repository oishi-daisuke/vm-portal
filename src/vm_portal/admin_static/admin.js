// 管理者用の画面。API は同じ場所の api/ 以下にある（same-origin では /admin/api/、separate-listener でも /admin/api/）。
// 検証はサーバーで行う。画面の入力の制限は、入力の手間を減らすためのもので、検証の代わりにはしない。

const $ = (id) => document.getElementById(id);

// 権限マトリクスのロール。サーバーが検証するため、ここにないロールも一覧の値から選べるようにする
const KNOWN_ROLES = ["step1-operator", "step2-creator", "step3-manager", "desktop-user"];
const MODES = [0, 1, 2, 3];
const ORIGINS = { assigned: "割り当て", created: "ポータルで作成" };
const ERRORS = {
  invalid_request: "入力内容を確認してください。",
  conflict: "同じ名前がすでにあるか、関連するデータが残っているため、変更できません。",
  too_many_requests: "操作が多すぎます。しばらく待ってから、もう一度操作してください。",
  upstream_unavailable: "基盤に接続できなかったため、確認できませんでした。しばらく待ってから、もう一度操作してください。",
  forbidden: "この画面からは操作できません。ページを開き直してください。",
  not_found: "この操作は許可されていません。",
};

let tenants = [];
let users = [];
let formSubmit = null;

async function api(path, options = {}) {
  const init = { method: options.method || "GET", headers: {} };
  if (options.body) {
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(options.body);
  }
  return fetch(`api/${path}`, init);
}

async function errorText(response) {
  let body = {};
  try {
    body = await response.json();
  } catch {
    // 本文がない応答
  }
  // rejected は、CLI と同じ検証の理由。サーバーが作った文で、入力をそのまま含めない
  if (body.error === "rejected" && typeof body.message === "string") return body.message;
  return ERRORS[body.error] || `失敗しました（${response.status}）。`;
}

function showMessage(text) {
  $("message").textContent = text;
  $("message").hidden = !text;
}

function showLogin() {
  for (const id of ["tenants", "users", "vms", "account", "message"]) $(id).hidden = true;
  $("login").hidden = false;
  $("code").value = "";
}

function showMain(username) {
  $("login").hidden = true;
  $("who").textContent = username;
  for (const id of ["tenants", "users", "vms", "account"]) $(id).hidden = false;
}

function cell(row, text, className) {
  const td = document.createElement("td");
  td.textContent = text;
  if (className) td.className = className;
  row.append(td);
  return td;
}

function button(label, onClick, danger = false) {
  const element = document.createElement("button");
  element.type = "button";
  element.textContent = label;
  if (danger) element.className = "danger";
  element.addEventListener("click", onClick);
  return element;
}

// --- 入力のダイアログ ---

function field(spec) {
  const wrap = document.createElement("div");
  wrap.className = spec.type === "checkboxes" ? "choices" : "field";
  if (spec.type === "checkboxes") {
    const legend = document.createElement("span");
    legend.className = "hint";
    legend.textContent = spec.label;
    wrap.append(legend);
    for (const option of spec.options) {
      const label = document.createElement("label");
      label.className = "choice";
      const input = document.createElement("input");
      input.type = "checkbox";
      input.name = spec.name;
      input.value = option;
      input.checked = (spec.value || []).includes(option);
      label.append(input, ` ${option}`);
      wrap.append(label);
    }
    return wrap;
  }
  const id = `field-${spec.name}`;
  const label = document.createElement("label");
  label.htmlFor = id;
  label.textContent = spec.label;
  let input;
  if (spec.type === "select") {
    input = document.createElement("select");
    for (const option of spec.options) {
      const element = document.createElement("option");
      element.value = String(option.value);
      element.textContent = option.label;
      input.append(element);
    }
  } else {
    input = document.createElement("input");
    input.type = spec.type || "text";
    if (spec.type === "password") input.autocomplete = "new-password";
    for (const key of ["min", "max", "minLength", "maxLength", "pattern", "placeholder"]) {
      if (spec[key] !== undefined) input[key] = spec[key];
    }
  }
  input.id = id;
  input.name = spec.name;
  input.required = spec.required !== false;
  if (spec.value !== undefined && spec.value !== null) input.value = String(spec.value);
  wrap.append(label, input);
  if (spec.hint) {
    const hint = document.createElement("p");
    hint.className = "hint";
    hint.textContent = spec.hint;
    wrap.append(hint);
  }
  return wrap;
}

function values(fields) {
  const form = $("form");
  const result = {};
  for (const spec of fields) {
    if (spec.type === "checkboxes") {
      result[spec.name] = [...form.querySelectorAll(`input[name="${spec.name}"]:checked`)].map((input) => input.value);
    } else {
      const raw = form.elements[spec.name].value;
      result[spec.name] = spec.type === "number" || spec.numeric ? (raw === "" ? null : Number(raw)) : raw;
    }
  }
  return result;
}

function openForm({ title, hint, fields, submitLabel, danger, submit }) {
  $("form-title").textContent = title;
  $("form-hint").textContent = hint || "";
  $("form-hint").hidden = !hint;
  $("form-fields").replaceChildren(...fields.map(field));
  $("form-error").hidden = true;
  $("form-submit").textContent = submitLabel;
  $("form-submit").className = danger ? "danger" : "primary-small";
  $("form-submit").disabled = false;
  formSubmit = async () => {
    $("form-submit").disabled = true;
    try {
      const response = await submit(values(fields));
      if (response.status === 401) {
        $("form-dialog").close();
        return showLogin();
      }
      if (!response.ok) {
        $("form-error").textContent = await errorText(response);
        $("form-error").hidden = false;
        return;
      }
      const body = await response.json();
      $("form-dialog").close();
      const notices = Array.isArray(body.notices) ? body.notices : [];
      showMessage([`${title}: 完了しました。`, ...notices].join(" "));
      await loadAll();
    } finally {
      $("form-submit").disabled = false;
    }
  };
  $("form-dialog").showModal();
}

$("form").addEventListener("submit", (event) => {
  event.preventDefault();
  if (formSubmit) formSubmit();
});
$("form-cancel").addEventListener("click", () => $("form-dialog").close());
// 閉じたら入力欄を消し、パスワードを画面に残さない
$("form-dialog").addEventListener("close", () => {
  $("form-fields").replaceChildren();
  formSubmit = null;
});

const post = (path, body) => api(path, { method: "POST", body });
const tenantOptions = () => tenants.map((tenant) => ({ value: tenant.name, label: tenant.name }));
const modeOptions = () => MODES.map((mode) => ({ value: mode, label: `モード ${mode}` }));
const roleOptions = (current = []) => [...new Set([...KNOWN_ROLES, ...current])];
const passwordField = {
  name: "password", label: "パスワード（12 文字以上）", type: "password", minLength: 12, maxLength: 256,
};

// --- テナント ---

function quotaText(tenant) {
  const quota = tenant.quota;
  const backup = quota.backup_gb === null ? "ディスクと同じ" : `${quota.backup_gb} GB`;
  return `VM ${quota.vms} 台、メモリ ${quota.memory_mb} MB、ディスク ${quota.disk_gb} GB、バックアップ ${backup}`;
}

function tenantRow(tenant) {
  const row = document.createElement("tr");
  row.dataset.tenant = tenant.name;
  cell(row, tenant.name);
  cell(row, String(tenant.mode), "num");
  cell(row, tenant.vmid_min === null ? "未設定" : `${tenant.vmid_min}〜${tenant.vmid_max}`, "num");
  cell(row, quotaText(tenant));
  cell(row, String(tenant.users), "num");
  cell(row, String(tenant.vms), "num");
  const actions = cell(row, "");
  const wrap = document.createElement("div");
  wrap.className = "actions";
  wrap.append(
    button("モード", () => openForm({
      title: `${tenant.name} のモード`,
      hint: "モードを上げるときは、基盤のトークンの権限を確かめてから変えます。",
      fields: [{ name: "mode", label: "モード", type: "select", numeric: true, options: modeOptions() }],
      submitLabel: "変更",
      submit: (value) => post("tenants/mode", { tenant: tenant.name, mode: value.mode }),
    })),
    button("VM ID の範囲", () => openForm({
      title: `${tenant.name} の VM ID の範囲`,
      fields: [
        { name: "vmid_min", label: "最小", type: "number", min: 100, value: tenant.vmid_min },
        { name: "vmid_max", label: "最大", type: "number", min: 100, value: tenant.vmid_max },
      ],
      submitLabel: "変更",
      submit: (value) => post("tenants/range", { tenant: tenant.name, ...value }),
    })),
    button("上限", () => openForm({
      title: `${tenant.name} の上限`,
      fields: [
        { name: "vms", label: "VM 数（台）", type: "number", min: 0, value: tenant.quota.vms },
        { name: "memory_mb", label: "メモリ（MB）", type: "number", min: 0, value: tenant.quota.memory_mb },
        { name: "disk_gb", label: "ディスク（GB）", type: "number", min: 0, value: tenant.quota.disk_gb },
        {
          name: "backup_gb", label: "バックアップ（GB）", type: "number", min: 0, required: false,
          value: tenant.quota.backup_gb, hint: "空にすると、ディスクの上限と同じにします。",
        },
      ],
      submitLabel: "変更",
      submit: (value) => {
        const body = { tenant: tenant.name, vms: value.vms, memory_mb: value.memory_mb, disk_gb: value.disk_gb };
        if (value.backup_gb === null) body.backup_default = true;
        else body.backup_gb = value.backup_gb;
        return post("tenants/quota", body);
      },
    })),
    button("削除", () => openForm({
      title: `${tenant.name} の削除`,
      hint: "利用者と VM の割り当てがないテナントだけを削除できます。確認のため、テナント名を入力してください。",
      fields: [{ name: "confirm_name", label: "テナント名" }],
      submitLabel: "削除",
      danger: true,
      submit: (value) => post("tenants/delete", { name: tenant.name, confirm_name: value.confirm_name }),
    }), true),
  );
  actions.append(wrap);
  return row;
}

$("tenant-add").addEventListener("click", () => openForm({
  title: "テナントの追加",
  fields: [{
    name: "name", label: "テナント名", pattern: "[a-z0-9][a-z0-9_\\-]{0,62}",
    hint: "半角の英小文字、数字、ハイフン、下線。先頭は英小文字か数字。",
  }],
  submitLabel: "追加",
  submit: (value) => post("tenants", { name: value.name }),
}));

// --- 利用者 ---

function userRow(user) {
  const row = document.createElement("tr");
  row.dataset.user = user.username;
  cell(row, user.username);
  cell(row, user.tenant);
  cell(row, user.roles.length ? user.roles.join(", ") : "なし");
  cell(row, user.enabled ? "有効" : "無効");
  const actions = cell(row, "");
  const wrap = document.createElement("div");
  wrap.className = "actions";
  wrap.append(
    button("ロール", () => openForm({
      title: `${user.username} のロール`,
      fields: [{ name: "roles", label: "ロール", type: "checkboxes", options: roleOptions(user.roles), value: user.roles }],
      submitLabel: "変更",
      submit: (value) => post("users/roles", { username: user.username, roles: value.roles }),
    })),
    button(user.enabled ? "無効にする" : "有効にする", async () => {
      if (user.enabled && !confirm(`${user.username} を無効にします。ログイン中のセッションも切れます。`)) return;
      const response = await post("users/enabled", { username: user.username, enabled: !user.enabled });
      if (response.status === 401) return showLogin();
      showMessage(response.ok ? `${user.username}: 変更しました。` : await errorText(response));
      await loadAll();
    }),
    button("パスワード", () => openForm({
      title: `${user.username} のパスワードの再設定`,
      hint: "再設定すると、この利用者のログイン中のセッションはすべて切れます。",
      fields: [passwordField],
      submitLabel: "再設定",
      submit: (value) => post("users/password", { username: user.username, password: value.password }),
    })),
    button("削除", () => openForm({
      title: `${user.username} の削除`,
      hint: "確認のため、利用者名を入力してください。",
      fields: [{ name: "confirm_name", label: "利用者名" }],
      submitLabel: "削除",
      danger: true,
      submit: (value) => post("users/delete", { username: user.username, confirm_name: value.confirm_name }),
    }), true),
  );
  actions.append(wrap);
  return row;
}

$("user-add").addEventListener("click", () => {
  if (!tenants.length) return showMessage("先にテナントを追加してください。");
  openForm({
    title: "利用者の追加",
    fields: [
      {
        name: "username", label: "利用者名", pattern: "[A-Za-z0-9][A-Za-z0-9._@\\-]{0,63}",
        hint: "半角の英数字と . _ @ -。先頭は英数字。",
      },
      { name: "tenant", label: "テナント", type: "select", options: tenantOptions() },
      { name: "roles", label: "ロール", type: "checkboxes", options: roleOptions(), value: ["step1-operator"] },
      passwordField,
    ],
    submitLabel: "追加",
    submit: (value) => post("users", value),
  });
});

// --- VM の割り当て ---

function vmRow(vm) {
  const row = document.createElement("tr");
  row.dataset.vmid = String(vm.vmid);
  cell(row, String(vm.vmid), "num");
  cell(row, vm.tenant);
  cell(row, ORIGINS[vm.origin] || vm.origin);
  cell(row, vm.busy ? "処理中" : "利用可");
  const actions = cell(row, "");
  actions.append(button("割り当てを解除", async () => {
    if (!confirm(`VM ${vm.vmid} の割り当てを解除します。VM は削除しません。`)) return;
    const response = await post("vms/unassign", { vmid: vm.vmid });
    if (response.status === 401) return showLogin();
    showMessage(response.ok ? `VM ${vm.vmid}: 割り当てを解除しました。` : await errorText(response));
    await loadAll();
  }, true));
  return row;
}

$("vm-assign").addEventListener("click", () => {
  if (!tenants.length) return showMessage("先にテナントを追加してください。");
  openForm({
    title: "VM の割り当て",
    hint: "基盤に VM があることと、他のテナントの VM ID の範囲にないことを確かめてから割り当てます。",
    fields: [
      { name: "vmid", label: "VM ID", type: "number", min: 100 },
      { name: "tenant", label: "テナント", type: "select", options: tenantOptions() },
    ],
    submitLabel: "割り当て",
    submit: (value) => post("vms/assign", value),
  });
});

// --- 読み込み ---

function fill(tableId, rowsId, emptyId, items, makeRow) {
  $(rowsId).replaceChildren(...items.map(makeRow));
  $(tableId).hidden = !items.length;
  $(emptyId).hidden = Boolean(items.length);
}

async function loadAll() {
  const responses = await Promise.all([api("tenants"), api("users"), api("vms")]);
  if (responses.some((response) => response.status === 401)) return showLogin();
  const failed = responses.find((response) => !response.ok);
  if (failed) return showMessage(await errorText(failed));
  const [tenantList, userList, vmList] = await Promise.all(responses.map((response) => response.json()));
  tenants = tenantList;
  users = userList;
  fill("tenant-table", "tenant-rows", "tenant-empty", tenants, tenantRow);
  fill("user-table", "user-rows", "user-empty", users, userRow);
  fill("vm-table", "vm-rows", "vm-empty", vmList, vmRow);
}

$("login").addEventListener("submit", async (event) => {
  event.preventDefault();
  $("login-error").hidden = true;
  const response = await api("login", {
    method: "POST",
    body: { username: $("username").value, password: $("password").value, code: $("code").value },
  });
  $("password").value = "";
  $("code").value = "";
  if (!response.ok) {
    $("login-error").textContent = response.status === 429
      ? "ログインの試行が多すぎます。しばらく待ってから、もう一度ログインしてください。"
      : "管理者名、パスワード、確認コードのいずれかが違います。";
    $("login-error").hidden = false;
    return;
  }
  const body = await response.json();
  showMain(body.username);
  showMessage("");
  await loadAll();
});

$("logout").addEventListener("click", async () => {
  await api("logout", { method: "POST" });
  showLogin();
});

$("refresh").addEventListener("click", () => {
  showMessage("");
  loadAll();
});

async function start() {
  const response = await api("me");
  if (!response.ok) return showLogin();
  const body = await response.json();
  showMain(body.username);
  await loadAll();
}

start();
