import { App, applyDocumentTheme, applyHostStyleVariables, applyHostFonts } from "@modelcontextprotocol/ext-apps";
import { PanelConnection } from "./connection.mjs";
import { MAX_AUTO_EXPAND_CHARS, classifyCommand, fitFileAndDir, selectTimelineEvents, sortJobsForDisplay, summarizeFileChanges } from "./view-helpers.mjs";

const app = new App({ name: "Codex Worker", version: "1.0.0" }, {}, { autoResize: false });
const $ = id => document.getElementById(id);
const cards = new Map();
const activeStatuses = new Set(["queued", "starting", "running", "cancelling"]);
const healthLabels = { quiet: "长时间无新进展，Codex 仍响应", retrying: "Codex 正在重试", checking: "正在核对执行状态" };
const labels = {
  queued: "排队中", starting: "启动中", running: "运行中", cancelling: "正在取消",
  completed: "已完成", succeeded: "已完成", failed: "失败", error: "失败",
  cancelled: "已取消", canceled: "已取消", timed_out: "已超时", interrupted: "已中断"
};
const tokenNumber = new Intl.NumberFormat();
const custom = ":custom";
let view = "tasks";
let hasSnapshot = false;
let revision = 0;
let settingsLoaded = false;
let settingsDirty = false;
let settingsOperation = null;
let models = [];
let activeConfirm = null;
let clearingChat = false;
let maintenanceBusy = null;
let cacheStateText = "";
let historyClearStateText = "";

function applyHostContext(context) {
  if (context?.theme) applyDocumentTheme(context.theme);
  if (context?.styles?.variables) applyHostStyleVariables(context.styles.variables);
  if (context?.styles?.css?.fonts) applyHostFonts(context.styles.css.fonts);
}

function payload(value) {
  if (value?.isError) {
    const error = new Error(value.content?.find(item => item.text)?.text || "请求失败");
    error.code = value.structuredContent?.code;
    throw error;
  }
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
  const deleteControls = pick(".delete-controls");
  const detailButtons = article.querySelectorAll("[data-detail]");
  const card = {
    article, title, detail, expand, cancel, deleteControls, detailButtons, job,
    status: pick(".status"), duration: pick(".duration"), divider: pick(".duration-divider"),
    tab: "activity", data: null, error: "", pending: false, terminal: false, dirty: false, cancelling: false, deleting: false,
    expandedCommands: new Set(),
    history: {
      jobId: job.id,
      list: pick(".history-turns"), status: pick(".history-notice"), more: pick(".history-more"), result: pick(".history-result"),
      turns: [], rendered: new Map(), messageIndex: 0, cursor: null, version: null, loaded: false, paged: false,
      request: null, nextPageFailed: false, reloadRequired: false, error: "", notice: "", dirty: true,
      outputKey: null, changesKey: null, outputHost: null, changesBox: null, changesInitialized: false, changesUserToggled: false,
      expandedDiffPath: null, fileDiffs: new Map(), diffRequests: new Set(), lastJob: job
    }
  };
  pick(".job-id").textContent = job.id;
  card.history.more.onclick = () => void refreshHistory(card, {
    older: !!card.history.cursor && (!card.history.error || card.history.nextPageFailed),
    reload: card.history.reloadRequired, retry: true
  });
  title.id = "job-title-" + job.id;
  article.setAttribute("aria-labelledby", title.id);
  detail.id = "job-detail-" + job.id;
  expand.setAttribute("aria-controls", detail.id);
  expand.onclick = () => {
    detail.hidden = !detail.hidden;
    expand.setAttribute("aria-expanded", String(!detail.hidden));
    expand.querySelector("span").textContent = detail.hidden ? "查看详情" : "收起详情";
    if (!detail.hidden) {
      if (!card.opened && !activeStatuses.has(card.job.status)) showDetail(card, "history");
      card.opened = true;
      renderDetail(card);
      void refreshDetail(card);
      void refreshHistory(card, { retry: true });
    }
  };
  for (const button of detailButtons) {
    const section = pick('[data-part="' + button.dataset.detail + '"]');
    section.id = detail.id + "-" + button.dataset.detail;
    button.setAttribute("aria-controls", section.id);
    button.onclick = () => {
      showDetail(card, button.dataset.detail);
      renderDetail(card);
      if (button.dataset.detail === "history" && card.history.changesBox) {
        requestAnimationFrame(() => relayoutChangePaths(card.history.changesBox));
      }
      void refreshHistory(card, { retry: true });
    };
  }
  cancel.onclick = async () => {
    if (!connection.online || card.cancelling) return;
    const epoch = connection.epoch;
    card.cancelling = true;
    if (activeConfirm === card.job.id) activeConfirm = null;
    notice("action-notice");
    updateCard(card, card.job);
    renderTasksBar();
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
      renderTasksBar();
      connection.refresh();
    }
  };
  return card;
}

function showDetail(card, tab) {
  card.tab = tab;
  selectPanel(card.detailButtons, Array.from(card.detailButtons).find(button => button.dataset.detail === tab));
}

function removeCardElement(card) {
  card.history.changesBox?.resizeObserver?.disconnect();
  card.article.remove();
  cards.delete(card.job.id);
}

function syncAllControls() {
  for (const card of cards.values()) updateCard(card, card.job);
  renderTasksBar();
  renderMaintenance();
}

async function deleteSingleJob(card) {
  if (!connection.online || card.deleting) return;
  const epoch = connection.epoch;
  const hadFocus = card.article.contains(document.activeElement);
  const nextSibling = card.article.nextElementSibling;
  const prevSibling = card.article.previousElementSibling;
  activeConfirm = null;
  card.deleting = true;
  notice("action-notice");
  syncAllControls();
  revision++;
  try {
    await call("codex_delete_jobs", { job_id: card.job.id }, true);
    if (epoch !== connection.epoch) return;
    removeCardElement(card);
    if (!cards.size) {
      const list = $("jobs");
      if (!list.querySelector(".empty")) list.append(node("p", "empty", "还没有任务。通过 Agent 提交任务后，这里会显示进度。"));
    }
    renderTasksBar();
    if (hadFocus) {
      const fallback = nextSibling?.querySelector(".expand")
        ?? prevSibling?.querySelector(".expand")
        ?? $("tasks-bar-actions")?.querySelector("button")
        ?? document.querySelector("#view-nav button");
      fallback?.focus();
    }
  } catch (error) {
    if (epoch === connection.epoch) {
      notice("action-notice", "删除失败。" + (error.message || String(error)), true);
    }
  } finally {
    if (epoch !== connection.epoch) return;
    card.deleting = false;
    revision++;
    syncAllControls();
    connection.refresh();
  }
}

