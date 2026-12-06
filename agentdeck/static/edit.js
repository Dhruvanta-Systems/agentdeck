"use strict";
// Editing UI. Every write is: build a change -> server previews it as a diff -> you read it ->
// "Save exactly this" applies that reviewed change. No path is ever sent; the token goes in a header.
(function () {
  var AD = window.AD, el = AD.el, clear = AD.clear;
  var caps = null;
  var GROUPS = ["main", "sub-orchestrator", "review", "specialist", "bridge", "plugin", "builtin"];

  function enabled() { return !!(AD.token() && caps && caps.enabled); }
  function post(action, body) {
    return fetch("/api/edit/" + action, {
      method: "POST", cache: "no-store",
      headers: { "Content-Type": "application/json", "X-AgentDeck-Token": AD.token() || "" },
      body: JSON.stringify(body || {})
    }).then(function (r) {
      return r.json().then(function (j) {
        if (!r.ok) { var e = new Error(j.error || ("HTTP " + r.status)); e.status = r.status; e.info = j; throw e; }
        return j;
      });
    });
  }
  function note(text, cls) { return el("div", "banner " + (cls || ""), text); }
  function gate(container) {
    if (!AD.token()) {
      container.appendChild(note("This page is read-only. To edit, open the one-time address agentdeck printed when it started (it ends in #code=...). It works once; the session token it gives stays in this tab only and is never sent in a URL.", "warn"));
      return false;
    }
    if (!caps || !caps.enabled) { container.appendChild(note("Editing is switched off on this server (--read-only).", "warn")); return false; }
    return true;
  }
  function stateChip() {
    var c = document.getElementById("editstate");
    if (!c) return;
    c.textContent = !AD.token() ? "read-only page" : (caps && caps.enabled ? "editing enabled" : "editing off");
    c.className = "chip " + (enabled() ? "ok" : "");
  }

  // ---- the review dialog -------------------------------------------------------------
  function review(op, after) {
    return post("preview", { op: op }).then(function (r) { showReview(r, after); }).catch(function (e) {
      if (e.status === 409 && e.info && e.info.reload) showConflict(e, op, after);
      else AD.toast(e.message);
    });
  }
  function showConflict(e, op, after) {
    AD.openDialog(function (dlg) {
      var h = el("div", "dlghead"); h.appendChild(el("span", null, "The file changed on disk")); dlg.appendChild(h);
      dlg.appendChild(note(e.message + ". Your edit was not saved. Reload to start again from the current file, or look at what is on disk now.", "warn"));
      var pre = el("pre", "dpre", e.info.content === undefined ? "" : e.info.content);
      pre.hidden = true;
      var row = el("div", "item");
      var rl = el("button", null, "Reload"); rl.type = "button"; rl.addEventListener("click", function () { AD.closeDialog(); AD.route(); });
      var cmp = el("button", null, "Compare (show the file on disk)"); cmp.type = "button"; cmp.addEventListener("click", function () { pre.hidden = !pre.hidden; });
      var bk = el("button", null, "Back to editing"); bk.type = "button"; bk.addEventListener("click", AD.closeDialog);
      row.appendChild(rl); row.appendChild(cmp); row.appendChild(bk); dlg.appendChild(row); dlg.appendChild(pre);
    });
  }
  function showReview(r, after) {
    AD.openDialog(function (dlg) {
      var h = el("div", "dlghead"); h.appendChild(el("span", null, "Review changes: " + r.label)); dlg.appendChild(h);
      dlg.appendChild(el("div", "item", r.summary));
      if (r.git && r.git.inRepo) dlg.appendChild(note("This file is inside a git repository (" + r.git.repo + ")" + (r.git.mayHaveUncommitted ? " and may have uncommitted changes" : "") + ". agentdeck never runs git: check it yourself.", "warn"));
      dlg.appendChild(note("This file steers your agents. The old file is backed up before it is replaced.", ""));
      if (r.noChange) dlg.appendChild(el("div", "empty", "Nothing changed."));
      else {
        dlg.appendChild(el("div", "item", r.added + " lines added, " + r.removed + " removed" + (r.truncated ? " (diff truncated)" : "")));
        var box = el("div", "diff");
        r.diff.forEach(function (l) {
          var cls = l.indexOf("+++") === 0 || l.indexOf("---") === 0 ? "dhead" : l.charAt(0) === "+" ? "add" : l.charAt(0) === "-" ? "del" : l.charAt(0) === "@" ? "hunk" : "";
          box.appendChild(el("div", "dline " + cls, l === "" ? " " : l));
        });
        dlg.appendChild(box);
      }
      var row = el("div", "item");
      var save = el("button", "primary", r.noChange ? "Close" : "Save exactly this"); save.type = "button";
      save.addEventListener("click", function () {
        if (r.noChange) { AD.closeDialog(); return; }
        save.disabled = true;
        post("apply", { review: r.review }).then(function (res) {
          AD.closeDialog(); AD.toast(res.trashed ? "Moved to the trash (backup kept)" : "Saved" + (res.backup ? " (old file backed up)" : ""));
          if (after) after(res); else AD.route();
        }).catch(function (e) {
          save.disabled = false;
          if (e.status === 409 && e.info && e.info.reload) { AD.closeDialog(); showConflict(e); } else AD.toast(e.message);
        });
      });
      var back = el("button", null, "Back to editing"); back.type = "button"; back.addEventListener("click", AD.closeDialog);
      row.appendChild(save); row.appendChild(back); dlg.appendChild(row);
    });
  }

  // ---- edit view: list, new agent, edit form ---------------------------------------------
  function fmtTime(ts) { return ts ? new Date(ts * 1000).toLocaleString() : ""; }
  function renderList() {
    var main = AD.main;
    clear(main); clear(AD.detail);
    main.appendChild(el("h1", null, "Edit agents"));
    if (!gate(main)) return;
    main.appendChild(note("Changes are shown as a diff first, the old file is copied to a backup folder, and deleting only moves a file to the trash.", ""));
    post("targets").then(function (t) {
      main.appendChild(el("h2", "sec", "NEW AGENT FROM A TEMPLATE"));
      var f = el("div", "filters");
      var tpl = el("select"); tpl.setAttribute("aria-label", "Template");
      t.templates.forEach(function (x) { var o = el("option", null, x.title); o.value = x.id; tpl.appendChild(o); });
      var nm = el("input"); nm.type = "text"; nm.placeholder = "new-agent-name"; nm.setAttribute("aria-label", "Agent name"); nm.maxLength = 64;
      var sc = el("select"); sc.setAttribute("aria-label", "Where");
      var u = el("option", null, "my user agents"); u.value = "user"; sc.appendChild(u);
      t.projects.forEach(function (p, i) { var o = el("option", null, "project " + (i + 1) + " (" + p.scope.slice(8, 14) + ")"); o.value = p.scope; sc.appendChild(o); });
      var go = el("button", "primary", "Review new agent"); go.type = "button";
      go.addEventListener("click", function () { review({ op: "create", template: tpl.value, target: { kind: "agent", scope: sc.value, name: nm.value } }, function () { AD.route(); }); });
      f.appendChild(tpl); f.appendChild(nm); f.appendChild(sc); f.appendChild(go);
      var tr = el("a", null, "Trash and backups"); tr.href = "#trash"; tr.className = "dim"; f.appendChild(tr);
      main.appendChild(f);
      main.appendChild(el("h2", "sec", "AGENTS"));
      var tb = el("table"), hr = el("tr");
      ["Agent", "Source", "Description", ""].forEach(function (c) { hr.appendChild(el("th", null, c)); });
      var th = el("thead"); th.appendChild(hr); tb.appendChild(th); var body = el("tbody");
      t.agents.forEach(function (a) {
        var r = el("tr"); r.appendChild(el("td", "mono", a.name)); r.appendChild(el("td", "dim", a.source));
        r.appendChild(el("td", "dim", a.description.slice(0, 120)));
        var act = el("td");
        if (a.editable) {
          var eb = el("button", null, "Edit"); eb.type = "button";
          eb.addEventListener("click", function () { openEditor({ kind: "agent", scope: a.scope, name: a.file }, a.name); });
          act.appendChild(eb);
        }
        var cp = el("button", null, a.editable ? "Duplicate" : "Copy to my agents"); cp.type = "button";
        cp.addEventListener("click", function () { duplicate(a); });
        act.appendChild(cp); r.appendChild(act); body.appendChild(r);
      });
      tb.appendChild(body); main.appendChild(tb);
    }).catch(function (e) { main.appendChild(note(e.message, "warn")); });
  }
  function duplicate(a) {
    AD.openDialog(function (dlg) {
      var h = el("div", "dlghead"); h.appendChild(el("span", null, "Copy " + a.name + " to your user agents")); dlg.appendChild(h);
      var nm = el("input", "pal-input"); nm.type = "text"; nm.maxLength = 64; nm.value = a.name.split(":").pop(); nm.setAttribute("aria-label", "New agent name");
      dlg.appendChild(nm);
      var row = el("div", "item"), go = el("button", "primary", "Review copy"); go.type = "button";
      go.addEventListener("click", function () {
        AD.closeDialog();
        review({ op: "duplicate", source: { name: a.name, source: a.source, scope: a.scope }, newName: nm.value }, function () { AD.route(); });
      });
      var cx = el("button", null, "Cancel"); cx.type = "button"; cx.addEventListener("click", AD.closeDialog);
      row.appendChild(go); row.appendChild(cx); dlg.appendChild(row);
    }, "input");
  }
  function openEditor(target, title) {
    var main = AD.main;
    clear(main); clear(AD.detail); main.appendChild(el("h1", null, "Edit agent: " + title));
    post("load", { target: target }).then(function (d) {
      if (!d.fields || !d.fields.hasFrontmatter) { main.appendChild(note("This file has no frontmatter; edit it in an editor.", "warn")); return; }
      var f = d.fields, form = el("div", "form");
      if (d.git && d.git.inRepo) form.appendChild(note("Inside a git repository (" + d.git.repo + ")" + (d.git.mayHaveUncommitted ? ": this file may have uncommitted changes" : "") + ". agentdeck never runs git.", "warn"));
      form.appendChild(note("This file steers your agents. Changes are reviewed first and the old file is backed up.", ""));
      function field(label, node) { var w = el("label", "field"); w.appendChild(el("span", "dim", label)); w.appendChild(node); form.appendChild(w); return node; }
      var name = el("input"); name.type = "text"; name.value = f.name; name.readOnly = true; field("Name (fixed)", name);
      var desc = el("textarea"); desc.rows = 3; desc.maxLength = 1500; desc.value = f.description; field("Description", desc);
      var model = el("input"); model.type = "text"; model.maxLength = 80; model.value = f.model; field("Model", model);
      var tools = f.tools.slice(), chips = el("div", "chips");
      function drawChips() {
        clear(chips);
        tools.forEach(function (t, i) {
          var c = el("span", "chip", t + " "), x = el("button", "copy", "remove"); x.type = "button";
          x.addEventListener("click", function () { tools.splice(i, 1); drawChips(); }); c.appendChild(x); chips.appendChild(c);
        });
      }
      drawChips();
      var addRow = el("div", "filters"), addIn = el("input"); addIn.type = "text"; addIn.placeholder = "tool name"; addIn.maxLength = 100;
      var addBtn = el("button", null, "Add tool"); addBtn.type = "button";
      addBtn.addEventListener("click", function () { var v = addIn.value.trim(); if (v && tools.indexOf(v) < 0) { tools.push(v); drawChips(); } addIn.value = ""; });
      addRow.appendChild(addIn); addRow.appendChild(addBtn);
      var tw = el("div", "field"); tw.appendChild(el("span", "dim", "Tools")); tw.appendChild(chips); tw.appendChild(addRow); form.appendChild(tw);
      var body = el("textarea", "mono bodyarea"); body.rows = 18; body.value = f.body; field("Body (markdown)", body);
      var row = el("div", "filters");
      var rv = el("button", "primary", "Review changes"); rv.type = "button";
      rv.addEventListener("click", function () {
        var ch = {};
        if (desc.value !== f.description) ch.description = desc.value;
        if (model.value !== f.model) ch.model = model.value;
        if (tools.join("\u0000") !== f.tools.join("\u0000")) ch.tools = tools;
        if (body.value !== f.body) ch.body = body.value;
        if (!Object.keys(ch).length) { AD.toast("No changes to review"); return; }
        review({ op: "edit", target: target, baseHash: d.hash, changes: ch }, function () { AD.route(); });
      });
      var dup = el("button", null, "Duplicate"); dup.type = "button"; dup.addEventListener("click", function () { duplicate({ name: f.name, source: target.scope === "user" ? "user" : "project", scope: target.scope }); });
      var del = el("button", null, "Move to trash"); del.type = "button";
      del.addEventListener("click", function () { review({ op: "delete", target: target, baseHash: d.hash }, function () { location.hash = "#trash"; }); });
      var cx = el("button", null, "Cancel"); cx.type = "button"; cx.addEventListener("click", function () { AD.route(); });
      [rv, dup, del, cx].forEach(function (b) { row.appendChild(b); });
      form.appendChild(row); main.appendChild(form);
    }).catch(function (e) { main.appendChild(note(e.message, "warn")); });
  }

  // ---- trash and backups ---------------------------------------------------------------------
  function renderTrash() {
    var main = AD.main;
    clear(main); clear(AD.detail); main.appendChild(el("h1", null, "Trash and backups"));
    if (!gate(main)) return;
    post("targets").then(function (t) {
      main.appendChild(el("h2", "sec", "DELETED AGENT FILES"));
      if (!t.trash.length) main.appendChild(el("div", "empty", "The trash is empty."));
      else {
        var tb = el("table"), hr = el("tr");
        ["Name", "Scope", "Deleted", "Size", ""].forEach(function (c) { hr.appendChild(el("th", null, c)); });
        var th = el("thead"); th.appendChild(hr); tb.appendChild(th); var body = el("tbody");
        t.trash.forEach(function (x) {
          var r = el("tr"); r.appendChild(el("td", "mono", x.name)); r.appendChild(el("td", "dim", x.scope.slice(0, 14)));
          r.appendChild(el("td", "dim", fmtTime(x.deleted))); r.appendChild(el("td", "mono", x.size + " B"));
          var act = el("td"), rb = el("button", null, "Restore"); rb.type = "button"; rb.disabled = !!x.taken;
          rb.addEventListener("click", function () { review({ op: "restore", trashId: x.id }, function () { AD.route(); }); });
          act.appendChild(rb); if (x.taken) act.appendChild(el("span", "errline", " path is now taken"));
          r.appendChild(act); body.appendChild(r);
        });
        tb.appendChild(body); main.appendChild(tb);
      }
      main.appendChild(el("h2", "sec", "BACKUPS (the file as it was before each save or delete)"));
      if (!t.backups.length) main.appendChild(el("div", "empty", "No backups yet."));
      else {
        var tb2 = el("table"), hr2 = el("tr");
        ["Time (UTC)", "File", "Size"].forEach(function (c) { hr2.appendChild(el("th", null, c)); });
        var th2 = el("thead"); th2.appendChild(hr2); tb2.appendChild(th2); var b2 = el("tbody");
        t.backups.forEach(function (x) { var r = el("tr"); r.appendChild(el("td", "mono", x.time)); r.appendChild(el("td", "mono", x.file)); r.appendChild(el("td", "mono", x.size + " B")); b2.appendChild(r); });
        tb2.appendChild(b2); main.appendChild(tb2);
      }
    }).catch(function (e) { main.appendChild(note(e.message, "warn")); });
  }

  // ---- routing rows (decorates the Routing view) -----------------------------------------------
  AD.hooks.routing = function (main, d, table) {
    if (!enabled()) { main.appendChild(note(AD.token() ? "Editing is switched off." : "Read-only page: open the one-time edit address to edit routing.", "")); return; }
    var rows = table.tBodies[0].rows;
    d.routes.forEach(function (r, i) {
      var td = el("td"), b = el("button", null, "Remove"); b.type = "button";
      b.addEventListener("click", function () {
        post("load", { target: { kind: "routing", index: r.index } }).then(function (f) {
          review({ op: "routing_remove", target: { kind: "routing", index: r.index }, baseHash: f.hash, line: r.line, hash: r.hash }, function () { AD.route(); });
        }).catch(function (e) { AD.toast(e.message); });
      });
      td.appendChild(b); rows[i].appendChild(td);
    });
    table.tHead.rows[0].appendChild(el("th", null, ""));
    main.appendChild(el("h2", "sec", "ADD A ROUTE"));
    var f = el("div", "filters"), file = el("select"); file.setAttribute("aria-label", "Routing file");
    d.files.forEach(function (x, i) { var o = el("option", null, x.file); o.value = String(i); file.appendChild(o); });
    var work = el("input"); work.type = "text"; work.placeholder = "work, in a few words"; work.maxLength = 200; work.setAttribute("aria-label", "Work");
    var agent = el("input"); agent.type = "text"; agent.placeholder = "agent-name"; agent.maxLength = 79; agent.setAttribute("aria-label", "Agent");
    var go = el("button", "primary", "Review new route"); go.type = "button";
    go.addEventListener("click", function () {
      var idx = parseInt(file.value, 10);
      post("load", { target: { kind: "routing", index: idx } }).then(function (fl) {
        review({ op: "routing_add", target: { kind: "routing", index: idx }, baseHash: fl.hash, work: work.value, agent: agent.value }, function () { AD.route(); });
      }).catch(function (e) { AD.toast(e.message); });
    });
    [file, work, agent, go].forEach(function (n) { f.appendChild(n); });
    main.appendChild(f);
  };

  // ---- graph layout and groups (decorates the Agent graph view) -----------------------------------
  AD.hooks.graph = function (main, box, d, gopts) {
    if (!enabled()) return;
    var dirty = false, pins = gopts.pins, hidden = gopts.hidden, groups = JSON.parse(JSON.stringify(d.agentGroups || {}));
    var bar = el("div", "banner"), msg = el("span", null, "Layout has unsaved changes. "), sv = el("button", "primary", "Review and save layout");
    sv.type = "button"; bar.appendChild(msg); bar.appendChild(sv); bar.hidden = true; main.insertBefore(bar, box);
    function mark() { dirty = true; bar.hidden = false; }
    gopts.editable = true;
    gopts.onLayout = function (p, h) { pins = p; hidden = h; mark(); };
    var base = gopts.onSelect;
    gopts.onSelect = function (n, edges) {
      base(n, edges);
      if (!n) return;
      var box2 = el("div", "item");
      var hide = el("button", null, "Hide from graph"); hide.type = "button"; hide.addEventListener("click", function () { var g = AD.graph(); if (g) g.hide(n.id); });
      var un = el("button", null, "Unpin"); un.type = "button"; un.addEventListener("click", function () { var g = AD.graph(); if (g) g.unpin(n.id); });
      var gs = el("select"); gs.setAttribute("aria-label", "Group");
      GROUPS.forEach(function (g) { var o = el("option", null, g); o.value = g; gs.appendChild(o); });
      gs.value = groups[n.id] || n.group;
      gs.addEventListener("change", function () { groups[n.id] = gs.value; mark(); });
      box2.appendChild(hide); box2.appendChild(un); box2.appendChild(gs);
      AD.detail.appendChild(box2);
      AD.detail.appendChild(el("div", "dim", "Drag boxes to pin them. Pins, hidden agents and groups are saved to your agentdeck config."));
    };
    sv.addEventListener("click", function () {
      post("load", { target: { kind: "config" } }).then(function (c) {
        review({ op: "layout", baseHash: c.hash, pins: pins, hidden: hidden, groups: groups }, function () { AD.route(); });
      }).catch(function (e) { AD.toast(e.message); });
    });
  };

  AD.hooks.afterRoute = stateChip;
  AD.views.edit = renderList;
  AD.views.trash = renderTrash;
  AD.api("edit/capabilities").then(function (c) { caps = c; stateChip(); AD.route(); }).catch(function () { caps = { enabled: false }; stateChip(); });
})();
