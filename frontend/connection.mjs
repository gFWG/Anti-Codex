// One iframe bridge. Reuse its App so JSON-RPC request IDs keep advancing after reconnect.
const retryDelays = [1000, 2000, 4000];

export class PanelConnection {
  constructor(app, { readQueue, onState, onSync, visible, wantsPoll, localTimeoutTools = [] }) {
    Object.assign(this, { app, readQueue, onState, onSync, visible, wantsPoll, localTimeoutTools });
    this.epoch = 0;
    this.online = false;
    this.waiting = false;
    this.linked = false;
    this.failures = 0;
    this.inflight = new Set();
    this.disposed = false;
    this.closing = null;
    this._epochSignal = null;
    app.onclose = () => {
      // connect() closes its own transport when the handshake fails.
      if (!this.linked || this.disposed) return;
      this.linked = false;
      if (this.failures && !this.busy) return;
      this.offline(new Error("宿主连接已关闭"));
    };
  }

  _bumpEpoch() {
    this.epoch++;
    if (this._epochSignal) {
      this._epochSignal.resolve();
      this._epochSignal = null;
    }
  }

  _waitEpoch() {
    if (!this._epochSignal) {
      let resolve;
      const promise = new Promise(done => { resolve = done; });
      this._epochSignal = { promise, resolve };
    }
    return this._epochSignal.promise;
  }

  _closeTransport() {
    const closing = Promise.resolve()
      .then(() => this.app.close())
      .catch(() => {});
    this.closing = closing;
    return closing;
  }

  async call(name, args, options, action = false) {
    const epoch = this.epoch;
    // Antigravity allows four tools/call per view. Reserve the fourth for a user action.
    while (this.inflight.size >= (action ? 4 : 3)) {
      if (!this.linked || epoch !== this.epoch || this.disposed) throw new Error("连接已中断");
      await Promise.race([...this.inflight, this._waitEpoch()]);
    }
    if (!this.linked || epoch !== this.epoch || this.disposed) throw new Error("连接已中断");
    if (!action && !this.visible()) throw new Error("侧栏已隐藏");
    const request = this.app.callServerTool({ name, arguments: args }, options);
    const settled = request.then(() => {}, () => {});
    this.inflight.add(settled);
    try {
      const response = await request;
      if (epoch !== this.epoch) throw new Error("连接已更改");
      return response;
    } catch (error) {
      if (epoch === this.epoch) {
        if (error.code === "CONNECTION_CLOSED" && this.linked) {
          this.linked = false;
          this.offline(error);
          this._closeTransport();
        } else if (error.code === "REQUEST_TIMEOUT" && this.online && !this.localTimeoutTools.includes(name)) {
          this.offline(error);
        }
      }
      throw error;
    } finally {
      this.inflight.delete(settled);
    }
  }

  enterWaiting() {
    const changed = !this.waiting || this.online || this.failures > 0;
    if (this.online) {
      this._bumpEpoch();
      this.busy = false;
      this.again = false;
    }
    this.online = false;
    this.waiting = true;
    this.failures = 0;
    if (changed) this.onState("", false, true);
    if (!this.busy) this.schedule();
  }

  offline(error) {
    this._bumpEpoch();
    this.online = false;
    this.waiting = false;
    this.busy = false;
    this.again = false;
    this.failures++;
    this.onState(error.message || String(error), this.failures > retryDelays.length, false);
    this.schedule();
  }

  schedule() {
    clearTimeout(this.timer);
    if (this.disposed || !this.visible() || this.busy) return;
    if (this.failures > retryDelays.length) return;
    if (this.failures || ((this.online || this.waiting) && this.wantsPoll())) {
      this.timer = setTimeout(() => this.sync(), this.failures ? retryDelays[this.failures - 1] : 5000);
    }
  }

  refresh() {
    if (!this.failures) void this.sync();
  }

  retry() {
    if (this.busy || this.disposed || this.failures <= retryDelays.length) return;
    this.failures = 0;
    this.waiting = false;
    this.onState("正在重新连接…", false, false);
    if (this.linked) {
      this.linked = false;
      this._closeTransport();
    }
    void this.sync();
  }

  async sync() {
    if (this.disposed || !this.visible()) return;
    if (this.busy) {
      this.again = true;
      return;
    }
    clearTimeout(this.timer);
    this.busy = true;
    const epoch = this.epoch;
    const recovering = !this.online;
    try {
      if (!this.linked) {
        await this.closing;
        if (epoch !== this.epoch || this.disposed) return;
        await this.app.connect(undefined, { timeout: 10000 });
        if (epoch !== this.epoch || this.disposed) {
          this._closeTransport();
          return;
        }
        this.linked = true;
      }
      const state = await this.readQueue();
      if (epoch !== this.epoch || this.disposed) return;
      if (state?.waiting) {
        this.enterWaiting();
        return;
      }
      this.waiting = false;
      this.online = true;
      this.failures = 0;
      if (recovering) this.onState("", false, false);
      await this.onSync(recovering);
    } catch (error) {
      if (epoch === this.epoch && this.visible() && !this.disposed) {
        if (error?.code === "missing_conversation_id") this.enterWaiting();
        else this.offline(error);
      }
    } finally {
      if (epoch === this.epoch && !this.disposed) {
        this.busy = false;
        if (this.again && this.visible()) {
          this.again = false;
          this.refresh();
        } else {
          this.schedule();
        }
      }
    }
  }

  dispose() {
    this.disposed = true;
    this.linked = false;
    this._bumpEpoch();
    clearTimeout(this.timer);
    void this._closeTransport();
  }
}
