// ステップ3の画面（スナップショット、バックアップ、HA、アフィニティ）。ノード名やストレージ名は扱わない。
const $ = (id) => document.getElementById(id);

const ERRORS = {
  busy: "この仮想マシンは別の処理を実行中です。終わってから操作してください。",
  snapshot_limit: "スナップショットの上限に達しています。不要なものを削除してください。",
  backup_limit: "バックアップの上限に達しています。不要なものを削除してください。",
  backup_capacity: "バックアップの合計容量の上限に達しています。不要なものを削除してください。",
  must_be_stopped: "停止してから実行してください。",
  config_changed: "作成した後で管理者が設定を変更しているため、戻せません。管理者に連絡してください。",
  in_rule: "アフィニティのルールに含まれています。先にルールから外してください。",
  ha_required: "HA が有効な仮想マシンだけを選べます。",
  already_in_rule: "選んだ仮想マシンの一部は、別のルールに含まれています。",
  too_many_vms: "分けて配置できる台数を超えています。",
  not_configured: "設定が完了していません。管理者に連絡してください。",
  invalid_request: "入力内容を確認してください。",
};
const STATE_LABELS = { ready: "完了", creating: "処理中", deleting: "削除中", missing: "見つかりません" };
const AFFINITY_LABELS = { positive: "同じ場所に置く", negative: "別の場所に分ける" };
const REFRESH_MS = 3000;

let deps = null;
let capabilities = [];
let vms = [];
let current = null;
let refreshTimer = null;
let editingRule = null;

function can(capability) {
  return capabilities.includes(capability);
}

function button(label, onClick, options = {}) {
  const element = document.createElement("button");
  element.type = "button";
  element.textContent = label;
  if (options.danger) element.className = "danger";
  element.disabled = Boolean(options.disabled);
  element.addEventListener("click", onClick);
  return element;
}

function formatBytes(bytes) {
  if (bytes >= 1024 ** 3) return `${(bytes / 1024 ** 3).toFixed(1)} GB`;
  if (bytes >= 1024 ** 2) return `${(bytes / 1024 ** 2).toFixed(1)} MB`;
  return `${Math.ceil(bytes / 1024)} KB`;
}

function formatTime(seconds) {
  return new Date(seconds * 1000).toLocaleString("ja-JP");
}

async function errorText(response, fallback) {
  const body = await response.json().catch(() => ({}));
  return ERRORS[body.error] || fallback;
}

function showError(text) {
  $("protect-error").textContent = text;
  $("protect-error").hidden = !text;
}

function showNotice(text) {
  $("protect-notice").textContent = text;
  $("protect-notice").hidden = !text;
}

async function act(method, path, body, accepted, failed) {
  showError("");
  showNotice("");
  const response = await deps.api(path, { method, body });
  if (response.status === 401) {
    $("protect-dialog").close();
    deps.showLogin();
    return false;
  }
  if (!response.ok) {
    showError(await errorText(response, failed));
    return false;
  }
  // 処理中の表示と通知が前後しないよう、先に一覧を更新する
  await refreshDialog();
  showNotice(accepted);
  return true;
}

function row(cells, actions) {
  const element = document.createElement("tr");
  cells.forEach((text) => {
    element.insertCell().textContent = text;
  });
  const holder = document.createElement("div");
  holder.className = "actions";
  holder.append(...actions);
  element.insertCell().append(holder);
  return element;
}

function renderSnapshots(body) {
  const base = `/api/vms/${current.vmid}/snapshots`;
  $("snapshot-usage").textContent = `${body.items.length} / ${body.limit} 個`;
  $("snapshot-rows").replaceChildren(...body.items.map((item) => {
    const ready = item.state === "ready" && !body.busy;
    const actions = [];
    if (can("vm.snapshot.rollback")) {
      actions.push(button("ロールバック", () => {
        if (!confirm(`${item.name}: この時点へ戻します。それ以降の変更は失われます。`)) return;
        act("POST", `${base}/${item.id}/rollback`, null, "ロールバックを受け付けました。", "ロールバックに失敗しました。");
      }, { disabled: !ready, danger: true }));
    }
    if (can("vm.snapshot.write")) {
      actions.push(button("削除", () => {
        if (!confirm(`${item.name}: スナップショットを削除します。`)) return;
        act("DELETE", `${base}/${item.id}`, null, "削除を受け付けました。", "削除に失敗しました。");
      }, { disabled: !ready, danger: true }));
    }
    return row([item.name, formatTime(item.created_at), STATE_LABELS[item.state] || ""], actions);
  }));
  $("snapshot-table").hidden = body.items.length === 0;
  return body.busy;
}

