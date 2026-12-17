import assert from "node:assert/strict";
import { setImmediate as flush } from "node:timers/promises";
import test from "node:test";
import { PanelConnection } from "../frontend/connection.mjs";
import { classifyCommand, fitFileAndDir, fitMiddlePath, selectTimelineEvents, sortJobsForDisplay, summarizeFileChanges, toRelativePath } from "../frontend/view-helpers.mjs";

function setup(t, app, overrides = {}) {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const states = [];
  const connection = new PanelConnection(app, {
    readQueue: () => connection.call("codex_list", {}),
    onSync() {},
    onState: (message, manual, waiting = false) => states.push({ message, manual, waiting }),
    visible: () => true,
    wantsPoll: () => true,
    ...overrides,
  });
  app.close ??= async () => app.onclose();
  t.after(() => connection.dispose());
  return { connection, states };
}

test("handshake attempts back off, pause while hidden, then require manual reconnect", async t => {
  let hidden = false;
  let attempts = 0;
  const app = {
    async connect() {
      attempts++;
      if (attempts < 5) throw new Error("bridge unavailable");
    },
    async callServerTool() {},
  };
  const { connection, states } = setup(t, app, { visible: () => !hidden });
  await connection.sync();
  hidden = true;
  connection.schedule();
  t.mock.timers.tick(30000);
  assert.equal(attempts, 1);
  hidden = false;
  connection.schedule();
  for (const [i, delay] of [1000, 2000, 4000].entries()) {
    t.mock.timers.tick(delay - 1);
    assert.equal(attempts, i + 1);
    t.mock.timers.tick(1);
    await flush();
  }
  assert.equal(states.at(-1).manual, true);
  t.mock.timers.tick(60000);
  connection.refresh();
  assert.equal(attempts, 4);
  await connection.retry();
  await flush();
  assert.equal(connection.online, true);
  assert.equal(attempts, 5);
});

test("a failed Worker read reuses the bridge; closing it drops stale replies without replaying writes", async t => {
  const mutation = Promise.withResolvers();
  let handshakes = 0;
  let reads = 0;
  let writes = 0;
  const app = {
    async connect() { handshakes++; },
    async callServerTool({ name }) {
      if (name === "codex_settings") {
        writes++;
        return mutation.promise;
      }
      if (++reads === 2) throw new Error("worker unavailable");
      return {};
    },
  };
  const { connection } = setup(t, app);
  await connection.sync();
  await connection.sync();
  assert.equal(connection.online, false);
  t.mock.timers.tick(1000);
  await flush();
  assert.equal(handshakes, 1);
  const pending = connection.call("codex_settings", {}, undefined, true);
  app.onclose();
  t.mock.timers.tick(1000);
  await flush();
  assert.equal(handshakes, 2);
  mutation.resolve({ result: "stale" });
  await assert.rejects(pending);
  assert.equal(writes, 1);
  assert.equal(connection.online, true);
});

test("concurrent reads leave a host slot for actions", async t => {
  const gates = [];
  const names = [];
  const app = {
    async connect() {},
    callServerTool({ name }) {
      names.push(name);
      const gate = Promise.withResolvers();
      gates.push(gate);
      return gate.promise;
    },
  };
  const { connection } = setup(t, app, { readQueue: async () => {} });
  await connection.sync();
  const reads = Array.from({ length: 6 }, () => connection.call("codex_result", {}));
  const action = connection.call("codex_cancel", {}, undefined, true);
  assert.deepEqual(names, ["codex_result", "codex_result", "codex_result", "codex_cancel"]);
  for (const gate of [...gates]) gate.resolve();
  await flush();
  assert.equal(names.length, 7);
  for (const gate of gates) gate.resolve();
  await Promise.all([...reads, action]);
});

test("a closed transport error without onclose triggers a new handshake", async t => {
  let handshakes = 0;
  let reads = 0;
  const app = {
    async connect() { handshakes++; },
    async callServerTool() {
      if (++reads === 2) throw Object.assign(new Error("lost bridge"), { code: "CONNECTION_CLOSED" });
    },
  };
  const { connection } = setup(t, app);
  await connection.sync();
  await connection.sync();
  assert.equal(connection.online, false);
  t.mock.timers.tick(1000);
  await flush();
  assert.equal(connection.online, true);
  assert.equal(handshakes, 2);
});

