import { App, applyDocumentTheme, applyHostStyleVariables, applyHostFonts } from "@modelcontextprotocol/ext-apps";
import { PanelConnection } from "./connection.mjs";

const app = new App({ name: "Codex Worker", version: "1.0.0" }, {}, { autoResize: false });
const $ = id => document.getElementById(id);
const cards = new Map();
const activeStatuses = new Set(["queued", "starting", "running", "cancelling"]);
const healthLabels = { quiet: "长时间无新进展，Codex 仍响应", retrying: "Codex 正在重试", checking: "正在核对执行状态" };
const labels = {
  queued: "排队中", starting: "启动中", running: "运行中", cancelling: "正在取消",
  completed: "已完成", succeeded: "已完成", failed: "失败", error: "失败",
  cancelled: "已取消", canceled: "已取消", timed_out: "已超时"
};
const clock = new Intl.DateTimeFormat(undefined, { hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23" });
const custom = ":custom";
let view = "tasks";
let hasSnapshot = false;
let revision = 0;
let settingsLoaded = false;
let settingsDirty = false;
let settingsOperation = null;
let models = [];

function applyHostContext(context) {
  if (context?.theme) applyDocumentTheme(context.theme);
  if (context?.styles?.variables) applyHostStyleVariables(context.styles.variables);
  if (context?.styles?.css?.fonts) applyHostFonts(context.styles.css.fonts);
}

function payload(value) {
  if (value?.isError) throw new Error(value.content?.find(item => item.text)?.text || "请求失败");
  let data = value?.structuredContent;
  if (data == null) {
    const text = value?.content?.find(item => typeof item.text === "string")?.text;
    if (text == null) throw new Error("未收到有效数据");
    data = JSON.parse(text);
  }
  while (data && typeof data === "object" && "result" in data && !Array.isArray(data.jobs) && !data.id) {
    data = data.result;
  }
  return data;
}

async function call(name, args = {}, action = false) {
  const options = action ? undefined : { timeout: 10000 };
  return payload(await connection.call(name, args, options, action));
}

function node(tag, cls, text) {
  const element = document.createElement(tag);
  if (cls) element.className = cls;
  if (text != null) element.textContent = String(text);
  return element;
}

function notice(id, text = "", error = false) {
  const element = $(id);
  element.textContent = text;
  element.classList.toggle("error", error);
}

function showError(id, error) {
  notice(id, error.message || String(error), true);
}

function dateAt(value) {
  if (value == null || value === "") return null;
  const numeric = typeof value === "number" ? value : /^\d+(\.\d+)?$/.test(value) ? Number(value) : null;
  const date = new Date(numeric == null ? value : numeric < 1e12 ? numeric * 1000 : numeric);
  return Number.isNaN(date.getTime()) ? null : date;
}

function elapsed(value) {
  if (!Number.isFinite(value) || value < 0) return "";
  const whole = Math.floor(value);
  if (whole < 60) return whole + " 秒";
  if (whole < 3600) return Math.floor(whole / 60) + " 分 " + whole % 60 + " 秒";
  return Math.floor(whole / 3600) + " 小时 " + Math.floor(whole % 3600 / 60) + " 分";
}

function selectPanel(buttons, selected) {
  for (const button of buttons) {
    const active = button === selected;
    button.setAttribute("aria-pressed", String(active));
    $(button.getAttribute("aria-controls")).hidden = !active;
  }
}

function createCard(job) {
  const article = $("job-template").content.firstElementChild.cloneNode(true);
  const pick = selector => article.querySelector(selector);
  const title = pick(".job-title");
  const detail = pick(".detail");
  const expand = pick(".expand");
  const cancel = pick(".cancel");
  const detailButtons = article.querySelectorAll("[data-detail]");
  const card = {
    article, title, detail, cancel, detailButtons, job,
    status: pick(".status"), duration: pick(".duration"),
    tab: "activity", data: null, error: "", pending: false, terminal: false, dirty: false, cancelling: false
  };
  title.id = "job-title-" + job.id;
  article.setAttribute("aria-labelledby", title.id);
  detail.id = "job-detail-" + job.id;
  expand.setAttribute("aria-controls", detail.id);
  expand.onclick = () => {
    detail.hidden = !detail.hidden;
    expand.setAttribute("aria-expanded", String(!detail.hidden));
    expand.querySelector("span").textContent = detail.hidden ? "查看详情" : "收起详情";
    if (!detail.hidden) {
      if (!card.data && !activeStatuses.has(card.job.status)) showDetail(card, "result");
      renderDetail(card);
      void refreshDetail(card);
    }
  };
  for (const button of detailButtons) {
    const section = pick('[data-part="' + button.dataset.detail + '"]');
    section.id = detail.id + "-" + button.dataset.detail;
    button.setAttribute("aria-controls", section.id);
    button.onclick = () => {
      showDetail(card, button.dataset.detail);
      renderDetail(card);
    };
  }
  cancel.onclick = async () => {
    if (!connection.online || card.cancelling) return;
    const epoch = connection.epoch;
    card.cancelling = true;
    notice("action-notice");
    updateCard(card, card.job);
    revision++;
    try {
      const summary = await call("codex_cancel", { job_id: card.job.id }, true);
      if (summary.id === card.job.id) updateCard(card, summary);
      if (cancel.hidden) expand.focus();
    } catch (error) {
      if (epoch === connection.epoch) {
        notice("action-notice", "取消结果未确认，请核对任务状态。" + error.message, true);
      }
    } finally {
      if (epoch !== connection.epoch) return;
      card.cancelling = false;
      revision++;
      updateCard(card, card.job);
      connection.refresh();
    }
  };
  return card;
}

function showDetail(card, tab) {
  card.tab = tab;
  selectPanel(card.detailButtons, Array.from(card.detailButtons).find(button => button.dataset.detail === tab));
}

function updateCard(card, job) {
  card.job = { ...card.job, ...job };
  const current = card.job;
  const status = card.cancelling && activeStatuses.has(current.status) ? "cancelling" : current.status;
  card.title.textContent = current.title || "未命名任务";
  card.status.textContent = labels[status] || status || "未知状态";
  card.article.dataset.status = status ?? "";
  const duration = elapsed(current.elapsed_sec);
  card.duration.textContent = current.started_at != null && duration
    ? (activeStatuses.has(status) ? "已运行 " : "耗时 ") + duration : "";
  card.duration.hidden = !card.duration.textContent;
  card.cancel.hidden = !activeStatuses.has(status);
  card.cancel.disabled = !connection.online || status === "cancelling";
  const message = activeStatuses.has(status) ? healthLabels[current.health] : "";
  const healthNote = card.article.querySelector(".health");
  healthNote.textContent = message || "";
  healthNote.hidden = !message;
}

function timeline(section, job) {
  if (!job.events?.length) {
    section.append(node("p", "notice", "暂无活动。"));
    return;
  }
  const list = node("ol", "timeline");
  for (const event of job.events) {
    const item = node("li");
    const date = dateAt(event.time);
    const time = node("time", "", date ? clock.format(date) : "");
    if (date) {
      time.dateTime = date.toISOString();
      time.title = date.toLocaleString();
    }
    const mark = node("span", "track");
    mark.setAttribute("aria-hidden", "true");
    item.append(time, mark, node("span", "event", event.text));
    list.append(item);
  }
  section.append(list);
}

function result(section, job) {
  const output = node("div", "detail-section");
  const placeholder = activeStatuses.has(job.status) ? "任务完成后显示输出。" : "暂无输出。";
  output.append(node("h3", "", "输出"), job.output ? node("pre", "", job.output) : node("p", "muted", placeholder));
  section.append(output);
  if (job.error) {
    const error = node("div", "detail-section");
    error.append(node("h3", "", "错误"), node("pre", "error", job.error));
    section.append(error);
  }
  if (job.files?.length) {
    const files = node("div", "detail-section");
    const list = node("ul", "files");
    for (const file of job.files) {
      const item = node("li");
      item.append(node("code", "", file.path), node("span", "", file.kind));
      list.append(item);
    }
    files.append(node("h3", "", "文件变更"), list);
    section.append(files);
  }
}

function runInfo(section, job) {
  const info = node("dl", "run-info detail-section");
  const rows = [
    ["模型", job.model ?? "跟随 Codex 配置"], ["推理强度", job.effort ?? "自动"],
    ["工作目录", job.cwd, true], ["沙箱", job.sandbox, true], ["Job ID", job.id, true],
    ["Thread ID", job.thread_id, true], ["Turn ID", job.turn_id, true],
    ["创建", dateAt(job.created_at)?.toLocaleString()], ["开始", dateAt(job.started_at)?.toLocaleString()],
    ["最近 Codex 事件", dateAt(job.last_native_event_at)?.toLocaleString()],
    ["最近探测成功", dateAt(job.last_probe_at)?.toLocaleString()],
    ["结束", dateAt(job.ended_at)?.toLocaleString()]
  ];
  for (const [label, value, code] of rows) {
    if (value == null || value === "") continue;
    const desc = node("dd");
    desc.append(code ? node("code", "", value) : document.createTextNode(value));
    info.append(node("dt", "", label), desc);
  }
  section.append(info);
}

function renderDetail(card) {
  const part = card.detail.querySelector('[data-part="' + card.tab + '"]');
  const selection = window.getSelection();
  if (selection?.toString() && part.contains(selection.anchorNode)) {
    card.dirty = true;
    return;
  }
  card.dirty = false;
  part.replaceChildren();
  const job = { ...card.data, ...card.job };
  if (card.tab === "info") runInfo(part, job);
  else if (card.error && !card.data) part.append(node("p", "notice error", card.error));
  else if (!card.data) part.append(node("p", "notice", "正在读取详情…"));
  else if (card.tab === "activity") timeline(part, job);
  else result(part, job);
  if (card.error && card.data) part.prepend(node("p", "notice error", "详情更新失败，显示上次结果。" + card.error));
}

async function refreshDetail(card) {
  if (!connection.online || card.pending || card.terminal || document.hidden || view !== "tasks" || card.detail.hidden) return;
  const epoch = connection.epoch;
  card.pending = true;
  const version = revision;
  try {
    const detail = await call("codex_result", { job_id: card.job.id, wait_sec: 0, include_events: true });
    if (epoch !== connection.epoch || version !== revision || !cards.has(card.job.id)) return;
    card.data = detail;
    card.error = "";
    card.terminal = !!detail.status && !activeStatuses.has(detail.status);
    renderDetail(card);
  } catch (error) {
    if (!document.hidden && epoch === connection.epoch && version === revision) {
      card.error = error.message || String(error);
      renderDetail(card);
    }
  } finally {
    if (epoch === connection.epoch) card.pending = false;
  }
}

function renderTasks(data) {
  if (!Array.isArray(data?.jobs)) throw new Error("任务列表格式无效");
  hasSnapshot = true;
  const list = $("jobs");
  const seen = new Set();
  list.querySelector(".empty")?.remove();
  for (const job of data.jobs) {
    if (!job?.id) continue;
    seen.add(job.id);
    let card = cards.get(job.id);
    if (!card) {
      card = createCard(job);
      cards.set(job.id, card);
      list.append(card.article);
    }
    updateCard(card, job);
    if (!card.detail.hidden) renderDetail(card);
  }
  for (const [id, card] of cards) {
    if (!seen.has(id)) {
      card.article.remove();
      cards.delete(id);
    }
  }
  if (!cards.size) list.append(node("p", "empty", "还没有任务。通过 Agent 提交任务后，这里会显示进度。"));
  notice("task-notice");
}

const connection = new PanelConnection(app, {
  visible: () => !document.hidden,
  wantsPoll: () => view === "tasks",
  async readQueue() {
    const version = revision;
    const data = await call("codex_list");
    if (version === revision) renderTasks(data);
  },
  onState(error, manual) {
    $("reconnect").hidden = !manual;
    const state = hasSnapshot ? "连接中断，当前显示上次结果。" : "暂时无法连接。";
    notice("connection-notice", error ? state + (manual ? "自动重试已结束。" : "正在重试。") + error : "", !!error);
    for (const card of cards.values()) {
      if (error) {
        if (card.cancelling) notice("action-notice", "取消结果未确认，恢复后请核对任务状态。", true);
        card.cancelling = false;
        card.pending = false;
      }
      updateCard(card, card.job);
    }
    if (error && settingsOperation === "save") notice("settings-notice", "保存结果未确认，当前保留填写的设置。", true);
    setSettingsOperation(error ? null : settingsOperation);
  },
  async onSync(recovered) {
    if (recovered) applyHostContext(app.getHostContext());
    if (document.hidden) return;
    if (view === "settings") {
      if (recovered) await readSettings();
    } else {
      for (const card of cards.values()) await refreshDetail(card);
    }
  }
});
$("reconnect").onclick = () => connection.retry();

function modelId() {
  return $("model").value === custom ? $("custom-model").value.trim() : $("model").value;
}

function updateEfforts(preferred = $("effort").value) {
  const model = models.find(item => item.model === modelId());
  const efforts = model?.supportedReasoningEfforts.map(item => item.reasoningEffort) ?? [];
  const automatic = model?.defaultReasoningEffort ? "自动（" + model.defaultReasoningEffort + "）" : "自动";
  $("effort").replaceChildren(new Option(automatic, ""), ...efforts.map(value => new Option(value, value)));
  $("effort").value = efforts.includes(preferred) ? preferred : "";
}

function showCustom() {
  const show = $("model").value === custom;
  $("custom-model-field").hidden = !show;
  $("custom-model").disabled = !show;
  $("custom-model").required = show;
}

function setModelOptions(selected, keepCustom = false) {
  const known = models.some(item => item.model === selected);
  const selectedCustom = keepCustom || Boolean(selected && !known);
  $("model").replaceChildren(
    new Option("跟随 Codex 配置", ""),
    ...models.map(item => new Option(item.displayName || item.model, item.model)),
    new Option("自定义模型…", custom)
  );
  $("model").value = selectedCustom ? custom : selected ?? "";
  if (selectedCustom && !keepCustom) $("custom-model").value = selected;
  showCustom();
}

function setSettingsOperation(operation) {
  settingsOperation = operation;
  const refreshingModels = operation === "refresh";
  $("settings-fields").disabled = !settingsLoaded || operation === "read" || operation === "save";
  $("model-refresh").disabled = !connection.online || refreshingModels;
  $("model-refresh").setAttribute("aria-busy", String(refreshingModels));
  $("save-settings").disabled = !connection.online || refreshingModels;
}

async function readSettings() {
  if (!connection.online || settingsOperation || settingsDirty) return;
  const epoch = connection.epoch;
  setSettingsOperation("read");
  notice("settings-notice", "正在读取设置…");
  try {
    const [settings, catalog] = await Promise.allSettled([call("codex_settings"), call("codex_models", { refresh: false })]);
    if (epoch !== connection.epoch) return;
    if (settings.status === "rejected") throw settings.reason;
    if (catalog.status === "fulfilled") models = catalog.value.models;
    $("custom-model").value = "";
    setModelOptions(settings.value.model);
    updateEfforts(settings.value.effort);
    $("limit").value = String(settings.value.limit);
    settingsLoaded = true;
    if (catalog.status === "rejected") notice("settings-notice", "请刷新模型列表。", true);
    else notice("settings-notice");
  } catch (error) {
    showError("settings-notice", error);
  } finally {
    if (epoch === connection.epoch) setSettingsOperation(null);
  }
}

$("model-refresh").onclick = async () => {
  if (!connection.online || settingsOperation) return;
  const epoch = connection.epoch;
  setSettingsOperation("refresh");
  notice("settings-notice", "正在刷新…");
  try {
    const catalog = await call("codex_models", { refresh: true }, true);
    const selected = modelId();
    const keepCustom = $("model").value === custom;
    const effort = $("effort").value;
    models = catalog.models;
    setModelOptions(selected, keepCustom);
    updateEfforts(effort);
    if (effort !== $("effort").value) settingsDirty = true;
    notice("settings-notice", models.length ? "模型列表已更新" : "未返回可选模型");
  } catch (error) {
    if (epoch === connection.epoch) showError("settings-notice", error);
  } finally {
    if (epoch === connection.epoch) setSettingsOperation(null);
  }
};

$("model").onchange = () => {
  showCustom();
  updateEfforts();
  if (!$("custom-model").disabled) $("custom-model").focus();
};
$("custom-model").oninput = () => {
  $("custom-model").setCustomValidity("");
  updateEfforts();
};
$("settings-form").oninput = () => {
  settingsDirty = true;
  if (settingsOperation !== "refresh") notice("settings-notice");
};
$("settings-form").onsubmit = async event => {
  event.preventDefault();
  if (!connection.online || !settingsLoaded || settingsOperation) return;
  const epoch = connection.epoch;
  const model = modelId();
  if ($("model").value === custom && !model) {
    $("custom-model").setCustomValidity("请输入模型 ID。");
    $("custom-model").reportValidity();
    return;
  }
  setSettingsOperation("save");
  try {
    await call("codex_settings", { settings: { model: model || null, effort: $("effort").value || null, concurrency: Number($("limit").value) } }, true);
    if ($("model").value === custom) $("custom-model").value = model;
    settingsDirty = false;
    notice("settings-notice", "已保存");
  } catch (error) {
    if (epoch === connection.epoch) notice("settings-notice", "保存结果未确认。" + error.message, true);
  } finally {
    if (epoch === connection.epoch) setSettingsOperation(null);
  }
};

const viewButtons = document.querySelectorAll("#view-nav button");
for (const button of viewButtons) {
  button.onclick = () => {
    if (view === button.dataset.view) return;
    view = button.dataset.view;
    selectPanel(viewButtons, button);
    if (view === "settings") {
      connection.schedule();
      void readSettings();
    } else {
      connection.refresh();
    }
  };
}

app.ontoolresult = response => {
  if (connection.disposed || connection.failures) return;
  try {
    const data = payload(response);
    if (!Array.isArray(data?.jobs)) return;
    // Repeated monitor calls update the same tab. Fetch the current queue since
    // the notification itself carries no connection generation or snapshot revision.
    connection.refresh();
  } catch (error) {
    showError("task-notice", error);
  }
};
app.onhostcontextchanged = applyHostContext;
document.addEventListener("selectionchange", () => {
  for (const card of cards.values()) {
    if (card.dirty && !window.getSelection()?.toString()) renderDetail(card);
  }
});
document.addEventListener("visibilitychange", () => {
  connection.schedule();
  if (!document.hidden && (!connection.online || view === "tasks")) connection.refresh();
});
window.addEventListener("pagehide", event => {
  if (!event.persisted) connection.dispose();
});
connection.refresh();
