"use strict";
// All data reaches the DOM through textContent and createElement only.
(function () {
  var REFRESH_MS = 3000;
  var WINDOWS = ["1h", "6h", "24h", "7d"];
  var main = document.getElementById("main");
  var detail = document.getElementById("detail");
  var feedBox = document.getElementById("feed");
  var selected = null;
  var EXTRA_VIEWS = {};   // tab -> function, registered by edit.js
  var HOOKS = {};         // routing / graph decorators, registered by edit.js

  // Editing starts from a ONE-TIME code in the URL fragment (#code=...), which the browser never sends
  // to the server. It is removed from the address bar at once and traded for a session token kept only
  // in this tab's memory. The code dies on use, so the address left in history or a file is useless,
  // and a reload gives a read-only page again (open a fresh address to edit).
  var editToken = null;
  function takeCode() {
    var m = /^#code=([A-Za-z0-9_-]{20,100})$/.exec(location.hash || "");
    if (!m) return false;
    var code = m[1];
    history.replaceState(null, "", location.pathname + "#overview");
    fetch("/api/edit/exchange", { method: "POST", cache: "no-store", headers: { "Content-Type": "application/json" },
                                  body: JSON.stringify({ code: code }) })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (j) {
        if (j && j.token) { editToken = j.token; if (window.AD) window.AD.route(); }
        else toast("That edit address was already used or is not valid. Restart agentdeck or use the newest address.");
      })
      .catch(function () { toast("Could not start editing."); });
    return true;
  }
  takeCode();

  var lastOk = 0;       // when data last arrived (ms)
  var overview = null;  // last /api/overview
  var busy = false;

  // ---- small helpers -------------------------------------------------------
  function store(key, def) { try { var v = localStorage.getItem(key); return v === null ? def : v; } catch (e) { return def; } }
  function put(key, val) { try { localStorage.setItem(key, val); } catch (e) { /* private mode: not remembered */ } }

  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined && text !== null) n.textContent = String(text);
    return n;
  }
  function clear(n) { while (n.firstChild) n.removeChild(n.firstChild); }
  function api(path) {
    return fetch("/api/" + path, { cache: "no-store" }).then(function (r) {
      if (!r.ok) throw new Error("HTTP " + r.status);
      return r.json();
    }).then(function (j) {
      // While the server reads your transcripts for the first time every data route answers with its progress.
      if (j && j.indexing === true) { var e = new Error("indexing"); e.indexing = j; throw e; }
      return j;
    });
  }
  function ago(ts) {
    if (!ts) return "";
    var s = Math.max(0, Math.round(Date.now() / 1000 - ts));
    if (s < 60) return s + "s ago";
    if (s < 3600) return Math.round(s / 60) + "m ago";
    if (s < 86400) return Math.round(s / 3600) + "h ago";
    return Math.round(s / 86400) + "d ago";
  }
  // Relative time with the exact local time on hover.
  function when(ts) {
    var t = el("time", "dim", ago(ts));
    if (ts) { var d = new Date(ts * 1000); t.title = d.toLocaleString(); t.setAttribute("datetime", d.toISOString()); }
    return t;
  }
  function dur(s) {
    s = Math.round(s || 0);
    if (s < 60) return s + "s";
    if (s < 3600) return Math.round(s / 60) + "m";
    return (s / 3600).toFixed(1) + "h";
  }
  function tok(n) { return n >= 1e6 ? (n / 1e6).toFixed(1) + "M" : n >= 1e3 ? (n / 1e3).toFixed(1) + "k" : String(n); }
  function badge(status) { return el("span", "badge " + status, status); }
  var indexTimer = null, wasIndexing = false;
  function showIndexing(p) {
    wasIndexing = true;
    clear(main);
    var box = el("div", "empty indexing");
    var known = p.total > 0;
    box.appendChild(el("div", null, known ? "Indexing your sessions\u2026 " + p.done + " of " + p.total + " files" : "Indexing your sessions\u2026"));
    var bar = el("progress");
    if (known) { bar.max = p.total; bar.value = p.done; }
    bar.setAttribute("aria-label", "Indexing progress");
    box.appendChild(bar);
    box.appendChild(el("div", "dim", "This happens once, at start. It can take a while on a large history."));
    main.appendChild(box);
    if (!indexTimer) indexTimer = setTimeout(function () { indexTimer = null; route(); }, 1500);
  }
  function fail(e) {
    if (e && e.indexing) { showIndexing(e.indexing); return; }
    clear(main); main.appendChild(el("div", "empty", "Could not load: " + e.message));
  }
  function toast(msg) {
    var t = el("div", "toast", msg);
    document.getElementById("toasts").appendChild(t);
    setTimeout(function () { if (t.parentNode) t.parentNode.removeChild(t); }, 2500);
  }
  function copyBtn(text, what) {
    var b = el("button", "copy", "copy");
    b.type = "button";
    b.setAttribute("aria-label", "Copy " + what);
    b.addEventListener("click", function (e) {
      e.stopPropagation();
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(text).then(function () { toast("Copied " + what); },
          function () { toast("Copy was blocked by the browser"); });
      } else { toast("Copy is not available here"); }
    });
    return b;
  }
  function loading(msg) { clear(main); main.appendChild(el("div", "empty", msg || "Loading...")); }

  // ---- state remembered in the browser ------------------------------------
  var state = {
    win: WINDOWS.indexOf(store("ad.window", "24h")) >= 0 ? store("ad.window", "24h") : "24h",
    session: "",
    headless: store("ad.headless", "0") === "1",
    live: store("ad.live", "1") === "1",
    panel: store("ad.panel", "1") === "1",
    theme: store("ad.theme", "system")
  };
  var dismissed = {};
  try { (JSON.parse(store("ad.dismissed", "[]")) || []).forEach(function (id) { if (typeof id === "string") dismissed[id] = 1; }); } catch (e) { dismissed = {}; }
  function saveDismissed() { put("ad.dismissed", JSON.stringify(Object.keys(dismissed).slice(-500))); }
  function qs() {
    var p = "window=" + encodeURIComponent(state.win) + "&headless=" + (state.headless ? "1" : "0");
    if (state.session) p += "&session=" + encodeURIComponent(state.session);
    return p;
  }

  // ---- top bar -------------------------------------------------------------
  function applyTheme() {
    if (state.theme === "system") document.documentElement.removeAttribute("data-theme");
    else document.documentElement.setAttribute("data-theme", state.theme);
    document.getElementById("themesel").value = state.theme;
  }
  function applyControls() {
    Array.prototype.forEach.call(document.querySelectorAll("#winseg button"), function (b) {
      b.setAttribute("aria-pressed", b.getAttribute("data-window") === state.win ? "true" : "false");
    });
    document.getElementById("headless").checked = state.headless;
    var lb = document.getElementById("livebtn");
    lb.setAttribute("aria-pressed", state.live ? "true" : "false");
    document.getElementById("livetxt").textContent = state.live ? "Live" : "Paused";
    document.getElementById("panelbtn").setAttribute("aria-pressed", state.panel ? "true" : "false");
    document.getElementById("layout").className = "layout" + (state.panel ? "" : " nopanel");
    applyTheme();
  }
  Array.prototype.forEach.call(document.querySelectorAll("#winseg button"), function (b) {
    b.addEventListener("click", function () { state.win = b.getAttribute("data-window"); put("ad.window", state.win); applyControls(); refresh(true); });
  });
  document.getElementById("headless").addEventListener("change", function (e) {
    state.headless = e.target.checked; put("ad.headless", state.headless ? "1" : "0"); loadSessionOptions(); refresh(true);
  });
  document.getElementById("livebtn").addEventListener("click", function () {
    state.live = !state.live; put("ad.live", state.live ? "1" : "0"); applyControls(); if (state.live) refresh(false);
  });
  document.getElementById("panelbtn").addEventListener("click", function () {
    state.panel = !state.panel; put("ad.panel", state.panel ? "1" : "0"); applyControls();
  });
  document.getElementById("themesel").addEventListener("change", function (e) {
    state.theme = e.target.value; put("ad.theme", state.theme); applyTheme();
  });
  document.getElementById("sessionsel").addEventListener("change", function (e) {
    state.session = e.target.value; refresh(true);
  });
  function loadSessionOptions() {
    api("sessions?limit=50&headless=" + (state.headless ? "1" : "0")).then(function (d) {
      var sel = document.getElementById("sessionsel"), keep = state.session;
      clear(sel);
      var all = el("option", null, "All sessions"); all.value = ""; sel.appendChild(all);
      var found = false;
      d.sessions.forEach(function (s) {
        var o = el("option", null, (s.cwd || s.project).split("/").slice(-2).join("/") + "  " + s.id.slice(0, 8));
        o.value = s.id; sel.appendChild(o);
        if (s.id === keep) found = true;
      });
      if (!found) state.session = "";
      sel.value = state.session;
    }).catch(function () {});
  }
  function tickAge() {
    var a = document.getElementById("age");
    if (!lastOk) { a.textContent = ""; return; }
    var s = Math.round((Date.now() - lastOk) / 1000);
    a.textContent = "data " + s + " s old" + (state.live ? "" : " (paused)");
  }

  // ---- attention bell + dialog (focus trapped) -----------------------------
  var returnFocus = null;
  function openDialog(build, focusSel) {
    returnFocus = document.activeElement;
    var overlay = document.getElementById("overlay"), dlg = document.getElementById("dialog");
    overlay.hidden = false;
    clear(dlg);
    build(dlg);
    var first = dlg.querySelector(focusSel || "button");
    (first || dlg).focus();
  }
  function openAttention() { openDialog(renderAttentionDialog); }
  function closeDialog() {
    document.getElementById("overlay").hidden = true;
    if (returnFocus && returnFocus.focus) returnFocus.focus();
  }
  function visibleAttention() {
    return ((overview && overview.attention) || []).filter(function (a) { return !dismissed[a.id]; });
  }
  function renderAttentionDialog(dlg) {
    dlg = dlg || document.getElementById("dialog"); clear(dlg);
    var head = el("div", "dlghead"); var t = el("span", null, "Needs attention"); t.id = "dlgtitle"; head.appendChild(t);
    var close = el("button", null, "Close"); close.type = "button"; close.addEventListener("click", closeDialog); head.appendChild(close);
    dlg.appendChild(head);
    var items = visibleAttention();
    if (!items.length) dlg.appendChild(el("div", "empty", "Nothing needs your attention in this window."));
    items.forEach(function (a) { dlg.appendChild(attentionRow(a, true)); });
    var n = Object.keys(dismissed).length;
    if (n) {
      var foot = el("div", "item"); var cl = el("button", null, "Forget " + n + " dismissed"); cl.type = "button";
      cl.addEventListener("click", function () { dismissed = {}; saveDismissed(); updateBell(); renderAttentionDialog(); renderOverviewIfShown(); });
      foot.appendChild(cl); dlg.appendChild(foot);
    }
  }
  document.getElementById("overlay").addEventListener("keydown", function (e) {
    if (e.key === "Escape") { e.preventDefault(); closeDialog(); return; }
    if (e.key !== "Tab") return;
    var f = document.getElementById("dialog").querySelectorAll("button, input, select, a[href]");
    if (!f.length) { e.preventDefault(); return; }
    var first = f[0], last = f[f.length - 1];
    if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
    else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
    else if (!document.getElementById("dialog").contains(document.activeElement)) { e.preventDefault(); first.focus(); }
  });
  document.getElementById("overlay").addEventListener("click", function (e) { if (e.target === this) closeDialog(); });
  function renderAbout(dlg) {
    var head = el("div", "dlghead"); var t = el("span", null, "About agentdeck"); t.id = "dlgtitle"; head.appendChild(t);
    var close = el("button", null, "Close"); close.type = "button"; close.addEventListener("click", closeDialog); head.appendChild(close);
    dlg.appendChild(head);
    var box = el("div", "abt");
    box.appendChild(el("p", null, "agentdeck is made by Dhruvanta Systems."));
    var cards = el("div", "cards");
    window.ADBrand.cards.forEach(function (c) {
      var card = el("div", "pcard"); card.appendChild(el("h3", null, c.name)); card.appendChild(el("p", null, c.text));
      card.appendChild(window.ADBrand.extLink(c.site, "about", "Open " + c.name));
      cards.appendChild(card);
    });
    box.appendChild(cards);
    box.appendChild(el("p", "tm", window.ADBrand.trademark));
    dlg.appendChild(box);
  }
  function openAbout() { openDialog(renderAbout); }
  document.getElementById("aboutbtn").addEventListener("click", openAbout);
  document.getElementById("bell").addEventListener("click", openAttention);
  document.getElementById("palettebtn").addEventListener("click", openPalette);
  function updateBell() {
    var n = visibleAttention().length, c = document.getElementById("bellcount");
    c.textContent = String(n); c.className = "count" + (n ? " some" : "");
  }
  function attentionRow(a, inDialog) {
    var row = el("div", "item");
    row.appendChild(el("span", "badge " + a.severity, a.kind.replace("_", " ")));
    row.appendChild(el("span", "mono", a.agentType));
    row.appendChild(el("span", "grow dim", a.text));
    row.appendChild(when(a.ts));
    if (a.sessionId) {
      var open = el("button", null, "Open"); open.type = "button";
      open.addEventListener("click", function () { if (inDialog) closeDialog(); selected = a.sessionId; openSession(a.sessionId); });
      row.appendChild(open);
    }
    var dis = el("button", null, "Dismiss"); dis.type = "button";
    dis.setAttribute("aria-label", "Dismiss " + a.kind + " for " + a.agentType);
    dis.addEventListener("click", function () {
      dismissed[a.id] = 1; saveDismissed(); updateBell();
      if (inDialog) renderAttentionDialog();
      renderOverviewIfShown();
      toast("Dismissed (remembered in this browser)");
    });
    row.appendChild(dis);
    return row;
  }

  // ---- overview ------------------------------------------------------------
  function kpi(label, value, trendText, trendCls) {
    var k = el("div", "kpi");
    k.appendChild(el("div", "lbl", label));
    k.appendChild(el("div", "val", value));
    k.appendChild(el("div", "trend " + (trendCls || ""), trendText || " "));
    return k;
  }
  function pctDelta(cur, prev) {
    if (!prev) return cur ? "no earlier runs to compare" : "";
    var d = Math.round(100 * (cur - prev) / prev);
    return (d > 0 ? "+" : "") + d + "% vs previous " + state.win;
  }
  function renderOverview(d) {
    clear(main);
    main.appendChild(el("h1", null, "Overview (last " + d.window + ")"));
    var k = d.kpi, kp = el("div", "kpis");
    kp.appendChild(kpi("Running now", k.runningNow, "runs written to recently"));
    kp.appendChild(kpi("Active sessions", k.activeSessions, "written in the active-session window"));
    var rd = k.runsInWindow - k.prevRunsInWindow;
    kp.appendChild(kpi("Runs in window", k.runsInWindow, pctDelta(k.runsInWindow, k.prevRunsInWindow), rd > 0 ? "up" : rd < 0 ? "down" : ""));
    var ed = Math.round((k.errorRate - k.prevErrorRate) * 10) / 10;
    kp.appendChild(kpi("Error rate", k.errorRate + "%", (ed > 0 ? "+" : "") + ed + " points vs previous " + state.win + " (" + k.failedToolCalls + " of " + k.toolCalls + " calls)", ed > 0 ? "up" : ed < 0 ? "down" : ""));
    var u = d.usage;
    kp.appendChild(kpi("Tokens (" + d.window + ")", tok(u.tokens), pctDelta(u.tokens, u.prevTokens), u.tokens > u.prevTokens ? "up" : ""));
    kp.appendChild(kpi("Est. cost", moneyShort(u.costUsd), "estimate" + (u.costPartial ? ", excludes models with no price" : "") + (u.prevCostUsd === null ? "" : "; was " + moneyShort(u.prevCostUsd)), u.costUsd !== null && u.prevCostUsd !== null && u.costUsd > u.prevCostUsd ? "up" : ""));
    kp.appendChild(kpi("Cache hit rate", u.cacheHitRate === null ? "-" : u.cacheHitRate + "%", "cache reads / prompt tokens"));
    main.appendChild(kp);
    if (u.unknownModels.length) main.appendChild(el("div", "empty", "Price unknown for: " + u.unknownModels.join(", ") + ". Their tokens are counted but add no cost. Add them under \"prices\" in the config."));
    if (d.budget) main.appendChild(budgetEl(d.budget));

    main.appendChild(el("h2", "sec", "NEEDS ATTENTION"));
    var items = visibleAttention();
    if (!items.length) main.appendChild(el("div", "empty", "Nothing needs your attention in this window."));
    items.slice(0, 8).forEach(function (a) { main.appendChild(attentionRow(a, false)); });
    if (items.length > 8) main.appendChild(el("div", "empty", (items.length - 8) + " more in the bell above."));

    main.appendChild(el("h2", "sec", "AGENTS ACTIVE NOW"));
    if (!d.activeAgents.length) main.appendChild(el("div", "empty", "No run is active right now."));
    d.activeAgents.forEach(function (a) {
      var r = el("div", "item");
      r.appendChild(el("span", "mono", a.agentType));
      r.appendChild(el("span", "badge running", "x" + a.count));
      r.appendChild(el("span", "grow dim", a.lastAction || ""));
      main.appendChild(r);
    });

    main.appendChild(el("h2", "sec", "RECENT RUNS"));
    if (!d.recentRuns.length) { main.appendChild(el("div", "empty", "No runs in this window. Try a longer window or turn on Headless.")); return; }
    var t = el("table"), hr = el("tr");
    [["Status"], ["Agent"], ["Description"], ["Duration", "r"], ["Tools", "r"], ["Failed", "r"], ["Tokens", "r"], ["Est. cost", "r"], ["Last write"]].forEach(function (c) { hr.appendChild(el("th", c[1], c[0])); });
    var th = el("thead"); th.appendChild(hr); t.appendChild(th);
    var tb = el("tbody");
    d.recentRuns.forEach(function (r) {
      var tr = el("tr", "row"); tr.tabIndex = 0;
      var td = el("td"); td.appendChild(badge(r.state)); tr.appendChild(td);
      tr.appendChild(el("td", "mono", r.agentType));
      tr.appendChild(el("td", "dim", r.description));
      tr.appendChild(el("td", "r mono", dur(r.duration)));
      tr.appendChild(el("td", "r mono", r.toolCalls));
      tr.appendChild(el("td", "r mono", r.errorCount));
      tr.appendChild(el("td", "r mono", tok(r.tokens)));
      tr.appendChild(el("td", "r mono", money(r.costUsd, r.costPartial)));
      var w = el("td"); w.appendChild(when(r.mtime)); tr.appendChild(w);
      var open = function () { selected = r.sessionId; openSession(r.sessionId); };
      tr.addEventListener("click", open);
      tr.addEventListener("keydown", function (e) { if (e.key === "Enter") open(); });
      tb.appendChild(tr);
    });
    t.appendChild(tb); main.appendChild(t);
  }
  // ---- tokens and cost (every figure is an estimate) --------------------------
  function money(v, partial) {
    if (v === null || v === undefined) return "price unknown";
    return (partial ? "at least " : "") + "$" + (v >= 100 ? v.toFixed(0) : v >= 1 ? v.toFixed(2) : v.toFixed(4)) + " est.";
  }
  function moneyShort(v) {
    if (v === null || v === undefined) return "price unknown";
    return "$" + (v >= 100 ? v.toFixed(0) : v >= 1 ? v.toFixed(2) : v.toFixed(3));
  }
  function budgetEl(b) {
    var box = el("div", "item");
    box.appendChild(el("span", "badge " + (b.crossed ? "high" : "low"), "budget / " + b.period));
    b.gauges.forEach(function (g) {
      var wrap = el("span", "grow");
      var label = g.kind === "usd" ? (g.used === null ? "price unknown" : "$" + g.used.toFixed(2)) + " of $" + g.limit + " est." : tok(g.used) + " of " + tok(g.limit) + " tokens";
      wrap.appendChild(el("span", "mono", label + (g.pct === null ? "" : "  (" + g.pct + "%)")));
      var bar = el("div", "bar wide" + (g.pct !== null && g.pct >= 100 ? " full" : "")); var fill = el("div");
      fill.style.width = Math.min(100, g.pct || 0) + "%"; bar.appendChild(fill); wrap.appendChild(bar);
      box.appendChild(wrap);
    });
    return box;
  }
  function burnChart(burn) {
    var box = el("div", "burn"); box.setAttribute("role", "img"); box.setAttribute("aria-label", "Token use over the window");
    var max = 1; burn.forEach(function (b) { if (b.tokens > max) max = b.tokens; });
    burn.forEach(function (b) {
      var col = el("div", "col"); col.title = new Date(b.t * 1000).toLocaleString() + ": " + tok(b.tokens) + " tokens";
      var fill = el("div"); fill.style.height = Math.round(100 * b.tokens / max) + "%"; col.appendChild(fill); box.appendChild(col);
    });
    return box;
  }
  function rankTable(title, rows, nameLabel) {
    main.appendChild(el("h2", "sec", title));
    if (!rows.length) { main.appendChild(el("div", "empty", "Nothing in this window.")); return; }
    var t = el("table"), hr = el("tr");
    [[nameLabel], ["Tokens", "r"], ["Input", "r"], ["Output", "r"], ["Cache read", "r"], ["Cache write", "r"], ["Est. cost", "r"]].forEach(function (c) { hr.appendChild(el("th", c[1], c[0])); });
    var th = el("thead"); th.appendChild(hr); t.appendChild(th);
    var tb = el("tbody");
    rows.forEach(function (r) {
      var tr = el("tr");
      tr.appendChild(el("td", "mono", r.name));
      [r.tokens.total, r.tokens.input, r.tokens.output, r.tokens.cacheRead, r.tokens.cacheWrite].forEach(function (v) { tr.appendChild(el("td", "r mono", tok(v))); });
      tr.appendChild(el("td", "r mono", money(r.costUsd, r.partial)));
      tb.appendChild(tr);
    });
    t.appendChild(tb); main.appendChild(t);
  }
  function renderUsage(d, budget) {
    clear(main);
    main.appendChild(el("h1", null, "Tokens and cost (last " + d.window + ")"));
    main.appendChild(el("div", "empty", "All costs are estimates: tokens times a price table last read from the public price page on " + d.pricesAsOf + ". Plans, discounts, batch and regional pricing are not modelled. A model with no price shows \"price unknown\"."));
    var kp = el("div", "kpis");
    kp.appendChild(kpi("Tokens", tok(d.totals.tokens.total), pctDelta(d.totals.tokens.total, d.previous.tokens.total)));
    kp.appendChild(kpi("Est. cost", moneyShort(d.totals.costUsd), "estimate" + (d.totals.partial ? ", excludes models with no price" : "")));
    kp.appendChild(kpi("Cache hit rate", d.cacheHitRate === null ? "-" : d.cacheHitRate + "%", "cache reads / prompt tokens"));
    main.appendChild(kp);
    if (budget) main.appendChild(budgetEl(budget));
    if (d.unknownModels.length) main.appendChild(el("div", "empty", "Price unknown for: " + d.unknownModels.join(", ") + "."));
    main.appendChild(el("h2", "sec", "BURN RATE (tokens per slice of the window)"));
    var holder = el("div", "item"); holder.appendChild(burnChart(d.burn)); main.appendChild(holder);
    main.appendChild(el("h2", "sec", "CONTEXT FILL OF ACTIVE SESSIONS (latest prompt vs model window)"));
    if (!d.contextFill.length) main.appendChild(el("div", "empty", "No active session has usage yet."));
    d.contextFill.forEach(function (f) {
      var r = el("div", "item");
      r.appendChild(el("span", "grow", f.name));
      r.appendChild(el("span", "mono dim", f.model));
      r.appendChild(el("span", "mono", tok(f.promptTokens) + (f.window ? " / " + tok(f.window) + " (" + f.pct + "%)" : " (window unknown)")));
      if (f.window) {
        var bar = el("div", "bar" + (f.pct >= 90 ? " full" : "")), fill = el("div");
        fill.style.width = Math.min(100, f.pct) + "%"; bar.appendChild(fill); r.appendChild(bar);
      }
      main.appendChild(r);
    });
    rankTable("TOP MODELS BY COST", d.byModel, "Model");
    rankTable("TOP SESSIONS BY COST", d.bySession, "Session");
    rankTable("TOP AGENTS BY COST", d.byAgent, "Agent");
    rankTable("PROJECTS", d.byProject, "Project");
  }
  function renderOverviewIfShown() { if (currentTab() === "overview" && overview) renderOverview(overview); }

  // ---- live feed (side panel) ----------------------------------------------
  function renderFeed(d) {
    clear(feedBox);
    var h = el("div", "sidehead"); h.appendChild(el("span", null, "LIVE FEED (tool calls)"));
    h.appendChild(el("span", "mono", d.lines.length + " lines")); feedBox.appendChild(h);
    if (!d.lines.length) feedBox.appendChild(el("div", "dim", "No tool calls in this window."));
    d.lines.slice(0, 60).forEach(function (l) {
      var row = el("div", "feedline mono" + (l.error ? " bad" : ""));
      var time = new Date(l.ts * 1000);
      row.title = time.toLocaleString();
      row.textContent = time.toLocaleTimeString() + "  " + l.agentType + "  " + l.summary + (l.error ? "  [failed]" : "");
      feedBox.appendChild(row);
    });
  }

  // ---- sessions + agent tree -----------------------------------------------
  function renderSessions(data) {
    clear(main);
    main.appendChild(el("h1", null, "Sessions"));
    var rows = data.sessions.filter(function (s) { return !state.session || s.id === state.session; });
    if (!rows.length) { main.appendChild(el("div", "empty", "No sessions found. Headless (claude -p / SDK) sessions are hidden unless you tick Headless.")); return; }
    var t = el("table"), hr = el("tr");
    [["Status"], ["Working directory"], ["Model"], ["Last activity"], ["Subagents", "r"], ["Tool calls", "r"], ["Tokens", "r"]].forEach(function (c) {
      hr.appendChild(el("th", c[1], c[0]));
    });
    var th = el("thead"); th.appendChild(hr); t.appendChild(th);
    var tb = el("tbody");
    rows.forEach(function (s) {
      var tr = el("tr", "row" + (s.id === selected ? " sel" : ""));
      tr.tabIndex = 0;
      var td = el("td"); td.appendChild(badge(s.status)); if (s.headless) td.appendChild(el("span", "badge low", "headless")); tr.appendChild(td);
      var cw = el("td", "mono", s.cwd || s.project); cw.appendChild(copyBtn(s.cwd || s.project, "path")); tr.appendChild(cw);
      tr.appendChild(el("td", "mono dim", s.model || ""));
      var w = el("td"); w.appendChild(when(s.lastActivity)); tr.appendChild(w);
      tr.appendChild(el("td", "r mono", s.subagents));
      tr.appendChild(el("td", "r mono", s.toolCalls));
      tr.appendChild(el("td", "r mono", tok(s.tokens)));
      var open = function () { selected = s.id; openSession(s.id); };
      tr.addEventListener("click", open);
      tr.addEventListener("keydown", function (e) { if (e.key === "Enter") open(); });
      tb.appendChild(tr);
    });
    t.appendChild(tb); main.appendChild(t);
  }
  function nodeEl(n) {
    var box = el("div");
    var card = el("div", "node" + (n.errors && n.errors.length ? " err" : ""));
    var h = el("div", "nh"); h.appendChild(el("span", "mono", n.agentType)); h.appendChild(badge(n.status));
    card.appendChild(h);
    if (n.description) card.appendChild(el("div", "dim", n.description));
    (n.errors || []).forEach(function (e) { card.appendChild(el("div", "errline", "ERR: " + e)); });
    var meta = [n.model, n.toolCalls + " tool calls", n.lastActivity ? ago(n.lastActivity) : ""].filter(Boolean).join(" · ");
    card.appendChild(el("div", "act", (n.lastAction ? "Action: " + n.lastAction : "No action recorded") + (meta ? "  (" + meta + ")" : "")));
    (n.log || []).forEach(function (l) { card.appendChild(el("div", "logline mono" + (l.error ? " bad" : ""), l.summary + (l.error ? "  [failed]" : ""))); });
    box.appendChild(card);
    if (n.children && n.children.length) {
      var kids = el("div", "children");
      n.children.forEach(function (c) { kids.appendChild(nodeEl(c)); });
      box.appendChild(kids);
    }
    return box;
  }
  function openSession(id) {
    if (!state.panel) { state.panel = true; put("ad.panel", "1"); applyControls(); }
    api("sessions/" + encodeURIComponent(id)).then(function (d) {
      clear(detail);
      var h = el("div", "sidehead"); h.appendChild(el("span", null, "AGENT TREE")); h.appendChild(copyBtn(id, "session id")); detail.appendChild(h);
      var p = el("div", "mono", d.cwd || id); p.appendChild(copyBtn(d.cwd || id, "path")); detail.appendChild(p);
      detail.appendChild(nodeEl(d.tree));
    }).catch(function (e) { clear(detail); detail.appendChild(el("div", "empty", "Could not load: " + e.message)); });
  }

  // ---- catalogue, boards, search (unchanged behaviour) ----------------------
  function renderAgents(data) {
    clear(main);
    main.appendChild(el("h1", null, "Agent catalogue (" + data.agents.length + ")"));
    if (!data.agents.length) main.appendChild(el("div", "empty", "No agent files found."));
    data.agents.forEach(function (a) {
      var c = el("div", "card");
      var h = el("h3", "mono", a.name); c.appendChild(h);
      c.appendChild(el("div", "dim", a.description));
      c.appendChild(el("div", "act", [a.source, a.model, a.tools.length ? "tools: " + a.tools.join(", ") : ""].filter(Boolean).join(" · ")));
      main.appendChild(c);
    });
  }
  // Minimal markdown: headings, bullets, fenced code, pipe tables, paragraphs. Text nodes only.
  function renderMarkdown(text) {
    var root = el("div", "md"), lines = text.split("\n"), i = 0, para = [];
    function flush() { if (para.length) { root.appendChild(el("p", null, para.join(" "))); para = []; } }
    while (i < lines.length) {
      var l = lines[i], m;
      if (/^```/.test(l)) {
        flush(); var code = []; i++;
        while (i < lines.length && !/^```/.test(lines[i])) { code.push(lines[i]); i++; }
        root.appendChild(el("pre", null, code.join("\n"))); i++; continue;
      }
      if ((m = /^(#{1,4})\s+(.*)$/.exec(l))) { flush(); root.appendChild(el("h" + (m[1].length + 1), null, m[2])); i++; continue; }
      if (/^\s*[-*]\s+/.test(l)) {
        flush(); var ul = el("ul");
        while (i < lines.length && /^\s*[-*]\s+/.test(lines[i])) { ul.appendChild(el("li", null, lines[i].replace(/^\s*[-*]\s+/, ""))); i++; }
        root.appendChild(ul); continue;
      }
      if (/^\|.*\|\s*$/.test(l)) {
        flush(); var tbl = el("table");
        while (i < lines.length && /^\|.*\|\s*$/.test(lines[i])) {
          if (!/^\|[\s:|-]+\|\s*$/.test(lines[i])) {
            var tr = el("tr");
            lines[i].replace(/^\||\|\s*$/g, "").split("|").forEach(function (c) { tr.appendChild(el("td", null, c.trim())); });
            tbl.appendChild(tr);
          }
          i++;
        }
        root.appendChild(tbl); continue;
      }
      if (!l.trim()) flush(); else para.push(l.trim());
      i++;
    }
    flush();
    return root;
  }
  function renderBoards() {
    loading();
    api("boards").then(function (d) {
      clear(main); main.appendChild(el("h1", null, "Boards"));
      if (!d.boards.length) { main.appendChild(el("div", "empty", "No boards configured. List markdown files under \"boards\" in the config file.")); return; }
      d.boards.forEach(function (b) {
        api("boards/" + b.id).then(function (full) {
          var sec = el("section"); sec.appendChild(el("h3", "card", full.title));
          sec.appendChild(renderMarkdown(full.text)); main.appendChild(sec);
        }).catch(function () {});
      });
    }).catch(fail);
  }
  function renderSearch(q) {
    clear(main); main.appendChild(el("h1", null, "Search results"));
    if (!q || q.length < 2) { main.appendChild(el("div", "empty", "Type at least two characters.")); return; }
    api("search?q=" + encodeURIComponent(q)).then(function (d) {
      if (!d.results.length) main.appendChild(el("div", "empty", "No matches."));
      d.results.forEach(function (r) {
        var c = el("div", "card"); c.appendChild(el("h3", null, r.kind + ": " + r.title));
        c.appendChild(el("div", "dim", r.snippet));
        if (r.kind === "session") { c.className += " row"; c.tabIndex = 0; c.addEventListener("click", function () { selected = r.ref; openSession(r.ref); }); }
        main.appendChild(c);
      });
    }).catch(fail);
  }


  // ---- agent graph ------------------------------------------------------------
  var graphKinds = { observed: true, declared: true };
  var graphApi = null;
  function showNode(n, edges) {
    clear(detail);
    if (!n) return;
    if (!state.panel) { state.panel = true; put("ad.panel", "1"); applyControls(); }
    var h = el("div", "sidehead"); h.appendChild(el("span", null, "AGENT")); h.appendChild(copyBtn(n.id, "agent name")); detail.appendChild(h);
    detail.appendChild(el("div", "mono", n.id));
    detail.appendChild(el("div", "dim", n.group + (n.source ? " / " + n.source : "") + (n.known ? "" : " / not in your catalogue")));
    if (n.description) detail.appendChild(el("div", null, n.description));
    detail.appendChild(el("div", "act", n.runs + " runs (" + n.running + " running), " + n.toolCalls + " tool calls, " + n.errors + " failed"));
    var out = edges.filter(function (e) { return e.from === n.id; }), inn = edges.filter(function (e) { return e.to === n.id; });
    [["HANDS WORK TO", out, "to"], ["RECEIVES WORK FROM", inn, "from"]].forEach(function (g) {
      detail.appendChild(el("div", "sidehead", g[0]));
      if (!g[1].length) detail.appendChild(el("div", "dim", "none"));
      g[1].forEach(function (e) { detail.appendChild(el("div", "mono", e[g[2]] + "  (" + e.kind + (e.count ? ", " + e.count + " runs" : "") + ")")); });
    });
  }
  function loadGraph() {
    loading();
    api("graph?" + qs()).then(function (d) {
      clear(main);
      main.appendChild(el("h1", null, "Agent graph (last " + d.window + ")"));
      if (d.nodes.length <= 1 && !d.edges.length) main.appendChild(el("div", "empty", "No agent runs or declared links yet in this window."));
      var box = el("div", "gbox"); main.appendChild(box);
      var gopts = { kinds: graphKinds, onKinds: function (k) { graphKinds = k; }, onSelect: showNode,
                    pins: (d.layout && d.layout.pins) || {}, hidden: (d.layout && d.layout.hidden) || [] };
      if (HOOKS.graph) HOOKS.graph(main, box, d, gopts);
      graphApi = AgentGraph.render(box, d, gopts);
    }).catch(fail);
  }

  // ---- messages ---------------------------------------------------------------
  var msgKind = "", msgAgent = "";
  function loadMessages() {
    var q = qs() + "&limit=200" + (msgKind ? "&kind=" + encodeURIComponent(msgKind) : "") + (msgAgent ? "&agent=" + encodeURIComponent(msgAgent) : "");
    return api("messages?" + q).then(function (d) {
      clear(main);
      main.appendChild(el("h1", null, "Messages (last " + d.window + ")"));
      var f = el("div", "filters");
      [["", "All"], ["dispatch", "Dispatch"], ["result", "Result"], ["message", "Message"]].forEach(function (k) {
        var b = el("button", null, k[1]); b.type = "button"; b.setAttribute("aria-pressed", msgKind === k[0] ? "true" : "false");
        b.addEventListener("click", function () { msgKind = k[0]; loadMessages().catch(fail); }); f.appendChild(b);
      });
      var sel = el("select"); sel.setAttribute("aria-label", "Filter by agent");
      var all = el("option", null, "All agents"); all.value = ""; sel.appendChild(all);
      d.agents.concat(msgAgent && d.agents.indexOf(msgAgent) < 0 ? [msgAgent] : []).forEach(function (a) { var o = el("option", null, a); o.value = a; sel.appendChild(o); });
      sel.value = msgAgent;
      sel.addEventListener("change", function () { msgAgent = sel.value; loadMessages().catch(fail); });
      f.appendChild(sel); main.appendChild(f);
      if (!d.messages.length) { main.appendChild(el("div", "empty", "No messages in this window. Dispatch prompts, agent results and agent-to-agent messages appear here.")); return; }
      d.messages.forEach(function (m) {
        var r = el("div", "msg");
        r.appendChild(el("span", "badge " + (m.kind === "result" ? (m.status && m.status !== "completed" ? "error" : "done") : m.kind === "dispatch" ? "running" : "idle"), m.kind));
        r.appendChild(el("span", "mono", (m.from || "?") + " -> " + (m.to || "?")));
        r.appendChild(el("span", "txt dim", m.text));
        r.appendChild(when(m.ts));
        var o = el("button", null, "Open"); o.type = "button"; o.addEventListener("click", function () { selected = m.sessionId; openSession(m.sessionId); });
        r.appendChild(o); main.appendChild(r);
      });
    });
  }

  // ---- insights + routing -------------------------------------------------------
  function loadInsights() {
    return api("insights?" + qs()).then(function (d) {
      clear(main);
      main.appendChild(el("h1", null, "Insights (last " + d.window + ")"));
      main.appendChild(el("h2", "sec", "PER AGENT"));
      if (!d.agents.length) main.appendChild(el("div", "empty", "No runs in this window."));
      else {
        var t = el("table"), hr = el("tr");
        [["Agent"], ["Runs", "r"], ["Median", "r"], ["Longest", "r"], ["Tool calls", "r"], ["Failed", "r"], ["Error rate", "r"], ["Top tools"]].forEach(function (c) { hr.appendChild(el("th", c[1], c[0])); });
        var th = el("thead"); th.appendChild(hr); t.appendChild(th); var tb = el("tbody");
        d.agents.forEach(function (a) {
          var tr = el("tr");
          tr.appendChild(el("td", "mono", a.agent)); tr.appendChild(el("td", "r mono", a.runs));
          tr.appendChild(el("td", "r mono", dur(a.medianDuration))); tr.appendChild(el("td", "r mono", dur(a.maxDuration)));
          tr.appendChild(el("td", "r mono", a.toolCalls)); tr.appendChild(el("td", "r mono", a.errors));
          tr.appendChild(el("td", "r mono", a.errorRate === null ? "-" : a.errorRate + "%"));
          tr.appendChild(el("td", "mono dim", a.topTools.map(function (x) { return x.tool + " " + x.count; }).join(", ")));
          tb.appendChild(tr);
        });
        t.appendChild(tb); main.appendChild(t);
      }
      main.appendChild(el("h2", "sec", "AGENTS NOT USED IN THIS WINDOW"));
      if (!d.unused.length) main.appendChild(el("div", "empty", "Every agent you have ran at least once."));
      else { var u = el("div", "item"); u.appendChild(el("span", "mono grow", d.unused.join("   "))); main.appendChild(u); }
      main.appendChild(el("h2", "sec", "ROUTING CHECKS"));
      if (!d.routingConfigured) main.appendChild(el("div", "empty", "No routing file configured, so route checks are skipped. Add one under \"routing_files\" in the config. Description-overlap checks still run."));
      if (!d.checks.length) main.appendChild(el("div", "empty", "No findings."));
      d.checks.forEach(function (c) {
        var r = el("div", "item");
        r.appendChild(el("span", "badge " + (c.severity === "high" ? "error" : c.severity === "medium" ? "idle" : "done"), c.kind.replace("_", " ")));
        r.appendChild(el("span", "grow", c.text)); main.appendChild(r);
      });
    });
  }
  function loadRouting() {
    loading();
    api("routing").then(function (d) {
      clear(main);
      main.appendChild(el("h1", null, "Routing (read-only)"));
      if (!d.configured) { main.appendChild(el("div", "empty", "No routing file configured. Add CLAUDE.md-style files under \"routing_files\" in the config; tables and list lines that name agents in backticks are shown here.")); return; }
      d.files.forEach(function (f) { main.appendChild(el("div", "item", f.file + (f.ok ? ": " + f.routes + " routes found" : ": could not be read"))); });
      if (!d.routes.length) { main.appendChild(el("div", "empty", "No routes found in the listed files.")); return; }
      var t = el("table"), hr = el("tr");
      [["Work"], ["Agent"], ["Check"], ["Source"]].forEach(function (c) { hr.appendChild(el("th", null, c[0])); });
      var th = el("thead"); th.appendChild(hr); t.appendChild(th); var tb = el("tbody");
      d.routes.forEach(function (r) {
        var tr = el("tr");
        tr.appendChild(el("td", null, r.work));
        var ag = el("td", "mono"); r.agents.forEach(function (a) { ag.appendChild(el("div", null, a.name)); }); tr.appendChild(ag);
        var ck = el("td"); ck.appendChild(el("span", "chip " + (r.ok ? "ok" : "bad"), r.ok ? "OK" : "unknown agent")); tr.appendChild(ck);
        tr.appendChild(el("td", "mono dim", r.file + ":" + r.line));
        tb.appendChild(tr);
      });
      t.appendChild(tb); main.appendChild(t);
      if (HOOKS.routing) HOOKS.routing(main, d, t);
    }).catch(fail);
  }
  var LIVE_VIEWS = { messages: loadMessages, insights: loadInsights };

  // ---- command palette (Ctrl/Cmd-K or /) ------------------------------------------
  var paletteData = null, paletteAt = 0;
  var VIEWS = [["overview", "Overview"], ["sessions", "Sessions"], ["graph", "Agent graph"], ["messages", "Messages"], ["insights", "Insights"],
               ["routing", "Routing"], ["usage", "Tokens and cost"], ["agents", "Agent catalogue"], ["boards", "Boards"]];
  function paletteItems() {
    var out = VIEWS.map(function (v) { return { kind: "view", text: v[1], go: function () { location.hash = "#" + v[0]; } }; });
    [["system", "Theme: follow the system"], ["dark", "Theme: dark"], ["light", "Theme: light"]].forEach(function (t) {
      out.push({ kind: "command", text: t[1], go: function () { state.theme = t[0]; put("ad.theme", t[0]); applyTheme(); } });
    });
    out.push({ kind: "command", text: "About agentdeck and Dhruvanta Systems", go: openAbout });
    out.push({ kind: "command", text: "Show or hide the side panel", go: function () { document.getElementById("panelbtn").click(); } });
    out.push({ kind: "command", text: "Pause or resume live refresh", go: function () { document.getElementById("livebtn").click(); } });
    var d = paletteData || {};
    (d.agents || []).forEach(function (a) { out.push({ kind: "agent", text: a.name + "  " + a.description, go: function () { location.hash = "#agents"; } }); });
    (d.sessions || []).forEach(function (s) { out.push({ kind: "session", text: (s.cwd || s.project) + "  " + (s.title || ""), go: function () { selected = s.id; openSession(s.id); } }); });
    ((d.overview && d.overview.recentRuns) || []).forEach(function (r) { out.push({ kind: "run", text: r.agentType + "  " + r.description, go: function () { selected = r.sessionId; openSession(r.sessionId); } }); });
    ((d.messages && d.messages.messages) || []).forEach(function (m) { out.push({ kind: "message", text: (m.from || "?") + " -> " + (m.to || "?") + "  " + m.text, go: function () { location.hash = "#messages"; } }); });
    ((d.feed && d.feed.lines) || []).forEach(function (l) { out.push({ kind: "tool call", text: l.agentType + "  " + l.summary, go: function () { selected = l.sessionId; openSession(l.sessionId); } }); });
    return out;
  }
  function openPalette() {
    openDialog(function (dlg) {
      var input = el("input", "pal-input"); input.type = "text"; input.placeholder = "Jump to a view, agent, session, run, message or tool call, or run a command"; input.setAttribute("aria-label", "Command palette");
      var list = el("div"); dlg.appendChild(input); dlg.appendChild(list);
      var shown = [];
      function draw() {
        clear(list);
        var q = input.value.trim().toLowerCase();
        shown = paletteItems().filter(function (it) { return !q || it.text.toLowerCase().indexOf(q) >= 0 || it.kind.indexOf(q) >= 0; }).slice(0, 30);
        if (!shown.length) list.appendChild(el("div", "empty", "No match."));
        shown.forEach(function (it) {
          var b = el("button", "pal-item"); b.type = "button"; b.appendChild(el("span", "pal-kind", it.kind)); b.appendChild(el("span", "grow mono", it.text.slice(0, 160)));
          b.addEventListener("click", function () { closeDialog(); it.go(); });
          b.addEventListener("keydown", function (e) {
            if (e.key === "ArrowDown" && b.nextSibling) { e.preventDefault(); b.nextSibling.focus(); }
            else if (e.key === "ArrowUp") { e.preventDefault(); (b.previousSibling || input).focus(); }
          });
          list.appendChild(b);
        });
      }
      input.addEventListener("input", draw);
      input.addEventListener("keydown", function (e) {
        if (e.key === "ArrowDown" && list.firstChild && list.firstChild.focus) { e.preventDefault(); list.firstChild.focus(); }
        else if (e.key === "Enter" && shown.length) { e.preventDefault(); closeDialog(); shown[0].go(); }
      });
      draw();
      if (!paletteData || Date.now() - paletteAt > 15000) {
        Promise.all([api("agents"), api("sessions?limit=30&headless=" + (state.headless ? "1" : "0")), api("overview?" + qs()),
                     api("messages?" + qs() + "&limit=50"), api("feed?" + qs() + "&limit=60")]).then(function (r) {
          paletteData = { agents: r[0].agents, sessions: r[1].sessions, overview: r[2], messages: r[3], feed: r[4] }; paletteAt = Date.now(); draw();
        }).catch(function () {});
      }
    }, "input");
  }

  // ---- status, routing, refresh --------------------------------------------
  function refreshStatus() {
    api("status").then(function (s) {
      var g = document.getElementById("gauge");
      g.hidden = !s.gauge.enabled;
      if (s.gauge.enabled) {
        document.getElementById("gauge-text").textContent = s.gauge.live + " / " + s.gauge.cap;
        var pct = Math.min(100, Math.round(100 * s.gauge.live / s.gauge.cap));
        document.getElementById("gauge-fill").style.width = pct + "%";
        g.querySelector(".bar").className = "bar" + (s.gauge.live >= s.gauge.cap ? " full" : "");
      }
      var p = document.getElementById("procs"); clear(p);
      p.appendChild(el("div", null, s.procsSupported ? "claude processes: " + s.processes.length : "process stats unavailable here"));
      s.processes.slice(0, 8).forEach(function (x) {
        p.appendChild(el("div", "mono", x.pid + "  " + (x.cpuPercent === null ? "-" : x.cpuPercent + "%") + "  " + Math.round(x.rssBytes / 1048576) + " MB"));
      });
    }).catch(function () {});
  }
  function currentTab() { return (location.hash || "#overview").slice(1); }
  function refresh(showLoading) {
    if (busy) return;
    busy = true;
    var tab = currentTab();
    if (showLoading && tab === "overview") loading();
    var reroute = false;
    Promise.all([api("overview?" + qs()), api("feed?" + qs() + "&limit=100")]).then(function (r) {
      overview = r[0]; lastOk = Date.now();
      if (wasIndexing) { wasIndexing = false; reroute = true; loadSessionOptions(); }
      updateBell(); renderFeed(r[1]);
      if (tab === "overview") renderOverview(overview);
      else if (tab === "usage") return api("usage?" + qs()).then(function (u) { renderUsage(u, overview.budget); });
      else if (LIVE_VIEWS[tab]) return LIVE_VIEWS[tab]();
      else if (tab === "sessions") return api("sessions?headless=" + (state.headless ? "1" : "0")).then(renderSessions);
    }).catch(function (e) {
      if (e.indexing) { if (!EXTRA_VIEWS[tab] && tab !== "boards") fail(e); }
      else if (currentTab() === "overview") fail(e);
    }).then(function () { busy = false; tickAge(); if (reroute) route(); });
    refreshStatus();
  }
  function route() {
    if (HOOKS.afterRoute) HOOKS.afterRoute();
    var tab = currentTab();
    Array.prototype.forEach.call(document.querySelectorAll("#nav a"), function (a) {
      a.className = a.getAttribute("data-tab") === tab ? "active" : "";
    });
    if (tab === "agents") { loading(); api("agents").then(renderAgents).catch(fail); }
    else if (tab === "usage") { loading(); Promise.all([api("usage?" + qs()), api("overview?" + qs())]).then(function (r) { overview = r[1]; renderUsage(r[0], r[1].budget); }).catch(fail); }
    else if (EXTRA_VIEWS[tab]) EXTRA_VIEWS[tab]();
    else if (tab === "graph") loadGraph();
    else if (tab === "routing") loadRouting();
    else if (LIVE_VIEWS[tab]) { loading(); LIVE_VIEWS[tab]().catch(fail); }
    else if (tab === "boards") renderBoards();
    else if (tab === "search") renderSearch(document.getElementById("q").value.trim());
    else if (tab === "sessions") { loading(); api("sessions?headless=" + (state.headless ? "1" : "0")).then(renderSessions).catch(fail); }
    else { if (overview) renderOverview(overview); else loading(); refresh(false); }
  }
  document.getElementById("searchform").addEventListener("submit", function (e) {
    e.preventDefault(); if (location.hash === "#search") route(); else location.hash = "#search";
  });
  document.addEventListener("keydown", function (e) {
    var tag = (e.target && e.target.tagName) || "";
    var typing = tag === "INPUT" || tag === "SELECT" || tag === "TEXTAREA";
    if ((e.key === "k" || e.key === "K") && (e.ctrlKey || e.metaKey)) { e.preventDefault(); openPalette(); }
    else if (e.key === "/" && !typing && document.getElementById("overlay").hidden) { e.preventDefault(); openPalette(); }
  });
  window.addEventListener("hashchange", function () { takeCode(); route(); });
  window.AD = {
    el: el, clear: clear, api: api, toast: toast, when: when, badge: badge, copyBtn: copyBtn, loading: loading, fail: fail,
    openDialog: openDialog, closeDialog: closeDialog, main: main, detail: detail, qs: qs, state: state,
    token: function () { return editToken; }, views: EXTRA_VIEWS, hooks: HOOKS, route: function () { route(); },
    graph: function () { return graphApi; }, showNode: showNode, refreshNav: function () {}
  };
  applyControls(); loadSessionOptions(); route();
  setInterval(function () { if (state.live) refresh(false); }, REFRESH_MS);
  setInterval(tickAge, 1000);
})();
