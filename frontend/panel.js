import { App, applyDocumentTheme, applyHostStyleVariables, applyHostFonts } from "@modelcontextprotocol/ext-apps";

const app = new App({ name: "Codex Tasks", version: "1.0.0" }, {});
const $ = id => document.getElementById(id);
const cards = new Map();
const activeStatuses = new Set(["queued", "starting", "running", "cancelling"]);
const labels = {
  queued: "排队中", starting: "启动中", running: "运行中", cancelling: "正在取消",
  completed: "已完成", succeeded: "已完成", failed: "失败", error: "失败",
  cancelled: "已取消", canceled: "已取消", timed_out: "已超时"
};
let timer;
let polling = false;
let refreshRequested = false;
let ready = false;
let revision = 0;
let settingLimit = false;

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

async function call(name, args) {
  return payload(await app.callServerTool({ name, arguments: args }));
}

function node(tag, cls, text) {
  const element = document.createElement(tag);
  if (cls) element.className = cls;
  if (text != null) element.textContent = String(text);
  return element;
}

function notice(error) {
  $("notice").textContent = error ? (error.message || String(error)) : "";
}

function when(value) {
  if (value == null || value === "") return "";
  const numeric = typeof value === "number" ? value : /^\d+(\.\d+)?$/.test(value) ? Number(value) : null;
  const date = new Date(numeric == null ? value : numeric < 1e12 ? numeric * 1000 : numeric);
  return Number.isNaN(date.getTime()) ? String(value) : date.toLocaleString();
}

function elapsed(value) {
  const seconds = Number(value);
  if (value == null || !Number.isFinite(seconds) || seconds < 0) return "";
  const whole = Math.floor(seconds);
  if (whole < 60) return `${whole} 秒`;
  if (whole < 3600) return `${Math.floor(whole / 60)} 分 ${whole % 60} 秒`;
  return `${Math.floor(whole / 3600)} 小时 ${Math.floor(whole % 3600 / 60)} 分`;
}

function displayDefault(value) {
  return !value || value === "default" ? "默认" : String(value);
}

function button(label, action) {
  const element = node("button", "", label);
  element.type = "button";
  element.onclick = async () => {
    element.disabled = true;
    try { await action(); } catch (error) { notice(error); }
    finally { element.disabled = false; }
  };
  return element;
}

async function copy(text) {
  if (!navigator.clipboard?.writeText) throw new Error("无法访问剪贴板，请手动选择复制。");
  await navigator.clipboard.writeText(text);
  notice("");
}

function createCard(job) {
  const article = node("article", "job");
  const head = node("div", "job-head");
  const top = node("div", "top");
  const title = node("div", "title");
  const status = node("span", "status");
  const id = node("div", "id");
  const event = node("div", "event");
  const meta = node("div", "meta");
  top.append(title, status);
  head.append(top, id, event, meta);

  const details = node("details");
  const summary = node("summary", "", "查看详情");
  const body = node("div", "detail");
  const content = node("div", "detail-content", "加载中…");
  const actions = node("div", "actions");
  const fallback = node("div", "fallback");
  fallback.hidden = true;
  const fallbackText = node("code");
  fallback.append(node("div", "", "无法打开链接时，可在终端继续此会话："), fallbackText);
  const card = { article, title, status, id, event, meta, details, content, actions, fallback, fallbackText,
    job, detail: null, detailPending: false, detailTerminal: false, fallbackVisible: false };
  const cancel = button("取消任务", async () => {
    revision++;
    try { await call("codex_cancel", { job_id: card.job.id }); }
    finally { revision++; requestRefresh(); }
  });
  const copyId = button("复制 Thread ID", () => copy(card.job.thread_id || card.detail?.thread_id));
  const open = button("在 Codex 中打开", async () => {
    try {
      const result = await app.openLink({ url: "codex://threads/" + encodeURIComponent(card.job.thread_id || card.detail?.thread_id) });
      if (result?.isError) throw new Error("宿主拒绝打开链接");
    } catch {
      card.fallbackVisible = true;
      updateActions(card);
    }
  });
  fallback.append(button("复制命令", () => copy("codex resume " + (card.job.thread_id || card.detail?.thread_id))));
  card.cancel = cancel;
  card.copyId = copyId;
  card.open = open;
  actions.append(cancel, copyId, open);
  body.append(content, actions, fallback);
  details.append(summary, body);
  article.append(head, details);
  details.addEventListener("toggle", () => { if (details.open) void refreshDetail(card); });
  return card;
}

function updateActions(card) {
  const thread = card.job.thread_id || card.detail?.thread_id;
  card.cancel.hidden = !activeStatuses.has(card.job.status) || card.job.status === "cancelling";
  card.copyId.hidden = !thread;
  card.open.hidden = !thread;
  card.fallback.hidden = !thread || !card.fallbackVisible;
  card.fallbackText.textContent = thread ? "codex resume " + thread : "";
}