async function clearChatFinished() {
  if (!connection.online || clearingChat) return;
  const epoch = connection.epoch;
  activeConfirm = null;
  clearingChat = true;
  notice("action-notice");
  syncAllControls();
  revision++;
  try {
    await call("codex_delete_jobs", { clear_finished: true }, true);
    if (epoch !== connection.epoch) return;
    for (const card of Array.from(cards.values())) {
      if (!activeStatuses.has(card.job.status)) removeCardElement(card);
    }
    if (!cards.size) {
      const list = $("jobs");
      if (!list.querySelector(".empty")) list.append(node("p", "empty", "还没有任务。通过 Agent 提交任务后，这里会显示进度。"));
    }
    renderTasksBar();
  } catch (error) {
    if (epoch === connection.epoch) {
      notice("action-notice", "清理失败。" + (error.message || String(error)), true);
    }
  } finally {
    if (epoch !== connection.epoch) return;
    clearingChat = false;
    revision++;
    syncAllControls();
    connection.refresh();
  }
}

function renderCardDeleteControls(card, status) {
  const host = card.deleteControls;
  const active = activeStatuses.has(status);
  host.hidden = active;
  if (active) {
    host.replaceChildren();
    return;
  }
  const disabled = !connection.online || card.deleting || clearingChat;
  const confirming = activeConfirm === card.job.id;
  const key = `${confirming ? "confirm" : "idle"}:${disabled}`;
  if (host.dataset.state === key) return;
  host.dataset.state = key;
  host.replaceChildren();
  if (confirming) {
    const cancelBtn = createIconButton("close", "取消", "", () => {
      activeConfirm = null;
      syncAllControls();
    });
    const confirmBtn = createIconButton("check", "确认删除记录", "icon-btn-danger", () => {
      void deleteSingleJob(card);
    });
    cancelBtn.disabled = disabled;
    confirmBtn.disabled = disabled;
    host.append(cancelBtn, confirmBtn);
  } else {
    const deleteBtn = createIconButton("trash", "删除记录", "", () => {
      activeConfirm = card.job.id;
      notice("action-notice");
      syncAllControls();
    });
    deleteBtn.disabled = disabled;
    host.append(deleteBtn);
  }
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
  card.divider.hidden = card.duration.hidden;
  const isEphemeral = Boolean(current.ephemeral);
  card.article.dataset.ephemeral = isEphemeral ? "true" : "false";
  if (isEphemeral) card.article.setAttribute("aria-description", "临时会话");
  else card.article.removeAttribute("aria-description");
  card.cancel.hidden = !activeStatuses.has(status);
  card.cancel.disabled = !connection.online || status === "cancelling";
  renderCardDeleteControls(card, status);
  const message = activeStatuses.has(status) ? healthLabels[current.health] : "";
  const healthNote = card.article.querySelector(".health");
  healthNote.textContent = message || "";
  healthNote.hidden = !message;
}

function renderTasksBar() {
  const bar = $("tasks-bar");
  const summary = $("tasks-summary");
  const actions = $("tasks-bar-actions");
  if (!bar || !summary || !actions) return;
  let finishedCount = 0;
  for (const card of cards.values()) {
    const status = card.cancelling && activeStatuses.has(card.job.status) ? "cancelling" : card.job.status;
    if (!activeStatuses.has(status)) finishedCount++;
  }
  if (!finishedCount) {
    bar.hidden = true;
    actions.replaceChildren();
    actions.dataset.state = "";
    if (activeConfirm === "clear-chat") activeConfirm = null;
    return;
  }
  bar.hidden = false;
  const confirming = activeConfirm === "clear-chat";
  const disabled = !connection.online || clearingChat;
  summary.textContent = confirming ? `清理 ${finishedCount} 条已结束？` : `已结束 ${finishedCount}`;
  const key = `${confirming ? "confirm" : "idle"}:${disabled}`;
  if (actions.dataset.state === key) return;
  actions.dataset.state = key;
  actions.replaceChildren();
  if (confirming) {
    const cancelBtn = createIconButton("close", "取消", "", () => {
      activeConfirm = null;
      syncAllControls();
    });
    const confirmBtn = createIconButton("check", "确认清理本聊天已结束任务", "icon-btn-danger", () => {
      void clearChatFinished();
    });
    cancelBtn.disabled = disabled;
    confirmBtn.disabled = disabled;
    actions.append(cancelBtn, confirmBtn);
  } else {
    const clearBtn = createIconButton("sweep", "清理本聊天已结束任务", "icon-btn-outline", () => {
      activeConfirm = "clear-chat";
      notice("action-notice");
      syncAllControls();
    });
    clearBtn.disabled = disabled;
    actions.append(clearBtn);
  }
}

function renderActivity(card, section, job) {
  const commands = Array.isArray(job.commands) ? job.commands : [];
  if (!commands.length) {
    if (activeStatuses.has(job.status)) {
      const statusRow = node("div", "activity-status");
      const dot = node("span", "cmd-dot running");
      dot.setAttribute("aria-hidden", "true");
      statusRow.append(dot, node("span", "", job.activity || "正在运行"));
      section.append(statusRow);
      return;
    }
    const emptyText = job.restored
      ? (job.ephemeral
        ? "临时会话在重启时中断，无历史可恢复。"
        : "此任务记录恢复自重启前，详细活动未保留；可在「历史」页查看 Codex 原生会话。")
      : "暂无活动。";
    section.append(node("p", "notice", emptyText));
    return;
  }

  const list = node("ol", "activity-list");
  if (job.commands_omitted > 0) {
    const omittedItem = node("li", "activity-ellipsis", `……（已省略 ${job.commands_omitted} 条）`);
    omittedItem.setAttribute("aria-label", `已省略更早的 ${job.commands_omitted} 条命令`);
    list.append(omittedItem);
  }

  for (const entry of selectTimelineEvents(commands.map((cmd, idx) => ({ cmd, idx })))) {
    if (entry.ellipsis) {
      const omittedItem = node("li", "activity-ellipsis", `……（已省略 ${entry.omitted} 条）`);
      omittedItem.setAttribute("aria-label", `已省略中间 ${entry.omitted} 条命令`);
      omittedItem.title = `已省略中间 ${entry.omitted} 条命令`;
      list.append(omittedItem);
      continue;
    }
    const { cmd, idx } = entry.event;
    const { state, prefix, badge } = classifyCommand(cmd);
    const expanded = card.expandedCommands.has(idx);
    const commandText = String(cmd?.command ?? "");

    const li = node("li");
    const btn = node("button", "activity-cmd");
    btn.type = "button";
    btn.title = commandText;
    btn.setAttribute("aria-expanded", String(expanded));

    const main = node("span", "activity-cmd-main");
    const dot = node("span", "cmd-dot " + state);
    dot.setAttribute("aria-hidden", "true");
    const text = node("span", "cmd-text " + state + (expanded ? " expanded" : ""), prefix + commandText);
    main.append(dot, text);
    btn.append(main);

    if (badge) {
      btn.append(node("span", "cmd-code", badge));
    }

    btn.onclick = () => {
      if (card.expandedCommands.has(idx)) card.expandedCommands.delete(idx);
      else card.expandedCommands.add(idx);
      renderDetail(card);
    };

    li.append(btn);
    list.append(li);
  }
  section.append(list);
}

