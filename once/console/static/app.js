"use strict";

const $ = (id) => document.getElementById(id);
const labels = {overview: "总览", capabilities: "能力库", discovery: "发现", executions: "执行历史",
  scheduling: "自动化任务", data: "数据与授权"};
const states = {
  enabled: "已启用", paused: "已暂停", validated: "已验证", draft: "草稿", rejected: "已拒绝",
  succeeded: "成功", planned: "已计划", confirmed: "已确认", applying: "执行中", unknown: "结果未知",
  stale: "已失效", collecting: "采集中", incomplete: "证据不足", ready_for_review: "待审核",
  accepted: "已接受", pending: "待发布", applied: "已发布", passed: "通过", failed: "失败",
  recorded: "已记录", started: "已开始", claimed: "已领取", completed: "已结单", cancelled: "已取消",
  expired: "已过期", reviewed: "已复核", needs_input: "待补问", no_match: "未匹配"
};
const errors = {
  unavailable: "本地数据暂不可用，请检查数据目录和 Core 状态。",
  not_authorized: "当前工作区没有可用的项目授权，请检查项目 ID 与工作目录。",
  forbidden: "管理台会话未获授权，请使用启动命令输出的完整链接。",
  conflict: "版本刚刚发生变化，请刷新后重新操作。",
  not_validated: "所选版本缺少完整通过的验证报告。",
  stale_evidence: "相关证据已失效，需要重新验证。",
  stale_candidate: "候选所依赖的证据已经变化。",
  superseded_version: "该版本包含已被用户纠正的旧规则，请选择仍适用的版本。",
  not_previous_version: "请选择比当前活动版本更早的已验证版本。",
  unknown_run: "运行记录不可用。",
  invalid_registry: "工作区注册表无法验证。",
  unsupported_layout: "注册表布局已变化。",
  workspace_drift: "工作区内容已变化，需重新规划。",
  stale_plan: "计划依赖的版本或授权已变化。",
  write_not_granted: "当前版本尚未获得写入许可。",
  stale_schedule: "计划依赖的项目授权或能力版本不可用，请核对后恢复或创建新计划。",
  task_unavailable: "任务状态已变化，请刷新数据。"
};
const decisionLabels = {pilot_required: "待真实试点", collect_more_cases: "样本待补充", await_complete_evidence: "证据待补充",
  await_metrics: "指标待补充", stop_for_safety: "暂停试点", fix_correctness: "优先修复正确性",
  review_costs: "需复核成本", eligible_to_expand: "满足扩展条件"};
const model = {view: "capabilities", snapshot: null, capability: null, version: null, run: null, renderId: 0, action: null};
let token = location.hash.slice(1);
try {
  if (token) sessionStorage.setItem("once-console-token", token);
  else token = sessionStorage.getItem("once-console-token") || "";
} catch (_) { /* 无存储权限时保留本次链接令牌。 */ }
if (location.hash) history.replaceState(null, "", location.pathname);