function updateCard(card, job) {
  card.job = { ...card.job, ...job };
  const current = card.job;
  card.title.textContent = current.title || "未命名任务";
  card.status.textContent = labels[current.status] || current.status || "未知状态";
  card.status.className = "status " + String(current.status || "").replace(/[^a-z_]/g, "");
  card.id.textContent = current.id || "";
  card.event.textContent = [current.activity || "暂无活动", when(current.last_event_at)].filter(Boolean).join(" · ");
  card.meta.textContent = [`模型：${displayDefault(current.model)}`, `推理：${displayDefault(current.effort)}`, elapsed(current.elapsed_sec)].filter(Boolean).join(" · ");
  updateActions(card);
}

function line(parent, label, value) {
  if (value == null || value === "") return;
  const paragraph = node("p");
  paragraph.append(node("strong", "", label + "："), document.createTextNode(String(value)));
  parent.append(paragraph);
}

function section(parent, title, content) {
  if (!content) return;
  parent.append(node("h3", "", title), node("pre", "", content));
}

function renderDetail(card) {
  const selection = window.getSelection();
  if (selection?.toString() && card.content.contains(selection.anchorNode)) {
    card.detailDirty = true;
    return;
  }
  card.detailDirty = false;
  const job = { ...card.detail, ...card.job };
  const content = card.content;
  content.replaceChildren();
  line(content, "模型", displayDefault(job.model));
  line(content, "推理强度", displayDefault(job.effort));
  line(content, "工作目录", job.cwd);
  line(content, "沙箱", job.sandbox);
  line(content, "创建", when(job.created_at));
  line(content, "开始", when(job.started_at));
  line(content, "结束", when(job.ended_at));
  line(content, "Thread ID", job.thread_id);
  line(content, "Turn ID", job.turn_id);
  section(content, "输出", job.output);
  section(content, "错误", job.error);
  if (job.events?.length) section(content, "活动", job.events.map(event => [when(event.time), event.text].filter(Boolean).join(" · ")).join("\n"));
  if (job.files?.length) section(content, "文件变更", job.files.map(file => [file.kind, file.path].filter(Boolean).join(" · ")).join("\n"));
  updateActions(card);
}

async function refreshDetail(card) {
  if (card.detailPending || card.detailTerminal || document.hidden || !card.details.open) return;
  card.detailPending = true;
  const version = revision;
  try {
    const detail = await call("codex_result", { job_id: card.job.id, wait_sec: 0, include_events: true });
    if (version !== revision) return;
    card.detail = detail;
    card.detailTerminal = !!detail.status && !activeStatuses.has(detail.status);
    renderDetail(card);
  } catch (error) { notice(error); }
  finally { card.detailPending = false; }
}

function render(data) {
  if (!data || !Array.isArray(data.jobs)) throw new Error("任务列表格式无效");
  ready = true;
  $("limit").disabled = settingLimit;
  if (!settingLimit && document.activeElement !== $("limit") && data.limit != null) $("limit").value = String(data.limit);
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
  }
  for (const [id, card] of cards) {
    if (!seen.has(id)) { card.article.remove(); cards.delete(id); }
  }
  if (!cards.size) list.append(node("div", "empty", "还没有任务。通过 Agent 提交任务后，这里会显示进度。"));
  $("sync").textContent = "已更新 · " + new Date().toLocaleTimeString();
}

function requestRefresh() {
  if (polling) refreshRequested = true;
  else void refresh();
}

async function refresh() {
  if (!ready || document.hidden) return;
  if (polling) { refreshRequested = true; return; }
  polling = true;
  const version = revision;
  try {
    const data = await call("codex_list", {});
    if (version === revision) {
      render(data);
      notice("");
      for (const card of cards.values()) if (card.details.open) await refreshDetail(card);
    }
  } catch (error) { notice(error); }
  finally {
    polling = false;
    clearTimeout(timer);
    if (!document.hidden) {
      if (refreshRequested) { refreshRequested = false; void refresh(); }
      else timer = setTimeout(refresh, 5000);
    }
  }
}

app.ontoolresult = result => {
  try { revision++; render(payload(result)); requestRefresh(); } catch (error) { notice(error); }
};
app.onhostcontextchanged = applyHostContext;
$("limit").onchange = async () => {
  const limit = Number($("limit").value);
  settingLimit = true;
  $("limit").disabled = true;
  revision++;
  try {
    const data = await call("codex_list", { concurrency: limit });
    revision++;
    settingLimit = false;
    render(data);
    notice("");
  } catch (error) { notice(error); settingLimit = false; }
  finally { $("limit").disabled = false; revision++; requestRefresh(); }
};
document.addEventListener("selectionchange", () => {
  for (const card of cards.values()) {
    if (card.detailDirty && !window.getSelection()?.toString()) renderDetail(card);
  }
});
document.addEventListener("visibilitychange", () => {
  if (document.hidden) clearTimeout(timer);
  else requestRefresh();
});
app.connect().then(() => applyHostContext(app.getHostContext())).catch(notice);
