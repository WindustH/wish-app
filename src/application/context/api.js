// A fresh realm per call. Entry bodies are fetched only when a script reads them.
// The Rust broker, not this facade, is the authority for every key and operation.
((bridge) => {
  delete globalThis.__host;
  function send(...args) {
    const reply = JSON.parse(bridge(JSON.stringify(args)));
    if (reply.error != null) throw new Error(reply.error);
    return reply.value;
  }
  const { rows, anchors, state, capabilities } = send("open");
  const directory = new Map();
  function entry(row) {
    let body;
    const load = () => (body ??= send("detail", row.id));
    Object.defineProperties(row, {
      text: { get: () => load().text },
      preview: { get: () => load().text.slice(0, 120) },
      arguments: { get: () => load().arguments },
      type: { value: row.role },
    });
    directory.set(row.id, Object.freeze(row));
    return row;
  }
  const ids = (entries) => entries.map((e) => e.id);
  const measure = (entries) => ({
    entries: entries.length,
    tokens: entries.reduce((t, e) => t + e.tokens, 0),
  });
  function checkView(v) {
    if (!(v instanceof View)) throw new TypeError("expected a context view");
    return v;
  }
  class View {
    constructor(entries, usage, dropped = []) {
      Object.defineProperty(this, "dropped", { value: Object.freeze(dropped) });
      this.entries = Object.freeze(entries);
      this.length = entries.length;
      if (usage) this.usage = usage;
      Object.freeze(this);
    }
    slice(start, end) {
      return new View(this.entries.slice(start, end), null, this.dropped);
    }
    filter(fn) {
      return new View(this.entries.filter(fn), null, this.dropped);
    }
    find(fn) {
      return this.entries.find(fn);
    }
    findUnique(fn) {
      const matches = this.entries.filter(fn);
      if (matches.length !== 1)
        throw new Error(`expected one entry, matched ${matches.length}`);
      return matches[0];
    }
    concat(other) {
      return new View(
        this.entries.concat(checkView(other).entries),
        null,
        [...new Set(this.dropped.concat(other.dropped))],
      );
    }
    extend(start, end) {
      return this.concat(current.slice(start, end));
    }
    note(text) {
      return new View(this.entries.concat(entry(send("note", text))), null, this.dropped);
    }
    estimate() {
      return measure(this.entries).tokens;
    }
    units() {
      const units = [];
      for (const e of this.entries) {
        let unit = units[units.length - 1];
        if (!unit || unit.id !== e.unitId) {
          unit = { id: e.unitId, entries: [], tokens: 0, locked: false };
          units.push(unit);
        }
        unit.entries.push(e);
        unit.tokens += e.tokens;
        unit.locked ||= e.locked;
      }
      return units;
    }
    without(unit) {
      const id = typeof unit === "number" ? unit : (unit.unitId ?? unit.id);
      const next = this.filter((e) => e.unitId !== id);
      if (next.length === this.length) throw new Error("unit not found");
      return next;
    }
    dropCompaction(id) {
      const e = this.findUnique(e => e.id === id && e.role === "compaction");
      return new View(this.without(e).entries, null, this.dropped.concat(id));
    }
    diff(other) {
      const a = this.entries,
        b = checkView(other).entries;
      const n = Math.min(a.length, b.length);
      let prefix = 0,
        suffix = 0;
      while (prefix < n && a[prefix].id === b[prefix].id) prefix++;
      while (
        suffix < n - prefix &&
        a[a.length - 1 - suffix].id === b[b.length - 1 - suffix].id
      )
        suffix++;
      const left = new Set(ids(a)),
        right = new Set(ids(b));
      return {
        before: measure(a),
        after: measure(b),
        commonPrefix: measure(a.slice(0, prefix)),
        commonSuffix: measure(a.slice(a.length - suffix)),
        removed: measure(a.filter((e) => !right.has(e.id))),
        added: measure(b.filter((e) => !left.has(e.id))),
      };
    }
    preview() {
      const diff = current.diff(this);
      return {
        ...diff,
        estimated: true,
        remainingTokens: diff.after.tokens - diff.commonPrefix.tokens,
        resetsIncremental:
          diff.commonPrefix.entries !== this.length ||
          this.length !== current.length,
      };
    }
    validate() {
      return send("validate", ids(this.entries), this.dropped);
    }
    commit() {
      return send("commit", ids(this.entries), this.dropped);
    }
    async countTokens() {
      return send("count", ids(this.entries), this.dropped);
    }
    async compact() {
      const result = send("compact", ids(this.entries));
      return new View(
        this.entries
          .slice(0, result.start)
          .concat(result.items.map(entry), this.entries.slice(result.end)),
        result.usage,
      );
    }
  }
  for (const row of anchors) entry(row);
  unpack(state);
  const current = new View(rows.map(entry));
  const generations = new Map([[capabilities.generation, current]]);
  function generation(n) {
    if (!Number.isSafeInteger(n) || n < 0) throw new Error("invalid generation number");
    if (!generations.has(n)) generations.set(n, new View(send("generation", n).map(entry)));
    return generations.get(n);
  }
  function unpack(value) {
    if (!value || typeof value !== "object") return value;
    if (Object.prototype.hasOwnProperty.call(value, "$wishView"))
      return new View(value.$wishView.map((id) => directory.get(id)));
    for (const k of Object.keys(value)) value[k] = unpack(value[k]);
    return value;
  }
  function pack(value, depth = 0) {
    if (depth > 48) throw new Error("state nesting limit exceeded");
    if (value instanceof View) return { $wishView: ids(value.entries) };
    if (
      value === null ||
      typeof value === "string" ||
      typeof value === "boolean" ||
      Number.isFinite(value)
    )
      return value;
    if (Array.isArray(value)) return value.map((v) => pack(v, depth + 1));
    if (
      typeof value !== "object" ||
      (Object.getPrototypeOf(value) !== Object.prototype &&
        Object.getPrototypeOf(value) !== null)
    )
      throw new TypeError("state accepts JSON and stored views only");
    const result = Object.create(null);
    for (const k of Object.keys(value)) {
      if (k === "$wishView") throw new Error("reserved $wishView key");
      result[k] = pack(value[k], depth + 1);
    }
    return result;
  }
  Object.defineProperties(globalThis, {
    state: { value: state },
    context: {
      value: Object.freeze({
        snapshot: () => current,
        generation,
        capabilities: () => capabilities,
        analyze: (view) => checkView(view).preview(),
      }),
    },
    console: { value: { log: (...args) => send("log", ...args) } },
    assert: {
      value: (condition, message = "assertion failed") => {
        if (!condition) throw new Error(message);
      },
    },
    __saveState: { value: () => send("save", pack(state)) },
  });
})(__host);