function renderBackups(body) {
  const base = `/api/vms/${current.vmid}/backups`;
  const { used_bytes: used, limit_bytes: limit } = body.capacity;
  $("backup-usage").textContent = `${body.items.length} / ${body.limit} 個。テナント全体の合計 ${formatBytes(used)} / ${formatBytes(limit)}`;
  $("backup-rows").replaceChildren(...body.items.map((item) => {
    const ready = item.state === "ready" && !body.busy;
    const removable = ["ready", "missing"].includes(item.state) && !body.busy;
    const actions = [];
    if (can("vm.backup.restore")) {
      actions.push(button("リストア", () => {
        if (!confirm("仮想マシンをこの時点の内容に置き換えます。現在のディスクの内容とスナップショットは失われます。")) return;
        act("POST", `${base}/${item.id}/restore`, null, "リストアを受け付けました。", "リストアに失敗しました。");
      }, { disabled: !ready, danger: true }));
    }
    if (can("vm.backup.delete")) {
      actions.push(button("削除", () => {
        if (!confirm("バックアップを削除します。元に戻せません。")) return;
        act("DELETE", `${base}/${item.id}`, null, "削除を受け付けました。", "削除に失敗しました。");
      }, { disabled: !removable, danger: true }));
    }
    return row([formatTime(item.created_at), item.state === "ready" ? formatBytes(item.size_bytes) : "-", STATE_LABELS[item.state] || ""], actions);
  }));
  $("backup-table").hidden = body.items.length === 0;
  return body.busy;
}

function renderHa(body) {
  $("ha-state").textContent = body.enabled ? "HA: 有効" : "HA: 無効";
  const toggle = $("ha-toggle");
  toggle.textContent = body.enabled ? "HA を無効にする" : "HA を有効にする";
  toggle.dataset.enabled = body.enabled ? "1" : "";
  toggle.hidden = !can("vm.ha.write");
}

async function refreshDialog() {
  clearTimeout(refreshTimer);
  if (!current || !$("protect-dialog").open) return;
  let pending = false;
  const base = `/api/vms/${current.vmid}`;
  const load = async (capability, path, render, section) => {
    $(section).hidden = !can(capability);
    if (!can(capability)) return;
    const response = await deps.api(`${base}/${path}`);
    if (response.ok) {
      pending = Boolean(render(await response.json())) || pending;
    } else {
      showError(await errorText(response, "情報を取得できませんでした。"));
    }
  };
  await load("vm.snapshot.read", "snapshots", renderSnapshots, "protect-snapshots");
  await load("vm.backup.read", "backups", renderBackups, "protect-backups");
  await load("vm.ha.read", "ha", renderHa, "protect-ha");
  $("snapshot-form").hidden = !can("vm.snapshot.write");
  $("backup-run").hidden = !can("vm.backup.run");
  // 処理の間は他の操作を受け付けないため、終わるまで押せなくして、一覧を更新し続ける
  $("protect-busy").hidden = !pending;
  $("snapshot-submit").disabled = pending;
  $("backup-run").disabled = pending;
  $("ha-toggle").disabled = pending;
  if (pending) refreshTimer = setTimeout(refreshDialog, REFRESH_MS);
}

export function protectButton(vm) {
  return button("保護", async () => {
    current = vm;
    $("protect-title").textContent = `${vm.name || vm.vmid} の保護`;
    showError("");
    showNotice("");
    $("protect-dialog").showModal();
    await refreshDialog();
  });
}

function vmLabel(vmid) {
  const vm = vms.find((item) => item.vmid === vmid);
  return vm && vm.name ? `${vmid}（${vm.name}）` : String(vmid);
}