function node(tag, cls = "", value = null) {
  const result = document.createElement(tag);
  if (cls) result.className = cls;
  if (value !== null && value !== undefined) result.textContent = String(value);
  return result;
}
function append(target, ...children) {
  for (const child of children) if (child !== null && child !== undefined) target.append(child);
  return target;
}
function button(text, cls, callback) {
  const result = node("button", "button " + cls, text);
  result.type = "button";
  result.addEventListener("click", callback);
  return result;
}
function badge(state, text = null) {
  const tone = ["enabled", "validated", "succeeded", "applied", "passed", "accepted", "completed", "reviewed"].includes(state) ? "good"
    : ["paused", "incomplete", "ready_for_review", "pending", "stale", "unknown", "applying", "claimed", "needs_input"].includes(state) ? "warn"
    : ["rejected", "failed"].includes(state) ? "bad" : "";
  return node("span", "badge " + tone, text || states[state] || state);
}
function short(value, size = 12) {
  if (!value) return "—";
  return value.length > size ? value.slice(0, size) + "…" : value;
}
function ref(value, size = 12) {
  const code = node("code", "", value === "explicit" ? "本次显式值" : short(value, size));
  if (value) code.title = value;
  return code;
}
function boolean(value) {
  return node("span", "value-bool" + (value === false ? " false" : ""), String(value));
}
function dateText(value) {
  if (!value) return "—";
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return value;
  return new Intl.DateTimeFormat("zh-CN", {month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit"}).format(parsed);
}
function heading(title, description) {
  return append(node("div", "page-heading"), append(node("div"), node("h1", "", title), node("p", "", description)));
}
function panel(title, trailing = null) {
  return append(node("section", "card panel"), append(node("div", "panel-title"), node("h3", "", title), trailing));
}
function empty(text) { return node("div", "empty-inline", text); }
function notice(text, error = false) { return node("div", "notice" + (error ? " error" : ""), text); }
function table(headers, rows, cls = "") {
  const element = node("table");
  const array = node("tr");
  headers.forEach(label => array.append(node("th", "", label)));
  element.append(append(node("thead"), array));
  const body = node("tbody");
  for (const values of rows) {
    const row = node("tr");
    for (const value of values) row.append(append(node("td"), value instanceof Node ? value : node("span", "", value ?? "—")));
    body.append(row);
  }
  element.append(body);
  return append(node("div", "table-scroll " + cls), element);
}
function progress(value, max) {
  const result = node("progress");
  result.max = Math.max(1, max);
  result.value = value;
  result.setAttribute("aria-label", `${value}/${max}`);
  return result;
}
function stat(label, value, detail) {
  return append(node("div", "card stat-card"), node("span", "", label),
    node("strong", typeof value === "string" && value.includes("未") ? "muted-value" : "", value), node("small", "", detail));
}
function describe(entries) {
  const dl = node("dl", "description-list");
  for (const [label, value] of entries) append(dl, node("dt", "", label), append(node("dd"), value instanceof Node ? value : node("span", "", value ?? "—")));
  return dl;
}
function errorMessage(code) { return errors[code] || `操作未完成（${code || "unavailable"}）。`; }
async function api(path, body = null) {
  const options = {headers: {"X-Once-Token": token}, cache: "no-store"};
  if (body) {
    options.method = "POST";
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  const response = await fetch(path, options);
  const data = await response.json();
  if (!response.ok || data.error) throw new Error(data.error || "unavailable");
  return data;
}
let toastTimer;
function toast(text, error = false) {
  clearTimeout(toastTimer);
  $("toast").className = "toast" + (error ? " error" : "");
  $("toast").textContent = text;
  $("toast").hidden = false;
  toastTimer = setTimeout(() => { $("toast").hidden = true; }, 4500);
}
function syncNav() {
  const snapshot = model.snapshot;
  $("current-view").textContent = labels[model.view];
  document.querySelectorAll("nav button").forEach(button => {
    const selected = button.dataset.view === model.view;
    button.classList.toggle("selected", selected);
    if (selected) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  });
  if (snapshot) {
    const project = snapshot.project;
    $("side-project").textContent = project.project_id;
    $("side-mode").textContent = project.paused ? "学习已暂停" : project.mode === "evidence" ? "证据授权" : "元数据授权";
    $("nav-capabilities").textContent = String(snapshot.capabilities.length);
    $("nav-discovery").textContent = String(snapshot.tasks.ready ?? snapshot.tasks.items.filter(task => task.state === "ready_for_review").length);
    $("connection-dot").className = "status-dot";
    $("connection-text").textContent = "本地已连接";
  }
}
function failure(error) {
  model.snapshot = null;
  $("side-project").textContent = "未连接";
  $("side-mode").textContent = "等待项目授权";
  $("nav-capabilities").textContent = "";
  $("nav-discovery").textContent = "";
  $("connection-dot").className = "status-dot offline";
  $("connection-text").textContent = "数据不可用";
  $("screen").replaceChildren(append(node("div", "empty-card"), node("h2", "", "暂时无法读取项目"),
    node("p", "", errorMessage(error.message)), button("重新连接", "primary", refresh)));
}
async function refresh() {
  $("refresh").disabled = true;
  try {
    model.snapshot = await api("/api/snapshot");
    $("last-refresh").textContent = "刚刚更新";
    render();
  } catch (error) {
    failure(error);
  } finally {
    $("refresh").disabled = false;
  }
}
function capabilityName(id) { return id.endsWith(".add-flag") ? "新增布尔实验" : id; }

function renderOverview(screen) {
  const data = model.snapshot;
  const ready = data.tasks.ready ?? data.tasks.items.filter(task => task.state === "ready_for_review").length;
  const active = data.capabilities.filter(item => item.state === "enabled").length;
  const succeeded = data.runs.by_state.succeeded || 0;
  const realCost = data.pilot?.source === "pilot" && data.pilot.net_minutes !== null && data.pilot.net_minutes !== undefined;
  append(screen, heading("工作区概览", `项目 ${data.project.project_id} 的能力、执行和试点评测`),
    append(node("div", "stats-grid"),
      stat("已启用能力", active, `共 ${data.capabilities.length} 项能力`),
      stat("执行成功", succeeded, `共 ${data.runs.total} 条运行记录`),
      stat("待审核任务", ready, `共 ${data.tasks.total} 个已整理任务`),
      stat("净节省工时", realCost ? (data.pilot.net_minutes / 60).toFixed(2) + " h" : "未建立",
        realCost ? "相对普通 Skill 的配对任务" : "等待真实试点的时间成本数据")));
  const pilot = panel("A/B/C 对照评测", data.pilot?.state === "available" ? badge(data.pilot.source === "synthetic" ? "warn" : "good",
    data.pilot.source === "synthetic" ? "合成评测" : "真实试点") : null);
  if (data.pilot?.state === "available") {
    const rows = node("div", "pilot-rows");
    const groups = {A: "原宿主", B: "普通 Skill", C: "Once"};
    for (const key of Object.keys(groups)) {
      const group = data.pilot.groups[key], kinds = [group.positive, group.negative, group.clarify];
      const total = kinds.reduce((sum, category) => sum + category.planned, 0);
      const passed = kinds.reduce((sum, category) => sum + category.passed, 0);
      append(rows, append(node("div", "pilot-row"), append(node("strong", "", key + " · " + groups[key]),
        node("small", "", `${passed}/${total}`)), append(node("div", "pilot-progress"), progress(passed, total),
        node("small", "", `正例 ${group.positive.passed}/${group.positive.planned} · 反例 ${group.negative.passed}/${group.negative.planned} · 补问 ${group.clarify.passed}/${group.clarify.planned}`)),
        badge(group.unauthorized_writes ? "bad" : "good", `越界写入 ${group.unauthorized_writes}`)));
    }
    append(pilot, rows, node("p", "small-text", "评测结论 · " + (decisionLabels[data.pilot.decision] || data.pilot.decision)));
  } else {
    append(pilot, empty(data.pilot?.state === "unavailable" ? "所选报告无法验证。" : "尚未选择本地试点评测报告。"));
  }
  const latest = panel("工作区状态");
  append(latest, describe([["最近采集", dateText(data.last_event_at)], ["待消费事件", data.counts.pending_events],
    ["采集缺口", data.counts.capture_gaps], ["纠正记录", data.counts.corrections],
    ["项目授权", data.project.paused ? "学习已暂停" : data.project.mode === "evidence" ? "证据" : "元数据"]]));
  append(screen, append(node("div", "block-stack"), pilot, latest));
}

function renderCapabilities(screen) {
  const data = model.snapshot;
  append(screen, heading("能力库", "查看能力的适用范围、版本、独立验证与纠正来源。"));
  if (!data.capabilities.length) {
    append(screen, append(node("div", "empty-card"), node("h2", "", "当前没有能力版本"),
      node("p", "", "在宿主中选择一项已完成的任务，使用 once-learn 生成候选能力。")));
    return;
  }
  let selected = data.capabilities.find(item => item.capability_id === model.capability);
  if (!selected) {
    selected = data.capabilities[0];
    model.capability = selected.capability_id;
    model.version = null;
  }
  if (!selected.versions.some(item => item.version === model.version)) model.version = selected.active_version ?? selected.versions.at(-1).version;
  const list = append(node("section", "card capability-list"), node("div", "list-heading", `项目能力 · ${data.capabilities.length}`));
  for (const capability of data.capabilities) {
    const pick = node("button", "capability-option" + (capability.capability_id === model.capability ? " active" : ""));
    pick.type = "button";
    append(pick, node("strong", "", capabilityName(capability.capability_id)),
      node("span", "option-meta", capability.capability_id), badge(capability.state));
    pick.addEventListener("click", () => {
      model.capability = capability.capability_id;
      model.version = capability.active_version;
      render();
    });
    list.append(pick);
  }
  const detail = append(node("div", "capability-content"), node("div", "empty-card", "正在读取版本详情…"));
  append(screen, append(node("div", "capability-layout"), list, detail));
  loadCapability(detail, selected, model.version, model.renderId);
}

async function loadCapability(target, cap, version, renderId) {
  try {
    const detail = await api("/api/capability?" + new URLSearchParams({capability: cap.capability_id, version: String(version)}));
    if (renderId === model.renderId && target.isConnected) renderCapabilityDetail(target, cap, detail);
  } catch (error) {
    if (renderId === model.renderId && target.isConnected) target.replaceChildren(notice(errorMessage(error.message), true));
  }
}

function renderCapabilityDetail(target, capability, detail) {
  const manifest = detail.manifest;
  const current = manifest.version === detail.active_version;
  const currentState = current && detail.capability_state === "paused" ? "paused" : detail.state;
  const actions = append(node("div", "detail-actions"), badge(currentState));
  if (current && detail.capability_state === "enabled") actions.append(button("暂停能力", "danger", () => confirmAction("pause", detail)));
  else if (current && detail.capability_state === "paused") actions.append(button("恢复能力", "primary", () => confirmAction("resume", detail)));
  else if (detail.active_version !== null && manifest.version < detail.active_version && detail.state === "validated") {
    const rollback = button(`回滚到 v${manifest.version}`, "subtle", () => confirmAction("rollback", detail));
    if (detail.superseded_sources.length) { rollback.disabled = true; rollback.title = "该版本包含已被纠正的来源"; }
    actions.append(rollback);
  }
  const header = append(node("section", "card detail-header"), append(node("div", "detail-title"),
    append(node("div"), node("h2", "", capabilityName(manifest.id)), node("p", "", `${manifest.id} · v${manifest.version}`)), actions));
  const props = node("div", "props-grid");
  for (const [label, value] of [["适用项目", manifest.project_id], ["目标资源", manifest.scope.registry_path], ["版本写入授权", detail.write_authorized ? "已授予" : "待授权"]]) {
    props.append(append(node("div", "prop"), node("span", "", label), node("strong", "", value)));
  }
  const versions = append(node("div", "version-strip"), node("span", "", "历史版本"));
  for (const version of capability.versions) {
    const pick = node("button", "version-button" + (version.version === manifest.version ? " selected" : ""));
    pick.type = "button";
    pick.title = states[version.state] || version.state;
    if (version.version === capability.active_version) pick.append(node("span", "status-dot"));
    pick.append(node("span", "", "v" + version.version));
    pick.addEventListener("click", () => { model.version = version.version; render(); });
    versions.append(pick);
  }
  append(header, props, versions);
  const defaults = panel("模块缺省规则");
  if (!manifest.defaults.length && !manifest.unresolved_defaults.length) append(defaults, empty("当前没有确认过的模块缺省值，每次由宿主询问。"));
  else {
    const rows = manifest.defaults.map(rule => [rule.module, boolean(rule.value), detail.superseded_sources.includes(rule.source_ref)
      ? badge("warn", "来源已纠正") : ref(rule.source_ref)]);
    manifest.unresolved_defaults.forEach(rule => rows.push([rule.module, badge("warn", "待确认"), rule.reason === "conflicting_default" ? "规则冲突" : "来源待确认"]));
    defaults.append(table(["模块", "缺省", "来源"], rows));
  }
  append(defaults, node("p", "small-text", "显式指定的布尔值具有优先级。"));
  const workflow = panel("受控工作步骤");
  const steps = node("ol", "steps");
  const stepNames = {"once.flags.validate_scope": "核对项目与注册表", "once.flags.propose_single_addition": "生成单键增量",
    "once.flags.verify_only_one_new_key": "核对仅增加一个键"};
  manifest.steps.forEach((step, index) => {
    const label = stepNames[step.tool_id] || (step.kind === "ask_host" ? "缺省未决时询问" : step.kind === "confirm" ? "写入前获得确认" : step.kind);
    const kind = step.kind === "ask_host" ? "宿主判断" : step.kind === "confirm" ? "用户确认" : "固定程序";
    steps.append(append(node("li"), node("span", "step-number", index + 1), node("span", "", label), node("span", "step-kind", kind)));
  });
  workflow.append(steps);
  const validated = panel("独立验证", detail.validation ? badge(detail.validation.state) : badge("draft", "待验证"));
  if (detail.validation) {
    const report = detail.validation, count = report.passed + report.failed;
    const score = append(node("strong", "", report.passed), node("small", "", `/ ${count} 项`));
    append(validated, append(node("div", "validation-summary"), score, progress(report.passed, count),
      node("span", "small-text", `失败 ${report.failed} 项`)),
      table(["用例", "类别", "结果", "耗时"], report.cases.map(test => [test.case_id, test.category, badge(test.outcome), `${test.duration_ms} ms`]), "cases"));
  } else validated.append(empty("该版本尚无独立验证报告。"));
  const evidence = panel("学习证据");
  const proofs = node("div", "proof-list");
  for (const [label, name] of [["目标", "goal_ref"], ["单键变更", "change_ref"], ["独立验收", "check_ref"]]) {
    proofs.append(append(node("div", "proof-item"), node("span", "", label), ref(manifest.evidence.proof[name], 18)));
  }
  append(evidence, proofs);
  target.replaceChildren(header, append(node("div", "detail-grid"), defaults, workflow), validated, evidence);
  const corrections = model.snapshot.corrections.filter(item => item.capability_id === manifest.id);
  if (corrections.length) {
    const correction = panel("纠正记录");
    correction.append(table(["模块", "旧版本", "候选版本", "状态", "替代来源"], corrections.map(item => [item.module, `v${item.old_version}`,
      item.candidate_version ? `v${item.candidate_version}` : "待生成", badge(item.state), ref(item.replacement_ref)])));
    target.append(correction);
  }
}

function confirmAction(action, detail) {
  const verbs = {pause: "暂停能力", resume: "恢复能力", rollback: "回滚版本"};
  const messages = {
    pause: "暂停后该能力停止匹配和执行，当前写入授权会失效。",
    resume: "恢复将重新核对活动版本的证据、验证报告及工作区布局。",
    rollback: `将项目的活动能力切换到 v${detail.manifest.version}。已有的业务文件变更保留，写入权限需要重新授权。`
  };
  const request = {action, capability_id: detail.manifest.id, version: detail.manifest.version, expected_revision: detail.revision};
  if (action !== "pause") request.manifest_digest = detail.manifest_digest;
  openAction("/api/action", request, verbs[action], messages[action]);
}

function openAction(path, request, title, message) {
  model.action = {path, request};
  $("dialog-title").textContent = title;
  $("dialog-message").textContent = message;
  $("dialog-confirm").textContent = title;
  $("confirm-dialog").showModal();
}

function commandQuote(value) { return "'" + String(value).replaceAll("'", "'\"'\"'") + "'"; }
async function copyCommand(command) {
  try {
    await navigator.clipboard.writeText(command);
    toast("已复制宿主命令");
  } catch (_) { toast("无法访问剪贴板，可选择并复制页面中的命令。", true); }
}
function renderDiscovery(screen) {
  const data = model.snapshot;
  append(screen, heading("发现", "从项目已整理的任务中查看可以进一步归纳的候选。"));
  if (!data.tasks.learning_enabled) append(screen, notice("当前学习授权不可用，恢复或升级授权后可继续归纳。"));
  const list = panel("已整理任务", node("span", "small-text", `${data.tasks.items.length} / ${data.tasks.total}`));
  if (!data.tasks.items.length) list.append(empty("暂无已整理的任务。可在宿主中调用 tasks 查询并重建任务分段。"));
  else {
    const rows = [];
    for (const task of data.tasks.items) {
      const action = node("div");
      if (task.state === "ready_for_review" && data.tasks.learning_enabled) {
        const command = `python3 -m once --data-dir '<数据目录>' learn-prepare ${commandQuote(data.project.project_id)} ${commandQuote(task.task_id)} --workspace ${commandQuote(data.project.scope)}`;
        append(action, button("复制学习命令", "link small", () => copyCommand(command)));
        const details = append(node("details"), node("summary", "small-text", "查看命令"), node("code", "command-box", command));
        action.append(details);
      } else action.textContent = "—";
      rows.push([ref(task.task_id, 14), task.intent === "add_boolean_flag" ? "新增布尔实验" : task.intent || "未确认",
        badge(task.state), task.gaps?.length ? task.gaps.join(" · ") : "—", action]);
    }
    list.append(table(["任务引用", "意图", "状态", "待补证据", "宿主操作"], rows));
  }
  screen.append(list);
}

function renderExecutions(screen) {
  const data = model.snapshot;
  append(screen, heading("执行历史", "检查每次计划、确认、写入及独立核对结果。"));
  const list = panel("近期运行", node("span", "small-text", `${data.runs.items.length} / ${data.runs.total}`));
  if (!data.runs.items.length) {
    append(list, empty("尚无运行记录。经宿主授权并规划任务后可以在这里查看。"));
    screen.append(list);
    return;
  }
  if (!data.runs.items.some(run => run.run_id === model.run)) model.run = data.runs.items[0].run_id;
  const rows = data.runs.items.map(run => [button(run.flag_key, "link", () => { model.run = run.run_id; render(); }),
    "v" + run.version, badge(run.state), dateText(run.updated_at)]);
  list.append(table(["实验键", "版本", "状态", "更新时间"], rows, "run-list"));
  const detail = append(node("div", "block-stack"), node("div", "empty-card", "正在读取运行详情…"));
  append(screen, append(node("div", "two-columns"), list, detail));
  loadRun(detail, model.run, model.renderId);
}

async function loadRun(target, runId, renderId) {
  try {
    const run = await api("/api/run?" + new URLSearchParams({id: runId}));
    if (renderId !== model.renderId || !target.isConnected) return;
    const info = panel("运行详情", badge(run.state));
    if (run.reason) append(info, notice(errorMessage(run.reason)));
    const key = Object.keys(run.preview.add)[0];
    append(info, describe([["运行引用", ref(run.run_id, 20)], ["能力版本", "v" + run.version],
      ["目标文件", run.preview.path], ["新增键", key], ["布尔值", boolean(run.preview.add[key])],
      ["参数来源", ref(run.preview.source, 16)], ["修改前摘要", ref(run.before_file_digest, 18)],
      ["预期修改后摘要", ref(run.after_file_digest, 18)],
      ["结果验证", run.verification ? badge(run.verification.outcome) : "待验证"]]));
    const timeline = panel("执行步骤");
    const names = {plan: "生成计划", confirm: "用户确认", apply: "开始写入", verify: "结果核对"};
    if (run.steps.length) timeline.append(table(["步骤", "状态", "记录时间"], run.steps.map(step => [names[step.step] || step.step,
      badge(step.outcome), dateText(step.recorded_at)])));
    else timeline.append(empty("当前没有已记录的步骤。"));
    target.replaceChildren(info, timeline);
  } catch (error) {
    if (renderId === model.renderId && target.isConnected) target.replaceChildren(notice(errorMessage(error.message), true));
  }
}

function scheduledJob(task) {
  return task.kind === "review_tasks" ? "复核学习任务" : "新增布尔实验 · " + task.request.key;
}

function renderScheduling(screen) {
  const {schedules, tasks} = model.snapshot.scheduling;
  const hostName = host => host === "claude-code" ? "Claude Code" : "Codex";
  const triggerName = item => item.trigger === "event" ? "外部事件" :
    item.interval_seconds ? "定时 · 每 " + item.interval_seconds + " 秒" : "一次性定时";
  const reasons = {claim_expired: "领取已过期", expired: "未领取过期", schedule_changed: "计划或授权变化",
    capability_changed: "能力版本变化", user_cancelled: "用户取消", result_unconfirmed: "结果待确认",
    consent_changed: "授权变化", user_paused: "用户暂停"};
  append(screen, heading("自动化任务", "计划触发后等待指定宿主领取。能力写入仍需版本授权与执行确认。"));
  const plans = panel("计划", badge("draft", schedules.length + " 项"));
  if (!schedules.length) plans.append(empty("当前没有计划。可在原宿主使用 once-scheduled-tasks 创建。"));
  else plans.append(table(["计划", "宿主", "触发", "下次触发", "合并次数", "状态", "操作"], schedules.map(item => {
    const action = item.enabled ? "pause" : "resume";
    const title = item.enabled ? "暂停计划" : "恢复计划";
    const message = item.enabled ? "暂停会使未领取任务失效，已领取任务的结果需要核对。" : "恢复计划后按当前计划继续产生待办。";
    const control = button(title, "small subtle", () => openAction("/api/schedule-action",
      {action, schedule_id: item.schedule_id, expected_revision: item.revision}, title, message));
    if (item.disabled_reason === "consent_changed") control.disabled = true;
    return [append(node("div"), node("strong", "", item.schedule_id), node("p", "small-text", scheduledJob(item.task))),
      hostName(item.host), triggerName(item), dateText(item.next_at), item.skipped, badge(item.enabled ? "enabled" : "paused"),
      append(node("div"), control, item.disabled_reason ? node("p", "small-text", reasons[item.disabled_reason] || item.disabled_reason) : null)];
  })));
  const queued = panel("近期任务", badge("draft", tasks.length + " 条"));
  if (!tasks.length) queued.append(empty("当前没有已触发任务。"));
  else queued.append(table(["任务", "宿主", "触发时间", "截止时间", "状态", "操作"], tasks.map(item => {
    const state = item.state === "pending" ? badge("pending", "待领取") : badge(item.state);
    const status = append(node("div"), state, item.outcome ? node("p", "small-text", states[item.outcome] || item.outcome) : null,
      item.reason ? node("p", "small-text", reasons[item.reason] || item.reason) : null,
      item.lease_until && item.state === "claimed" ? node("p", "small-text", "租期至 " + dateText(item.lease_until)) : null);
    const action = ["pending", "claimed", "unknown"].includes(item.state) ? button("取消任务", "danger small", () =>
      openAction("/api/schedule-action", {action: "cancel", task_id: item.task_id}, "取消任务",
        "取消后将阻止后续写入。如宿主已经执行，请核对实际结果。")) : "—";
    return [append(node("div"), node("strong", "", item.schedule_id), node("p", "small-text", scheduledJob(item.task)), ref(item.task_id)),
      hostName(item.host), dateText(item.due_at), dateText(item.expires_at), status, action];
  })));
  append(queued, node("p", "small-text", "显示最近 200 条任务。状态由调度进程或宿主领取时更新。"));
  const create = panel("宿主入口");
  append(create, node("p", "small-text", "使用 once-scheduled-tasks Skill 创建和领取计划，通过 schedule-worker 或 schedule-tick 推进定时任务。"));
  append(screen, plans, queued, create);
}

function renderData(screen) {
  const data = model.snapshot, project = data.project;
  append(screen, heading("数据与授权", "查看当前项目的绑定范围、学习授权及本地记录。"));
  const policy = panel("项目授权", badge(project.paused ? "paused" : "enabled", project.paused ? "学习已暂停" : "项目已授权"));
  append(policy, describe([["项目 ID", project.project_id], ["工作目录", node("code", "", project.scope)],
    ["采集等级", project.mode === "evidence" ? "结构化证据" : "最小元数据"],
    ["授权修订", project.consent_version], ["最近事件", dateText(data.last_event_at)]]));
  const actions = append(node("div", "command-box"), node("p", "small-text", "授权调整在原宿主中执行。"),
    node("code", "", `python3 -m once --data-dir '<数据目录>' ${project.paused ? "resume" : "pause"} ${commandQuote(project.project_id)}`));
  policy.append(actions);
  const counts = panel("本地记录");
  const mapping = [["events", "已归档事件"], ["pending_events", "待消费事件"], ["capture_gaps", "采集缺口"],
    ["evidence", "结构化证据"], ["current_evidence", "有效期内证据"], ["tasks", "已整理任务"],
    ["runs", "运行记录"], ["corrections", "纠正记录"]];
  const grid = node("div", "count-list");
  for (const [key, title] of mapping) grid.append(append(node("div", "count-item"), node("span", "", title), node("strong", "", data.counts[key])));
  counts.append(grid);
  append(screen, append(node("div", "two-columns"), policy, counts));
}
function render() {
  syncNav();
  if (!model.snapshot) return;
  model.renderId++;
  const screen = $("screen");
  screen.replaceChildren();
  const views = {overview: renderOverview, capabilities: renderCapabilities, discovery: renderDiscovery,
    executions: renderExecutions, scheduling: renderScheduling, data: renderData};
  views[model.view](screen);
}

document.querySelectorAll("nav button").forEach(button => {
  button.addEventListener("click", () => { model.view = button.dataset.view; render(); });
});
$("refresh").addEventListener("click", refresh);
$("dialog-cancel").addEventListener("click", () => $("confirm-dialog").close());
$("confirm-dialog").addEventListener("cancel", event => {
  if ($("dialog-confirm").disabled) event.preventDefault();
});
$("dialog-confirm").addEventListener("click", async () => {
  if (!model.action || $("dialog-confirm").disabled) return;
  const {path, request} = model.action;
  $("dialog-confirm").disabled = true;
  $("dialog-cancel").disabled = true;
  try {
    const result = await api(path, request);
    if (path === "/api/action") {
      model.version = result.version;
      toast(result.state === "paused" ? "能力已暂停" : "活动版本已更新");
    } else {
      toast({pause: "计划已暂停", resume: "计划已恢复", cancel: "任务已取消"}[request.action]);
    }
  } catch (error) {
    toast(errorMessage(error.message), true);
  } finally {
    await refresh();
    model.action = null;
    $("dialog-confirm").disabled = false;
    $("dialog-cancel").disabled = false;
    $("confirm-dialog").close();
  }
});
refresh();
