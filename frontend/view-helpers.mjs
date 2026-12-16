export const ACTIVITY_HEAD_COUNT = 4;
export const ACTIVITY_TAIL_COUNT = 6;
export const CHANGES_COLLAPSE_THRESHOLD = 5;
export const MAX_AUTO_EXPAND_CHARS = 256 * 1024;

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

export function summarizeFileChanges(files, filesOmitted = 0, collapseThreshold = CHANGES_COLLAPSE_THRESHOLD) {
  const list = Array.isArray(files) ? files : [];
  let totalAdded = 0;
  let totalRemoved = 0;
  let hasLineStats = false;

  const entries = list.map(file => {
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
      path: String(file?.path ?? ""),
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