function openRuleDialog(rule) {
  editingRule = rule;
  $("rule-title").textContent = rule ? "ルールの編集" : "ルールの作成";
  $("rule-error").hidden = true;
  $("rule-affinity").value = rule ? rule.affinity : "negative";
  const choices = vms.filter((vm) => vm.protectable);
  $("rule-vms").replaceChildren(...choices.map((vm) => {
    const label = document.createElement("label");
    label.className = "choice";
    const box = document.createElement("input");
    box.type = "checkbox";
    box.value = vm.vmid;
    box.checked = Boolean(rule && rule.vmids.includes(vm.vmid));
    label.append(box, ` ${vmLabel(vm.vmid)}`);
    return label;
  }));
  $("rule-dialog").showModal();
}

async function loadRules() {
  if (!can("vm.affinity.read")) return;
  const response = await deps.api("/api/affinity-rules");
  if (!response.ok) return;
  const { items } = await response.json();
  $("rule-rows").replaceChildren(...items.map((rule) => {
    const actions = [];
    if (can("vm.affinity.write")) {
      actions.push(button("編集", () => openRuleDialog(rule)));
      actions.push(button("削除", async () => {
        if (!confirm("ルールを削除します。")) return;
        const deleted = await deps.api(`/api/affinity-rules/${rule.id}`, { method: "DELETE" });
        deps.showMessage(deleted.ok ? "ルールを削除しました。" : await errorText(deleted, "ルールを削除できませんでした。"));
        loadRules();
      }, { danger: true }));
    }
    return row([AFFINITY_LABELS[rule.affinity], rule.vmids.map(vmLabel).join("、")], actions);
  }));
  $("rule-table").hidden = items.length === 0;
  $("rule-empty").hidden = items.length !== 0;
}

export function updateProtection(nextCapabilities, nextVms) {
  capabilities = nextCapabilities;
  vms = nextVms;
  $("affinity").hidden = !can("vm.affinity.read");
  $("rule-create").hidden = !can("vm.affinity.write");
  loadRules();
}

export function initProtection(dependencies) {
  deps = dependencies;
  $("protect-close").addEventListener("click", () => {
    clearTimeout(refreshTimer);
    $("protect-dialog").close();
    deps.loadVms();
  });
  $("snapshot-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const created = await act(
      "POST", `/api/vms/${current.vmid}/snapshots`, { name: $("snapshot-name").value },
      "作成を受け付けました。", "作成に失敗しました。",
    );
    if (created) $("snapshot-name").value = "";
  });
  $("backup-run").addEventListener("click", () => {
    act("POST", `/api/vms/${current.vmid}/backups`, null, "バックアップを受け付けました。", "バックアップに失敗しました。");
  });
  $("ha-toggle").addEventListener("click", () => {
    const enabled = !$("ha-toggle").dataset.enabled;
    if (!enabled && !confirm("HA を無効にします。障害時に自動で復旧しなくなります。")) return;
    act("PUT", `/api/vms/${current.vmid}/ha`, { enabled }, enabled ? "HA を有効にしました。" : "HA を無効にしました。", "HA を変更できませんでした。");
  });
  $("rule-create").addEventListener("click", () => openRuleDialog(null));
  $("rule-cancel").addEventListener("click", () => $("rule-dialog").close());
  $("rule-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const selected = [...$("rule-vms").querySelectorAll("input:checked")].map((box) => Number(box.value));
    if (selected.length < 2) {
      $("rule-error").textContent = "仮想マシンを 2 台以上選んでください。";
      $("rule-error").hidden = false;
      return;
    }
    const body = { vmids: selected, affinity: $("rule-affinity").value };
    const response = await deps.api(
      editingRule ? `/api/affinity-rules/${editingRule.id}` : "/api/affinity-rules",
      { method: editingRule ? "PUT" : "POST", body },
    );
    if (!response.ok) {
      $("rule-error").textContent = await errorText(response, "ルールを保存できませんでした。");
      $("rule-error").hidden = false;
      return;
    }
    $("rule-dialog").close();
    deps.showMessage("ルールを保存しました。");
    loadRules();
  });
}
