export const ACTIVITY_HEAD_COUNT = 4;
export const ACTIVITY_TAIL_COUNT = 6;
export const CHANGES_COLLAPSE_THRESHOLD = 5;
export const MAX_AUTO_EXPAND_CHARS = 256 * 1024;

export function classifyCommand(cmd) {
  const status = String(cmd?.status ?? "");
  const code = cmd?.exit_code;
  if (status === "inProgress") {
    return { state: "running", prefix: "Running ", badge: "" };
  }
  if (status === "declined") {
    return { state: "fail", prefix: "Failed ", badge: "declined" };
  }
  if (status === "failed" || (typeof code === "number" && Number.isFinite(code) && code !== 0)) {
    return {
      state: "fail",
      prefix: "Failed ",
      badge: typeof code === "number" && Number.isFinite(code) ? "code " + code : "failed",
    };
  }
  return { state: "ok", prefix: "Ran ", badge: "" };
}

export function selectTimelineEvents(events, head = ACTIVITY_HEAD_COUNT, tail = ACTIVITY_TAIL_COUNT) {
  if (!Array.isArray(events) || !events.length) return [];
  const limit = head + tail;
  if (events.length <= limit) {
    return events.map(event => ({ ellipsis: false, event }));
  }
  const omitted = events.length - limit;
  return [
    ...events.slice(0, head).map(event => ({ ellipsis: false, event })),
    { ellipsis: true, omitted },
    ...events.slice(-tail).map(event => ({ ellipsis: false, event })),
  ];
}

function classifyKind(kind) {
  const normalized = String(kind ?? "").toLowerCase();
  if (normalized === "add" || normalized === "added" || normalized === "create" || normalized === "created") {
    return { badge: "A", tone: "add" };
  }
  if (normalized === "delete" || normalized === "deleted" || normalized === "remove" || normalized === "removed") {
    return { badge: "D", tone: "del" };
  }
  return { badge: "M", tone: "mod" };
}

function statBars(added, removed, width = 5) {
  const total = added + removed;
  if (total <= 0) return { add: 0, del: 0 };
  const slots = Math.min(width, total);
  if (added === 0) return { add: 0, del: slots };
  if (removed === 0) return { add: slots, del: 0 };
  let addBars = Math.round((added / total) * slots);
  if (slots >= 2) addBars = Math.max(1, Math.min(slots - 1, addBars));
  return { add: addBars, del: slots - addBars };
}

export function toRelativePath(rawPath, cwd = "") {
  const norm = s => {
    const cleaned = String(s ?? "").trim().replace(/\\/g, "/");
    if (cleaned === "/" || /^[A-Za-z]:\/$/.test(cleaned)) return cleaned;
    return cleaned.replace(/\/+$/, "");
  };
  const target = norm(rawPath);
  if (!target) return "";
  const isWinAbs = s => /^[A-Za-z]:\//.test(s);
  const isPosixAbs = s => s.startsWith("/") && !s.startsWith("//");
  if (!isWinAbs(target) && !isPosixAbs(target)) {
    return target.startsWith("./") ? target.slice(2) : target;
  }
  const base = norm(cwd);
  if (!base) return target;
  const winTarget = isWinAbs(target);
  const winBase = isWinAbs(base);
  if (winTarget !== winBase) return target;
  if (winTarget && target[0].toLowerCase() !== base[0].toLowerCase()) return target;
  const tParts = (winTarget ? target.slice(3) : target.slice(1)).split("/").filter(Boolean);
  const bParts = (winBase ? base.slice(3) : base.slice(1)).split("/").filter(Boolean);
  let common = 0;
  while (common < tParts.length && common < bParts.length) {
    const eq = winTarget ? tParts[common].toLowerCase() === bParts[common].toLowerCase() : tParts[common] === bParts[common];
    if (!eq) break;
    common++;
  }
  if (!winTarget && common === 0) return target;
  const up = bParts.length - common;
  if (up > 3) return target;
  const rest = tParts.slice(common);
  return [...Array(up).fill(".."), ...rest].join("/") || ".";
}