test("a history timeout leaves the connection usable and other timeouts still trigger recovery", async t => {
  const app = {
    async connect() {},
    async callServerTool({ name }) {
      if (name !== "codex_list") throw Object.assign(new Error("request timed out"), { code: "REQUEST_TIMEOUT" });
      return {};
    },
  };
  const { connection } = setup(t, app, { localTimeoutTools: ["codex_history"] });
  await connection.sync();
  await assert.rejects(connection.call("codex_history", {}), { code: "REQUEST_TIMEOUT" });
  assert.equal(connection.online, true);
  await assert.rejects(connection.call("codex_result", {}), { code: "REQUEST_TIMEOUT" });
  assert.equal(connection.online, false);
});

test("waiting for conversation keeps polling without error backoff and recovers when bound", async t => {
  let bound = false;
  let hidden = false;
  let syncCalls = [];
  const app = {
    async connect() {},
    async callServerTool() {},
  };
  const { connection, states } = setup(t, app, {
    visible: () => !hidden,
    readQueue: async () => (bound ? undefined : { waiting: true }),
    onSync: recovered => syncCalls.push(recovered),
  });

  await connection.sync();
  assert.equal(connection.linked, true);
  assert.equal(connection.online, false);
  assert.equal(connection.waiting, true);
  assert.equal(connection.failures, 0);
  assert.deepEqual(states, [{ message: "", manual: false, waiting: true }]);
  assert.deepEqual(syncCalls, []);

  for (let i = 0; i < 4; i++) {
    t.mock.timers.tick(5000);
    await flush();
  }
  assert.equal(connection.waiting, true);
  assert.equal(connection.failures, 0);
  assert.equal(states.length, 1);

  hidden = true;
  connection.schedule();
  t.mock.timers.tick(15000);
  await flush();
  assert.equal(connection.waiting, true);

  hidden = false;
  bound = true;
  connection.refresh();
  await flush();
  assert.equal(connection.online, true);
  assert.equal(connection.waiting, false);
  assert.equal(connection.failures, 0);
  assert.deepEqual(states.at(-1), { message: "", manual: false, waiting: false });
  assert.deepEqual(syncCalls, [true]);
});

test("missing_conversation_id rejection enters waiting state and transport close recovers back to waiting", async t => {
  let mode = "missing_error";
  const app = {
    async connect() {},
    async callServerTool() {},
  };
  const { connection, states } = setup(t, app, {
    readQueue: async () => {
      if (mode === "missing_error") {
        throw Object.assign(new Error("Open Codex Worker in an Antigravity App conversation."), {
          code: "missing_conversation_id",
        });
      }
      if (mode === "waiting") return { waiting: true };
    },
  });

  await connection.sync();
  assert.equal(connection.waiting, true);
  assert.equal(connection.online, false);
  assert.equal(connection.failures, 0);
  assert.deepEqual(states, [{ message: "", manual: false, waiting: true }]);

  mode = "waiting";
  app.onclose();
  assert.equal(connection.waiting, false);
  assert.equal(connection.failures, 1);
  assert.equal(states.at(-1).waiting, false);

  t.mock.timers.tick(1000);
  await flush();
  assert.equal(connection.linked, true);
  assert.equal(connection.waiting, true);
  assert.equal(connection.failures, 0);
  assert.deepEqual(states.at(-1), { message: "", manual: false, waiting: true });

  mode = "bound";
  connection.refresh();
  await flush();
  assert.equal(connection.online, true);
  assert.equal(connection.waiting, false);
});

test("rejected app.close() does not break subsequent reconnects", async t => {
  let handshakes = 0;
  let reads = 0;
  const app = {
    async connect() { handshakes++; },
    async close() { throw new Error("close failed"); },
    async callServerTool() {
      if (++reads === 2) throw Object.assign(new Error("lost"), { code: "CONNECTION_CLOSED" });
      return {};
    },
  };
  const { connection } = setup(t, app);
  await connection.sync();
  await connection.sync();
  assert.equal(connection.online, false);
  t.mock.timers.tick(1000);
  await flush();
  assert.equal(connection.online, true);
  assert.equal(handshakes, 2);
});

test("connect() resolving after dispose closes the stale transport", async t => {
  const handshake = Promise.withResolvers();
  let closes = 0;
  const app = {
    connect() { return handshake.promise; },
    async close() { closes++; },
    async callServerTool() { return {}; },
  };
  const { connection } = setup(t, app);
  const syncing = connection.sync();
  connection.dispose();
  const closesBeforeResolve = closes;
  handshake.resolve();
  await syncing;
  assert.equal(connection.linked, false);
  assert.equal(closes, closesBeforeResolve + 1);
});

