"use strict";
// Agent graph on an SVG canvas. Every label reaches the DOM through textContent; group names are
// checked against a fixed list before they become a class name; coordinates are numbers.
(function () {
  var NS = "http://www.w3.org/2000/svg";
  var GROUPS = ["main", "sub-orchestrator", "review", "specialist", "bridge", "plugin", "builtin"];
  var BOX_W = 228, BOX_H = 60, COL_GAP = 24, ROW_GAP = 40, PAD = 24, PER_ROW = 5;

  function svg(tag, attrs, text) {
    var n = document.createElementNS(NS, tag);
    Object.keys(attrs || {}).forEach(function (k) { n.setAttribute(k, String(attrs[k])); });
    if (text !== undefined) n.textContent = String(text);
    return n;
  }
  function html(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined) n.textContent = String(text);
    return n;
  }
  function trunc(s, n) { s = String(s); return s.length > n ? s.slice(0, n - 1) + "…" : s; }

  // Layers run top to bottom, one row per group (long groups wrap), each row centred, so the
  // picture is wider than tall like the canvas and boxes stay large when fitted to the screen.
  function layout(nodes) {
    var rows = [], pos = {};
    GROUPS.forEach(function (g) {
      var list = nodes.filter(function (n) { return n.group === g; });
      for (var k = 0; k < list.length; k += PER_ROW) rows.push(list.slice(k, k + PER_ROW));
    });
    var widest = 1;
    rows.forEach(function (r) { widest = Math.max(widest, r.length); });
    var full = widest * (BOX_W + COL_GAP) - COL_GAP;
    rows.forEach(function (r, ri) {
      var rowW = r.length * (BOX_W + COL_GAP) - COL_GAP, x0 = PAD + (full - rowW) / 2;
      r.forEach(function (n, ci) { pos[n.id] = { x: x0 + ci * (BOX_W + COL_GAP), y: PAD + ri * (BOX_H + ROW_GAP), row: ri }; });
    });
    return { pos: pos, w: PAD * 2 + full, h: PAD * 2 + Math.max(1, rows.length) * (BOX_H + ROW_GAP) - ROW_GAP };
  }

  function render(box, data, opts) {
    opts = opts || {};
    while (box.firstChild) box.removeChild(box.firstChild);
    var kinds = opts.kinds || { observed: true, declared: true };
    var focusMode = !!opts.focus;
    var selected = opts.selected || null;
    var hiddenSet = {};
    (opts.hidden || []).forEach(function (h) { hiddenSet[h] = true; });
    var vnodes = data.nodes.filter(function (n) { return !hiddenSet[n.id]; });
    var pins = JSON.parse(JSON.stringify(opts.pins || {}));
    var lay = layout(vnodes);
    Object.keys(pins).forEach(function (id) { if (lay.pos[id]) { lay.pos[id].x = pins[id].x; lay.pos[id].y = pins[id].y; } });
    function bounds() {
      var x0 = 1e9, y0 = 1e9, x1 = -1e9, y1 = -1e9;
      Object.keys(lay.pos).forEach(function (id) {
        var p = lay.pos[id];
        x0 = Math.min(x0, p.x); y0 = Math.min(y0, p.y); x1 = Math.max(x1, p.x + BOX_W); y1 = Math.max(y1, p.y + BOX_H);
      });
      if (x0 > x1) return { x: 0, y: 0, w: 400, h: 200 };
      return { x: x0 - PAD, y: y0 - PAD, w: x1 - x0 + 2 * PAD, h: y1 - y0 + 2 * PAD };
    }
    var view = bounds();
    function emit() { if (opts.onLayout) opts.onLayout(pins, Object.keys(hiddenSet)); }
    function again(over) {
      var o = {}; Object.keys(opts).forEach(function (k) { o[k] = opts[k]; });
      o.pins = pins; o.hidden = Object.keys(hiddenSet); o.kinds = kinds; o.selected = selected; o.focus = focusMode;
      Object.keys(over || {}).forEach(function (k) { o[k] = over[k]; });
      render(box, data, o);
    }

    var bar = html("div", "gbar");
    function chip(label, on, fn) {
      var b = html("button", null, label); b.type = "button"; b.setAttribute("aria-pressed", on ? "true" : "false");
      b.addEventListener("click", function () { fn(b); }); bar.appendChild(b); return b;
    }
    chip("Observed spawns", kinds.observed, function (b) { kinds.observed = !kinds.observed; b.setAttribute("aria-pressed", kinds.observed); draw(); if (opts.onKinds) opts.onKinds(kinds); });
    chip("Declared links", kinds.declared, function (b) { kinds.declared = !kinds.declared; b.setAttribute("aria-pressed", kinds.declared); draw(); if (opts.onKinds) opts.onKinds(kinds); });
    chip("Focus on selection", focusMode, function (b) { focusMode = !focusMode; b.setAttribute("aria-pressed", focusMode); restyle(); });
    var zin = chip("Zoom in", false, function () { zoom(0.8); });
    var zout = chip("Zoom out", false, function () { zoom(1.25); });
    var fitBtn = chip("Fit", false, fit);
    zin.removeAttribute("aria-pressed"); zout.removeAttribute("aria-pressed"); fitBtn.removeAttribute("aria-pressed");
    if (Object.keys(hiddenSet).length) {
      var sh = chip("Show " + Object.keys(hiddenSet).length + " hidden", false, function () { hiddenSet = {}; emit(); again(); });
      sh.removeAttribute("aria-pressed");
    }
    if (opts.editable && Object.keys(pins).length) {
      var rp = chip("Unpin all", false, function () { pins = {}; emit(); again(); });
      rp.removeAttribute("aria-pressed");
    }
    box.appendChild(bar);

    var root = svg("svg", { "class": "gsvg", role: "group", tabindex: 0, "aria-label": "Agent graph. Arrow keys pan, plus and minus zoom, zero fits." });
    var defs = svg("defs");
    ["observed", "declared"].forEach(function (k) {
      var m = svg("marker", { id: "arrow-" + k, viewBox: "0 0 10 10", refX: 9, refY: 5, markerWidth: 7, markerHeight: 7, orient: "auto-start-reverse" });
      m.appendChild(svg("path", { d: "M0,0 L10,5 L0,10 z", "class": "garrow " + k })); defs.appendChild(m);
    });
    root.appendChild(defs);
    var edgeLayer = svg("g"), nodeLayer = svg("g");
    root.appendChild(edgeLayer); root.appendChild(nodeLayer);
    box.appendChild(root);

    var legend = html("div", "glegend");
    GROUPS.forEach(function (g) {
      if (!data.nodes.some(function (n) { return n.group === g; })) return;
      var it = html("span", "gl"); it.appendChild(html("span", "sw g-" + g)); it.appendChild(document.createTextNode(" " + g)); legend.appendChild(it);
    });
    legend.appendChild(html("span", "gl dim", "solid line = observed spawn, dashed = declared link; red outline = errors; green = running"));
    box.appendChild(legend);

    var nodeEls = {}, edgeEls = [], nd = null, moved = false;
    var nodeById = {};
    data.nodes.forEach(function (n) { nodeById[n.id] = n; });

    function setView() { root.setAttribute("viewBox", [view.x, view.y, view.w, view.h].join(" ")); }
    function fit() { view = bounds(); setView(); }
    function zoom(f, cx, cy) {
      var px = cx === undefined ? view.x + view.w / 2 : cx, py = cy === undefined ? view.y + view.h / 2 : cy;
      var nw = Math.max(120, Math.min(bounds().w * 6, view.w * f)), nh = view.h * (nw / view.w);
      view = { x: px - (px - view.x) * (nw / view.w), y: py - (py - view.y) * (nh / view.h), w: nw, h: nh };
      setView();
    }

    function path(a, b) {
      var A = lay.pos[a], B = lay.pos[b];
      if (!A || !B) return null;
      var x1 = A.x + BOX_W / 2, x2 = B.x + BOX_W / 2, y1, y2, c;
      if (B.y > A.y + BOX_H / 2) { y1 = A.y + BOX_H; y2 = B.y; c = Math.max(20, (y2 - y1) / 2); return "M" + x1 + "," + y1 + " C" + x1 + "," + (y1 + c) + " " + x2 + "," + (y2 - c) + " " + x2 + "," + y2; }
      if (B.y < A.y - BOX_H / 2) { y1 = A.y; y2 = B.y + BOX_H; c = Math.max(20, (y1 - y2) / 2); return "M" + x1 + "," + y1 + " C" + x1 + "," + (y1 - c) + " " + x2 + "," + (y2 + c) + " " + x2 + "," + y2; }
      y1 = A.y + BOX_H; y2 = B.y + BOX_H; return "M" + x1 + "," + y1 + " C" + x1 + "," + (y1 + 36) + " " + x2 + "," + (y2 + 36) + " " + x2 + "," + y2;
    }

    function related(id) {
      var s = {}; s[id] = true;
      data.edges.forEach(function (e) { if (kinds[e.kind] && !hiddenSet[e.from] && !hiddenSet[e.to] && (e.from === id || e.to === id)) { s[e.from] = true; s[e.to] = true; } });
      return s;
    }
    var hover = null;
    function restyle() {
      var focus = hover || (focusMode ? selected : null);
      var rel = focus ? related(focus) : null;
      Object.keys(nodeEls).forEach(function (id) {
        var cls = nodeEls[id].base + (id === selected ? " sel" : "") + (rel && !rel[id] ? " faded" : "");
        nodeEls[id].el.setAttribute("class", cls);
      });
      edgeEls.forEach(function (x) {
        var on = !rel || (x.e.from === focus || x.e.to === focus);
        x.el.setAttribute("class", "gedge " + x.e.kind + (on ? "" : " faded"));
      });
    }
    function select(id) {
      selected = id;
      restyle();
      if (opts.onSelect) opts.onSelect(nodeById[id], data.edges.filter(function (e) { return e.from === id || e.to === id; }));
    }

    function draw() {
      while (edgeLayer.firstChild) edgeLayer.removeChild(edgeLayer.firstChild);
      edgeEls = [];
      data.edges.forEach(function (e) {
        if (!kinds[e.kind] || hiddenSet[e.from] || hiddenSet[e.to]) return;
        var d = path(e.from, e.to);
        if (!d) return;
        var p = svg("path", { d: d, "class": "gedge " + e.kind, "stroke-width": 1 + Math.min(3, e.count || 0), "marker-end": "url(#arrow-" + e.kind + ")" });
        p.appendChild(svg("title", {}, e.from + " -> " + e.to + " (" + e.kind + (e.count ? ", " + e.count + " runs" : "") + ")"));
        edgeLayer.appendChild(p); edgeEls.push({ e: e, el: p });
      });
      restyle();
    }

    vnodes.forEach(function (n) {
      var P = lay.pos[n.id];
      var g = GROUPS.indexOf(n.group) >= 0 ? n.group : "specialist";
      var base = "gnode g-" + g + (n.running ? " run" : "") + (n.errors ? " err" : "") + (n.known ? "" : " unknown");
      var el = svg("g", { "class": base, transform: "translate(" + P.x + "," + P.y + ")", tabindex: 0, role: "button",
                          "aria-label": n.label + ", " + g + ", " + n.runs + " runs" });
      el.appendChild(svg("rect", { width: BOX_W, height: BOX_H, rx: 4 }));
      el.appendChild(svg("text", { x: 12, y: 26, "class": "gname" }, trunc(n.label, 17)));
      el.appendChild(svg("text", { x: 12, y: 47, "class": "gmeta" }, n.runs + " runs" + (n.errors ? ", " + n.errors + " failed" : "") + (n.known ? "" : ", not in catalogue")));
      el.appendChild(svg("title", {}, n.label));
      el.addEventListener("pointerenter", function () { hover = n.id; restyle(); });
      el.addEventListener("pointerleave", function () { hover = null; restyle(); });
      el.addEventListener("focus", function () { hover = n.id; restyle(); });
      el.addEventListener("blur", function () { hover = null; restyle(); });
      el.addEventListener("click", function (ev) { ev.stopPropagation(); if (moved) { moved = false; return; } select(n.id); });
      if (opts.editable) {
        el.addEventListener("pointerdown", function (ev) {
          ev.stopPropagation();
          nd = { id: n.id, x: ev.clientX, y: ev.clientY, px: lay.pos[n.id].x, py: lay.pos[n.id].y, el: el };
          el.setPointerCapture(ev.pointerId);
        });
        el.addEventListener("pointermove", function (ev) {
          if (!nd || nd.id !== n.id) return;
          var r = root.getBoundingClientRect();
          var dx = (ev.clientX - nd.x) * (view.w / r.width), dy = (ev.clientY - nd.y) * (view.h / r.height);
          if (Math.abs(dx) + Math.abs(dy) < 3 && !moved) return;
          moved = true;
          lay.pos[n.id].x = Math.round(nd.px + dx); lay.pos[n.id].y = Math.round(nd.py + dy);
          el.setAttribute("transform", "translate(" + lay.pos[n.id].x + "," + lay.pos[n.id].y + ")");
          draw();
        });
        el.addEventListener("pointerup", function () {
          if (nd && moved) { pins[n.id] = { x: lay.pos[n.id].x, y: lay.pos[n.id].y }; emit(); }
          nd = null;
        });
      }
      el.addEventListener("keydown", function (ev) { if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); select(n.id); } });
      nodeLayer.appendChild(el); nodeEls[n.id] = { el: el, base: base };
    });

    // pan (drag the background), zoom (wheel, keys)
    var drag = null;
    root.addEventListener("pointerdown", function (ev) { if (ev.target === root) { drag = { x: ev.clientX, y: ev.clientY, vx: view.x, vy: view.y }; root.setPointerCapture(ev.pointerId); } });
    root.addEventListener("pointermove", function (ev) {
      if (!drag) return;
      var r = root.getBoundingClientRect();
      view.x = drag.vx - (ev.clientX - drag.x) * (view.w / r.width); view.y = drag.vy - (ev.clientY - drag.y) * (view.h / r.height); setView();
    });
    root.addEventListener("pointerup", function () { drag = null; });
    root.addEventListener("wheel", function (ev) {
      ev.preventDefault();
      var r = root.getBoundingClientRect();
      zoom(ev.deltaY > 0 ? 1.15 : 0.87, view.x + (ev.clientX - r.left) * view.w / r.width, view.y + (ev.clientY - r.top) * view.h / r.height);
    }, { passive: false });
    root.addEventListener("keydown", function (ev) {
      var step = view.w * 0.08;
      if (ev.target !== root) return;
      if (ev.key === "+" || ev.key === "=") zoom(0.8); else if (ev.key === "-") zoom(1.25); else if (ev.key === "0") fit();
      else if (ev.key === "ArrowLeft") view.x -= step; else if (ev.key === "ArrowRight") view.x += step;
      else if (ev.key === "ArrowUp") view.y -= step; else if (ev.key === "ArrowDown") view.y += step; else return;
      ev.preventDefault(); setView();
    });
    root.addEventListener("click", function () { if (selected) { selected = null; restyle(); if (opts.onSelect) opts.onSelect(null, []); } });
    setView(); draw();
    return {
      hide: function (id) { hiddenSet[id] = true; delete pins[id]; if (selected === id) selected = null; emit(); again(); },
      unpin: function (id) { delete pins[id]; emit(); again(); },
      pinned: function (id) { return !!pins[id]; }
    };
  }

  window.AgentGraph = { render: render, layout: layout, GROUPS: GROUPS };
})();