const kindLabels = { add: "新增", del: "删除", mod: "修改" };
const SVG_NS = "http://www.w3.org/2000/svg";
const measureCanvas = document.createElement("canvas");
const measureCtx = measureCanvas.getContext("2d");

function svgNode(tag, attrs = {}) {
  const el = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, String(v));
  return el;
}

const ICON_PATHS = {
  trash: [
    ["path", { d: "M3 6h18" }],
    ["path", { d: "M8 6V4a1 1 0 0 1 1-1h6a1 1 0 0 1 1 1v2" }],
    ["path", { d: "M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6" }],
    ["path", { d: "M10 11v6M14 11v6" }]
  ],
  sweep: [
    ["path", { d: "M3 6h18" }],
    ["path", { d: "M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6" }],
    ["path", { d: "M8 6V4a1 1 0 0 1 1-1h6a1 1 0 0 1 1 1v2" }],
    ["path", { d: "M9.5 12.5 14.5 17.5M14.5 12.5 9.5 17.5" }]
  ],
  check: [["path", { d: "M20 6 9 17l-5-5" }]],
  close: [["path", { d: "M18 6 6 18M6 6l12 12" }]]
};

function createIconButton(iconKey, label, extraClass, onClick) {
  const btn = node("button", "icon-btn" + (extraClass ? " " + extraClass : ""));
  btn.type = "button";
  btn.title = label;
  btn.setAttribute("aria-label", label);
  const svg = svgNode("svg", {
    viewBox: "0 0 24 24",
    fill: "none",
    stroke: "currentColor",
    "stroke-width": iconKey === "check" || iconKey === "close" ? 2 : 1.8,
    "stroke-linecap": "round",
    "stroke-linejoin": "round",
    "aria-hidden": "true"
  });
  for (const [tag, attrs] of ICON_PATHS[iconKey] ?? []) svg.append(svgNode(tag, attrs));
  btn.append(svg);
  btn.onclick = onClick;
  return btn;
}

function createFileIcon(relPath, tone) {
  const ext = String(relPath || "").split(".").pop().toLowerCase();
  const svg = svgNode("svg", {
    viewBox: "0 0 24 24",
    class: "file-icon" + (tone === "del" ? " del" : ""),
    "aria-hidden": "true",
    fill: "none"
  });
  if (["js", "mjs", "cjs", "jsx"].includes(ext)) {
    svg.style.color = "var(--warn)";
    const text = svgNode("text", { x: 4, y: 17, "font-size": 12, "font-weight": 800, "font-family": "ui-sans-serif, system-ui, sans-serif", fill: "currentColor" });
    text.textContent = "JS";
    svg.append(text);
    return svg;
  }
  if (["ts", "tsx"].includes(ext)) {
    svg.style.color = "var(--accent)";
    const text = svgNode("text", { x: 4, y: 17, "font-size": 12, "font-weight": 800, "font-family": "ui-sans-serif, system-ui, sans-serif", fill: "currentColor" });
    text.textContent = "TS";
    svg.append(text);
    return svg;
  }
  if (["md", "mdx"].includes(ext)) {
    svg.style.color = "var(--accent)";
    const text = svgNode("text", { x: 1, y: 17, "font-size": 11, "font-weight": 800, "font-family": "ui-sans-serif, system-ui, sans-serif", fill: "currentColor" });
    text.textContent = "M";
    svg.append(
      text,
      svgNode("path", { d: "M17 7v9m0 0-3-3m3 3 3-3", stroke: "currentColor", "stroke-width": 2, "stroke-linecap": "round", "stroke-linejoin": "round" })
    );
    return svg;
  }
  if (ext === "go") {
    svg.style.color = "var(--accent)";
    const text = svgNode("text", { x: 2, y: 17, "font-size": 11, "font-weight": 800, "font-family": "ui-sans-serif, system-ui, sans-serif", fill: "currentColor" });
    text.textContent = "GO";
    svg.append(text);
    return svg;
  }
  if (ext === "py") {
    svg.style.color = "var(--ok)";
    svg.append(
      svgNode("path", { d: "M12 3c-3 0-3 1.5-3 3v2h6v1H7.5C5.5 9 4 10.5 4 13s1.5 4 3.5 4H9v-2c0-1.5 1-2.5 2.5-2.5h4c1 0 1.5-.8 1.5-1.8V6c0-1.8-1.5-3-5-3Z", fill: "currentColor" }),
      svgNode("path", { d: "M12 21c3 0 3-1.5 3-3v-2H9v-1h7.5c2 0 3.5-1.5 3.5-4s-1.5-4-3.5-4H15v2c0 1.5-1 2.5-2.5 2.5h-4C7.5 11.5 7 12.3 7 13.3V18c0 1.8 1.5 3 5 3Z", fill: "currentColor", opacity: ".78" })
    );
    return svg;
  }
  svg.setAttribute("stroke", "currentColor");
  svg.setAttribute("stroke-width", "1.8");
  svg.setAttribute("stroke-linecap", "round");
  svg.setAttribute("stroke-linejoin", "round");
  if (["yaml", "yml", "json", "toml"].includes(ext)) {
    svg.style.color = "var(--warn)";
    svg.append(
      svgNode("path", { d: "M8 3H6a2 2 0 0 0-2 2v4a2 2 0 0 1-2 2 2 2 0 0 1 2 2v4a2 2 0 0 0 2 2h2" }),
      svgNode("path", { d: "M16 3h2a2 2 0 0 1 2 2v4a2 2 0 0 0 2 2 2 2 0 0 0-2 2v4a2 2 0 0 1-2 2h-2" })
    );
    return svg;
  }
  if (["png", "jpg", "jpeg", "webp", "gif", "svg"].includes(ext)) {
    svg.style.color = "var(--ok)";
    svg.append(
      svgNode("rect", { x: 3, y: 3, width: 18, height: 18, rx: 2 }),
      svgNode("circle", { cx: 9, cy: 9, r: 2 }),
      svgNode("path", { d: "m21 15-5-5L5 21" })
    );
    return svg;
  }
  svg.style.color = "var(--muted)";
  svg.append(
    svgNode("path", { d: "M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z" }),
    svgNode("polyline", { points: "14 2 14 8 20 8" }),
    svgNode("line", { x1: 8, y1: 13, x2: 16, y2: 13 }),
    svgNode("line", { x1: 8, y1: 17, x2: 13, y2: 17 })
  );
  return svg;
}