test("queued calls wake up immediately when connection goes offline", async t => {
  const gates = [];
  const app = {
    async connect() {},
    callServerTool() {
      const gate = Promise.withResolvers();
      gates.push(gate);
      return gate.promise;
    },
  };
  const { connection } = setup(t, app, { readQueue: async () => {} });
  await connection.sync();
  const inflight = Array.from({ length: 3 }, () => connection.call("codex_history", {}));
  const queued = connection.call("codex_result", {});
  app.onclose();
  await assert.rejects(queued, /连接已中断/);
  for (const gate of gates) gate.resolve();
  await Promise.allSettled(inflight);
});

test("selectTimelineEvents keeps up to 10 items (first 4 + ellipsis + latest 6)", () => {
  const ten = Array.from({ length: 10 }, (_, i) => ({ time: i, text: `e${i}` }));
  const exact = selectTimelineEvents(ten);
  assert.equal(exact.length, 10);
  assert.ok(exact.every(item => !item.ellipsis));

  const twenty = Array.from({ length: 20 }, (_, i) => ({ time: i, text: `e${i}` }));
  const sliced = selectTimelineEvents(twenty);
  assert.equal(sliced.length, 11);
  assert.deepEqual(sliced.slice(0, 4).map(x => x.event.text), ["e0", "e1", "e2", "e3"]);
  assert.deepEqual(sliced[4], { ellipsis: true, omitted: 10 });
  assert.deepEqual(sliced.slice(5).map(x => x.event.text), ["e14", "e15", "e16", "e17", "e18", "e19"]);
});

test("summarizeFileChanges computes git-style totals and collapses beyond 5 files", () => {
  const fiveFiles = Array.from({ length: 5 }, (_, i) => ({
    path: `src/f${i}.js`,
    kind: i === 0 ? "add" : i === 1 ? "delete" : "update",
    added: i === 1 ? 0 : 10,
    removed: i === 0 ? 0 : 2,
  }));
  const five = summarizeFileChanges(fiveFiles);
  assert.equal(five.defaultCollapsed, false);
  assert.equal(five.totalFiles, 5);
  assert.equal(five.totalAdded, 40);
  assert.equal(five.totalRemoved, 8);
  assert.equal(five.entries[0].badge, "A");
  assert.equal(five.entries[1].badge, "D");
  assert.equal(five.entries[2].badge, "M");
  assert.deepEqual(five.entries[0].bars, { add: 5, del: 0 });
  assert.deepEqual(five.entries[1].bars, { add: 0, del: 2 });
  assert.equal(five.entries[2].bars.add + five.entries[2].bars.del, 5);
  assert.ok(five.entries[2].bars.add >= 1 && five.entries[2].bars.del >= 1);

  const sixFiles = [...fiveFiles, { path: "/repo/src/f5.js", kind: "update", added: 1, removed: 0 }];
  const six = summarizeFileChanges(sixFiles, 3, undefined, "/repo");
  assert.equal(six.defaultCollapsed, true);
  assert.equal(six.omittedFiles, 3);
  assert.equal(six.entries[5].relativePath, "src/f5.js");
});

test("toRelativePath normalizes POSIX, Windows, relative, and nearby external paths", () => {
  assert.equal(toRelativePath("/home/user/repo/src/app.py", "/home/user/repo"), "src/app.py");
  assert.equal(toRelativePath("C:\\Work\\Proj\\a\\b.go", "c:/work/proj"), "a/b.go");
  assert.equal(toRelativePath("./scripts/run.py", "/home/user/repo"), "scripts/run.py");
  assert.equal(toRelativePath("/home/user/shared/cfg.yaml", "/home/user/repo"), "../shared/cfg.yaml");
  assert.equal(toRelativePath("/etc/hosts", "/home/user/repo"), "/etc/hosts");
  assert.equal(toRelativePath("D:\\other\\x.txt", "C:\\work\\repo"), "D:/other/x.txt");
});

test("fitMiddlePath preserves prefix and filename before middle-truncating directory and filename", () => {
  const measure = s => s.length * 7;
  assert.deepEqual(
    fitMiddlePath("service/vmax/prompts/show.txt", 400, measure),
    { dir: "service/vmax/prompts/", file: "show.txt" },
  );
  const midDir = fitMiddlePath("packages/frontend/src/components/settings/panel.tsx", 260, measure);
  assert.equal(midDir.dir, "packages/.../settings/");
  assert.equal(midDir.file, "panel.tsx");
  const ellipsisDir = fitMiddlePath("packages/frontend/src/components/settings/panel.tsx", 120, measure);
  assert.equal(ellipsisDir.dir, ".../");
  assert.equal(ellipsisDir.file, "panel.tsx");
  const narrow = fitMiddlePath("service/very-long-file-name-for-testing.en.txt", 140, measure);
  assert.ok(narrow.file.includes("..."));
  assert.ok(narrow.file.endsWith(".txt"));
  assert.ok(measure(narrow.dir + narrow.file) <= 140);
});