function middleTruncateFile(name, maxWidth, measureWidth) {
  if (!name || measureWidth(name) <= maxWidth) return name;
  if (measureWidth("...") >= maxWidth) return "...";
  const dot = name.lastIndexOf(".");
  const ext = dot > 0 && name.length - dot <= 10 ? name.slice(dot) : "";
  const stem = ext ? name.slice(0, dot) : name;
  let keepTail = Math.max(3, Math.min(8, Math.floor(stem.length * 0.3))) + ext.length;
  if (keepTail >= name.length - 2) keepTail = Math.min(name.length - 2, ext.length + 3);
  const tail = name.slice(-keepTail);
  let headLen = Math.max(2, name.length - keepTail - 1);
  while (headLen > 1 && measureWidth(name.slice(0, headLen) + "..." + tail) > maxWidth) {
    headLen--;
  }
  const candidate = name.slice(0, headLen) + "..." + tail;
  if (measureWidth(candidate) <= maxWidth) return candidate;
  let lo = 1;
  let hi = name.length - 1;
  let best = "...";
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    const left = Math.ceil(mid / 2);
    const right = Math.floor(mid / 2);
    const sliced = name.slice(0, left) + "..." + (right ? name.slice(-right) : "");
    if (measureWidth(sliced) <= maxWidth) {
      best = sliced;
      lo = mid + 1;
    } else {
      hi = mid - 1;
    }
  }
  return best;
}

export function fitMiddlePath(relPath, maxWidth, measureWidth) {
  const value = String(relPath ?? "");
  if (!value) return { dir: "", file: "" };
  const idx = value.lastIndexOf("/");
  if (idx === -1) {
    return { dir: "", file: middleTruncateFile(value, maxWidth, measureWidth) };
  }
  const fullDir = value.slice(0, idx + 1);
  const file = value.slice(idx + 1);
  if (measureWidth(fullDir + file) <= maxWidth) {
    return { dir: fullDir, file };
  }
  const segments = fullDir.slice(0, -1).split("/").filter(Boolean);
  const candidates = [];
  if (segments.length >= 3) candidates.push(`${segments[0]}/.../${segments[segments.length - 1]}/`);
  if (segments.length >= 2) {
    candidates.push(`${segments[0]}/.../`);
    candidates.push(`.../${segments[segments.length - 1]}/`);
  }
  candidates.push(".../");
  for (const dirCandidate of candidates) {
    if (measureWidth(dirCandidate + file) <= maxWidth) {
      return { dir: dirCandidate, file };
    }
  }
  const prefix = ".../";
  const prefixWidth = measureWidth(prefix);
  if (prefixWidth + measureWidth("...") + 8 < maxWidth) {
    return { dir: prefix, file: middleTruncateFile(file, maxWidth - prefixWidth, measureWidth) };
  }
  return { dir: "", file: middleTruncateFile(file, maxWidth, measureWidth) };
}

function middleTruncateText(text, maxWidth, measureWidth) {
  if (!text || measureWidth(text) <= maxWidth) return text;
  if (measureWidth("...") > maxWidth) return "";
  let lo = 1;
  let hi = text.length - 1;
  let best = "...";
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    const left = Math.ceil(mid / 2);
    const right = Math.floor(mid / 2);
    const sliced = text.slice(0, left) + "..." + (right ? text.slice(-right) : "");
    if (measureWidth(sliced) <= maxWidth) {
      best = sliced;
      lo = mid + 1;
    } else {
      hi = mid - 1;
    }
  }
  return best;
}

