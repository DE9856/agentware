// Agentware dashboard: polls the local server and appends trace rows.
// Rows arrive as HTML already escaped by src/dashboard/render.py; every
// other value from the server is set with textContent, never as HTML.
"use strict";

(function () {
  const $ = (id) => document.getElementById(id);
  const log = $("log"), runSel = $("run"), conn = $("conn"), banner = $("banner");
  const state = { run: null, offset: 0, pinned: false, busy: false, armed: null, armTimer: null,
                  mode: null, replayOf: "", seen: null };

  // Replay mode (python -m src.dashboard --trace ...): no Kill controls, no
  // kill-flag banner, a "REPLAY of <file>" badge instead of "live".
  function setMode(data) {
    if (state.mode) return;
    state.mode = data.mode === "replay" ? "replay" : "live";
    state.replayOf = String(data.replay_of || "");
    if (state.mode === "replay") {
      $("controls").hidden = true;
      banner.hidden = true;
      $("mode-sub").textContent = "replay";
      document.title = "Agentware: replay of " + state.replayOf;
    } else {
      $("controls").hidden = false;
    }
  }

  async function getJSON(url, opts) {
    const r = await fetch(url, Object.assign({ cache: "no-store" }, opts || {}));
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(data.error || ("HTTP " + r.status));
    return data;
  }

  function setConn(ok, text) {
    if (ok && state.mode === "replay") {
      conn.textContent = "REPLAY of " + state.replayOf;
      conn.className = "conn replay";
      return;
    }
    conn.textContent = text;
    conn.className = "conn " + (ok ? "live" : "down");
  }

  function resetLog() {
    log.replaceChildren();
    state.offset = 0;
    updateStats();
  }

  function updateStats() {
    const n = (sel) => String(log.querySelectorAll(sel).length);
    $("n-llm").textContent = n(".ev.type-tool_call.origin-llm");
    $("n-agent").textContent = n(".ev.type-tool_call.origin-agent");
    $("n-block").textContent = n(".ev.blocked");
    $("n-all").textContent = n(".ev");
    // Live cost: the latest decide row holds the run's token total so far.
    let tokens = 0;
    for (const el of log.querySelectorAll(".ev[data-tokens]")) {
      tokens = Math.max(tokens, Number(el.dataset.tokens) || 0);
    }
    $("n-tokens").textContent = tokens.toLocaleString("en-US");
  }

  function showKill(info, label) {
    if (!info || state.mode !== "live") { banner.hidden = true; banner.textContent = ""; return; }
    banner.hidden = false;
    banner.textContent = "KILLED " + label + "  (source: " + (info.source || "?") +
      ", by: " + (info.by || "?") + ")  " + (info.reason || "");
  }

  async function refreshRuns() {
    let data;
    try { data = await getJSON("/api/runs"); }
    catch (e) { setConn(false, "server unreachable"); return; }
    setMode(data);
    setConn(true, "live");
    const runs = data.runs || [];
    const ids = runs.map((r) => r.run_id);
    // Follow on: a trace file that wasn't there at the last listing is a new
    // run. Switch to it (newest first), even if another run was picked.
    const fresh = state.seen ? ids.filter((id) => !state.seen.has(id)) : [];
    state.seen = new Set(ids);
    if (fresh.length && $("follow").checked && fresh[0] !== state.run) {
      state.run = fresh[0];
      state.pinned = false;
      resetLog();
    } else if (!ids.includes(state.run) || (!state.pinned && $("follow").checked)) {
      // Nothing shown yet (or its file is gone), or following the newest run.
      const newest = ids.length ? ids[0] : null;
      if (newest !== state.run) { state.run = newest; resetLog(); }
    }
    runSel.replaceChildren();
    for (const r of runs) {
      const opt = document.createElement("option");
      opt.value = r.run_id;
      opt.textContent = r.run_id + (r.killed ? "  [KILLED]" : "");
      if (r.run_id === state.run) opt.selected = true;
      runSel.appendChild(opt);
    }
    const empty = $("empty");
    if (!runs.length && !empty) {
      const p = document.createElement("p");
      p.id = "empty"; p.className = "empty";
      p.textContent = state.mode === "replay" ? "No runs in this trace."
                                              : "No trace files yet in the traces folder.";
      log.replaceChildren(p);
    }
    const cur = runs.find((r) => r.run_id === state.run);
    if (data.all_killed) showKill(data.all_killed, "ALL runs");
    else showKill(cur && cur.kill, state.run || "");
  }

  async function poll() {
    if (!state.run || state.busy) return;
    state.busy = true;
    const run = state.run;
    let more = false;
    try {
      const q = "/api/events?run=" + encodeURIComponent(run) + "&offset=" + state.offset;
      const data = await getJSON(q);
      if (run !== state.run) return;                 // switched runs meanwhile
      if (data.reset) resetLog();
      const empty = $("empty");
      if (empty) empty.remove();
      if (data.html) {
        const atBottom = window.innerHeight + window.scrollY >= document.body.scrollHeight - 40;
        // Server-escaped by render.py; CSP blocks inline script as a second layer.
        log.insertAdjacentHTML("beforeend", data.html);
        updateStats();
        if ($("follow").checked && atBottom) window.scrollTo(0, document.body.scrollHeight);
      }
      state.offset = data.offset;
      more = data.more === true;
      setConn(true, "live");
    } catch (e) {
      setConn(false, "poll failed: " + e.message);
    } finally {
      state.busy = false;
    }
    if (more) setTimeout(poll, 50);   // rows already due (e.g. --replay-speed 0): fetch the rest now
  }

  async function sendKill(runId) {
    const msg = $("kill-msg");
    try {
      const data = await getJSON("/api/kill", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ run_id: runId, reason: $("reason").value }),
      });
      msg.textContent = "Kill flag written: " + data.flag;
      msg.className = "msg ok";
      refreshRuns();
    } catch (e) {
      msg.textContent = "Kill failed: " + e.message;
      msg.className = "msg err";
    }
  }

  // Two clicks to kill. No browser confirm dialog: it would block browser automation.
  function armedClick(btn, target, label) {
    const msg = $("kill-msg");
    if (state.armed === btn) {
      clearTimeout(state.armTimer);
      state.armed = null;
      btn.textContent = label;
      sendKill(target());
      return;
    }
    const id = target();
    if (!id) { msg.textContent = "No run selected"; msg.className = "msg err"; return; }
    state.armed = btn;
    btn.textContent = "Click again to kill " + id;
    clearTimeout(state.armTimer);
    state.armTimer = setTimeout(() => { state.armed = null; btn.textContent = label; }, 4000);
  }

  $("kill-run").addEventListener("click", (e) =>
    armedClick(e.currentTarget, () => state.run, "Kill this run"));
  $("kill-all").addEventListener("click", (e) =>
    armedClick(e.currentTarget, () => "ALL", "Kill ALL runs"));
  $("hide-internal").addEventListener("change", (e) =>
    log.classList.toggle("hide-internal", e.currentTarget.checked));
  runSel.addEventListener("change", () => {
    state.run = runSel.value;
    state.pinned = true;
    resetLog();
    poll();
  });

  // One tick a second: list runs (and switch to a new one), then fetch rows,
  // so a fresh run shows within one poll.
  let ticking = false;
  async function tick() {
    if (ticking) return;
    ticking = true;
    try { await refreshRuns(); await poll(); } finally { ticking = false; }
  }
  tick();
  setInterval(tick, 1000);
})();
