(function () {
  "use strict";

  const fmtInt = new Intl.NumberFormat("en-US", { maximumFractionDigits: 0 });
  const fmtMina = new Intl.NumberFormat("en-US", { maximumFractionDigits: 0 });
  const fmtUsd = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", maximumFractionDigits: 2 });
  const fmtPrice = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", minimumFractionDigits: 4, maximumFractionDigits: 5 });

  let state = {
    stakingMina: null,
    minaUsd: null,
    treasuryMina: 1000000,
    modifierBp: 500,
    bondRateBp: 100,
  };

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function dtCurve(x, c) {
    const v = Math.max(0, Math.min(1, x));
    if (v === 0) return 0;
    if (v === 1) return 1;
    return v / (v + c * (1 - v));
  }

  function calcThreshold(askMina) {
    const ask = Math.max(0, Number(askMina) || 0);
    const ratio = Math.min(ask / state.treasuryMina, 1);
    const partBpBase = 2000 + (5000 - 2000) * dtCurve(ratio, 0.05);
    const appBp = 5100 + (7000 - 5100) * dtCurve(ratio, 0.10);
    const partPct = (partBpBase / 10000) * (state.modifierBp / 10000) * 100;
    const appPct = appBp / 100;
    const bondMina = ask * (state.bondRateBp / 10000);
    return {
      ask,
      sharePct: ratio * 100,
      partPct,
      appPct,
      bondMina,
      partMina: state.stakingMina != null ? state.stakingMina * (partPct / 100) : null,
      usd: state.minaUsd != null ? ask * state.minaUsd : null,
      bondUsd: state.minaUsd != null ? bondMina * state.minaUsd : null,
    };
  }

  function syncSliderVisual(slider) {
    slider.style.setProperty("--attr-min", slider.min || "0");
    slider.style.setProperty("--attr-max", slider.max || "100");
    slider.style.setProperty("--control-value", slider.value);
    slider.setAttribute("aria-valuetext", `${fmtMina.format(Number(slider.value))} MINA`);
  }

  function updateCalculator(rawAsk) {
    const ask = Math.max(0, Math.min(state.treasuryMina, Number(rawAsk) || 0));
    const r = calcThreshold(ask);
    document.getElementById("dt-ask-output").textContent = `${fmtMina.format(r.ask)} MINA`;
    document.getElementById("dt-share-badge").textContent = `${r.sharePct.toFixed(1)}% of pool`;
    document.getElementById("dt-usd").textContent = r.usd != null ? fmtUsd.format(r.usd) : "Unavailable";
    document.getElementById("dt-bond").textContent = r.bondUsd != null
      ? `${fmtMina.format(r.bondMina)} MINA (${fmtUsd.format(r.bondUsd)})`
      : `${fmtMina.format(r.bondMina)} MINA`;
    document.getElementById("dt-part").textContent = r.partMina != null
      ? `${r.partPct.toFixed(2)}% (~${fmtMina.format(r.partMina)} MINA)`
      : `${r.partPct.toFixed(2)}%`;
    document.getElementById("dt-app").textContent = `${r.appPct.toFixed(2)}%`;
  }

  function initCalculator() {
    const slider = document.getElementById("dt-slider");
    const num = document.getElementById("dt-number");
    slider.addEventListener("input", () => {
      num.value = slider.value;
      syncSliderVisual(slider);
      updateCalculator(slider.value);
    });
    num.addEventListener("input", () => {
      const val = Math.max(0, Math.min(state.treasuryMina, Number(num.value) || 0));
      slider.value = String(Math.max(Number(slider.min), Math.min(Number(slider.max), val)));
      syncSliderVisual(slider);
      updateCalculator(val);
    });
    syncSliderVisual(slider);
  }

  function statusClass(status) {
    if (status === "healthy" || status === "SYNCED") return "status-healthy";
    if (status === "degraded" || status === "BOOTSTRAP") return "status-degraded";
    return "status-critical";
  }

  function renderSummary(snap) {
    const cons = snap.consensus;
    const main = cons.mainnet;
    const ct = main.consensus_time_now || {};
    const cfg = main.consensus_config || {};
    const badge = document.getElementById("overall-badge");
    badge.className = `status-pill ${statusClass(cons.overall_status)}`;
    badge.textContent = `Status: ${cons.overall_status.toUpperCase()}`;

    document.getElementById("updated-at").textContent = `Collected ${snap.collected_at}`;
    document.getElementById("kpi-height").textContent = main.tip_block_height != null ? fmtInt.format(main.tip_block_height) : "-";
    const shortHash = main.tip_state_hash ? `${main.tip_state_hash.slice(0, 14)}...${main.tip_state_hash.slice(-6)}` : "-";
    document.getElementById("kpi-hash").textContent = `hash: ${shortHash}`;

    const slotsPerEpoch = cfg.slots_per_epoch || 7140;
    const slot = ct.slot != null ? ct.slot : 0;
    document.getElementById("kpi-epoch").textContent = ct.epoch != null ? `Epoch ${ct.epoch}` : "-";
    document.getElementById("kpi-slot-label").textContent = ct.slot != null
      ? `Slot ${fmtInt.format(slot)} / ${fmtInt.format(slotsPerEpoch)} (${((slot / slotsPerEpoch) * 100).toFixed(1)}%)`
      : "Slot -";
    const prog = document.getElementById("epoch-progress");
    prog.max = slotsPerEpoch;
    prog.value = Math.min(slot, slotsPerEpoch);

    document.getElementById("kpi-staking").textContent = main.staking_epoch_total_mina != null
      ? `${fmtMina.format(main.staking_epoch_total_mina)} MINA`
      : "-";
    document.getElementById("kpi-staking-hash").textContent = main.staking_epoch_ledger_hash
      ? `ledger: ${main.staking_epoch_ledger_hash.slice(0, 14)}...`
      : "ledger: -";

    const conflictLabel = main.hash_conflicts && main.hash_conflicts.length > 0 ? "conflict" : "no fork";
    document.getElementById("kpi-consensus").textContent = `${main.nodes_synced}/${main.nodes_total} (${conflictLabel})`;
    document.getElementById("kpi-price").textContent = snap.market && snap.market.mina_usd != null
      ? `MINA/USD: ${fmtPrice.format(snap.market.mina_usd)} (${snap.market.source})`
      : "MINA/USD: unavailable";
  }

  function renderFindings(snap) {
    const list = document.getElementById("findings-list");
    list.replaceChildren();
    const findings = snap.consensus.findings || [];
    if (findings.length === 0) {
      const li = el("li", "finding finding-healthy");
      li.appendChild(el("span", "finding-level", "ok"));
      li.appendChild(el("span", "", "All monitored mainnet/devnet daemons and archive probes are healthy with zero hash conflicts or drift."));
      list.appendChild(li);
      return;
    }
    for (const f of findings) {
      const li = el("li", `finding finding-${f.level}`);
      li.appendChild(el("span", "finding-level", f.level));
      li.appendChild(el("span", "", f.message));
      list.appendChild(li);
    }
  }

  function renderEndpoints(snap) {
    const tbody = document.getElementById("endpoints-tbody");
    tbody.replaceChildren();
    for (const ep of snap.endpoints || []) {
      const tr = document.createElement("tr");
      const nameCell = document.createElement("th");
      nameCell.scope = "row";
      nameCell.appendChild(el("div", "", ep.label));
      nameCell.appendChild(el("div", "muted mono", ep.operator));
      tr.appendChild(nameCell);

      tr.appendChild(el("td", "mono", `${ep.network} / ${ep.kind}`));

      const stTd = document.createElement("td");
      let label = "DOWN";
      let cls = "status-critical";
      if (ep.reachable) {
        if (ep.kind === "daemon") {
          label = ep.sync_status || "UNKNOWN";
          cls = statusClass(ep.sync_status);
        } else if (ep.lag_blocks != null) {
          label = ep.lag_blocks >= 500 ? "STALE" : ep.lag_blocks >= 50 ? "LAGGING" : "OK";
          cls = ep.lag_blocks >= 500 ? "status-critical" : ep.lag_blocks >= 50 ? "status-degraded" : "status-healthy";
        } else {
          label = ep.events_api_ok ? "API OK" : "ERROR";
          cls = ep.events_api_ok ? "status-healthy" : "status-degraded";
        }
      }
      stTd.appendChild(el("span", `status-pill ${cls}`, label));
      tr.appendChild(stTd);

      let heightText = "-";
      if (ep.kind === "daemon" && ep.tip_block_height != null) {
        heightText = fmtInt.format(ep.tip_block_height);
      } else if (ep.kind === "archive") {
        if (ep.pending_max_height != null) {
          const lagStr = ep.lag_blocks != null ? ` (lag ${fmtInt.format(ep.lag_blocks)})` : "";
          heightText = `p:${fmtInt.format(ep.pending_max_height)} / c:${fmtInt.format(ep.canonical_max_height || 0)}${lagStr}`;
        } else {
          heightText = ep.events_api_ok ? "events API live (no height field)" : "unavailable";
        }
      }
      tr.appendChild(el("td", "mono", heightText));
      tr.appendChild(el("td", "mono", ep.commit_short || "-"));
      tr.appendChild(el("td", "mono", ep.latency_ms != null ? `${ep.latency_ms} ms` : "-"));
      tr.appendChild(el(
        "td",
        "mono",
        ep.kind === "daemon" && ep.reachable
          ? `${ep.peer_count ?? "-"}p / u:${ep.pooled_user_commands ?? 0} z:${ep.pooled_zkapp_commands ?? 0}`
          : "-"
      ));
      tbody.appendChild(tr);
    }
  }

  function renderSchedule(snap) {
    const ol = document.getElementById("dt-schedule-list");
    ol.replaceChildren();
    const dtInfo = snap.decentralized_treasury || {};
    for (const item of dtInfo.schedule || []) {
      const li = el("li", "timeline-item");
      const head = el("div", "timeline-item-head");
      head.appendChild(el("strong", "", item.stage));
      head.appendChild(el("span", "mono muted", item.end ? `${item.start} to ${item.end}` : `From ${item.start}`));
      li.appendChild(head);
      li.appendChild(el("p", "", item.note));
      ol.appendChild(li);
    }

    const tbody = document.getElementById("epochs-tbody");
    tbody.replaceChildren();
    for (const ep of (snap.consensus.mainnet.epoch_schedule || []).slice(0, 5)) {
      const tr = document.createElement("tr");
      const th = el("th", "mono", `Epoch ${ep.epoch}`);
      th.scope = "row";
      tr.appendChild(th);
      tr.appendChild(el("td", "mono", ep.start_utc));
      tr.appendChild(el("td", "mono", ep.end_utc));
      tbody.appendChild(tr);
    }
  }

  function parseCsv(text) {
    const lines = text.trim().split(/\r?\n/);
    if (lines.length < 2) return [];
    const headers = lines[0].split(",");
    return lines.slice(1).map((line) => {
      const cols = line.split(",");
      const row = {};
      headers.forEach((h, i) => { row[h] = cols[i] ?? ""; });
      return row;
    });
  }

  function renderHistoryChart(rows) {
    const box = document.getElementById("history-chart");
    box.replaceChildren();
    if (!rows.length) {
      box.appendChild(el("p", "muted", "No history rows yet."));
      return;
    }
    const recent = rows.slice(-48);
    const msVals = recent.map((r) => Number(r.minascan_node_latency_ms)).filter((v) => Number.isFinite(v) && v > 0);
    const auVals = recent.map((r) => Number(r.auro_node_latency_ms)).filter((v) => Number.isFinite(v) && v > 0);
    const maxVal = Math.max(200, ...msVals, ...auVals);
    const w = 720;
    const h = 150;
    const padL = 44;
    const padR = 14;
    const padT = 14;
    const padB = 26;
    const ns = "http://www.w3.org/2000/svg";

    const svg = document.createElementNS(ns, "svg");
    svg.setAttribute("viewBox", `0 0 ${w} ${h}`);
    svg.setAttribute("class", "chart-svg");
    svg.setAttribute("role", "img");
    svg.setAttribute("aria-label", `Latency history across ${recent.length} hourly snapshots`);

    const xFor = (idx) => recent.length === 1
      ? (padL + w - padR) / 2
      : padL + (idx / (recent.length - 1)) * (w - padL - padR);
    const yFor = (val) => h - padB - (val / maxVal) * (h - padT - padB);

    [0, 0.5, 1].forEach((frac) => {
      const y = padT + frac * (h - padT - padB);
      const grid = document.createElementNS(ns, "line");
      grid.setAttribute("x1", String(padL));
      grid.setAttribute("x2", String(w - padR));
      grid.setAttribute("y1", String(y));
      grid.setAttribute("y2", String(y));
      grid.setAttribute("stroke", "currentColor");
      grid.setAttribute("stroke-opacity", "0.14");
      svg.appendChild(grid);

      const lbl = document.createElementNS(ns, "text");
      lbl.setAttribute("x", String(padL - 6));
      lbl.setAttribute("y", String(y + 4));
      lbl.setAttribute("text-anchor", "end");
      lbl.setAttribute("font-size", "10");
      lbl.setAttribute("fill", "currentColor");
      lbl.setAttribute("opacity", "0.65");
      lbl.textContent = `${Math.round(maxVal * (1 - frac))}`;
      svg.appendChild(lbl);
    });

    function addSeries(key, color) {
      const pts = [];
      recent.forEach((r, idx) => {
        const v = Number(r[key]);
        if (Number.isFinite(v) && v > 0) pts.push({ x: xFor(idx), y: yFor(v) });
      });
      if (pts.length >= 2) {
        const poly = document.createElementNS(ns, "polyline");
        poly.setAttribute("fill", "none");
        poly.setAttribute("stroke", color);
        poly.setAttribute("stroke-width", "2.2");
        poly.setAttribute("points", pts.map((p) => `${p.x.toFixed(1)},${p.y.toFixed(1)}`).join(" "));
        svg.appendChild(poly);
      }
      pts.forEach((p) => {
        const c = document.createElementNS(ns, "circle");
        c.setAttribute("cx", p.x.toFixed(1));
        c.setAttribute("cy", p.y.toFixed(1));
        c.setAttribute("r", "3.2");
        c.setAttribute("fill", color);
        svg.appendChild(c);
      });
    }

    addSeries("minascan_node_latency_ms", "#e06232");
    addSeries("auro_node_latency_ms", "#4a96e6");

    const xLabel = document.createElementNS(ns, "text");
    xLabel.setAttribute("x", String(padL));
    xLabel.setAttribute("y", String(h - 6));
    xLabel.setAttribute("font-size", "10");
    xLabel.setAttribute("fill", "currentColor");
    xLabel.setAttribute("opacity", "0.65");
    xLabel.textContent = recent[0].collected_at || "";
    svg.appendChild(xLabel);

    const xLabelEnd = document.createElementNS(ns, "text");
    xLabelEnd.setAttribute("x", String(w - padR));
    xLabelEnd.setAttribute("y", String(h - 6));
    xLabelEnd.setAttribute("text-anchor", "end");
    xLabelEnd.setAttribute("font-size", "10");
    xLabelEnd.setAttribute("fill", "currentColor");
    xLabelEnd.setAttribute("opacity", "0.65");
    xLabelEnd.textContent = `${recent.length} snapshot(s) | ms`;
    svg.appendChild(xLabelEnd);

    box.appendChild(svg);

    const legend = el("div", "chart-legend");
    const l1 = el("span", "");
    const d1 = el("span", "legend-dot");
    d1.style.background = "#e06232";
    l1.appendChild(d1);
    l1.appendChild(document.createTextNode("Minascan Mainnet Node (ms)"));
    const l2 = el("span", "");
    const d2 = el("span", "legend-dot");
    d2.style.background = "#4a96e6";
    l2.appendChild(d2);
    l2.appendChild(document.createTextNode("Auro Mainnet Node (ms)"));
    legend.appendChild(l1);
    legend.appendChild(l2);
    box.appendChild(legend);
  }

  async function boot() {
    initCalculator();
    try {
      const res = await fetch("data/latest.json", { cache: "no-store" });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const snap = await res.json();
      state.stakingMina = snap.consensus.mainnet.staking_epoch_total_mina;
      state.minaUsd = snap.market ? snap.market.mina_usd : null;
      state.treasuryMina = snap.decentralized_treasury.treasury_mina || 1000000;
      state.modifierBp = snap.decentralized_treasury.modifier_bp || 500;
      state.bondRateBp = snap.decentralized_treasury.bond_rate_bp || 100;

      renderSummary(snap);
      renderFindings(snap);
      renderEndpoints(snap);
      renderSchedule(snap);
      updateCalculator(document.getElementById("dt-number").value);
    } catch (err) {
      const box = document.getElementById("load-error");
      box.hidden = false;
      box.textContent = `Could not load live snapshot data/latest.json (${err.message}).`;
      const badge = document.getElementById("overall-badge");
      badge.className = "status-pill status-critical";
      badge.textContent = "Data Load Error";
    }

    try {
      const histRes = await fetch("data/history.csv", { cache: "no-store" });
      if (histRes.ok) {
        const text = await histRes.text();
        renderHistoryChart(parseCsv(text));
      }
    } catch (_err) {
      // Leave chart fallback untouched.
    }
  }

  boot();
})();