function renderStatNumbers(container, added, removed) {
  container.append(
    node("span", "diff-add", "+" + tokenNumber.format(added)),
    node("span", "diff-del", "-" + tokenNumber.format(removed))
  );
}

function fontOf(el) {
  const style = getComputedStyle(el);
  return `${style.fontWeight || "400"} ${style.fontSize || "12px"} ${style.fontFamily || "sans-serif"}`;
}

function relayoutChangePaths(box) {
  if (!box?.pathSlots?.length || !measureCtx) return;
  for (const slot of box.pathSlots) {
    const width = slot.pathEl.clientWidth;
    if (width <= 0) continue;
    const nameFont = fontOf(slot.nameEl);
    const dirFont = fontOf(slot.dirEl);
    const { file, dir } = fitFileAndDir(
      slot.rel,
      Math.max(24, width - 2),
      text => {
        measureCtx.font = nameFont;
        return measureCtx.measureText(text).width;
      },
      text => {
        measureCtx.font = dirFont;
        return measureCtx.measureText(text).width;
      }
    );
    slot.nameEl.textContent = file;
    slot.dirEl.textContent = dir;
    slot.dirEl.hidden = !dir;
  }
}

function renderDiffCode(diffText) {
  const pre = node("pre", "diff-code");
  const lines = diffText.split("\n");
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    let cls = "";
    if (line.startsWith("+") && !line.startsWith("+++")) cls = "diff-line-add";
    else if (line.startsWith("-") && !line.startsWith("---")) cls = "diff-line-del";
    else if (line.startsWith("@@")) cls = "diff-line-hunk";
    const span = node("span", cls, i + 1 < lines.length ? line + "\n" : line);
    pre.append(span);
  }
  return pre;
}

async function toggleFileDiff(history, path) {
  if (history.expandedDiffPath === path) {
    history.expandedDiffPath = null;
    updateChangesBox(history, history.lastJob);
    return;
  }
  if (history.fileDiffs.has(path)) {
    if (!history.fileDiffs.get(path)) return;
    history.expandedDiffPath = path;
    updateChangesBox(history, history.lastJob);
    return;
  }
  if (!connection.online || history.diffRequests.has(path)) return;
  const epoch = connection.epoch;
  history.diffRequests.add(path);
  try {
    const data = await call("codex_diff", { job_id: history.jobId, path, limit: 262144 });
    if (epoch !== connection.epoch) return;
    const text = typeof data?.diff === "string" ? data.diff : "";
    history.fileDiffs.set(path, text);
    if (text) {
      history.expandedDiffPath = path;
      updateChangesBox(history, history.lastJob);
    }
  } catch {
    // Silent fallback on diff fetch failure per UI preference.
    if (epoch === connection.epoch) history.fileDiffs.set(path, "");
  } finally {
    history.diffRequests.delete(path);
  }
}

function createChangesBox(history) {
  const details = document.createElement("details");
  details.className = "changes-box";
  const summary = document.createElement("summary");
  summary.className = "changes-head";
  summary.onclick = () => {
    history.changesUserToggled = true;
    requestAnimationFrame(() => {
      if (details.open) relayoutChangePaths(history.changesBox);
    });
  };
  const titleWrap = node("span", "changes-title-wrap");
  const title = node("span", "changes-title", "变更范围");
  const count = node("span", "changes-count");
  titleWrap.append(title, count);
  const totals = node("span", "diff-stats changes-totals");
  summary.append(titleWrap, totals);

  const body = node("div", "changes-body");
  const list = node("ul", "changes-list");
  body.append(list);
  details.append(summary, body);
  const box = { details, count, totals, list, pathSlots: [], resizeObserver: null };
  if (typeof ResizeObserver === "function") {
    box.resizeObserver = new ResizeObserver(() => relayoutChangePaths(box));
    box.resizeObserver.observe(list);
  }
  return box;
}

function updateChangesBox(history, job) {
  history.lastJob = job;
  const summary = summarizeFileChanges(job.files, job.files_omitted, undefined, job.cwd || "");
  const showBox = summary.totalFiles > 0;
  if (!showBox) {
    if (history.changesBox?.details.isConnected) history.changesBox.details.remove();
    return;
  }
  history.changesBox ??= createChangesBox(history);
  const box = history.changesBox;
  if (!history.changesInitialized) {
    if (!history.changesUserToggled) box.details.open = !summary.defaultCollapsed;
    history.changesInitialized = true;
  }

  box.count.textContent = `${summary.totalFiles}${summary.omittedFiles ? `+${summary.omittedFiles}` : ""} 个文件`;
  box.totals.replaceChildren();
  if (summary.hasLineStats) {
    renderStatNumbers(box.totals, summary.totalAdded, summary.totalRemoved);
  }
  box.totals.hidden = !box.totals.childElementCount;

  const fragment = document.createDocumentFragment();
  const slots = [];
  for (const entry of summary.entries) {
    const li = node("li", "change-item");
    const cachedDiff = history.fileDiffs.get(entry.path);
    const interactive = Boolean(job.has_diff) && cachedDiff !== "";
    const row = document.createElement(interactive ? "button" : "div");
    row.className = "change-row";
    if (interactive) {
      row.type = "button";
      row.setAttribute("aria-expanded", String(history.expandedDiffPath === entry.path));
      row.onclick = () => void toggleFileDiff(history, entry.path);
    }
    row.title = entry.relativePath || entry.path;

    const left = node("span", "change-file");
    const pathEl = node("span", "change-path" + (entry.tone === "del" ? " deleted" : ""));
    const nameEl = node("span", "change-name");
    const dirEl = node("span", "change-dir");
    pathEl.append(nameEl, dirEl);
    left.append(createFileIcon(entry.relativePath || entry.path, entry.tone), pathEl);

    const right = node("span", "change-stat");
    if (entry.added !== null && entry.removed !== null) {
      const nums = node("span", "diff-stats");
      renderStatNumbers(nums, entry.added, entry.removed);
      right.append(nums);
    } else {
      right.append(node("span", "change-kind " + entry.tone, kindLabels[entry.tone] || entry.kind || "修改"));
    }
    row.append(left, right);
    li.append(row);

    if (interactive && history.expandedDiffPath === entry.path && cachedDiff) {
      const diffBox = node("div", "change-diff");
      const bar = node("div", "change-diff-bar");
      const closeBtn = node("button", "change-diff-close", "收起");
      closeBtn.type = "button";
      closeBtn.onclick = () => {
        history.expandedDiffPath = null;
        updateChangesBox(history, history.lastJob);
      };
      bar.append(closeBtn);
      diffBox.append(bar, renderDiffCode(cachedDiff));
      li.append(diffBox);
    }

    fragment.append(li);
    slots.push({ rel: entry.relativePath || entry.path, pathEl, dirEl, nameEl });
  }
  box.pathSlots = slots;
  box.list.replaceChildren(fragment);

  if (!box.details.isConnected) history.result.append(box.details);
  requestAnimationFrame(() => relayoutChangePaths(box));
}

