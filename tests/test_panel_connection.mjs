import assert from "node:assert/strict";
import { setImmediate as flush } from "node:timers/promises";
import test from "node:test";
import { PanelConnection } from "../frontend/connection.mjs";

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
