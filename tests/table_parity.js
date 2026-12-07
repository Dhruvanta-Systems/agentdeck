// Test helper (not shipped): runs the page's real scripts against a fake DOM and a fixture API, opens every view
// that draws a table, and prints each table's header labels and the cell count of each body row as JSON.
//   node tests/table_parity.js <static dir> <fixtures.json>
"use strict";
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const staticDir = process.argv[2];
const fixtures = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));

class El {
  constructor(tag) {
    this.tagName = String(tag).toUpperCase(); this.children = []; this.parentNode = null; this.className = "";
    this._text = ""; this.attrs = {}; this.style = {}; this.dataset = {}; this.hidden = false; this.value = "";
    this.disabled = false; this.checked = false; this.tabIndex = 0; this.id = "";
  }
  get textContent() { return this._text + this.children.map((c) => c.textContent).join(""); }
  set textContent(v) { this.children = []; this._text = String(v); }
  get firstChild() { return this.children[0] || null; }
  get nextSibling() { const s = this.parentNode && this.parentNode.children; return s ? s[s.indexOf(this) + 1] || null : null; }
  get previousSibling() { const s = this.parentNode && this.parentNode.children; return s ? s[s.indexOf(this) - 1] || null : null; }
  appendChild(c) { if (c.parentNode) c.parentNode.removeChild(c); c.parentNode = this; this.children.push(c); return c; }
  removeChild(c) { const i = this.children.indexOf(c); if (i >= 0) this.children.splice(i, 1); c.parentNode = null; return c; }
  insertBefore(c, ref) { if (c.parentNode) c.parentNode.removeChild(c); c.parentNode = this; const i = ref ? this.children.indexOf(ref) : -1; if (i < 0) this.children.push(c); else this.children.splice(i, 0, c); return c; }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; }
  removeAttribute(k) { delete this.attrs[k]; }
  addEventListener() {} removeEventListener() {} focus() {} blur() {} click() {} scrollIntoView() {}
  contains(n) { for (; n; n = n.parentNode) if (n === this) return true; return false; }
  getBoundingClientRect() { return { left: 0, top: 0, width: 800, height: 600 }; }
  descendants() { const out = []; const walk = (n) => n.children.forEach((c) => { out.push(c); walk(c); }); walk(this); return out; }
  querySelectorAll(sel) {
    const parts = sel.split(",").map((s) => s.trim().split(/\s+/).pop());
    return this.descendants().filter((n) => parts.some((p) => {
      if (p[0] === "#") return n.id === p.slice(1);
      if (p[0] === ".") return n.className.split(" ").indexOf(p.slice(1)) >= 0;
      return n.tagName.toLowerCase() === p.replace(/\[.*$/, "").toLowerCase();
    }));
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  get rows() { return this.descendants().filter((n) => n.tagName === "TR"); }
  get tHead() { return this.children.find((n) => n.tagName === "THEAD") || null; }
  get tBodies() { return this.children.filter((n) => n.tagName === "TBODY"); }
  get options() { return this.children.filter((n) => n.tagName === "OPTION"); }
}

const byId = {};
const document = {
  getElementById(id) { if (!byId[id]) { byId[id] = new El("div"); byId[id].id = id; } return byId[id]; },
  createElement: (t) => new El(t), createElementNS: (ns, t) => new El(t), createTextNode: (t) => { const e = new El("#text"); e._text = String(t); return e; },
  addEventListener() {}, activeElement: null, documentElement: new El("html"), querySelectorAll: () => [],
};
const location = { hash: "#code=" + "a".repeat(24), pathname: "/" };
const sandbox = {
  document, location, console,
  history: { replaceState(a, b, url) { location.hash = String(url).split("#")[1] ? "#" + String(url).split("#")[1] : ""; } },
  localStorage: { getItem: () => null, setItem() {} }, navigator: {},
  setInterval: () => 0, clearInterval() {}, setTimeout, clearTimeout,
  fetch(url, opts) {
    const p = String(url).replace(/^\/api\//, "").split("?")[0];
    if (p === "edit/exchange") return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ token: "T".repeat(40) }) });
    if (!(p in fixtures)) return Promise.resolve({ ok: false, status: 404, json: () => Promise.resolve({}) });
    const body = JSON.parse(JSON.stringify(fixtures[p]));
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(body) });
  },
};
sandbox.window = sandbox;
sandbox.addEventListener = () => {};
vm.createContext(sandbox);
for (const f of ["brand.js", "graph.js", "app.js", "edit.js"]) {
  vm.runInContext(fs.readFileSync(path.join(staticDir, f), "utf8"), sandbox, { filename: f });
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
function tablesIn(root) {
  const out = [];
  for (const t of root.descendants().filter((n) => n.tagName === "TABLE")) {
    const trs = t.rows;
    const head = trs.find((r) => r.children.length && r.children.every((c) => c.tagName === "TH"));
    out.push({
      headers: head ? head.children.map((c) => c.textContent) : null,
      rows: trs.filter((r) => r !== head).map((r) => r.children.length),
    });
  }
  return out;
}

(async () => {
  await sleep(50);                         // the exchange for the edit token, the capabilities call
  const result = {};
  for (const tab of ["overview", "sessions", "usage", "insights", "messages", "routing", "agents", "boards", "edit", "trash"]) {
    location.hash = "#" + tab;
    sandbox.AD.route();
    await sleep(60);
    result[tab] = tablesIn(sandbox.AD.main);
  }
  console.log(JSON.stringify(result));
})().catch((e) => { console.error(e); process.exit(1); });