function updateHistoryOutput(history, card, job, outputText) {
  history.outputHost ??= node("div", "history-output-host");
  history.outputHost.replaceChildren();
  if (card.error) history.outputHost.append(node("p", "notice error", "详情更新失败。" + card.error));
  if (outputText) {
    const output = node("div", "detail-section");
    output.append(node("h3", "", "输出"), node("pre", "", outputText));
    history.outputHost.append(output);
  }
  if (job.error) {
    const error = node("div", "detail-section");
    error.append(node("h3", "", "错误"), node("pre", "error", job.error));
    history.outputHost.append(error);
  }
  if (history.outputHost.childElementCount) {
    if (history.changesBox?.details.isConnected) {
      history.result.insertBefore(history.outputHost, history.changesBox.details);
    } else if (!history.outputHost.isConnected) {
      history.result.prepend(history.outputHost);
    }
  } else if (history.outputHost.isConnected) {
    history.outputHost.remove();
  }
}

function keepOrder(parent, elements) {
  for (const [index, element] of elements.entries()) {
    const child = parent.children[index];
    if (element !== child) parent.insertBefore(element, child ?? null);
  }
  while (parent.children.length > elements.length) parent.lastElementChild.remove();
}

function renderMessage(message) {
  const lines = message.text.split("\n", 7);
  const collapsible = lines.length > 6 || message.text.length > 240 || !!message.cursor;
  const preview = lines.slice(0, 6).join("\n").slice(0, 240).replace(/[\ud800-\udbff]$/, "");
  const text = collapsible && !message.expanded ? preview.trimEnd() + "…" : message.text;
  if (message.content.data !== text) {
    if (text.startsWith(message.content.data)) message.content.appendData(text.slice(message.content.length));
    else message.content.data = text;
  }
  message.toggle.hidden = !collapsible;
  message.toggleLabel.textContent = message.expanded ? "收起全文" : "展开全文";
  message.toggle.setAttribute("aria-expanded", String(message.expanded));
  message.status.textContent = message.expanded
    ? message.error || (message.request ? "正在读取全文…" : message.pausedNotice || "")
    : "";
  message.status.classList.toggle("error", !!message.error);
  message.retry.hidden = !message.expanded || !message.cursor || !!message.request;
  message.retry.textContent = message.reloadRequired ? "重新读取历史" : "继续读取全文";
  message.footer.hidden = message.toggle.hidden && message.retry.hidden;
}

function createMessage(card, role) {
  const user = role === "user";
  const element = node("div", user ? "history-message user" : "history-message");
  element.setAttribute("role", "group");
  element.setAttribute("aria-label", user ? "用户消息" : "助手回复");
  const body = node("div", "message-text");
  body.id = card.detail.id + "-message-" + ++card.history.messageIndex;
  const content = document.createTextNode("");
  body.append(content);
  const status = node("p", "message-state settings-message");
  status.setAttribute("role", "status");
  const footer = node("div", "message-footer");
  const retry = node("button", "history-control", "继续读取全文");
  const toggle = node("button", "history-control message-toggle");
  const toggleLabel = node("span", "message-toggle-label", "展开全文");
  const toggleIcon = svgNode("svg", {
    viewBox: "0 0 24 24",
    fill: "none",
    stroke: "currentColor",
    "stroke-width": 1.8,
    "stroke-linecap": "round",
    "stroke-linejoin": "round",
    "aria-hidden": "true"
  });
  toggleIcon.append(svgNode("path", { d: "m6 9 6 6 6-6" }));
  toggle.append(toggleLabel, toggleIcon);
  retry.type = toggle.type = "button";
  toggle.setAttribute("aria-controls", body.id);
  footer.append(retry, toggle);
  element.append(body, status, footer);
  const message = { element, content, footer, toggle, toggleLabel, retry, status, role, expanded: false, request: null, pausedNotice: "" };
  toggle.onclick = () => {
    message.expanded = !message.expanded;
    renderMessage(message);
    if (message.expanded) void refreshMessage(card, message);
  };
  retry.onclick = () => {
    toggle.focus();
    if (message.reloadRequired) void refreshHistory(card, { reload: true });
    else void refreshMessage(card, message);
  };
  return message;
}

async function refreshMessage(card, message) {
  if (!message.cursor || message.request || message.reloadRequired || !connection.online) return;
  const epoch = connection.epoch;
  const request = {};
  message.request = request;
  message.error = "";
  message.pausedNotice = "";
  const startLength = message.text.length;
  const valid = () => epoch === connection.epoch && message.request === request && cards.get(card.job.id) === card;
  const visited = new Set();
  renderMessage(message);
  try {
    while (valid() && message.expanded && message.cursor && !card.detail.hidden && card.tab === "history" && view === "tasks" && !document.hidden) {
      if (visited.has(message.cursor)) throw new Error("全文续读没有进展。");
      visited.add(message.cursor);
      const data = await call("codex_history", { job_id: card.job.id, cursor: message.cursor });
      if (!valid()) return;
      if (typeof data?.text !== "string") throw new Error(data?.notice || "未收到全文内容。");
      message.text += data.text;
      message.cursor = data.next_cursor || null;
      if (message.cursor && message.text.length - startLength >= MAX_AUTO_EXPAND_CHARS) {
        message.pausedNotice = `已加载 ${tokenNumber.format(message.text.length)} 字符，点击“继续读取全文”加载更多。`;
        renderMessage(message);
        break;
      }
      renderMessage(message);
    }
  } catch (error) {
    if (valid()) {
      message.reloadRequired = error.code === "history_cursor_expired";
      message.error = "全文读取失败。" + (error.message || String(error));
    }
  } finally {
    if (message.request === request) {
      message.request = null;
      if (epoch !== connection.epoch && message.cursor) message.error = "全文读取中断。";
      renderMessage(message);
    }
  }
}