export function fitFileAndDir(relPath, maxWidth, measureFile, measureDir = measureFile, gap = 7) {
  const value = String(relPath ?? "");
  if (!value) return { file: "", dir: "" };
  const idx = value.lastIndexOf("/");
  if (idx === -1) {
    return { file: middleTruncateFile(value, maxWidth, measureFile), dir: "" };
  }
  const dir = value.slice(0, idx);
  const file = value.slice(idx + 1);
  if (!dir) {
    return { file: middleTruncateFile(file, maxWidth, measureFile), dir: "" };
  }
  const fileWidth = measureFile(file);
  const availDir = maxWidth - fileWidth - gap;
  if (availDir <= 0) {
    return { file: middleTruncateFile(file, maxWidth, measureFile), dir: "" };
  }
  if (measureDir(dir) <= availDir) {
    return { file, dir };
  }
  const segments = dir.split("/").filter(Boolean);
  const candidates = [];
  if (segments.length >= 3) candidates.push(`${segments[0]}/.../${segments[segments.length - 1]}`);
  if (segments.length >= 2) {
    candidates.push(`${segments[0]}/...`);
    candidates.push(`.../${segments[segments.length - 1]}`);
  }
  for (const dirCandidate of candidates) {
    if (measureDir(dirCandidate) <= availDir) {
      return { file, dir: dirCandidate };
    }
  }
  const truncatedDir = middleTruncateText(dir, availDir, measureDir);
  if (truncatedDir) {
    return { file, dir: truncatedDir };
  }
  return { file: middleTruncateFile(file, maxWidth, measureFile), dir: "" };
}

export function summarizeFileChanges(files, filesOmitted = 0, collapseThreshold = CHANGES_COLLAPSE_THRESHOLD, cwd = "") {
  const list = Array.isArray(files) ? files : [];
  let totalAdded = 0;
  let totalRemoved = 0;
  let hasLineStats = false;

  const entries = list.map(file => {
    const rawPath = String(file?.path ?? "");
    const { badge, tone } = classifyKind(file?.kind);
    const hasStats = Number.isSafeInteger(file?.added) && file.added >= 0
      && Number.isSafeInteger(file?.removed) && file.removed >= 0;
    const added = hasStats ? file.added : null;
    const removed = hasStats ? file.removed : null;
    if (hasStats) {
      hasLineStats = true;
      totalAdded += added;
      totalRemoved += removed;
    }
    return {
      path: rawPath,
      relativePath: toRelativePath(rawPath, cwd),
      kind: String(file?.kind ?? ""),
      badge,
      tone,
      added,
      removed,
      bars: hasStats ? statBars(added, removed) : { add: 0, del: 0 },
    };
  });

  const omittedFiles = Number.isSafeInteger(filesOmitted) && filesOmitted > 0 ? filesOmitted : 0;
  return {
    entries,
    totalFiles: entries.length,
    omittedFiles,
    hasLineStats,
    totalAdded,
    totalRemoved,
    defaultCollapsed: entries.length > collapseThreshold,
  };
}

const ACTIVE_SORT_STATUSES = new Set(["queued", "starting", "running", "cancelling"]);
const COMPLETED_SORT_STATUSES = new Set(["completed", "succeeded"]);

function jobDisplayGroup(status) {
  if (ACTIVE_SORT_STATUSES.has(status)) return 0;
  if (COMPLETED_SORT_STATUSES.has(status)) return 1;
  return 2;
}

function finiteTs(value) {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

export function sortJobsForDisplay(jobs) {
  if (!Array.isArray(jobs)) return [];
  return [...jobs].sort((a, b) => {
    const groupA = jobDisplayGroup(a?.status);
    const groupB = jobDisplayGroup(b?.status);
    if (groupA !== groupB) return groupA - groupB;

    const createdA = finiteTs(a?.created_at) ?? 0;
    const createdB = finiteTs(b?.created_at) ?? 0;

    if (groupA === 0) {
      const startedA = finiteTs(a?.started_at);
      const startedB = finiteTs(b?.started_at);
      if ((startedA !== null) !== (startedB !== null)) {
        return startedA !== null ? -1 : 1;
      }
      if (startedA !== null && startedB !== null) {
        if (startedA !== startedB) return startedB - startedA;
        if (createdA !== createdB) return createdB - createdA;
      } else if (createdA !== createdB) {
        return createdA - createdB;
      }
      return String(a?.id ?? "").localeCompare(String(b?.id ?? ""));
    }

    const endedA = finiteTs(a?.ended_at) ?? createdA;
    const endedB = finiteTs(b?.ended_at) ?? createdB;
    if (endedA !== endedB) return endedB - endedA;
    if (createdA !== createdB) return createdB - createdA;
    return String(a?.id ?? "").localeCompare(String(b?.id ?? ""));
  });
}