test("fitFileAndDir keeps filename first and middle-truncates directory before filename", () => {
  const measure = s => s.length * 7;
  assert.deepEqual(
    fitFileAndDir("frontend/panel.js", 300, measure),
    { file: "panel.js", dir: "frontend" },
  );
  assert.deepEqual(
    fitFileAndDir("README.md", 300, measure),
    { file: "README.md", dir: "" },
  );
  const midDir = fitFileAndDir("plugin/skills/codex-delegate/SKILL.md", 240, measure);
  assert.equal(midDir.file, "SKILL.md");
  assert.equal(midDir.dir, "plugin/.../codex-delegate");
  const shortDir = fitFileAndDir("plugin/skills/codex-delegate/SKILL.md", 170, measure);
  assert.equal(shortDir.file, "SKILL.md");
  assert.equal(shortDir.dir, "plugin/...");
  const veryNarrow = fitFileAndDir("plugin/worker/codex_worker/very-long-module-name.py", 120, measure);
  assert.equal(veryNarrow.dir, "");
  assert.ok(veryNarrow.file.includes("..."));
  assert.ok(veryNarrow.file.endsWith(".py"));
  assert.ok(measure(veryNarrow.file) <= 120);
});

test("classifyCommand maps command status and exit_code into running/ok/fail", () => {
  assert.deepEqual(
    classifyCommand({ command: "pytest", status: "inProgress", exit_code: null }),
    { state: "running", prefix: "Running ", badge: "" },
  );
  assert.deepEqual(
    classifyCommand({ command: "pytest", status: "completed", exit_code: 0 }),
    { state: "ok", prefix: "Ran ", badge: "" },
  );
  assert.deepEqual(
    classifyCommand({ command: "pytest", status: "completed", exit_code: null }),
    { state: "ok", prefix: "Ran ", badge: "" },
  );
  assert.deepEqual(
    classifyCommand({ command: "ls /bad", status: "failed", exit_code: 2 }),
    { state: "fail", prefix: "Failed ", badge: "code 2" },
  );
  assert.deepEqual(
    classifyCommand({ command: "rm -rf /", status: "declined", exit_code: null }),
    { state: "fail", prefix: "Failed ", badge: "declined" },
  );
  assert.deepEqual(
    classifyCommand({ command: "false", status: "completed", exit_code: 1 }),
    { state: "fail", prefix: "Failed ", badge: "code 1" },
  );
});

test("sortJobsForDisplay groups running, completed, and failed jobs with expected timestamp order", () => {
  const input = [
    { id: "fail-old", status: "failed", created_at: 10, ended_at: 20 },
    { id: "done-old", status: "completed", created_at: 15, ended_at: 30 },
    { id: "q-2", status: "queued", created_at: 45, started_at: null },
    { id: "run-old", status: "running", created_at: 35, started_at: 40 },
    { id: "cancel-new", status: "cancelled", created_at: 50, ended_at: 90 },
    { id: "done-new", status: "completed", created_at: 60, ended_at: 80 },
    { id: "run-new", status: "starting", created_at: 55, started_at: 70 },
    { id: "q-1", status: "queued", created_at: 42, started_at: null },
    { id: "int-mid", status: "interrupted", created_at: 50, ended_at: null },
    { id: "cancelling", status: "cancelling", created_at: 65, started_at: 85 },
  ];
  const snapshot = input.map(item => item.id);
  const sorted = sortJobsForDisplay(input);

  // Input array must remain untouched.
  assert.deepEqual(input.map(item => item.id), snapshot);

  // Group 0: active started (started_at desc) -> queued (created_at asc)
  // Group 1: completed (ended_at desc)
  // Group 2: failed / cancelled / interrupted (ended_at ?? created_at desc)
  assert.deepEqual(sorted.map(item => item.id), [
    "cancelling",
    "run-new",
    "run-old",
    "q-1",
    "q-2",
    "done-new",
    "done-old",
    "cancel-new",
    "int-mid",
    "fail-old",
  ]);
});