function updateHistoryTurns(card) {
  const history = card.history;
  const currentRow = Array.from(history.rendered.values()).find(row => row.current);
  const rendered = new Map();
  for (const turn of history.turns) {
    const row = history.rendered.get(turn.id) ?? (turn.current ? currentRow : null) ?? {
      element: node("li", "history-turn"), messages: new Map()
    };
    const messages = new Map();
    for (const item of turn.messages) {
      let message = row.messages.get(item.id);
      if (!message && turn.current) {
        message = Array.from(row.messages.values()).find(previous => previous.fallback && previous.role === item.role
          && previous.seed === item.text && !Array.from(messages.values()).includes(previous));
      }
      message ??= createMessage(card, item.role);
      message.fallback = item.fallback;
      const chunked = !!item.more_cursor;
      const refreshedCursor = chunked && message.sourceCursor !== item.more_cursor;
      if (message.seed !== item.text || message.chunked !== chunked || (refreshedCursor && message.error)) {
        message.seed = message.text = item.text;
        message.chunked = chunked;
        message.cursor = item.more_cursor || null;
        message.error = "";
        message.pausedNotice = "";
        message.reloadRequired = false;
        message.request = null;
      } else if (refreshedCursor && message.text === message.seed && !message.request) {
        message.cursor = item.more_cursor;
      }
      message.sourceCursor = item.more_cursor;
      renderMessage(message);
      messages.set(item.id, message);
    }
    keepOrder(row.element, Array.from(messages.values(), message => message.element));
    row.current = turn.current;
    row.messages = messages;
    rendered.set(turn.id, row);
  }
  keepOrder(history.list, Array.from(rendered.values(), row => row.element));
  history.rendered = rendered;
  history.dirty = false;
}

function mergeTurns(earlier, later) {
  const before = new Map(earlier.map(turn => [turn.id, turn]));
  const after = new Map(later.map(turn => [turn.id, turn]));
  const earlierCurrent = earlier.find(turn => turn.current);
  const merged = earlier.filter(turn => !after.has(turn.id));
  for (const turn of later) {
    const previous = before.get(turn.id) ?? (turn.current ? earlierCurrent : null);
    if (!previous) {
      merged.push(turn);
      continue;
    }
    const ids = new Set(turn.messages.map(message => message.id));
    const messages = [...previous.messages.filter(message => !ids.has(message.id)), ...turn.messages];
    const nativeRoles = new Set(messages.filter(message => !message.fallback).map(message => message.role));
    merged.push({ ...turn, messages: messages.filter(message => !message.fallback || !nativeRoles.has(message.role)) });
  }
  const current = later.find(turn => turn.current) ?? earlierCurrent;
  return current ? [...merged.filter(turn => !turn.current), merged.find(turn => turn.id === current.id)] : merged;
}

function renderHistory(card, job) {
  const history = card.history;
  const currentOutput = history.turns.some(turn => (turn.current || turn.id === job.turn_id)
    && turn.messages.some(message => message.role === "assistant"));
  const fallbackOutput = currentOutput ? "" : job.output;
  const status = history.error || history.notice || (!history.loaded ? "正在读取历史…"
    : !history.turns.length && !fallbackOutput ? "暂无历史记录。" : "");
  if (history.status.textContent !== status) history.status.textContent = status;
  history.status.classList.toggle("error", !!history.error);
  history.more.hidden = !history.error && !history.cursor;
  history.more.disabled = !!history.request || !connection.online;
  history.more.textContent = history.error ? history.nextPageFailed ? "重试加载更早消息" : "重试读取历史" : "加载更早消息";
  if (history.dirty) updateHistoryTurns(card);
  const outputKey = JSON.stringify([fallbackOutput, job.error, card.error]);
  if (outputKey !== history.outputKey) {
    history.outputKey = outputKey;
    updateHistoryOutput(history, card, job, fallbackOutput);
  }
  const changesKey = JSON.stringify([job.cwd || "", job.files || [], job.files_omitted || 0, Boolean(job.has_diff)]);
  if (changesKey !== history.changesKey) {
    history.changesKey = changesKey;
    updateChangesBox(history, job);
  }
}

function historyVersion(card) {
  const turn = card.job.turn_id ?? card.data?.turn_id ?? "";
  return turn + (card.terminal || !activeStatuses.has(card.job.status) ? ":finished" : ":open");
}

async function refreshHistory(card, { older = false, retry = false, reload = false } = {}) {
  const history = card.history;
  if (!connection.online || history.request || document.hidden || view !== "tasks" || card.detail.hidden || card.tab !== "history") return;
  const version = historyVersion(card);
  if (older ? !history.cursor : !reload && history.version === version && !(retry && history.error && !history.nextPageFailed)) return;
  const epoch = connection.epoch;
  const request = {};
  const valid = () => history.request === request && epoch === connection.epoch && cards.get(card.job.id) === card;
  const args = older ? { job_id: card.job.id, cursor: history.cursor } : { job_id: card.job.id };
  history.request = request;
  history.error = "";
  history.nextPageFailed = false;
  if (!older) history.version = version;
  renderDetail(card);
  try {
    const page = await call("codex_history", args);
    if (!valid()) return;
    if (!Array.isArray(page?.turns)) throw new Error("历史格式无效。");
    const turns = page.turns.filter(turn => turn?.id && Array.isArray(turn.messages))
      .map(turn => ({ ...turn, messages: turn.messages.filter(message => message?.id && typeof message.text === "string") }));
    if (reload && !page.retryable) {
      history.turns = turns;
      history.paged = false;
    } else history.turns = older ? mergeTurns(turns, history.turns) : mergeTurns(history.turns, turns);
    if (older && turns.some(turn => !turn.current)) history.paged = true;
    if (older || !history.paged) history.cursor = page.next_cursor || null;
    history.notice = history.paged && !older ? "" : page.notice || "";
    if (page.retryable) history.error = page.notice || "暂时无法读取历史。";
    else history.reloadRequired = false;
    history.loaded = true;
    history.dirty = true;
  } catch (error) {
    if (valid()) {
      history.error = "历史读取失败。" + (error.message || String(error));
      history.reloadRequired = reload || error.code === "history_cursor_expired";
      history.nextPageFailed = older && !history.reloadRequired;
    }
  } finally {
    if (history.request === request) {
      history.request = null;
      if (epoch !== connection.epoch) history.version = null;
      if (card.tab === "history") renderDetail(card);
      if (epoch === connection.epoch && cards.get(card.job.id) === card && history.version !== historyVersion(card)) void refreshHistory(card);
    }
  }
}

