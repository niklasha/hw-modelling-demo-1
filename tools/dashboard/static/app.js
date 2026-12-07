/* li-charger bench: live dashboard for the QEMU li-charger machine.
 *
 * State arrives over server-sent events (/api/stream): "state" snapshots at
 * about 10 Hz, "serial" console output and "status" changes.  Every knob
 * writes a QOM property through /api/set; changes can be undone.
 */
"use strict";

(() => {
  const BOARD = "/machine/charger";
  const SVGNS = "http://www.w3.org/2000/svg";
  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];
  const clamp = (v, lo, hi) => Math.min(hi, Math.max(lo, v));
  const isNum = (v) => typeof v === "number" && Number.isFinite(v);

  // ---------------------------------------------------------------------
  // state

  const S = {
    info: null,
    features: {},
    status: { state: "starting" },
    statusAt: performance.now(),
    board: {},
    objects: {},
    batteries: { model: "board", batteries: [] },
    selectedBattery: null,
    run: null,
    connected: false,
    undo: [],
    wdtResets: null,
    batteryConnected: null,
    lastSerialOffset: 0,
    fw: { state: "boot", detail: "" },
    expectConn: 0,        // until then a battery-connected change is ours
    replay: false,        // the next serial event replays the whole log
  };

  // ---------------------------------------------------------------------
  // helpers

  function el(tag, attrs = {}, ...children) {
    const node = tag.startsWith("svg:")
      ? document.createElementNS(SVGNS, tag.slice(4))
      : document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (v === null || v === undefined || v === false) continue;
      if (k === "class") node.setAttribute("class", v);
      else if (k === "text") node.textContent = v;
      else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
      else node.setAttribute(k, v === true ? "" : v);
    }
    for (const c of children.flat()) {
      if (c === null || c === undefined || c === false) continue;
      node.append(c instanceof Node ? c : document.createTextNode(String(c)));
    }
    return node;
  }

  async function api(path, body) {
    const opts = body === undefined ? {} : {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    };
    const resp = await fetch(path, opts);
    let data = null;
    try { data = await resp.json(); } catch (e) { /* empty body */ }
    if (!resp.ok) throw new Error((data && data.error) || `${resp.status} ${resp.statusText}`);
    return data;
  }

  const css = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();

  function fixed(v, digits) {
    return isNum(v) ? v.toFixed(digits) : "—";
  }

  /* Current with an adaptive unit: [number, unit] */
  function amps(v) {
    if (!isNum(v)) return ["—", "A"];
    const a = Math.abs(v);
    if (a < 1) return [(v * 1000).toFixed(a < 0.01 ? 1 : 0), "mA"];
    return [v.toFixed(3), "A"];
  }

  function hms(seconds, tenths = false) {
    if (!isNum(seconds)) return "—";
    const s = Math.max(0, seconds);
    const h = Math.floor(s / 3600), m = Math.floor(s / 60) % 60;
    const sec = s % 60;
    const ss = tenths ? sec.toFixed(1).padStart(4, "0") : String(Math.floor(sec)).padStart(2, "0");
    return `${String(h).padStart(2, "0")}:${String(m).padStart(2, "0")}:${ss}`;
  }

  // ---------------------------------------------------------------------
  // toasts

  const recentToasts = new Map();

  function toast(message, { kind = "info", sub = "", action = null, timeout = 4500 } = {}) {
    const key = kind + message;
    const now = performance.now();
    if (recentToasts.has(key) && now - recentToasts.get(key) < 2000) return;
    recentToasts.set(key, now);
    const box = el("div", { class: `toast ${kind}`, role: kind === "bad" ? "alert" : "status" },
      el("div", { class: "msg" }, message, sub ? el("small", { text: sub }) : null));
    if (action) {
      box.append(el("button", {
        class: "btn btn-small", text: action.label,
        onclick: () => { action.run(); dismiss(); },
      }));
    }
    const host = $("#toasts");
    host.append(box);
    while (host.children.length > 5) host.firstElementChild.remove();
    let timer = setTimeout(dismiss, timeout);
    box.addEventListener("mouseenter", () => clearTimeout(timer));
    box.addEventListener("mouseleave", () => { timer = setTimeout(dismiss, 1500); });
    function dismiss() {
      box.classList.add("out");
      setTimeout(() => box.remove(), 260);
    }
  }

  // ---------------------------------------------------------------------
  // property writes with undo

  function current(prop, path = BOARD) {
    const obj = S.objects[path] || {};
    return obj[prop];
  }

  async function setProps(changes, { label = null, undoable = true, quiet = false } = {}) {
    const before = changes.map((c) => ({ ...c, value: current(c.prop, c.path || BOARD) }));
    try {
      for (const c of changes) {
        await api("/api/set", { path: c.path || BOARD, property: c.prop, value: c.value });
        const obj = S.objects[c.path || BOARD];
        if (obj) obj[c.prop] = c.value;
      }
    } catch (e) {
      toast(`Could not set ${changes.map((c) => c.prop).join(", ")}`, { kind: "bad", sub: e.message });
      return false;
    }
    if (undoable && before.every((b) => b.value !== undefined)) {
      S.undo.push({ label, before });
      if (S.undo.length > 100) S.undo.shift();
      if (!quiet && label) {
        toast(label, { sub: describe(before, changes), action: { label: "Undo", run: undo } });
      }
    }
    return true;
  }

  function describe(before, after) {
    if (after.length !== 1) return `${after.length} parameters`;
    const b = before[0].value, a = after[0].value;
    const fmt = (v) => (typeof v === "number" ? +v.toPrecision(4) : String(v));
    return `${after[0].prop}: ${fmt(b)} → ${fmt(a)}`;
  }

  async function undo() {
    const entry = S.undo.pop();
    if (!entry) { toast("Nothing to undo"); return; }
    await setProps(entry.before, { undoable: false });
    toast(`Undone${entry.label ? ": " + entry.label : ""}`);
    refreshKnobs(true);
  }

  // ---------------------------------------------------------------------
  // knobs

  const knobs = [];
  const ARC = 135;    // degrees either side of top

  function polar(r, deg) {
    const a = (deg - 90) * Math.PI / 180;
    return [40 + r * Math.cos(a), 40 + r * Math.sin(a)];
  }

  function arcPath(r, from, to) {
    const [x1, y1] = polar(r, from), [x2, y2] = polar(r, to);
    const large = to - from > 180 ? 1 : 0;
    return `M${x1.toFixed(2)} ${y1.toFixed(2)}A${r} ${r} 0 ${large} 1 ${x2.toFixed(2)} ${y2.toFixed(2)}`;
  }

  class Knob {
    constructor(host) {
      this.host = host;
      const d = host.dataset;
      this.prop = d.prop;
      this.min = +d.min; this.max = +d.max; this.step = +d.step;
      this.unit = d.unit || ""; this.scale = +(d.scale || 1); this.digits = +(d.digits || 2);
      this.label = d.label || this.prop;
      this.value = this.min;
      this.busyUntil = 0;
      this.build();
    }

    build() {
      const svg = el("svg:svg", {
        viewBox: "0 0 80 80", role: "slider", tabindex: "0",
        "aria-label": this.label, "aria-valuemin": this.min * this.scale,
        "aria-valuemax": this.max * this.scale,
      });
      for (let i = 0; i <= 10; i++) {
        const deg = -ARC + i * (2 * ARC / 10);
        const [x1, y1] = polar(37, deg), [x2, y2] = polar(i % 5 ? 35 : 33.5, deg);
        svg.append(el("svg:line", { class: "knob-tick", x1, y1, x2, y2 }));
      }
      svg.append(el("svg:path", { class: "knob-track", d: arcPath(30, -ARC, ARC) }));
      this.arc = el("svg:path", { class: "knob-value", d: "" });
      svg.append(this.arc);
      svg.append(el("svg:circle", { class: "knob-ring", cx: 40, cy: 40, r: 24.5 }));
      svg.append(el("svg:circle", { class: "knob-cap", cx: 40, cy: 40, r: 22 }));
      this.pointer = el("svg:line", { class: "knob-pointer", x1: 40, y1: 40, x2: 40, y2: 22 });
      svg.append(this.pointer);
      this.svg = svg;
      this.readout = el("div", { class: "kv-val" });
      this.host.append(svg, this.readout, el("div", { class: "kv-lbl", text: this.label }));

      svg.addEventListener("pointerdown", (e) => this.dragStart(e));
      svg.addEventListener("pointermove", (e) => this.dragMove(e));
      svg.addEventListener("pointerup", (e) => this.dragEnd(e));
      svg.addEventListener("pointercancel", (e) => this.dragEnd(e));
      svg.addEventListener("wheel", (e) => this.wheel(e), { passive: false });
      svg.addEventListener("keydown", (e) => this.key(e));
      svg.addEventListener("dblclick", () => this.edit());
      this.render();
    }

    get coarse() { return (this.max - this.min) / 100; }

    quantize(v) {
      const q = Math.round((v - this.min) / this.step) * this.step + this.min;
      return clamp(+q.toFixed(6), this.min, this.max);
    }

    render() {
      const f = (this.value - this.min) / (this.max - this.min || 1);
      const deg = -ARC + clamp(f, 0, 1) * 2 * ARC;
      this.arc.setAttribute("d", f > 0.002 ? arcPath(30, -ARC, deg) : "");
      const [x2, y2] = polar(17, deg), [x1, y1] = polar(7, deg);
      this.pointer.setAttribute("x1", x1); this.pointer.setAttribute("y1", y1);
      this.pointer.setAttribute("x2", x2); this.pointer.setAttribute("y2", y2);
      const shown = fixed(this.value * this.scale, this.digits);
      this.readout.replaceChildren(shown, el("small", { text: this.unit }));
      this.svg.setAttribute("aria-valuenow", +(this.value * this.scale).toFixed(this.digits));
      this.svg.setAttribute("aria-valuetext", `${shown} ${this.unit}`);
    }

    /* A value from the emulation; ignored while the user turns the knob */
    sync(v) {
      if (!isNum(v) || this.dragging || performance.now() < this.busyUntil || this.editing) return;
      if (v !== this.value) { this.value = v; this.render(); }
    }

    setLocal(v) {
      this.value = this.quantize(v);
      this.busyUntil = performance.now() + 1200;
      this.render();
      this.sendSoon();
    }

    sendSoon() {
      if (this.pending) return;
      this.pending = setTimeout(() => {
        this.pending = null;
        setProps([{ prop: this.prop, value: this.value }], { undoable: false });
      }, 70);
    }

    begin() {
      if (this.origin === undefined) this.origin = current(this.prop);
    }

    commit() {
      clearTimeout(this.pending); this.pending = null;
      const origin = this.origin; this.origin = undefined;
      const value = this.value;
      api("/api/set", { path: BOARD, property: this.prop, value }).then(() => {
        if (isNum(origin) && origin !== value) {
          S.undo.push({ label: this.label, before: [{ prop: this.prop, value: origin }] });
          toast(`${this.label} ${fixed(value * this.scale, this.digits)} ${this.unit}`, {
            sub: `was ${fixed(origin * this.scale, this.digits)} ${this.unit}`,
            action: { label: "Undo", run: undo },
          });
        }
      }).catch((e) => toast(`Could not set ${this.label}`, { kind: "bad", sub: e.message }));
      this.busyUntil = performance.now() + 1200;
    }

    dragStart(e) {
      if (e.button !== 0) return;
      this.svg.setPointerCapture(e.pointerId);
      this.dragging = true;
      this.begin();
      this.startY = e.clientY; this.startV = this.value;
      this.svg.focus();
      e.preventDefault();
    }

    dragMove(e) {
      if (!this.dragging) return;
      const span = this.max - this.min;
      const dy = this.startY - e.clientY;
      this.setLocal(this.startV + dy / (e.shiftKey ? 900 : 180) * span);
    }

    dragEnd() {
      if (!this.dragging) return;
      this.dragging = false;
      this.commit();
    }

    wheel(e) {
      e.preventDefault();
      this.begin();
      const delta = (e.deltaY < 0 ? 1 : -1) * (e.shiftKey ? this.step : this.coarse);
      this.setLocal(this.value + delta);
      clearTimeout(this.wheelTimer);
      this.wheelTimer = setTimeout(() => this.commit(), 450);
    }

    key(e) {
      const fine = e.shiftKey ? this.step : this.coarse;
      const moves = {
        ArrowUp: fine, ArrowRight: fine, ArrowDown: -fine, ArrowLeft: -fine,
        PageUp: this.coarse * 10, PageDown: -this.coarse * 10,
      };
      let v = null;
      if (e.key in moves) v = this.value + moves[e.key];
      else if (e.key === "Home") v = this.min;
      else if (e.key === "End") v = this.max;
      else if (e.key === "Enter") { this.edit(); e.preventDefault(); return; }
      if (v === null) return;
      e.preventDefault(); e.stopPropagation();
      this.begin();
      this.setLocal(v);
      clearTimeout(this.keyTimer);
      this.keyTimer = setTimeout(() => this.commit(), 500);
    }

    edit() {
      if (this.editing) return;
      this.editing = true;
      const input = el("input", {
        type: "number", step: "any", value: +(this.value * this.scale).toFixed(this.digits),
        "aria-label": `${this.label}, ${this.unit}`,
      });
      this.readout.replaceWith(input);
      input.focus(); input.select();
      const done = (save) => {
        if (!this.editing) return;
        this.editing = false;
        input.replaceWith(this.readout);
        if (save && input.value !== "" && isNum(+input.value)) {
          this.begin();
          this.value = this.quantize(+input.value / this.scale);
          this.render();
          this.commit();
        } else {
          this.render();
        }
        this.svg.focus();
      };
      input.addEventListener("keydown", (e) => {
        e.stopPropagation();
        if (e.key === "Enter") done(true);
        if (e.key === "Escape") done(false);
      });
      input.addEventListener("blur", () => done(true));
    }
  }

  function refreshKnobs(force = false) {
    for (const k of knobs) {
      if (force) k.busyUntil = 0;
      k.sync(current(k.prop));
    }
  }

  // ---------------------------------------------------------------------
  // header: run state, clocks, speed, controls

  function renderStatus() {
    const st = S.status || {};
    let dot = "", label = "starting";
    if (!S.connected) { dot = "stopped"; label = "offline"; }
    else if (st.state === "running") { dot = "running"; label = "running"; }
    else if (st.state === "paused") { label = "paused"; }
    else if (st.state === "stopped") { dot = "stopped"; label = "QEMU stopped"; }
    $("#run-dot").className = `run-dot ${dot}`;
    const text = $("#run-text");
    text.textContent = label;
    text.title = st.error || "";

    const paused = st.state === "paused";
    const btn = $("#btn-pause");
    btn.classList.toggle("paused", paused);
    btn.querySelector("span").textContent = paused ? "Resume" : "Pause";
    btn.setAttribute("aria-label", paused ? "Resume the emulation" : "Pause the emulation");

    const speed = String(st.speed ?? "1");
    for (const b of $$("#speed button")) {
      b.setAttribute("aria-checked", String(b.dataset.speed === speed));
    }
    $("#rate").textContent = isNum(st.rate) && st.state === "running" ? `×${st.rate.toFixed(2)}` : "—";
    renderFirmware();
  }

  /* The title-bar pill: the charger state, as the firmware reports it on
   * its console, refined with live measurements (CC or CV phase). */
  function firmwareLine(line) {
    const l = line.trim();
    const fw = S.fw;
    const dump = l.match(/^state\s*=\s*(.+)$/);    // the "." status block
    if (dump) {
      const s = dump[1].toLowerCase();
      if (/error/.test(s)) { if (fw.state !== "error") { fw.state = "error"; fw.detail = ""; } }
      else if (/trickle/.test(s)) fw.state = "trickle";
      else if (/charg/.test(s)) fw.state = "charging";
      else if (/full/.test(s)) fw.state = "full";
      else if (/calib/.test(s)) fw.state = "calibration";
      else if (/wait/.test(s)) fw.state = "waiting";
    }
    else if (/L I {1,2}C H A R G E R/.test(l)) { fw.state = "boot"; fw.detail = ""; }
    else if (/ERROR/.test(l)) { fw.state = "error"; fw.detail = l.replace(/\s*ERROR\s*/, " ").trim(); }
    else if (/^Waiting for battery/.test(l)) fw.state = "waiting";
    else if (/^Trickle charging/.test(l)) fw.state = "trickle";
    else if (/^Charging/.test(l)) fw.state = "charging";
    else if (/^Battery full/.test(l)) fw.state = "full";
    else if (/^Calibration start/.test(l)) fw.state = "calibration";
    else if (/^Calibration stop/.test(l)) fw.state = "waiting";
  }

  function renderFirmware() {
    const b = S.board, st = S.status || {};
    let cls = "fw-wait", text = "Connecting";
    const cells = isNum(b["battery-cells"]) ? Math.max(1, b["battery-cells"]) : 1;
    const ibat = b["battery-current"];
    const iset = ((S.info && S.info.config) || {}).i_chrg;
    if (!S.connected) { cls = "fw-error"; text = "Offline"; }
    else if (st.state === "stopped") { cls = "fw-error"; text = "QEMU stopped"; }
    else if (st.state === "starting") { text = "Starting"; }
    else {
      switch (S.fw.state) {
        case "boot": text = "Booting"; break;
        case "waiting": {
          const supply = (b["supply-voltage"] ?? 0) > 1;
          if (b["battery-connected"] === true && b["output-short"] !== true && supply) {
            cls = "fw-check"; text = "Checking";
          } else text = "Waiting";
          break;
        }
        case "charging": {
          cls = "fw-live";
          const perCell = isNum(b["battery-voltage"]) ? b["battery-voltage"] / cells : 0;
          const cv = perCell >= 4.15 && isNum(ibat) && isNum(iset) && ibat < 0.95 * iset / 1000;
          text = cv ? `Charging · CV ${fixed(b["battery-voltage"], 2)} V`
                    : `Charging · CC ${fixed(ibat, 2)} A`;
          break;
        }
        case "trickle": cls = "fw-live"; text = `Trickle · ${fixed(ibat, 2)} A`; break;
        case "full": cls = "fw-ok"; text = "Full"; break;
        case "calibration": cls = "fw-check"; text = "Calibration"; break;
        case "error": cls = "fw-error"; text = S.fw.detail ? `ERROR · ${S.fw.detail}` : "ERROR"; break;
        default: text = "Booting";
      }
    }
    const pill = $("#fw-pill");
    if (pill.dataset.cls !== cls) { pill.dataset.cls = cls; pill.className = `pill ${cls}`; }
    const t = $("#fw-text");
    if (t.textContent !== text) t.textContent = text;
  }

  function tickClocks() {
    const st = S.status || {};
    const vt = isNum(S.board.time) ? S.board.time : st.vtime;
    $("#vtime").textContent = hms(vt, true);
    let wall = st.wall;
    if (isNum(wall) && st.state !== "stopped") wall += (performance.now() - S.statusAt) / 1000;
    $("#wtime").textContent = hms(wall);
  }

  function initHeader() {
    $("#speed").addEventListener("click", async (e) => {
      const b = e.target.closest("button[data-speed]");
      if (!b) return;
      const speed = b.dataset.speed === "max" ? "max" : +b.dataset.speed;
      try {
        const r = await api("/api/control", { action: "speed", speed });
        applyStatus(r.status);
      } catch (err) { toast("Could not change the speed", { kind: "bad", sub: err.message }); }
    });
    $("#btn-pause").addEventListener("click", togglePause);
    $("#btn-reset").addEventListener("click", resetMcu);
    $("#btn-restart").addEventListener("click", openRestart);
    $("#btn-theme").addEventListener("click", toggleTheme);
    $("#btn-help").addEventListener("click", () => $("#dlg-help").showModal());
  }

  async function togglePause() {
    const action = S.status.state === "paused" ? "resume" : "pause";
    try {
      const r = await api("/api/control", { action });
      applyStatus(r.status);
    } catch (e) { toast(`Could not ${action}`, { kind: "bad", sub: e.message }); }
  }

  async function resetMcu() {
    try {
      await api("/api/control", { action: "reset" });
      toast("MCU reset", { sub: "the battery keeps its state" });
    } catch (e) { toast("Reset failed", { kind: "bad", sub: e.message }); }
  }

  function openRestart() {
    const dlg = $("#dlg-restart"), form = $("#form-restart");
    const cfg = (S.info && S.info.config) || {};
    for (const k of ["num_cells", "c_full", "i_chrg", "i_full"]) {
      if (cfg[k] !== undefined) form.elements[k].value = cfg[k];
    }
    form.elements.eeprom.value = "config";
    const b = S.board;
    if (isNum(b["battery-cells"])) form.elements["battery-cells"].value = b["battery-cells"];
    if (isNum(b["battery-capacity"])) form.elements["battery-capacity"].value = b["battery-capacity"];
    if (isNum(b["battery-soc"])) form.elements["battery-soc"].value = +(b["battery-soc"] * 100).toFixed(1);
    dlg.returnValue = "";
    dlg.showModal();
  }

  async function restart(body, what = "QEMU restarted") {
    toast("Restarting QEMU…");
    try {
      await api("/api/control", { action: "restart", ...body });
      await loadInfo();
      toast(what, { kind: "good" });
    } catch (e) {
      toast("Restart failed", { kind: "bad", sub: e.message, timeout: 8000 });
    }
  }

  function initRestartDialog() {
    const dlg = $("#dlg-restart"), form = $("#form-restart");
    dlg.addEventListener("close", () => {
      if (dlg.returnValue !== "ok") return;
      const f = form.elements;
      const int = (name) => Math.round(+f[name].value);
      restart({
        eeprom: f.eeprom.value,
        config: { num_cells: int("num_cells"), c_full: int("c_full"), i_chrg: int("i_chrg"), i_full: int("i_full") },
        board: {
          "battery-cells": int("battery-cells"),
          "battery-capacity": +f["battery-capacity"].value,
          "battery-soc": clamp(+f["battery-soc"].value / 100, -0.02, 1.2),
        },
      });
    });
  }

  function toggleTheme() {
    const html = document.documentElement;
    const next = html.dataset.theme === "dark" ? "light" : "dark";
    html.dataset.theme = next;
    try { localStorage.setItem("lc-theme", next); } catch (e) { /* private mode */ }
    Charts.recolor();
  }

  // ---------------------------------------------------------------------
  // schematic

  const FLOW_NORMAL = "M60 141 V90 H168 V68 H212 V90 H600 V240 H60 V189";
  const FLOW_SHORT = "M60 141 V90 H168 V68 H212 V90 H548 V170 H600 V240 H60 V189";

  function renderSchematic() {
    const b = S.board;
    const set = (id, text) => { const n = document.getElementById(id); if (n) n.textContent = text; };
    set("s-vsup", fixed(b["supply-voltage"], 2));
    set("s-ilim", fixed(b["supply-current-limit"], 2));
    const duty = isNum(b["gate-duty"]) ? b["gate-duty"] : 0;
    set("s-duty", (duty * 100).toFixed(1));
    $("#duty-bar").setAttribute("width", (100 * clamp(duty, 0, 1)).toFixed(1));
    $("#sym-fet").classList.toggle("on", duty > 0);
    set("s-v1", fixed(b.v1, 3));
    set("s-adc0", fixed(b["adc0-voltage"], 3));
    set("s-v2", fixed(b.v2, 3));
    set("s-vbat", fixed(b["battery-voltage"], 3));
    const [ib, iu] = amps(b["battery-current"]);
    set("s-ibat", ib); set("s-ibat-u", iu);
    set("s-ion", fixed(b["on-current"], 2));

    const connected = b["battery-connected"] !== false;
    const short = b["output-short"] === true;
    $("#sym-bat").classList.toggle("absent", !connected || short);
    $("#s-removed").hidden = connected;
    $("#sym-short").hidden = !short;

    // Current flow: speed follows the average, thickness the pulse current
    const iavg = isNum(b["supply-current"]) ? b["supply-current"] : 0;
    const ion = isNum(b["on-current"]) ? b["on-current"] : 0;
    const flow = $("#flow"), glow = $("#flow-glow");
    const d = short ? FLOW_SHORT : FLOW_NORMAL;
    if (flow.getAttribute("d") !== d) { flow.setAttribute("d", d); glow.setAttribute("d", d); }
    const active = iavg > 0.002 && S.status.state === "running";
    const width = 2.5 + 4 * clamp(ion / 3.5, 0, 1);
    flow.style.opacity = active ? "0.95" : "0";
    glow.style.opacity = iavg > 0.002 ? String(0.10 + 0.22 * clamp(iavg / 2, 0, 1)) : "0";
    flow.style.strokeWidth = String(width);
    glow.style.strokeWidth = String(width + 7);
    const dur = clamp(0.9 / Math.max(iavg, 0.05), 0.25, 12);
    if (Math.abs((S.flowDur || 0) - dur) / dur > 0.1) {
      S.flowDur = dur;
      flow.style.animationDuration = `${dur.toFixed(2)}s`;
    }
  }

  // ---------------------------------------------------------------------
  // battery bay

  function tempTint(t) {
    if (!isNum(t)) return null;
    if (t < 15) return ["#5aa9ff", clamp((15 - t) / 30, 0, 0.45)];
    if (t > 35) return [css("--fault") || "#FF6B57", clamp((t - 35) / 30, 0, 0.55)];
    return null;
  }

  function activeBattery() {
    const bats = S.batteries.batteries || [];
    if (S.batteries.model === "board") return bats[0] || null;
    return bats.find((b) => b.id === S.selectedBattery) || bats.find((b) => b.inserted) || bats[0] || null;
  }

  /* Battery state common to both models: the board's built-in cell or a
   * QOM li-ion-battery object */
  function batteryView() {
    const b = S.board;
    const bat = activeBattery();
    const p = (bat && bat.properties) || {};
    const qom = S.batteries.model === "qom";
    const pick = (key, boardKey) => (isNum(p[key]) ? p[key] : (qom ? null : b[boardKey]));
    return {
      bat, qom,
      inserted: bat ? !!bat.inserted : false,
      cells: clamp(Math.round(pick("cells", "battery-cells") ?? 1), 1, 16),
      capacity: pick("capacity", "battery-capacity"),
      soc: pick("soc", "battery-soc"),
      ocv: pick("ocv", "battery-ocv"),
      temperature: isNum(p.temperature) ? p.temperature : null,
      chemistry: typeof p.chemistry === "string" ? p.chemistry : null,
    };
  }

  // Horizontal 18650 in a 300 x 92 view box: the well is the fill area
  const WELL = { x: 14, y: 14, w: 244, h: 52 };

  function buildCell(inserted, pack) {
    const svg = $("#cell");
    const n = {};
    if (!inserted) {
      svg.replaceChildren(
        el("svg:rect", { class: "cell-empty", x: 8, y: 8, width: 256, height: 64, rx: 13 }),
        el("svg:rect", { class: "cell-empty", x: 266, y: 27, width: 10, height: 26, rx: 3 }),
        el("svg:text", { class: "cell-sub", x: 136, y: 44, "text-anchor": "middle", text: "BAY EMPTY" }),
        (n.sub = el("svg:text", { class: "cell-sub", x: 136, y: 88, "text-anchor": "middle" })));
      S.cellNodes = n;
      return;
    }
    const { x, y, w, h } = WELL;
    svg.replaceChildren(
      el("svg:rect", { class: "cell-neg", x: 3, y: 20, width: 6, height: 40, rx: 2 }),
      el("svg:rect", { class: "cell-cap", x: 263, y: 26, width: 13, height: 28, rx: 3.5 }),
      el("svg:rect", { class: "cell-sleeve", x: 8, y: 8, width: 256, height: 64, rx: 13 }),
      el("svg:rect", { class: "cell-well", x, y, width: w, height: h, rx: 9 }),
      (n.glow = el("svg:rect", { class: "cell-glow", x, y, width: 0, height: h, rx: 9 })),
      (n.fill = el("svg:rect", { class: "cell-fill", x, y, width: 0, height: h, rx: 9 })),
      el("svg:rect", { class: "cell-band", x: 10.5, y: 10.5, width: 251, height: 59, rx: 11 }),
      (n.tint = el("svg:rect", { class: "cell-tint", x: 8, y: 8, width: 256, height: 64, rx: 13, opacity: 0 })),
      (n.text = el("svg:text", { class: "cell-text", x: 136, y: 47, "text-anchor": "middle" })),
      (n.bolt = el("svg:path", { class: "cell-bolt", d: "M199 22 L188 42 H195 L191 58 L204 36 H197 Z" })),
      pack ? el("svg:rect", { class: "cell-badge", x: 22, y: 29, width: 34, height: 22, rx: 6 }) : null,
      pack ? (n.badge = el("svg:text", { class: "cell-badge-t", x: 39, y: 44, "text-anchor": "middle" })) : null,
      (n.sub = el("svg:text", { class: "cell-sub", x: 136, y: 88, "text-anchor": "middle" })));
    S.cellNodes = n;
  }

  function renderCell(v) {
    const pack = v.cells > 1;
    const key = `${v.inserted}|${pack}`;
    if (key !== S.cellKey) { S.cellKey = key; buildCell(v.inserted, pack); }
    const n = S.cellNodes;
    const cap = isNum(v.capacity) ? `${+v.capacity.toPrecision(3)} Ah` : "? Ah";
    const kind = pack ? `${v.cells}S pack` : "18650 cell";
    n.sub.textContent = `${kind} · ${cap}${v.inserted ? "" : " · removed"}`;
    const svg = $("#cell");
    if (!v.inserted) {
      svg.setAttribute("aria-label", "Battery bay empty");
      return;
    }
    const level = isNum(v.soc) ? clamp(v.soc, 0, 1) : 0;
    const width = (WELL.w * level).toFixed(1);
    for (const r of [n.fill, n.glow]) {
      r.setAttribute("width", width);
      r.style.width = `${width}px`;       // lets the CSS transition animate it
    }
    n.text.textContent = isNum(v.soc) ? `${Math.round(v.soc * 100)}%` : "—";
    const current = S.board["battery-current"];
    const charging = isNum(current) && current > 0.003 && S.board["output-short"] !== true;
    n.bolt.style.display = charging ? "" : "none";
    if (n.badge) n.badge.textContent = `×${v.cells}`;
    const tint = tempTint(v.temperature);
    n.tint.setAttribute("fill", tint ? tint[0] : "transparent");
    n.tint.setAttribute("opacity", tint ? tint[1].toFixed(2) : "0");
    svg.setAttribute("aria-label",
      `${pack ? `${v.cells}-cell pack` : "Cell"}, ${isNum(v.soc) ? Math.round(v.soc * 100) : "unknown"} percent charged${charging ? ", charging" : ""}${isNum(v.temperature) ? `, ${v.temperature.toFixed(1)} °C` : ""}`);
  }

  function renderBay() {
    const b = S.board;
    const v = batteryView();
    renderCell(v);
    const set = (id, text) => { const n = $(id); if (n.textContent !== text) n.textContent = text; };
    set("#r-soc", isNum(v.soc) ? (v.soc * 100).toFixed(1) : "—");
    set("#r-ocv", v.inserted || !v.qom ? fixed(v.ocv, 3) : "—");
    set("#r-temp", isNum(v.temperature) ? v.temperature.toFixed(1) : "—");
    $("#r-temp").title = isNum(v.temperature) ? "Cell temperature" : "Needs the li-ion-battery thermal model";
    set("#r-charge", isNum(b.charge) ? (b.charge * 1000).toFixed(1) : "—");
    const chem = v.qom
      ? `${(v.chemistry || (v.bat ? v.bat.type.replace(/^li-ion-battery-?/, "") : "") || "Li-ion").toUpperCase()} · QOM model`
      : "NMC · board model";
    set("#chem-tag", chem);
    $("#btn-insert").disabled = !v.bat || v.inserted;
    $("#btn-eject").disabled = !v.bat || !v.inserted;
    if ($("#dlg-battery").open) {
      renderParams();
      renderQomBatteries();
    }
  }

  // Board model battery parameters: [key, label, unit, scale, step, prop]
  const BOARD_PARAMS = [
    ["cells", "Cells in series", "S", 1, 1, "battery-cells"],
    ["capacity", "Capacity", "Ah", 1, 0.001, "battery-capacity"],
    ["ocv", "Open-circuit voltage", "V", 1, 0.001, "battery-ocv"],
    ["ocv-offset", "OCV offset", "mV", 1000, 1, "battery-ocv-offset"],
    ["r0", "R0 series", "mΩ", 1000, 0.1, "battery-r0"],
    ["r1", "R1 polarization", "mΩ", 1000, 0.1, "battery-r1"],
    ["c1", "C1 polarization", "F", 1, 1, "battery-c1"],
    ["load-current", "Load", "A", 1, 0.01, "battery-load-current"],
  ];

  function buildParams() {
    const grid = $("#bat-param-grid");
    grid.replaceChildren();
    grid.dataset.key = "";
    S.paramInputs = {};
    if (S.batteries.model !== "board") return;
    const out = el("span", { class: "soc-out" });
    const range = el("input", { type: "range", min: "0", max: "1", step: "0.001", "aria-label": "State of charge" });
    range.addEventListener("input", () => { out.textContent = `${(+range.value * 100).toFixed(1)} %`; });
    range.addEventListener("change", () => setProps([{ prop: "battery-soc", value: +range.value }], { label: "State of charge" }));
    range.addEventListener("keydown", (e) => e.stopPropagation());
    grid.append(el("label", { class: "param wide" },
      el("span", { class: "param-head" }, "State of charge", out), range));
    S.paramInputs.soc = { input: range, scale: 1, digits: 3, prop: "battery-soc", out };
    for (const [key, label, unit, scale, step, prop] of BOARD_PARAMS) {
      const input = el("input", { type: "number", step: String(step), inputmode: "decimal", "aria-label": `${label}, ${unit}` });
      input.addEventListener("change", () => {
        const v = +input.value / scale;
        if (input.value === "" || !isNum(v)) return;
        setProps([{ prop, value: v }], { label });
      });
      input.addEventListener("keydown", (e) => e.stopPropagation());
      grid.append(el("label", { class: "param" }, label, el("span", { class: "in" }, input, el("span", { text: unit }))));
      S.paramInputs[key] = { input, scale, digits: Math.max(0, -Math.floor(Math.log10(step))), prop };
    }
  }

  function renderParams() {
    if (!S.paramInputs) return;
    for (const { input, scale, digits, prop, out } of Object.values(S.paramInputs)) {
      if (document.activeElement === input) continue;
      const v = S.board[prop];
      if (!isNum(v)) continue;
      if (input.type === "range") {
        input.value = String(v);
        if (out) out.textContent = `${(v * 100).toFixed(1)} %`;
      } else input.value = String(+(v * scale).toFixed(digits));
    }
  }

  function renderQomBatteries() {
    const qom = S.batteries.model === "qom";
    $("#qom-batteries").hidden = !qom;
    $("#bat-model-desc").textContent = qom
      ? "QOM li-ion-battery models. The board's battery link selects the inserted one; every property below is live."
      : "The board's built-in NMC cell: OCV(SoC) table, R0 and one R1‖C1 polarization stage. Changes apply at once and can be undone (Ctrl+Z).";
    if (!qom) return;
    const sel = $("#bat-select");
    const ids = S.batteries.batteries.map((b) => `${b.id}${b.inserted ? "*" : ""}`).join(",");
    if (sel.dataset.ids !== ids) {
      sel.dataset.ids = ids;
      sel.replaceChildren(...S.batteries.batteries.map((b) =>
        el("option", { value: b.id, text: `${b.id} (${b.type.replace(/^li-ion-battery-?/, "") || b.type})${b.inserted ? " · inserted" : ""}` })));
      if (!S.selectedBattery && S.batteries.batteries.length) S.selectedBattery = (activeBattery() || {}).id;
      sel.value = S.selectedBattery || "";
    }
    const types = $("#bat-type");
    const typeKey = (S.batteries.types || []).join(",");
    if (types.dataset.key !== typeKey) {
      types.dataset.key = typeKey;
      types.replaceChildren(...(S.batteries.types || []).map((t) => el("option", { value: t, text: t })));
    }
    // Generic property editor for the selected battery
    const bat = activeBattery();
    const grid = $("#bat-param-grid");
    const key = bat ? bat.id + Object.keys(bat.properties).join(",") : "none";
    if (grid.dataset.key !== key) {
      grid.dataset.key = key;
      grid.replaceChildren();
      S.qomInputs = {};
      if (bat) {
        for (const [name, value] of Object.entries(bat.properties)) {
          const desc = name;
          if (typeof value === "number") {
            const input = el("input", { type: "number", step: "any", "aria-label": desc });
            input.addEventListener("change", () => batteryAction({ action: "set", id: bat.id, properties: { [name]: +input.value } }));
            input.addEventListener("keydown", (e) => e.stopPropagation());
            grid.append(el("label", { class: "param" }, name, el("span", { class: "in" }, input)));
            S.qomInputs[name] = input;
          } else if (typeof value === "boolean") {
            const input = el("input", { type: "checkbox", "aria-label": desc });
            input.addEventListener("change", () => batteryAction({ action: "set", id: bat.id, properties: { [name]: input.checked } }));
            grid.append(el("label", { class: "param" }, name, input));
            S.qomInputs[name] = input;
          }
        }
      }
    }
    if (bat && S.qomInputs) {
      for (const [name, input] of Object.entries(S.qomInputs)) {
        if (document.activeElement === input) continue;
        const v = bat.properties[name];
        if (input.type === "checkbox") input.checked = !!v;
        else if (isNum(v)) input.value = String(+v.toPrecision(6));
      }
    }
  }

  async function batteryAction(body) {
    try {
      S.batteries = await api("/api/batteries", body);
      renderBay();
      if ($("#dlg-battery").open) { renderParams(); renderQomBatteries(); }
      return true;
    } catch (e) {
      toast("Battery action failed", { kind: "bad", sub: e.message });
      return false;
    }
  }

  async function insertEject(action) {
    const bat = activeBattery();
    if (!bat) return;
    S.expectConn = performance.now() + 2500;
    const ok = await batteryAction({ action, id: bat.id });
    if (!ok) return;
    if (S.batteries.model === "board") {
      S.undo.push({ label: action === "eject" ? "Eject" : "Insert",
        before: [{ prop: "battery-connected", value: action !== "insert" }] });
    }
    if (action === "eject") {
      toast("Battery ejected", { sub: "the charger output is open", action: { label: "Insert", run: () => insertEject("insert") } });
    } else {
      toast("Battery inserted", { kind: "good" });
    }
  }

  function openBatteryDialog() {
    if (!S.paramInputs && S.batteries.model === "board") buildParams();
    renderParams();
    renderQomBatteries();
    $("#dlg-battery").showModal();
  }

  function initBay() {
    $("#btn-insert").addEventListener("click", () => insertEject("insert"));
    $("#btn-eject").addEventListener("click", () => insertEject("eject"));
    $("#btn-model").addEventListener("click", openBatteryDialog);
    $("#bat-select").addEventListener("change", (e) => {
      S.selectedBattery = e.target.value; S.cellKey = null; renderBay(); renderQomBatteries();
    });
    $("#btn-bat-remove").addEventListener("click", () => {
      const bat = activeBattery();
      if (bat && confirmArm($("#btn-bat-remove"))) {
        batteryAction({ action: "remove", id: bat.id }).then((ok) => ok && toast(`Battery ${bat.id} removed`));
      }
    });
    $("#btn-bat-add").addEventListener("click", () => {
      const id = $("#bat-id").value.trim(), type = $("#bat-type").value;
      if (!/^[A-Za-z0-9_-]+$/.test(id)) { toast("Battery id: letters, digits, - and _ only", { kind: "bad" }); return; }
      const properties = {};
      for (const pair of $("#bat-props").value.split(/[\s,]+/).filter(Boolean)) {
        const [k, ...rest] = pair.split("=");
        const raw = rest.join("=");
        properties[k] = raw === "true" ? true : raw === "false" ? false : (raw !== "" && isNum(+raw) ? +raw : raw);
      }
      batteryAction({ action: "add", id, type, properties }).then((ok) => {
        if (ok) { S.selectedBattery = id; toast(`Battery ${id} added`, { kind: "good" }); }
      });
    });
    for (const input of $$("#dlg-battery input")) input.addEventListener("keydown", (e) => e.stopPropagation());
  }

  // ---------------------------------------------------------------------
  // faults and scenarios

  /* Two-step confirmation: the first click arms the button for 3 s */
  function confirmArm(btn) {
    if (btn.classList.contains("armed")) {
      btn.classList.remove("armed");
      clearTimeout(btn.armTimer);
      return true;
    }
    btn.classList.add("armed");
    btn.armTimer = setTimeout(() => btn.classList.remove("armed"), 3000);
    return false;
  }

  const FAULTS = {
    short: { label: "Output short", sub: "B+ shorted to B−", active: (b) => b["output-short"] === true,
      on: [{ prop: "output-short", value: true }], off: [{ prop: "output-short", value: false }] },
    removed: { label: "Battery removal", sub: "the charger output is open", active: (b) => b["battery-connected"] === false,
      on: [{ prop: "battery-connected", value: false }], off: [{ prop: "battery-connected", value: true }] },
    ov: { label: "Overvoltage", sub: "cell OCV +0.6 V", active: (b) => (b["battery-ocv-offset"] ?? 0) >= 0.3,
      on: [{ prop: "battery-ocv-offset", value: 0.6 }], off: [{ prop: "battery-ocv-offset", value: 0 }] },
    uv: { label: "Undervoltage", sub: "cell OCV −2.0 V", active: (b) => (b["battery-ocv-offset"] ?? 0) <= -0.3,
      on: [{ prop: "battery-ocv-offset", value: -2.0 }], off: [{ prop: "battery-ocv-offset", value: 0 }] },
    supply: { label: "Supply lost", sub: "adapter at 0 V", active: (b) => (b["supply-voltage"] ?? 19.5) < 1,
      on: [{ prop: "supply-voltage", value: 0 }], off: () => [{ prop: "supply-voltage", value: S.savedSupply || 19.5 }] },
    drift: { label: "Sense drift", sub: "V1 divider +5 %", active: (b) => Math.abs((b["divider-top"] ?? 180e3) - 180e3) > 1,
      on: [{ prop: "divider-top", value: 189e3 }], off: [{ prop: "divider-top", value: 180e3 }] },
  };

  function renderFaults() {
    for (const btn of $$(".fault")) {
      const f = FAULTS[btn.dataset.fault];
      const on = !!f && f.active(S.board);
      btn.classList.toggle("active", on);
      btn.setAttribute("aria-pressed", String(on));
    }
  }

  function initFaults() {
    for (const btn of $$(".fault")) {
      btn.addEventListener("click", async () => {
        const f = FAULTS[btn.dataset.fault];
        const on = f.active(S.board);
        if (!on && btn.dataset.confirm && !confirmArm(btn)) return;
        if (!on && btn.dataset.fault === "supply") S.savedSupply = S.board["supply-voltage"];
        const changes = on ? (typeof f.off === "function" ? f.off() : f.off) : f.on;
        if (changes.some((c) => c.prop === "battery-connected")) S.expectConn = performance.now() + 2500;
        const ok = await setProps(changes, { label: `${f.label} ${on ? "cleared" : "injected"}`, quiet: true });
        if (ok) {
          toast(on ? `${f.label} cleared` : `Fault injected: ${f.label}`, {
            kind: on ? "good" : "bad", sub: on ? "" : f.sub,
            action: { label: "Undo", run: undo }, timeout: on ? 3500 : 6000,
          });
        }
        renderFaults();
      });
    }
    $("#btn-clear-faults").addEventListener("click", async () => {
      const changes = [];
      for (const f of Object.values(FAULTS)) {
        if (f.active(S.board)) changes.push(...(typeof f.off === "function" ? f.off() : f.off));
      }
      if (!changes.length) { toast("No faults active"); return; }
      if (changes.some((c) => c.prop === "battery-connected")) S.expectConn = performance.now() + 2500;
      await setProps(changes, { label: "Faults cleared" });
      renderFaults();
    });
  }

  const SCENARIOS = {
    empty: { label: "Empty cell", changes: [["battery-connected", true], ["battery-soc", 0.02]] },
    deep: { label: "Deep discharged cell", changes: [["battery-connected", true], ["battery-ocv", 2.6]] },
    full: { label: "Nearly full cell", changes: [["battery-connected", true], ["battery-soc", 0.95]] },
    small: { label: "Small 20 mAh cell", changes: [["battery-connected", true], ["battery-capacity", 0.02], ["battery-soc", 0.3]] },
    pack4: { label: "4S pack", restart: { eeprom: "config", config: { num_cells: 4 }, board: { "battery-cells": 4, "battery-soc": 0.5 } } },
    blank: { label: "Blank EEPROM", restart: { eeprom: "blank" } },
  };

  function initScenarios() {
    for (const btn of $$(".scen")) {
      btn.addEventListener("click", async () => {
        const sc = SCENARIOS[btn.dataset.scenario];
        if (sc.restart) {
          if (!confirmArm(btn)) return;
          await restart(sc.restart, `${sc.label}: QEMU restarted`);
          return;
        }
        await setProps(sc.changes.map(([prop, value]) => ({ prop, value })), { label: sc.label });
        S.cellKey = null;
      });
    }
  }

  // ---------------------------------------------------------------------
  // front panel

  function setLed(node, brightness, name) {
    const b = clamp(isNum(brightness) ? brightness : 0, 0, 1);
    node.style.setProperty("--b", b.toFixed(3));
    node.setAttribute("aria-label", `${name} ${b > 0.01 ? `on, ${Math.round(b * 100)} percent` : "off"}`);
  }

  function renderPanel() {
    const b = S.board;
    setLed($("#led-main"), b.led ? 1 : 0, "D13 status LED");
    setLed($("#led-aux0"), b["aux-led0"], "Aux 0 LED");
    setLed($("#led-aux1"), b["aux-led1"], "Aux 1 LED");
    setLed($("#led-aux2"), b["aux-led2"], "Aux 2 LED");
    for (const btn of $$(".tact")) {
      const i = btn.dataset.button;
      if (btn.dataset.local) continue;     // the user is holding it
      btn.setAttribute("aria-pressed", String(b[`button${i}`] === true));
    }
  }

  function pressButton(i, down) {
    const btn = $(`.tact[data-button="${i}"]`);
    if (!btn || !S.features.panel) return;
    btn.setAttribute("aria-pressed", String(down));
    if (down) btn.dataset.local = "1"; else delete btn.dataset.local;
    api("/api/set", { path: BOARD, property: `button${i}`, value: down })
      .catch((e) => toast(`Button ${+i + 1} failed`, { kind: "bad", sub: e.message }));
  }

  function initPanel() {
    for (const btn of $$(".tact")) {
      const i = btn.dataset.button;
      btn.setAttribute("aria-label", `Panel button ${+i + 1} (PD${+i + 2})`);
      btn.addEventListener("pointerdown", (e) => {
        if (e.button !== 0) return;
        if (e.shiftKey) {
          const latched = !btn.classList.contains("latched");
          btn.classList.toggle("latched", latched);
          pressButton(i, latched);
          if (!latched) delete btn.dataset.local;
          return;
        }
        if (btn.classList.contains("latched")) return;
        btn.setPointerCapture(e.pointerId);
        pressButton(i, true);
      });
      const release = () => {
        if (btn.classList.contains("latched") || !btn.dataset.local) return;
        pressButton(i, false);
      };
      btn.addEventListener("pointerup", release);
      btn.addEventListener("pointercancel", release);
      btn.addEventListener("lostpointercapture", release);
      btn.addEventListener("keydown", (e) => {
        if ((e.key === " " || e.key === "Enter") && !e.repeat) { e.preventDefault(); e.stopPropagation(); pressButton(i, true); }
      });
      btn.addEventListener("keyup", (e) => {
        if (e.key === " " || e.key === "Enter") { e.preventDefault(); e.stopPropagation(); release(); }
      });
      btn.addEventListener("click", (e) => e.preventDefault());
    }
  }

  // ---------------------------------------------------------------------
  // tabs, GPIO, electrical, thermal, safety

  function initTabs() {
    const tabs = $$('[role="tab"]');
    const select = (tab) => {
      for (const t of tabs) {
        const on = t === tab;
        t.setAttribute("aria-selected", String(on));
        t.tabIndex = on ? 0 : -1;
        $(`#${t.getAttribute("aria-controls")}`).hidden = !on;
      }
      if (tab.id === "tab-console") scrollConsole();
    };
    for (const t of tabs) {
      t.addEventListener("click", () => select(t));
      t.addEventListener("keydown", (e) => {
        const i = tabs.indexOf(t);
        let j = null;
        if (e.key === "ArrowRight") j = (i + 1) % tabs.length;
        if (e.key === "ArrowLeft") j = (i - 1 + tabs.length) % tabs.length;
        if (e.key === "Home") j = 0;
        if (e.key === "End") j = tabs.length - 1;
        if (j !== null) { e.preventDefault(); e.stopPropagation(); tabs[j].focus(); select(tabs[j]); }
      });
    }
  }

  const PORTS = [
    ["B", "/machine/mcu/gpiob", ["D8", "Q1 gate", "Aux 0", "Aux 1", "Aux 2", "D13 LED", "XTAL", "XTAL"]],
    ["C", "/machine/mcu/gpioc", ["V1", "V2", "Pot 0", "Pot 1", "A4", "A5", "RST", ""]],
    ["D", "/machine/mcu/gpiod", ["RX", "TX", "Btn 1", "Btn 2", "Btn 3", "Btn 4", "D6", "D7"]],
  ];

  function renderGpio() {
    const host = $("#gpio");
    if (!host.dataset.built) {
      host.dataset.built = "1";
      for (const [name, , fns] of PORTS) {
        const row = el("div", { class: "port", "data-port": name },
          el("div", { class: "pname" }, `PORT${name}`, el("small", { class: "hexv", text: "" })));
        for (let bit = 0; bit < 8; bit++) {
          row.append(el("div", { class: "bit" },
            el("span", { class: "fn", text: fns[bit], title: fns[bit] }),
            el("i", { class: "pin pin-in", "data-bit": String(bit) }),
            `P${name}${bit}`));
        }
        host.append(row);
      }
    }
    for (const [name, path] of PORTS) {
      const o = S.objects[path];
      const row = $(`.port[data-port="${name}"]`, host);
      if (!o || !row) continue;
      const { ddr = 0, port = 0, pin = 0 } = o;
      row.querySelector(".hexv").textContent = `pin ${pin.toString(16).padStart(2, "0")}h`;
      for (const pinEl of $$("i.pin", row)) {
        const m = 1 << +pinEl.dataset.bit;
        let cls = "pin-in", desc = "input";
        if (ddr & m) { cls = port & m ? "pin-out1" : "pin-out0"; desc = port & m ? "output high" : "output low"; }
        else if (port & m) { cls = "pin-pu"; desc = "input with pull-up"; }
        pinEl.className = `pin ${cls}${pin & m ? " lvl1" : ""}`;
        pinEl.title = `P${name}${pinEl.dataset.bit}: ${desc}, reads ${pin & m ? 1 : 0}`;
      }
    }
    const w = S.objects["/machine/mcu/wdt"] || {};
    kv($("#wdt-kv"), [
      ["Watchdog resets", w["reset-count"], ""],
      ["Watchdog interrupts", w["irq-count"], ""],
      ["MCUSR", isNum(w.mcusr) ? `0x${w.mcusr.toString(16).padStart(2, "0")}` : "—", ""],
      ["LED toggles", S.board["led-toggles"], ""],
    ]);
  }

  function kv(host, rows) {
    if (host.childElementCount !== rows.length) {
      host.replaceChildren(...rows.map(([label]) => el("div", {}, el("dt", { text: label, title: label }), el("dd"))));
    }
    rows.forEach(([, value, unit], i) => {
      const dd = host.children[i].lastElementChild;
      const text = value === undefined || value === null ? "—" : String(value);
      if (dd.dataset.v !== text + unit) {
        dd.dataset.v = text + unit;
        dd.replaceChildren(text, unit ? el("small", { text: unit }) : "");
      }
    });
  }

  function renderElectrical() {
    const b = S.board;
    const rows = [
      ["Average current", fixed(b["battery-current"], 4), "A"],
      ["Pulse current", fixed(b["on-current"], 3), "A"],
      ["Adapter current", fixed(b["supply-current"], 4), "A"],
      ["Gate duty", isNum(b["gate-duty"]) ? (b["gate-duty"] * 100).toFixed(2) : "—", "%"],
      ["B+ (V1)", fixed(b.v1, 4), "V"],
      ["B− (V2)", fixed(b.v2, 4), "V"],
      ["ADC0 pin", fixed(b["adc0-voltage"], 4), "V"],
      ["ADC1 pin", fixed(b["adc1-voltage"], 4), "V"],
      ["Pack terminal", fixed(b["battery-voltage"], 4), "V"],
      ["Polarization", isNum(b["battery-polarization"]) ? (b["battery-polarization"] * 1000).toFixed(2) : "—", "mV"],
      ["Charge delivered", isNum(b.charge) ? (b.charge * 1000).toFixed(2) : "—", "mAh"],
      ["Gate on-time", fixed(b["gate-on-time"], 2), "s"],
      ["Highest cell voltage", fixed(b["max-cell-voltage"], 4), "V"],
      ["Highest current", fixed(b["max-current"], 3), "A"],
    ];
    const bat = activeBattery();
    if (bat && S.batteries.model === "qom") {
      const p = bat.properties;
      const prec = (v, n = 5) => (isNum(v) ? +v.toPrecision(n) : null);
      const mill = (v) => (isNum(v) ? (v * 1000).toFixed(2) : null);
      rows.push(
        [`${bat.id} · model`, `${bat.type.replace("li-ion-battery-", "")} · ${p.chemistry || "?"} · ${p.cells ?? "?"}S`, ""],
        [`${bat.id} · pack voltage`, prec(p.voltage), "V"],
        [`${bat.id} · cell voltage`, prec(p["cell-voltage"]), "V"],
        [`${bat.id} · EMF`, prec(p.emf), "V"],
        [`${bat.id} · resistance`, mill(p.resistance), "mΩ"],
        [`${bat.id} · current`, prec(p.current), "A"],
        [`${bat.id} · peak charge current`, prec(p["current-peak"]), "A"],
        [`${bat.id} · charge in / out`, isNum(p["charge-in"]) ? `${mill(p["charge-in"])} / ${mill(p["charge-out"])}` : null, "mAh"],
        [`${bat.id} · energy in`, mill(p["energy-in"]), "mWh"],
        [`${bat.id} · cell voltage range`, isNum(p["min-cell-voltage"]) ? `${p["min-cell-voltage"].toFixed(3)} … ${p["max-cell-voltage"].toFixed(3)}` : null, "V"],
        [`${bat.id} · protection`, p.protection === undefined ? null : p.protection ? `fitted · ${p.trip === "none" ? "closed" : `TRIPPED (${p.trip})`} · ${p.trips ?? 0} trips` : "none", ""],
      );
    }
    kv($("#elec-kv"), rows);
  }

  function renderThermalSafety() {
    const bat = activeBattery();
    const props = (bat && S.batteries.model === "qom") ? bat.properties : null;
    const thermalOk = !!(S.features.thermal && props);
    $("#thermal-empty").hidden = thermalOk;
    $("#thermal-kv").hidden = !thermalOk;
    if (thermalOk) {
      const units = {
        temperature: "°C", ambient: "°C", "max-temperature": "°C", heat: "W",
        "heating-rate": "°C/min", "thermal-mass": "J/K", "thermal-resistance": "K/W",
        "r-temp-coeff": "1/K", "safe-t-runaway": "°C",
      };
      const rows = Object.keys(units)
        .filter((k) => typeof props[k] === "number")
        .map((k) => [k, +props[k].toPrecision(5), units[k]]);
      if (isNum(props["thermal-mass"]) && isNum(props["thermal-resistance"])) {
        rows.push(["time constant", +(props["thermal-mass"] * props["thermal-resistance"] / 60).toPrecision(3), "min"]);
      }
      kv($("#thermal-kv"), rows.length ? rows : [["No thermal properties", "—", ""]]);
    }
    const safetyOk = !!(S.features.safety && props);
    $("#safety-empty").hidden = safetyOk;
    $("#safety-list").hidden = !safetyOk;
    const tag = $("#safety-tag");
    $("#btn-safety-reset").hidden = !safetyOk;
    if (!safetyOk) {
      tag.className = "tag";
      tag.textContent = S.features.safety ? "no battery" : "unavailable";
      return;
    }
    renderSafety(props);
  }

  /* The battery model's safety monitor.  "safety" is the live report
   * {ok, violations, first, time_s, checks: [{name, violated, active, count,
   * first_s, worst, total_s, limit, unit}]}, "safety-spec" the static
   * definition of each check (op, description, when, requirements). */
  function parseJson(v) {
    if (typeof v !== "string") return null;
    try { return JSON.parse(v); } catch (e) { return null; }
  }

  function renderSafety(props) {
    const host = $("#safety-list"), tag = $("#safety-tag");
    const report = parseJson(props.safety);
    const checks = report && Array.isArray(report.checks) ? report.checks : null;
    if (!checks) {
      tag.className = "tag"; tag.textContent = "no data";
      if (host.dataset.sig !== "none") {
        host.dataset.sig = "none";
        host.replaceChildren(el("p", { class: "dim", text: "This battery exports no safety status." }));
      }
      return;
    }
    const spec = {};
    for (const c of (parseJson(props["safety-spec"]) || {}).checks || []) spec[c.name] = c;
    const violated = checks.filter((c) => c.violated).length;
    const active = checks.filter((c) => c.active);
    tag.className = `tag ${violated ? "bad" : "ok"}`;
    tag.textContent = violated ? `${violated} of ${checks.length} violated` : `${checks.length} checks · OK`;
    const num = (v) => +(+v).toPrecision(4);
    // The safe range, i.e. the negation of the violation condition
    const allowed = (c, sp) => {
      const u = c.unit ? ` ${c.unit}` : "";
      const op = sp && sp.op;
      if (Array.isArray(c.limit)) return `${num(c.limit[0])} … ${num(c.limit[1])}${u}`;
      if (typeof c.limit === "number") {
        if (op === "<") return `≥ ${num(c.limit)}${u}`;
        if (op === "true") return `never (${sp.signal.replace(/_/g, " ")})`;
        return `≤ ${num(c.limit)}${u}`;
      }
      return sp && sp.signal ? `never (${sp.signal.replace(/_/g, " ")})` : "";
    };
    const sig = JSON.stringify(checks.map((c) => [c.name, c.active, c.count, c.limit,
      c.worst === null ? null : num(c.worst), Math.round((c.total_s || 0) * 10)]));
    if (host.dataset.sig !== sig) {
      host.dataset.sig = sig;
      host.replaceChildren(...checks.map((c) => {
        const sp = spec[c.name];
        const cls = c.active ? " bad" : c.violated ? " was" : "";
        const when = sp && sp.when && sp.when !== "always" ? ` while ${sp.when}` : "";
        const title = [sp ? `${sp.description}${when}.` : c.name,
          sp && sp.requirements ? `Requirements: ${sp.requirements.join(", ")}` : "",
          sp && sp.hold_s ? `Recorded after ${num(sp.hold_s)} s.` : "",
          c.violated ? `First at T+${c.first_s.toFixed(2)} s; worst ${num(c.worst)}${c.unit ? ` ${c.unit}` : ""}.` : ""]
          .filter(Boolean).join("\n");
        const cnt = c.violated
          ? `${num(c.worst)}${c.unit ? ` ${c.unit}` : ""} · ${c.count}× · ${(c.total_s || 0).toFixed(1)} s`
          : "0×";
        return el("div", { class: `check${cls}`, title },
          el("i", { "aria-hidden": "true" }),
          el("span", {}, c.name, el("span", { class: "lim", text: allowed(c, sp) })),
          el("span", { class: "cnt", text: cnt }));
      }));
    }
    const bad = active.map((c) => c.name).join(", ");
    if (bad && bad !== S.lastSafetyBad) toast("Safety violation", { kind: "bad", sub: bad, timeout: 7000 });
    S.lastSafetyBad = bad;
  }

  function initSafety() {
    $("#btn-safety-reset").addEventListener("click", async () => {
      const bat = activeBattery();
      if (!bat || S.batteries.model !== "qom") return;
      const ok = await setProps([{ path: bat.path, prop: "reset-monitor", value: true }],
        { undoable: false, quiet: true });
      if (ok) {
        S.lastSafetyBad = "";
        toast("Safety monitor reset", { sub: `${bat.id}: violations, statistics and trips cleared` });
      }
    });
  }

  function initElectrical() {
    $("#btn-reset-stats").addEventListener("click", () => setProps([
      { prop: "charge", value: 0 }, { prop: "max-cell-voltage", value: 0 },
      { prop: "max-current", value: 0 }, { prop: "gate-on-time", value: 0 },
    ], { label: "Counters reset", undoable: false }).then((ok) => ok && toast("Counters reset")));
  }

  // ---------------------------------------------------------------------
  // serial console

  const Console = {
    follow: true,
    history: [],
    hpos: 0,
    partial: "",

    append(text, quiet = false) {
      const pre = $("#console");
      const lines = (this.partial + text).split("\n");
      this.partial = lines.pop();
      const frag = document.createDocumentFragment();
      for (const raw of lines) {
        const line = raw.replace(/\r$/, "");
        let cls = null;
        if (/ERROR/.test(line) && !/^state\s*=/.test(line)) cls = "err";
        else if (/^(Battery full|Charging|Trickle charging)/.test(line)) cls = "good";
        else if (/^(Waiting for battery|Calibration|I_full reached|C_max reached|T_max reached)/.test(line)) cls = "note";
        frag.append(cls ? el("span", { class: cls, text: line + "\n" }) : document.createTextNode(line + "\n"));
        firmwareLine(line);
        if (!quiet) this.notify(line);
      }
      pre.append(frag);
      // Bound the DOM: keep the last ~4000 nodes
      while (pre.childNodes.length > 4000) pre.firstChild.remove();
      this.renderPartial();
      scrollConsole();
    },

    /* The unterminated last line, followed by the blinking caret */
    renderPartial() {
      const pre = $("#console");
      let tail = pre.querySelector(".partial");
      if (!tail) {
        tail = el("span", { class: "partial" }, el("span"), el("span", { class: "caret", "aria-hidden": "true" }));
      }
      pre.append(tail);
      tail.firstChild.textContent = this.partial;
    },

    notify(line) {
      if (/ERROR/.test(line) && !/^state\s*=/.test(line)) toast(line.trim(), { kind: "bad", sub: "reported by the firmware", timeout: 7000 });
      else if (/^Battery full/.test(line)) toast("Battery full", { kind: "good" });
      else if (/^(I_full|C_max|T_max) reached/.test(line)) toast(line.trim(), { kind: "good" });
      else if (/^Charging$/.test(line)) toast("Charging started", { kind: "good", timeout: 2500 });
    },

    clear() {
      $("#console").replaceChildren();
      this.partial = "";
      this.renderPartial();
    },
  };

  function scrollConsole() {
    if (!Console.follow) return;
    const pre = $("#console");
    pre.scrollTop = pre.scrollHeight;
  }

  function initConsole() {
    const input = $("#console-line");
    $("#console-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const line = input.value;
      if (line.length > 200) return;
      input.value = "";
      if (line && Console.history.at(-1) !== line) Console.history.push(line);
      Console.hpos = Console.history.length;
      try {
        await api("/api/serial", { line });
        $("#console").append(el("span", { class: "echo", text: `› ${line || "⏎"}\n` }));
        Console.renderPartial();
        scrollConsole();
      } catch (err) { toast("Could not send", { kind: "bad", sub: err.message }); }
    });
    input.addEventListener("keydown", (e) => {
      e.stopPropagation();
      if (e.key === "ArrowUp" && Console.hpos > 0) {
        Console.hpos--; input.value = Console.history[Console.hpos]; e.preventDefault();
      } else if (e.key === "ArrowDown") {
        Console.hpos = Math.min(Console.history.length, Console.hpos + 1);
        input.value = Console.history[Console.hpos] ?? ""; e.preventDefault();
      } else if (e.key === "Escape") { input.blur(); }
    });
    for (const chip of $$(".chip[data-cmd]")) {
      chip.addEventListener("click", () => api("/api/serial", { line: chip.dataset.cmd })
        .catch((err) => toast("Could not send", { kind: "bad", sub: err.message })));
    }
    const follow = $("#btn-autoscroll");
    follow.addEventListener("click", () => {
      Console.follow = !Console.follow;
      follow.setAttribute("aria-pressed", String(Console.follow));
      follow.textContent = Console.follow ? "Follow" : "Paused";
      scrollConsole();
    });
    $("#console").addEventListener("wheel", (e) => {
      const pre = $("#console");
      if (e.deltaY < 0 && Console.follow && pre.scrollHeight > pre.clientHeight) {
        Console.follow = false;
        follow.setAttribute("aria-pressed", "false");
        follow.textContent = "Paused";
      }
    }, { passive: true });
    $("#btn-copy").addEventListener("click", async () => {
      const text = $("#console").textContent;
      try {
        await navigator.clipboard.writeText(text);
        toast("Console copied", { sub: `${text.length} characters` });
      } catch (e) {
        const range = document.createRange();
        range.selectNodeContents($("#console"));
        const sel = getSelection(); sel.removeAllRanges(); sel.addRange(range);
        toast("Console selected", { sub: "press Ctrl+C to copy" });
      }
    });
    $("#btn-clear").addEventListener("click", () => Console.clear());
  }

  // ---------------------------------------------------------------------
  // charts

  const Charts = (() => {
    const MAX = 40000;
    const data = { t: [], cols: {} };
    let windowS = 60;
    let viewEnd = null;
    let hoverT = null;
    let colors = {};
    const charts = [];

    // Series per chart; "axis" picks the left or right scale
    const DEFS = {
      main: {
        series: [
          { key: "battery-current", label: "Current", color: "--live", axis: "left", fill: true, unit: "A", digits: 3 },
          { key: "battery-voltage", label: "Voltage", color: "--ink", axis: "right", unit: "V", digits: 3 },
        ],
        axes: { left: { unit: "A", floor0: true, pad: 0.02 }, right: { unit: "V", pad: 0.02 } },
      },
      soc: {
        series: [{ key: "soc-pct", label: "SoC", color: "--live", axis: "left", fill: true, unit: "%", digits: 1 }],
        axes: { left: { unit: "%", min: 0, max: 100 } },
      },
      duty: {
        series: [{ key: "duty-pct", label: "Duty", color: "--ink-2", axis: "left", step: true, fill: true, unit: "%", digits: 1 }],
        axes: { left: { unit: "%", min: 0, max: 100 } },
      },
    };

    function derive(sample) {
      const out = { ...sample };
      out["soc-pct"] = isNum(sample["battery-soc"]) ? sample["battery-soc"] * 100 : null;
      out["duty-pct"] = isNum(sample["gate-duty"]) ? sample["gate-duty"] * 100 : null;
      return out;
    }

    function push(sample) {
      if (!isNum(sample.time)) return;
      const t = data.t;
      if (t.length && sample.time <= t[t.length - 1]) {
        if (sample.time < t[t.length - 1] - 1) reset();   // a new run
        else return;
      }
      const s = derive(sample);
      t.push(s.time);
      for (const def of Object.values(DEFS)) {
        for (const ser of def.series) {
          (data.cols[ser.key] ||= []).push(isNum(s[ser.key]) ? s[ser.key] : null);
        }
      }
      if (t.length > MAX) {
        const drop = t.length - MAX;
        t.splice(0, drop);
        for (const c of Object.values(data.cols)) c.splice(0, drop);
      }
    }

    function reset() {
      data.t.length = 0;
      for (const c of Object.values(data.cols)) c.length = 0;
      viewEnd = null;
      for (const c of charts) c.dirty = true;
    }

    function lowerBound(arr, x) {
      let lo = 0, hi = arr.length;
      while (lo < hi) { const mid = (lo + hi) >> 1; if (arr[mid] < x) lo = mid + 1; else hi = mid; }
      return lo;
    }

    function niceStep(range, target) {
      const raw = range / Math.max(1, target);
      const p = 10 ** Math.floor(Math.log10(raw || 1));
      const f = raw / p;
      return (f < 1.5 ? 1 : f < 3 ? 2 : f < 7 ? 5 : 10) * p;
    }

    function fmtT(t, span) {
      if (span <= 90) return `${t.toFixed(span < 15 ? 1 : 0)}s`;
      const h = Math.floor(t / 3600), m = Math.floor(t / 60) % 60, s = Math.floor(t % 60);
      return h ? `${h}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}` : `${m}:${String(s).padStart(2, "0")}`;
    }

    function withAlpha(color, a) {
      const c = (color || "").trim();
      if (c.startsWith("#")) {
        let hex = c.slice(1);
        if (hex.length === 3) hex = [...hex].map((x) => x + x).join("");
        const n = parseInt(hex.slice(0, 6), 16);
        return `rgba(${(n >> 16) & 255}, ${(n >> 8) & 255}, ${n & 255}, ${a})`;
      }
      const m = c.match(/rgba?\(([^)]+)\)/);
      if (m) {
        const [r, g, b] = m[1].split(/[\s,/]+/).filter(Boolean);
        return `rgba(${r}, ${g}, ${b}, ${a})`;
      }
      return c;
    }

    /* Resolve CSS colours (color-mix included) to rgb() through the DOM */
    function resolveColor(name) {
      const probe = document.createElement("span");
      probe.style.color = `var(${name})`;
      probe.hidden = true;
      document.body.append(probe);
      const rgb = getComputedStyle(probe).color;
      probe.remove();
      // color-mix() computes to color(srgb r g b [/ a]) with 0..1 channels
      const m = (rgb || "").match(/^color\(srgb\s+([\d.e+-]+)\s+([\d.e+-]+)\s+([\d.e+-]+)(?:\s*\/\s*([\d.e+-]+))?\)$/);
      if (m) {
        const [r, g, b] = [m[1], m[2], m[3]].map((x) => Math.round(clamp(+x, 0, 1) * 255));
        return `rgba(${r}, ${g}, ${b}, ${m[4] === undefined ? 1 : +m[4]})`;
      }
      return rgb || "#888";
    }

    function recolor() {
      colors = {};
      for (const v of ["--live", "--ink", "--ink-2", "--ink-3", "--line", "--line-hi", "--card-hi", "--fault"]) {
        colors[v] = resolveColor(v);
      }
      colors.mono = css("--mono") || "monospace";
      for (const c of charts) c.dirty = true;
    }

    class Chart {
      constructor(fig) {
        this.fig = fig;
        this.def = DEFS[fig.dataset.chart];
        this.canvas = fig.querySelector("canvas");
        this.ctx = this.canvas.getContext("2d");
        this.dirty = true;
        new ResizeObserver(() => this.resize()).observe(this.canvas);
        this.canvas.addEventListener("pointermove", (e) => {
          const r = this.canvas.getBoundingClientRect();
          const x = e.clientX - r.left;
          hoverT = this.view && this.plot && x >= this.plot.x0 && x <= this.plot.x1
            ? this.view.t0 + (x - this.plot.x0) / (this.plot.x1 - this.plot.x0) * (this.view.t1 - this.view.t0)
            : null;
          for (const c of charts) c.dirty = true;
        });
        this.canvas.addEventListener("pointerleave", () => { hoverT = null; for (const c of charts) c.dirty = true; });
        this.resize();
      }

      resize() {
        const dpr = window.devicePixelRatio || 1;
        const w = this.canvas.clientWidth, h = this.canvas.clientHeight;
        if (!w || !h) return;
        this.canvas.width = Math.round(w * dpr);
        this.canvas.height = Math.round(h * dpr);
        this.w = w; this.h = h; this.dpr = dpr;
        this.dirty = true;
      }

      range(axisName, i0, i1) {
        const ax = this.def.axes[axisName];
        if (ax.min !== undefined && ax.max !== undefined) return [ax.min, ax.max];
        let mn = Infinity, mx = -Infinity;
        for (const s of this.def.series) {
          if (s.axis !== axisName) continue;
          const col = data.cols[s.key] || [];
          for (let i = i0; i < i1; i++) {
            const v = col[i];
            if (v !== null && v !== undefined) { if (v < mn) mn = v; if (v > mx) mx = v; }
          }
        }
        if (!Number.isFinite(mn)) { mn = 0; mx = 1; }
        if (ax.floor0) mn = Math.min(0, mn);
        const pad = Math.max((mx - mn) * 0.12, ax.pad || 0.01);
        return [ax.floor0 && mn >= 0 ? mn : mn - pad, mx + pad];
      }

      draw(t0, t1) {
        const { ctx, w, h, def } = this;
        if (!w) return;
        ctx.setTransform(this.dpr, 0, 0, this.dpr, 0, 0);
        ctx.clearRect(0, 0, w, h);
        const right = !!def.axes.right;
        const plot = this.plot = { x0: 42, x1: w - (right ? 44 : 8), y0: 8, y1: h - 17 };
        this.view = { t0, t1 };
        const X = (t) => plot.x0 + (t - t0) / (t1 - t0 || 1) * (plot.x1 - plot.x0);
        const i0 = Math.max(0, lowerBound(data.t, t0) - 1);
        const i1 = Math.min(data.t.length, lowerBound(data.t, t1) + 1);
        const scales = {};
        for (const name of Object.keys(def.axes)) {
          const [lo, hi] = this.range(name, i0, i1);
          scales[name] = { lo, hi, Y: (v) => plot.y1 - (v - lo) / (hi - lo || 1) * (plot.y1 - plot.y0) };
        }

        // grid (left scale) and labels
        ctx.font = `10px ${colors.mono}`;
        ctx.lineWidth = 1;
        const nTicks = Math.max(2, Math.floor((plot.y1 - plot.y0) / 34));
        for (const [name, sc] of Object.entries(scales)) {
          const step = niceStep(sc.hi - sc.lo, nTicks);
          const digits = step >= 1 ? 0 : Math.min(3, Math.ceil(-Math.log10(step) - 1e-9));
          ctx.textBaseline = "middle";
          ctx.textAlign = name === "left" ? "right" : "left";
          for (let v = Math.ceil(sc.lo / step) * step; v <= sc.hi + 1e-9; v += step) {
            const y = Math.round(sc.Y(v)) + 0.5;
            if (name === "left") {
              ctx.strokeStyle = withAlpha(colors["--line"], 1);
              ctx.beginPath(); ctx.moveTo(plot.x0, y); ctx.lineTo(plot.x1, y); ctx.stroke();
            }
            const ser = def.series.find((s) => s.axis === name);
            ctx.fillStyle = right ? withAlpha(colors[ser.color], 0.85) : colors["--ink-3"];
            ctx.fillText(v.toFixed(digits), name === "left" ? plot.x0 - 6 : plot.x1 + 6, y);
          }
        }
        const span = t1 - t0;
        const xstep = niceStep(span, Math.max(2, Math.floor((plot.x1 - plot.x0) / 86)));
        ctx.textAlign = "center"; ctx.textBaseline = "top";
        for (let t = Math.ceil(t0 / xstep) * xstep; t <= t1 + 1e-9; t += xstep) {
          const x = Math.round(X(t)) + 0.5;
          ctx.strokeStyle = withAlpha(colors["--line"], 0.7);
          ctx.beginPath(); ctx.moveTo(x, plot.y0); ctx.lineTo(x, plot.y1); ctx.stroke();
          ctx.fillStyle = colors["--ink-3"];
          ctx.fillText(fmtT(t, span), x, plot.y1 + 4);
        }

        // series
        ctx.save();
        ctx.beginPath(); ctx.rect(plot.x0, plot.y0 - 3, plot.x1 - plot.x0, plot.y1 - plot.y0 + 6); ctx.clip();
        const dense = (plot.x1 - plot.x0) / Math.max(1, i1 - i0) < 0.5;
        for (const s of def.series) {
          const col = data.cols[s.key] || [];
          const { Y, lo } = scales[s.axis];
          const color = colors[s.color] || "#888";
          const pts = [];
          if (!dense) {
            for (let i = i0; i < i1; i++) if (col[i] !== null && col[i] !== undefined) pts.push([X(data.t[i]), Y(col[i])]);
          } else {
            // min/max per pixel column keeps spikes visible
            let b = null;
            const flush = () => b && pts.push([b.x, Y(b.first)], [b.x, Y(b.mn)], [b.x, Y(b.mx)], [b.x, Y(b.last)]);
            for (let i = i0; i < i1; i++) {
              const v = col[i];
              if (v === null || v === undefined) continue;
              const x = Math.round(X(data.t[i]));
              if (!b || b.x !== x) { flush(); b = { x, first: v, last: v, mn: v, mx: v }; }
              else { b.last = v; if (v < b.mn) b.mn = v; if (v > b.mx) b.mx = v; }
            }
            flush();
          }
          if (!pts.length) continue;
          const path = new Path2D();
          path.moveTo(pts[0][0], pts[0][1]);
          for (let k = 1; k < pts.length; k++) {
            if (s.step) path.lineTo(pts[k][0], pts[k - 1][1]);
            path.lineTo(pts[k][0], pts[k][1]);
          }
          if (s.fill) {
            const area = new Path2D(path);
            const base = Y(Math.max(lo, 0));
            area.lineTo(pts[pts.length - 1][0], base);
            area.lineTo(pts[0][0], base);
            area.closePath();
            const g = ctx.createLinearGradient(0, plot.y0, 0, plot.y1);
            g.addColorStop(0, withAlpha(color, 0.30));
            g.addColorStop(1, withAlpha(color, 0.01));
            ctx.fillStyle = g;
            ctx.fill(area);
          }
          ctx.strokeStyle = color;
          ctx.lineWidth = s.axis === "right" ? 1.5 : 1.9;
          ctx.lineJoin = "round";
          ctx.stroke(path);
          if (i1 === data.t.length) {
            const [lx, ly] = pts[pts.length - 1];
            ctx.fillStyle = withAlpha(color, 0.25);
            ctx.beginPath(); ctx.arc(lx, ly, 6, 0, Math.PI * 2); ctx.fill();
            ctx.fillStyle = color;
            ctx.beginPath(); ctx.arc(lx, ly, 2.8, 0, Math.PI * 2); ctx.fill();
          }
        }
        ctx.restore();

        // hover cursor and readout, shared by all charts
        if (hoverT !== null && hoverT >= t0 && hoverT <= t1 && data.t.length) {
          const idx = clamp(lowerBound(data.t, hoverT), 0, data.t.length - 1);
          const j = idx > 0 && Math.abs(data.t[idx - 1] - hoverT) < Math.abs(data.t[idx] - hoverT) ? idx - 1 : idx;
          const x = Math.round(X(data.t[j])) + 0.5;
          ctx.strokeStyle = colors["--ink-2"]; ctx.setLineDash([3, 3]);
          ctx.beginPath(); ctx.moveTo(x, plot.y0); ctx.lineTo(x, plot.y1); ctx.stroke(); ctx.setLineDash([]);
          const rows = [{ text: `T+ ${hms(data.t[j], true)}`, color: colors["--ink-3"] }];
          for (const s of def.series) {
            const v = (data.cols[s.key] || [])[j];
            if (v === null || v === undefined) continue;
            rows.push({ text: `${s.label}  ${v.toFixed(s.digits)} ${s.unit}`, color: colors[s.color] });
            ctx.fillStyle = colors[s.color];
            ctx.beginPath(); ctx.arc(x, scales[s.axis].Y(v), 3.2, 0, Math.PI * 2); ctx.fill();
          }
          ctx.font = `11px ${colors.mono}`;
          const bw = Math.max(...rows.map((r) => ctx.measureText(r.text).width)) + 16;
          const bh = rows.length * 15 + 8;
          let bx = x + 10; if (bx + bw > plot.x1) bx = x - 10 - bw;
          const by = plot.y0 + 2;
          ctx.fillStyle = withAlpha(colors["--card-hi"], 0.95); ctx.strokeStyle = colors["--line-hi"];
          ctx.beginPath();
          if (ctx.roundRect) ctx.roundRect(bx, by, bw, bh, 6); else ctx.rect(bx, by, bw, bh);
          ctx.fill(); ctx.stroke();
          ctx.textAlign = "left"; ctx.textBaseline = "top";
          rows.forEach((r, k) => { ctx.fillStyle = r.color; ctx.fillText(r.text, bx + 8, by + 5 + k * 15); });
        }
        this.dirty = false;
      }
    }

    let lastKey = null;
    function frame() {
      const t = data.t;
      if (t.length) {
        const latest = t[t.length - 1];
        if (viewEnd === null || latest < viewEnd - 5) viewEnd = latest;
        viewEnd += (latest - viewEnd) * 0.2;
        if (Math.abs(latest - viewEnd) < 1e-3) viewEnd = latest;
        const first = t[0];
        let end = viewEnd, start;
        if (windowS) start = end - windowS;
        else { start = first; if (end - start < 5) end = start + 5; }
        const key = `${start.toFixed(4)}|${end.toFixed(4)}`;
        if (key !== lastKey) { lastKey = key; for (const c of charts) c.dirty = true; }
        for (const c of charts) if (c.dirty) c.draw(start, end);
      } else {
        for (const c of charts) if (c.dirty) c.draw(0, windowS || 10);
      }
      requestAnimationFrame(frame);
    }

    function init() {
      recolor();
      for (const fig of $$(".chart")) charts.push(new Chart(fig));
      const seg = $("#window");
      const select = (w) => {
        windowS = w;
        for (const b of $$("button", seg)) b.setAttribute("aria-checked", String(+b.dataset.window === w));
        for (const c of charts) c.dirty = true;
      };
      seg.addEventListener("click", (e) => {
        const b = e.target.closest("button[data-window]");
        if (b) select(+b.dataset.window);
      });
      select(60);
      requestAnimationFrame(frame);
    }

    return { init, push, reset, recolor };
  })();

  // ---------------------------------------------------------------------
  // data flow

  function applyStatus(st) {
    if (!st) return;
    const prev = S.status || {};
    if (S.run !== null && st.run !== S.run) {
      Charts.reset();
      Console.clear();
      S.lastSerialOffset = 0;
      S.wdtResets = null;
      S.batteryConnected = null;
      S.undo.length = 0;
      S.fw = { state: "boot", detail: "" };
      S.cellKey = null;
    }
    if (prev.state === "running" && st.state === "stopped") {
      toast("QEMU stopped", { kind: "bad", sub: st.error || "", timeout: 10000 });
    }
    S.run = st.run;
    S.status = st;
    S.statusAt = performance.now();
    renderStatus();
  }

  function applyState(snap) {
    if (!snap || !snap.objects) return;
    applyStatus(snap.status);
    S.objects = snap.objects;
    S.board = snap.objects[BOARD] || {};
    S.batteries = snap.batteries || S.batteries;
    const b = S.board;

    // Events worth a toast
    const conn = b["battery-connected"];
    if (S.batteryConnected !== null && conn !== S.batteryConnected && performance.now() > S.expectConn) {
      if (conn) toast("Battery inserted", { kind: "good" });
      else toast("Battery removed", { kind: "bad", sub: "the charger output is open", action: { label: "Insert", run: () => insertEject("insert") } });
    }
    S.batteryConnected = conn;
    const wdt = (snap.objects["/machine/mcu/wdt"] || {})["reset-count"];
    if (isNum(S.wdtResets) && isNum(wdt) && wdt > S.wdtResets) {
      toast("Watchdog reset", { kind: "bad", sub: `${wdt} so far` });
    }
    S.wdtResets = wdt;

    Charts.push({ time: b.time, ...b });
    if (!S.paramInputs && S.batteries.model === "board") buildParams();
    renderSchematic();
    renderBigs();
    renderBay();
    renderFaults();
    renderPanel();
    refreshKnobs();
    renderGpio();
    renderElectrical();
    renderThermalSafety();
    renderFirmware();
    tickClocks();
  }

  function renderBigs() {
    const b = S.board;
    const [i, u] = amps(b["battery-current"]);
    const set = (id, text) => { const n = $(id); if (n.textContent !== text) n.textContent = text; };
    set("#big-i", i); set("#big-i-u", u);
    set("#big-v", fixed(b["battery-voltage"], 3));
    set("#big-d", isNum(b["gate-duty"]) ? (b["gate-duty"] * 100).toFixed(1) : "—");
  }

  function applySerial(msg) {
    if (!msg || typeof msg.text !== "string" || !isNum(msg.offset)) return;
    // Each (re)connect starts with the whole log at offset 0: replayed lines
    // update the console and the charger state but raise no toasts
    const replay = S.replay && msg.offset === 0;
    if (replay) {
      S.replay = false;
      if (S.lastSerialOffset > 0) {
        Console.clear();
        S.fw = { state: "boot", detail: "" };
        S.lastSerialOffset = 0;
      }
    }
    let text = msg.text;
    const end = msg.offset + text.length;
    if (end <= S.lastSerialOffset) return;
    if (msg.offset < S.lastSerialOffset) text = text.slice(S.lastSerialOffset - msg.offset);
    Console.append(text, replay);
    S.lastSerialOffset = end;
    renderFirmware();
  }

  async function loadInfo() {
    try {
      S.info = await api("/api/info");
      S.features = S.info.features || {};
      const panel = !!S.features.panel;
      $("#panel-note").hidden = panel;
      for (const k of knobs) {
        if (["pot0", "pot1", "mcu-temperature"].includes(k.prop)) k.host.classList.toggle("disabled", !panel);
      }
      for (const b of $$(".tact")) b.disabled = !panel;
      if (S.batteries.model !== (S.features.battery_model || "board")) { S.paramInputs = null; S.cellKey = null; }
      applyStatus(S.info.status);
    } catch (e) {
      toast("Could not load the configuration", { kind: "bad", sub: e.message });
    }
  }

  async function loadHistory() {
    try {
      const h = await api("/api/history?since=-1");
      Charts.reset();
      for (const s of h.samples) Charts.push(s);
    } catch (e) { /* the live stream fills the charts anyway */ }
  }

  function connect() {
    const es = new EventSource("/api/stream");
    S.replay = true;
    es.addEventListener("open", async () => {
      S.connected = true;
      renderStatus();
      await loadInfo();
      await loadHistory();
    });
    es.addEventListener("error", () => {
      if (S.connected) toast("Connection to the dashboard server lost", { kind: "bad", sub: "reconnecting…" });
      S.connected = false;
      S.replay = true;
      renderStatus();
    });
    es.addEventListener("state", (e) => applyState(JSON.parse(e.data)));
    es.addEventListener("serial", (e) => applySerial(JSON.parse(e.data)));
    es.addEventListener("status", (e) => applyStatus(JSON.parse(e.data)));
  }

  // ---------------------------------------------------------------------
  // keyboard

  function initKeys() {
    const typing = (t) => t && (t.tagName === "INPUT" || t.tagName === "SELECT" || t.tagName === "TEXTAREA" || t.isContentEditable);
    document.addEventListener("keydown", (e) => {
      if (typing(e.target) || e.altKey) return;
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "z") { e.preventDefault(); undo(); return; }
      if (e.ctrlKey || e.metaKey) return;
      if ($("dialog[open]")) return;
      if (e.key === " " && !(e.target instanceof HTMLButtonElement)) { e.preventDefault(); if (!e.repeat) togglePause(); }
      else if (e.key === "r" || e.key === "R") { if (!e.repeat) resetMcu(); }
      else if (e.key === "t" || e.key === "T") toggleTheme();
      else if (e.key === "?") $("#dlg-help").showModal();
      else if (e.key === "/") { e.preventDefault(); $("#tab-console").click(); $("#console-line").focus(); }
      else if (/^[1-4]$/.test(e.key)) { if (!e.repeat) pressButton(+e.key - 1, true); }
    });
    document.addEventListener("keyup", (e) => {
      if (typing(e.target)) return;
      if (/^[1-4]$/.test(e.key)) {
        const btn = $(`.tact[data-button="${+e.key - 1}"]`);
        if (btn && !btn.classList.contains("latched")) pressButton(+e.key - 1, false);
      }
    });
  }

  // ---------------------------------------------------------------------

  function init() {
    try {
      const theme = localStorage.getItem("lc-theme");
      if (theme === "light" || theme === "dark") document.documentElement.dataset.theme = theme;
    } catch (e) { /* private mode */ }
    for (const host of $$(".knob")) knobs.push(new Knob(host));
    initHeader();
    initRestartDialog();
    initBay();
    initFaults();
    initScenarios();
    initPanel();
    initTabs();
    initElectrical();
    initSafety();
    initConsole();
    initKeys();
    Charts.init();
    renderStatus();
    setInterval(tickClocks, 250);
    connect();
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
})();