function runInfo(section, job, showUsage, active = false) {
  if (showUsage) {
    const usage = node("div", "detail-section usage");
    const header = node("div", "usage-head");
    header.append(node("h3", "", active ? "当前 Token 用量" : "本次调用 Token 用量"));
    usage.append(header);
    const tokens = job.token_usage;
    if (tokens && [tokens.input_tokens, tokens.output_tokens, tokens.total_tokens].every(value => Number.isSafeInteger(value) && value >= 0)) {
      const total = node("div", "usage-head");
      total.append(node("span", "muted", "合计"), node("strong", "usage-total", tokenNumber.format(tokens.total_tokens)));
      header.append(total);
      const breakdown = node("dl", "usage-breakdown");
      for (const [label, value] of [["输入", tokens.input_tokens], ["输出", tokens.output_tokens]]) {
        const item = node("div");
        item.append(node("dt", "", label), node("dd", "", tokenNumber.format(value)));
        breakdown.append(item);
      }
      usage.append(breakdown);
    } else usage.append(node("p", "muted", "暂无本次用量"));
    section.append(usage);
  }
  const info = node("dl", "run-info detail-section");
  const rows = [
    ["任务类型", job.job_kind === "review" ? "原生代码审查" : null],
    ["模型", job.model ?? "跟随 Codex 配置"], ["推理强度", job.effort ?? "自动"],
    ["服务档位", job.service_tier],
    ["工作目录", job.cwd, true], ["沙箱", job.sandbox, true],
    ["附带图片", job.image_count ? `${job.image_count} 张` : null],
    ["执行命令数", job.command_count ? String(job.command_count) : null],
    ["分叉自 Thread", job.forked_from_thread_id, true],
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
  const job = { ...card.data, ...card.job };
  if (card.tab === "history") {
    renderHistory(card, job);
    return;
  }
  part.replaceChildren();
  const active = activeStatuses.has(job.status);
  if (card.tab === "info") runInfo(part, job, !!card.data && (!active || job.token_usage != null), active);
  else if (card.error && !card.data) part.append(node("p", "notice error", card.error));
  else if (!card.data) part.append(node("p", "notice", "正在读取详情…"));
  else if (card.tab === "activity") renderActivity(card, part, job);
  if (card.error && card.data) part.prepend(node("p", "notice error", "详情更新失败，显示上次结果。" + card.error));
}

async function refreshDetail(card) {
  if (!connection.online || card.pending || card.terminal || document.hidden || view !== "tasks" || card.detail.hidden) return;
  const epoch = connection.epoch;
  card.pending = true;
  const version = revision;
  try {
    const detail = await call("codex_result", { job_id: card.job.id, wait_sec: 0, include_commands: true });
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

  const rawById = new Map();
  const sortable = [];
  for (const job of data.jobs) {
    if (!job?.id) continue;
    seen.add(job.id);
    rawById.set(job.id, job);
    const existing = cards.get(job.id);
    sortable.push(
      existing?.cancelling && activeStatuses.has(job.status)
        ? { ...job, status: "cancelling" }
        : job
    );
  }
  const orderedJobs = sortJobsForDisplay(sortable);
  if (activeConfirm && !["clear-chat", "clear-cache", "clear-history"].includes(activeConfirm)) {
    const confirmedRaw = rawById.get(activeConfirm);
    if (!confirmedRaw || activeStatuses.has(confirmedRaw.status)) activeConfirm = null;
  }

  for (const [id, card] of cards) {
    if (!seen.has(id)) removeCardElement(card);
  }
  const orderedArticles = [];
  for (const item of orderedJobs) {
    const job = rawById.get(item.id);
    let card = cards.get(job.id);
    if (!card) {
      card = createCard(job);
      cards.set(job.id, card);
    }
    updateCard(card, job);
    orderedArticles.push(card.article);
    if (!card.detail.hidden) renderDetail(card);
  }
  keepOrder(list, orderedArticles);
  if (!cards.size) list.append(node("p", "empty", "还没有任务。通过 Agent 提交任务后，这里会显示进度。"));
  renderTasksBar();
  notice("task-notice");
}

const connection = new PanelConnection(app, {
  visible: () => !document.hidden,
  wantsPoll: () => view === "tasks",
  localTimeoutTools: ["codex_history", "codex_diff"],
  async readQueue() {
    const version = revision;
    const data = await call("codex_list");
    if (data?.waiting_for_conversation) {
      notice("task-notice");
      return { waiting: true };
    }
    if (version === revision) renderTasks(data);
  },
  onState(error, manual, waiting = false) {
    $("reconnect").hidden = !manual;
    if (waiting) {
      notice("connection-notice", "等待当前对话开始…");
      notice("task-notice");
    } else {
      const state = hasSnapshot ? "连接中断，当前显示上次结果。" : "暂时无法连接。";
      notice("connection-notice", error ? state + (manual ? "自动重试已结束。" : "正在重试。") + error : "", !!error);
    }
    for (const card of cards.values()) {
      if (error || waiting) {
        if (error && card.cancelling) notice("action-notice", "取消结果未确认，恢复后请核对任务状态。", true);
        card.cancelling = false;
        card.deleting = false;
        card.pending = false;
        if (card.history.request) card.history.version = null;
        card.history.request = null;
      }
      updateCard(card, card.job);
      if (card.opened && !card.detail.hidden && card.tab === "history") renderDetail(card);
    }
    if (error || waiting) {
      activeConfirm = null;
      clearingChat = false;
      maintenanceBusy = null;
    }
    renderTasksBar();
    renderMaintenance();
    if (error && settingsOperation === "save") notice("settings-notice", "保存结果未确认，当前保留填写的设置。", true);
    setSettingsOperation(error || waiting ? null : settingsOperation);
  },
  async onSync(recovered) {
    if (recovered) applyHostContext(app.getHostContext());
    if (document.hidden) return;
    if (view === "settings") {
      if (recovered) await readSettings();
    } else {
      const snapshot = Array.from(cards.values());
      await Promise.allSettled(snapshot.map(async card => {
        await refreshDetail(card);
        void refreshHistory(card);
      }));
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

function updateConcurrencyLabel() {
  const label = $("limit").value + " 个任务";
  $("limit-value").value = label;
  $("limit").setAttribute("aria-valuetext", label);
}

function updateTimeoutValidation() {
  const timeout = $("default-timeout");
  const valid = timeout.validity.valid;
  if (valid) timeout.removeAttribute("aria-invalid");
  else timeout.setAttribute("aria-invalid", "true");
  notice("timeout-error", valid ? "" : "请输入 1 至 86,400 之间的整数秒。", true);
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
    $("service-tier").value = settings.value.service_tier ?? "";
    $("default-sandbox").value = settings.value.default_sandbox ?? "read-only";
    $("default-ephemeral").checked = Boolean(settings.value.default_ephemeral);
    $("review-keep").checked = settings.value.review_ephemeral === false;
    $("limit").value = String(settings.value.concurrency);
    $("default-timeout").value = String(settings.value.default_timeout_sec ?? 86400);
    updateConcurrencyLabel();
    updateTimeoutValidation();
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
$("limit").oninput = updateConcurrencyLabel;
$("default-timeout").oninput = updateTimeoutValidation;
$("default-timeout").oninvalid = event => {
  event.preventDefault();
  updateTimeoutValidation();
  $("default-timeout").focus();
};
const markSettingsDirty = () => {
  settingsDirty = true;
  if (settingsOperation !== "refresh") notice("settings-notice");
};
$("settings-form").oninput = markSettingsDirty;
$("settings-form").onchange = markSettingsDirty;
async function saveSettings() {
  if (!connection.online || !settingsLoaded || settingsOperation) return;
  const epoch = connection.epoch;
  const model = modelId();
  $("custom-model").setCustomValidity($("model").value === custom && !model ? "请输入模型 ID。" : "");
  if (!$("settings-form").reportValidity()) return;
  setSettingsOperation("save");
  try {
    const settings = {
      model: model || null,
      effort: $("effort").value || null,
      service_tier: $("service-tier").value || null,
      default_sandbox: $("default-sandbox").value || "read-only",
      default_ephemeral: $("default-ephemeral").checked,
      review_ephemeral: !$("review-keep").checked,
      concurrency: $("limit").valueAsNumber,
      default_timeout_sec: $("default-timeout").valueAsNumber
    };
    await call("codex_settings", { settings }, true);
    if ($("model").value === custom) $("custom-model").value = model;
    settingsDirty = false;
    notice("settings-notice", "已保存");
  } catch (error) {
    if (epoch === connection.epoch) notice("settings-notice", "保存结果未确认。" + error.message, true);
  } finally {
    if (epoch === connection.epoch) setSettingsOperation(null);
  }
}

// The host iframe may sandbox native form submission. Save through MCP directly.
$("save-settings").onclick = () => void saveSettings();
$("settings-form").onsubmit = event => event.preventDefault();
$("settings-form").onkeydown = event => {
  if (event.key !== "Enter" || event.isComposing || !event.target.matches('input:not([type="range"])')) return;
  event.preventDefault();
  void saveSettings();
};

async function runMaintenanceCleanup(target) {
  if (!connection.online || maintenanceBusy) return;
  const epoch = connection.epoch;
  const isHistory = target === "history";
  activeConfirm = null;
  maintenanceBusy = target;
  notice("maintenance-notice");
  if (isHistory) {
    historyClearStateText = "";
    revision++;
  } else {
    cacheStateText = "";
  }
  renderMaintenance();
  try {
    await call("codex_cleanup", { target }, true);
    if (epoch !== connection.epoch) return;
    if (isHistory) {
      historyClearStateText = "已清理";
      for (const card of Array.from(cards.values())) {
        if (!activeStatuses.has(card.job.status)) removeCardElement(card);
      }
      if (!cards.size) {
        const list = $("jobs");
        if (!list.querySelector(".empty")) list.append(node("p", "empty", "还没有任务。通过 Agent 提交任务后，这里会显示进度。"));
      }
      renderTasksBar();
    } else {
      models = [];
      cacheStateText = "已清理";
    }
  } catch (error) {
    if (epoch === connection.epoch) {
      notice("maintenance-notice", "清理失败。" + (error.message || String(error)), true);
    }
  } finally {
    if (epoch !== connection.epoch) return;
    maintenanceBusy = null;
    if (isHistory) {
      revision++;
      connection.refresh();
    }
    renderMaintenance();
  }
}

function renderMaintenance() {
  const cacheState = $("cache-state");
  const cacheActions = $("cache-actions");
  const historyState = $("history-clear-state");
  const historyActions = $("history-clear-actions");
  if (!cacheState || !cacheActions || !historyState || !historyActions) return;

  const disabled = !connection.online || !!maintenanceBusy;

  const cacheConfirming = activeConfirm === "clear-cache";
  cacheState.textContent = cacheConfirming ? "清空本地缓存？" : cacheStateText;
  const cacheKey = `${cacheConfirming ? "confirm" : "idle"}:${disabled}`;
  if (cacheActions.dataset.state !== cacheKey) {
    cacheActions.dataset.state = cacheKey;
    cacheActions.replaceChildren();
    if (cacheConfirming) {
      const cancelBtn = createIconButton("close", "取消", "", () => {
        activeConfirm = null;
        renderMaintenance();
      });
      const confirmBtn = createIconButton("check", "确认清理本地缓存", "icon-btn-danger", () => {
        void runMaintenanceCleanup("cache");
      });
      cancelBtn.disabled = disabled;
      confirmBtn.disabled = disabled;
      cacheActions.append(cancelBtn, confirmBtn);
    } else {
      const cleanBtn = createIconButton("trash", "清理本地缓存", "icon-btn-outline", () => {
        cacheStateText = "";
        notice("maintenance-notice");
        activeConfirm = "clear-cache";
        renderMaintenance();
      });
      cleanBtn.disabled = disabled;
      cacheActions.append(cleanBtn);
    }
  }

  const historyConfirming = activeConfirm === "clear-history";
  historyState.textContent = historyConfirming ? "清空全部聊天历史？" : historyClearStateText;
  const historyKey = `${historyConfirming ? "confirm" : "idle"}:${disabled}`;
  if (historyActions.dataset.state !== historyKey) {
    historyActions.dataset.state = historyKey;
    historyActions.replaceChildren();
    if (historyConfirming) {
      const cancelBtn = createIconButton("close", "取消", "", () => {
        activeConfirm = null;
        renderMaintenance();
      });
      const confirmBtn = createIconButton("check", "确认清理全部历史记录", "icon-btn-danger", () => {
        void runMaintenanceCleanup("history");
      });
      cancelBtn.disabled = disabled;
      confirmBtn.disabled = disabled;
      historyActions.append(cancelBtn, confirmBtn);
    } else {
      const cleanBtn = createIconButton("sweep", "清理全部历史记录", "icon-btn-outline", () => {
        historyClearStateText = "";
        notice("maintenance-notice");
        activeConfirm = "clear-history";
        renderMaintenance();
      });
      cleanBtn.disabled = disabled;
      historyActions.append(cleanBtn);
    }
  }
}

const viewButtons = document.querySelectorAll("#view-nav button");
for (const button of viewButtons) {
  button.onclick = () => {
    if (view === button.dataset.view) return;
    view = button.dataset.view;
    activeConfirm = null;
    cacheStateText = "";
    historyClearStateText = "";
    notice("maintenance-notice");
    selectPanel(viewButtons, button);
    syncAllControls();
    if (view === "settings") {
      if (connection.waiting) connection.refresh();
      else {
        connection.schedule();
        void readSettings();
      }
    } else {
      connection.refresh();
    }
  };
}

app.ontoolresult = response => {
  if (connection.disposed || connection.failures) return;
  try {
    const data = payload(response);
    if (data?.waiting_for_conversation) {
      notice("task-notice");
      return;
    }
    if (!Array.isArray(data?.jobs)) return;
    // Repeated monitor calls update the same tab. Fetch the current queue since
    // the notification itself carries no connection generation or snapshot revision.
    connection.refresh();
  } catch (error) {
    if (error?.code === "missing_conversation_id") {
      notice("task-notice");
      return;
    }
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
window.addEventListener("focus", () => {
  if (!document.hidden && connection.waiting) connection.refresh();
});
window.addEventListener("pagehide", event => {
  if (!event.persisted) connection.dispose();
});
connection.refresh();
