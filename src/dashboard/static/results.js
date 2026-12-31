"use strict";

// The backtest pages: rows of the form, the curves and the scatter of Plotly, and the trades on the price chart.
(function () {
  const dark = window.matchMedia("(prefers-color-scheme: dark)");

  function colour(name) {
    return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  }

  function onTheme(repaint) {
    dark.addEventListener("change", repaint);
    new MutationObserver(repaint).observe(document.documentElement, { attributeFilter: ["data-theme"] });
  }

  // ── The form ──────────────────────────────────────────────────────────

  const form = document.getElementById("backtest-form");
  if (form) {
    const rows = document.getElementById("strategy-rows");
    const template = document.getElementById("row-template");
    let next = 1000;
    const changed = () => form.dispatchEvent(new Event("change", { bubbles: true }));
    form.addEventListener("click", (event) => {
      if (event.target.closest("[data-add-row]")) {
        const holder = document.createElement("template");
        holder.innerHTML = template.innerHTML.replaceAll("__key__", String(next++));
        const row = holder.content.firstElementChild;
        rows.append(row);
        window.htmx.process(row);
        row.querySelector("select").focus();
        changed();
      } else if (event.target.closest("[data-remove-row]")) {
        event.target.closest(".strategy-row").remove();
        document.getElementById("add-row").focus();
        changed();
      } else if (event.target.closest("[data-recheck]")) {
        document.body.dispatchEvent(new Event("atlas-recheck"));
      }
    });
  }

  // ── Plotly ────────────────────────────────────────────────────────────

  function baseLayout() {
    return {
      paper_bgcolor: colour("--surface"),
      plot_bgcolor: colour("--surface"),
      font: { color: colour("--muted"), size: 12, family: "system-ui, sans-serif" },
      hoverlabel: { bgcolor: colour("--surface"), bordercolor: colour("--line"), font: { color: colour("--text") } },
      showlegend: false,
      dragmode: false,
    };
  }

  function axis(extra) {
    return Object.assign({
      gridcolor: colour("--line"), zerolinecolor: colour("--muted"), linecolor: colour("--line"),
      zerolinewidth: 1, gridwidth: 1, fixedrange: true, automargin: true,
    }, extra);
  }

  const options = { displayModeBar: false, responsive: true };

  async function fetchJson(element, note) {
    try {
      const response = await fetch(element.dataset.from, { headers: { Accept: "application/json" } });
      if (!response.ok) {
        throw new Error(String(response.status));
      }
      return await response.json();
    } catch (error) {
      console.warn(error);
      note.textContent = "The chart could not be loaded.";
      return null;
    }
  }

  // ── Equity and drawdown ───────────────────────────────────────────────

  // A page can hold several charts: each finds its own parts inside its [data-curves] box, or in the page.
  async function curves(element) {
    const root = element.closest("[data-curves]") || document;
    const find = (name, id) => root.querySelector(name) || root.querySelector(id);
    const note = find("[data-curves-note]", "#curves-note");
    const state = { show: "return", hover: null, pinned: new Set() };
    let data;
    let lines;
    let portfolio;
    let holding;
    let held;
    let drawn = false;
    let wired = false;
    const legend = find("[data-curve-legend]", "#curve-legend");
    const keys = find("[data-curve-keys]", "#curve-keys");
    // What is compared with holding: the only strategy that is pressed, or else the portfolio.
    const chosen = () => (state.pinned.size === 1 ? [...state.pinned][0] : portfolio);
    // Plotly reads tags and %{...} in names, and a label of a run is free text.
    const plain = (text) => text.replace(/</g, "\u2039").replace(/>/g, "\u203a").replace(/[{}]/g, "|");
    const tone = (index) => {
      if (index === portfolio) {
        return colour("--text");
      }
      return index < 8 ? colour(`--cat-${index + 1}`) : colour("--cat-other");
    };
    const lit = (index) => index === portfolio || state.pinned.has(index) || state.hover === index
      || (data.equal && state.hover === null && state.pinned.size === 0) || held.has(lines[index].name);

    function draw() {
      const money = state.show === "profit";
      const unit = money ? ` ${data.currency}` : "%";
      const format = money ? ",.2f" : ".2f";
      const traces = [];
      const labels = [];
      lines.forEach((line, index) => {
        const common = {
          x: data.days, name: plain(line.name), type: "scatter", mode: data.days.length > 1 ? "lines" : "markers",
          line: { width: 2, color: tone(index) }, opacity: lit(index) ? 1 : 0.3, meta: index,
        };
        traces.push({ ...common, y: line[state.show], hovertemplate: `%{y:${format}}${unit}<extra>${plain(line.name)}</extra>` });
        traces.push({ ...common, y: line.drawdown, yaxis: "y2", hovertemplate: `drawdown %{y:.2f}%<extra>${plain(line.name)}</extra>` });
        if (lit(index) && lines.length > 1 && line[state.show].some((value) => value !== null)) {
          let last = line[state.show].length - 1;
          while (last > 0 && line[state.show][last] === null) {
            last -= 1;
          }
          labels.push({
            x: data.days[last], y: line[state.show][last], text: plain(line.name), showarrow: false,
            xanchor: "right", yanchor: "bottom", font: { color: colour("--text"), size: 12 },
            bgcolor: colour("--surface"), bordercolor: tone(index), borderwidth: 1, borderpad: 1,
          });
        }
      });
      const index = chosen();
      const scope = index === portfolio ? "" : data.strategies[index].name;
      const kept = holding[scope];
      if (kept) {
        const common = {
          x: data.days, name: plain(kept.name), type: "scatter", mode: data.days.length > 1 ? "lines" : "markers",
          line: { width: 2, color: index === portfolio ? colour("--muted") : tone(index), dash: "dash" }, meta: portfolio,
        };
        traces.push({ ...common, y: kept[state.show], hovertemplate: `%{y:${format}}${unit}<extra>${plain(kept.name)}</extra>` });
        traces.push({ ...common, y: kept.drawdown, yaxis: "y2", hovertemplate: `drawdown %{y:.2f}%<extra>${plain(kept.name)}</extra>` });
      }
      showScope(scope, index, kept);
      apart(labels, lines.flatMap((line) => line[state.show].filter((value) => value !== null)));
      const layout = Object.assign(baseLayout(), {
        margin: { l: 56, r: 12, t: 24, b: 32 },
        hovermode: "x unified",
        annotations: [
          ...labels,
          { text: money ? `Profit in ${data.currency}` : "Return since the start", xref: "paper", yref: "paper", x: 0, y: 1, xanchor: "left", yanchor: "bottom", showarrow: false },
          { text: "Drawdown", xref: "paper", yref: "paper", x: 0, y: 0.26, xanchor: "left", yanchor: "bottom", showarrow: false },
        ],
        xaxis: axis({ anchor: "y2", type: "date", showspikes: true, spikemode: "across", spikesnap: "cursor", spikecolor: colour("--muted"), spikethickness: 1, spikedash: "solid", hoverformat: "%-d %b %Y", nticks: 6 }),
        yaxis: axis({ domain: [0.34, 1], ticksuffix: money ? "" : "%" }),
        yaxis2: axis({ domain: [0, 0.25], ticksuffix: "%", rangemode: "tozero", nticks: 4 }),
      });
      // The fall at which the kill switch acts, as far as it is in the currency shown.
      if (data.limit) {
        layout.shapes = [{ type: "line", xref: "paper", x0: 0, x1: 1, yref: "y2", y0: data.limit, y1: data.limit, line: { color: colour("--bad"), width: 1, dash: "dash" } }];
        layout.annotations.push({ text: `Kill switch \u2212${Math.abs(data.limit)}%`, bgcolor: colour("--surface"), xref: "paper", yref: "y2", x: 1, y: data.limit, xanchor: "right", yanchor: "bottom", showarrow: false, font: { color: colour("--bad"), size: 11 } });
      }
      window.Plotly.react(element, traces, layout, options);
      for (const button of keys ? keys.children : []) {
        button.setAttribute("aria-pressed", String(state.pinned.has(Number(button.dataset.index))));
      }
    }

    // The legend of the compared pair, and the table beside holding of the same choice.
    function showScope(scope, index, kept) {
      for (const table of document.querySelectorAll("#beside-holding [data-scope]")) {
        table.hidden = table.dataset.scope !== scope;
      }
      if (!legend) {
        return;
      }
      legend.replaceChildren();
      if (!kept) {
        return;
      }
      const solid = index === portfolio ? "legend-portfolio" : `key-${index}`;
      const dashed = index === portfolio ? "legend-portfolio-holding" : `key-${index}`;
      for (const [kind, name, style] of [[solid, lines[index].name, ""], [dashed, kept.name, " key-line-dashed"]]) {
        const entry = document.createElement("span");
        entry.className = `key ${kind}`;
        const mark = document.createElement("span");
        mark.className = `key-line${style}`;
        mark.setAttribute("aria-hidden", "true");
        entry.append(mark, name);
        legend.append(entry);
      }
    }

    // Names of lines that end close together are moved up, so that none hides another.
    function apart(labels, values) {
      const span = values.reduce((most, value) => Math.max(most, value), 0) - values.reduce((least, value) => Math.min(least, value), 0);
      // The upper plot has about two thirds of the height, and a name is 18 pixels high.
      const pixels = span > 0 ? (element.clientHeight * 0.6) / span : 0;
      let taken = -Infinity;
      for (const label of [...labels].sort((a, b) => a.y - b.y)) {
        const own = label.y * pixels;
        const place = Math.max(own, taken + 18);
        label.yshift = place - own;
        taken = place;
      }
    }

    function hover(index) {
      if (state.hover !== index) {
        state.hover = index;
        draw();
      }
    }

    function pin(index) {
      if (state.pinned.has(index)) {
        state.pinned.delete(index);
      } else {
        state.pinned.add(index);
      }
      draw();
    }

    // The line that is nearest to the pointer, within a few pixels.
    function nearest(event) {
      const layout = element._fullLayout;
      const top = event.event.clientY - element.getBoundingClientRect().top;
      let found = null;
      let gap = 24;
      for (const point of event.points) {
        const yaxis = point.yaxis;
        const distance = Math.abs(yaxis._offset + yaxis.l2p(point.y) - top);
        if (layout && point.data.meta !== portfolio && distance < gap) {
          found = point.data.meta;
          gap = distance;
        }
      }
      return found;
    }

    function makeKeys() {
      const focused = keys.contains(document.activeElement) ? document.activeElement.dataset.index : null;
      keys.replaceChildren();
      data.strategies.forEach((line, index) => {
        const button = document.createElement("button");
        button.type = "button";
        button.className = `button key key-${index}`;
        button.dataset.index = String(index);
        const mark = document.createElement("span");
        mark.className = "key-line";
        mark.setAttribute("aria-hidden", "true");
        button.append(mark, held.has(line.name) ? `${line.name} (holds)` : line.name);
        button.addEventListener("click", () => pin(index));
        button.addEventListener("focus", () => hover(index));
        button.addEventListener("blur", () => hover(null));
        button.addEventListener("mouseenter", () => hover(index));
        button.addEventListener("mouseleave", () => hover(null));
        keys.append(button);
      });
      if (focused !== null) {
        keys.querySelector(`[data-index="${focused}"]`)?.focus();
      }
    }

    function words() {
      if (data.equal) {
        return "Each line is the return of one run since its own start. Point at a name below to light one run.";
      }
      if (!data.strategies.length) {
        return "";
      }
      if (data.held) {
        return "The strong line is the account. A strong strategy holds something now. Point at a faint line, or press a name below, to light it.";
      }
      return "The strong line is the portfolio. Point at a faint line, or press a name below, to light a strategy.";
    }

    // Takes new data and keeps what is pressed, by name, because a strategy can be added.
    function take(next) {
      // With "equal" every line is a run of its own, as on the page that compares runs.
      const empty = (!next.portfolio && !next.equal) || next.strategies.length + (next.portfolio ? 1 : 0) === 0 || next.days.length === 0;
      if (empty) {
        note.textContent = "There are no values to draw.";
        element.hidden = true;
        return;
      }
      const pressed = drawn ? [...state.pinned].map((index) => lines[index].name) : [];
      const names = drawn ? JSON.stringify([data.strategies.map((line) => line.name), [...held]]) : "";
      data = next;
      lines = data.portfolio ? [...data.strategies, data.portfolio] : data.strategies;
      portfolio = data.portfolio ? lines.length - 1 : -1;
      holding = data.holding || {};
      held = new Set(data.held || []);
      state.hover = state.hover !== null && state.hover < lines.length ? state.hover : null;
      state.pinned = new Set(lines.map((line, index) => (pressed.includes(line.name) ? index : null)).filter((index) => index !== null));
      if (keys && names !== JSON.stringify([data.strategies.map((line) => line.name), [...held]])) {
        makeKeys();
      }
      note.textContent = words();
      element.hidden = false;
      draw();
      drawn = true;
      if (!wired && data.strategies.length) {
        wired = true;
        element.on("plotly_hover", (event) => hover(nearest(event)));
        element.on("plotly_unhover", () => hover(null));
        element.on("plotly_click", (event) => {
          const index = nearest(event);
          if (index !== null) {
            pin(index);
          }
        });
      }
    }

    for (const button of root.querySelectorAll("[data-curve]")) {
      button.addEventListener("click", () => {
        state.show = button.dataset.curve;
        for (const other of root.querySelectorAll("[data-curve]")) {
          other.setAttribute("aria-pressed", String(other === button));
        }
        if (drawn) {
          draw();
        }
      });
    }

    let shown = null;
    async function load() {
      const next = await fetchJson(element, note);
      if (!next) {
        return;
      }
      // Drawn again only if something changed, so that the pointer does not lose its place each minute.
      const text = JSON.stringify(next);
      if (text !== shown) {
        shown = text;
        take(next);
      } else if (drawn) {
        note.textContent = words();
      }
    }

    await load();
    if (element.dataset.refresh) {
      window.setInterval(load, Number(element.dataset.refresh) * 1000);
    }
    onTheme(() => drawn && !element.hidden && draw());
  }

  // ── Lines by day ──────────────────────────────────────────────────────

  // Data: {days, unit, lines: [{name, values}]}. A unit of "%" marks percentages, else it is a currency.
  async function dayLines(element) {
    const box = element.closest("[data-lines-box]");
    const note = box.querySelector("[data-lines-note]");
    const legend = box.querySelector("[data-lines-legend]");
    let data;
    let shown = null;

    function draw() {
      const share = data.unit === "%";
      const traces = data.lines.map((line, index) => ({
        x: data.days, y: line.values, name: line.name, type: "scatter",
        mode: data.days.length > 1 ? "lines" : "markers",
        line: { width: 2, color: colour(`--cat-${index + 1}`), dash: index ? "dash" : "solid" },
        hovertemplate: `%{y:,.2f}${share ? "%" : ` ${data.unit}`}<extra>${line.name}</extra>`,
      }));
      legend.replaceChildren(...data.lines.map((line, index) => {
        const entry = document.createElement("span");
        entry.className = `key key-${index}`;
        const mark = document.createElement("span");
        mark.className = `key-line${index ? " key-line-dashed" : ""}`;
        mark.setAttribute("aria-hidden", "true");
        entry.append(mark, line.name);
        return entry;
      }));
      const layout = Object.assign(baseLayout(), {
        margin: { l: 56, r: 12, t: 24, b: 32 },
        hovermode: "x unified",
        annotations: [{ text: share ? "Share of the equity" : `Amount in ${data.unit}`, xref: "paper", yref: "paper", x: 0, y: 1, xanchor: "left", yanchor: "bottom", showarrow: false }],
        xaxis: axis({ type: "date", showspikes: true, spikemode: "across", spikesnap: "cursor", spikecolor: colour("--muted"), spikethickness: 1, spikedash: "solid", hoverformat: "%-d %b %Y", nticks: 6 }),
        yaxis: axis({ ticksuffix: share ? "%" : "", rangemode: "tozero", tickformat: share ? "" : ",.0f" }),
      });
      window.Plotly.react(element, traces, layout, options);
    }

    async function load() {
      const next = await fetchJson(element, note);
      if (!next) {
        return;
      }
      const text = JSON.stringify(next);
      if (text === shown) {
        return;
      }
      shown = text;
      data = next;
      const empty = !data.lines.some((line) => line.values.some((value) => value !== null));
      note.textContent = empty ? "There are no values to draw." : "";
      note.hidden = !empty;
      element.hidden = empty;
      legend.hidden = empty;
      if (!empty) {
        draw();
      }
    }

    await load();
    if (element.dataset.refresh) {
      window.setInterval(load, Number(element.dataset.refresh) * 1000);
    }
    onTheme(() => data && !element.hidden && draw());
  }

  // ── A curve inside the range of its backtest ──────────────────────────

  // Data: {days, strategy, low, middle, high}, in percent. The last three are null without a range.
  async function dayBand(element) {
    const note = element.closest("[data-band-box]").querySelector("[data-band-note]");
    const data = await fetchJson(element, note);
    if (!data) {
      return;
    }
    if (!data.days.length) {
      note.textContent = "There are no values to draw.";
      element.hidden = true;
      return;
    }
    note.hidden = true;

    function draw() {
      const tone = colour("--cat-1");
      const line = (name, values, style) => ({
        x: data.days, y: values, name, type: "scatter", mode: data.days.length > 1 ? "lines" : "markers",
        line: style, hovertemplate: `%{y:.2f}%<extra>${name}</extra>`,
      });
      const traces = [];
      if (data.low) {
        traces.push(line("95 of 100 are below", data.high, { width: 0, color: tone }));
        traces.push({ ...line("5 of 100 are below", data.low, { width: 0, color: tone }), fill: "tonexty", fillcolor: `${tone}33` });
        traces.push(line("Half are below", data.middle, { width: 1.5, color: colour("--muted"), dash: "dash" }));
      }
      traces.push(line("The strategy", data.strategy, { width: 2.5, color: tone }));
      const layout = Object.assign(baseLayout(), {
        margin: { l: 56, r: 12, t: 24, b: 32 },
        hovermode: "x unified",
        annotations: [{ text: "Return since the start", xref: "paper", yref: "paper", x: 0, y: 1, xanchor: "left", yanchor: "bottom", showarrow: false }],
        xaxis: axis({ type: "date", showspikes: true, spikemode: "across", spikesnap: "cursor", spikecolor: colour("--muted"), spikethickness: 1, spikedash: "solid", hoverformat: "%-d %b %Y", nticks: 6 }),
        yaxis: axis({ ticksuffix: "%" }),
      });
      window.Plotly.react(element, traces, layout, options);
    }

    draw();
    onTheme(draw);
  }

  // ── Best and worst point of each trade ────────────────────────────────

  async function scatter(element) {
    const note = document.getElementById("excursions-note");
    const data = await fetchJson(element, note);
    if (!data) {
      return;
    }
    note.textContent = data.note;

    function draw() {
      const groups = [
        { winner: true, name: "Winners", symbol: "circle", tone: "--good" },
        { winner: false, name: "Losers", symbol: "x", tone: "--bad" },
      ];
      const traces = groups.map((group) => {
        const points = data.points.filter((point) => point.winner === group.winner);
        return {
          type: "scatter", mode: "markers", name: `${group.name} (${points.length})`,
          x: points.map((point) => point.worst), y: points.map((point) => point.best), text: points.map((point) => point.text),
          marker: { symbol: group.symbol, size: 9, color: colour(group.tone), opacity: 0.8 },
          hovertemplate: "%{text}<br>for you %{y:.2f}%, against you %{x:.2f}%<extra></extra>",
        };
      });
      const layout = Object.assign(baseLayout(), {
        margin: { l: 56, r: 12, t: 32, b: 48 },
        showlegend: true,
        legend: { orientation: "h", x: 0, y: 1.02, yanchor: "bottom", font: { color: colour("--text") } },
        hovermode: "closest",
        xaxis: axis({ title: { text: "Worst point: against you" }, ticksuffix: "%", rangemode: "tozero", showspikes: true, spikethickness: 1, spikecolor: colour("--muted"), spikedash: "solid", spikemode: "across" }),
        yaxis: axis({ title: { text: "Best point: for you" }, ticksuffix: "%", rangemode: "tozero", showspikes: true, spikethickness: 1, spikecolor: colour("--muted"), spikedash: "solid", spikemode: "across" }),
      });
      window.Plotly.react(element, traces, layout, options);
    }

    draw();
    onTheme(draw);
  }

  // ── Trades on the price chart ─────────────────────────────────────────

  function mark(figure) {
    const entry = window.priceChart?.get(figure);
    if (!entry || !entry.data.trades || !entry.markers) {
      return;
    }
    entry.markers.setMarkers(entry.data.trades.map((trade) => {
      let tone = "--accent";
      let text = "";
      if (trade.kind !== "entry") {
        tone = trade.kind === "gain" ? "--good" : "--bad";
        text = trade.kind === "gain" ? "+" : "\u2212";
      }
      return {
        time: trade.time, text, color: colour(tone),
        position: trade.buy ? "belowBar" : "aboveBar", shape: trade.buy ? "arrowUp" : "arrowDown",
      };
    }));
    entry.marked.clear();
    for (const trade of entry.data.trades) {
      const known = entry.marked.get(trade.time);
      entry.marked.set(trade.time, known ? `${known}; ${trade.text}` : trade.text);
    }
  }

  // The chart is drawn when its bars have arrived, which writes its legend.
  function watchCharts() {
    for (const figure of document.querySelectorAll("#trade-chart figure:not([data-watched])")) {
      figure.dataset.watched = "yes";
      const observer = new MutationObserver(() => {
        if (window.priceChart?.get(figure)) {
          observer.disconnect();
          mark(figure);
        }
      });
      observer.observe(figure.querySelector("[data-legend]"), { childList: true, characterData: true, subtree: true });
    }
  }

  for (const plot of document.querySelectorAll("#curves, [data-curves-plot]")) {
    curves(plot);
  }
  for (const plot of document.querySelectorAll("[data-lines-plot]")) {
    dayLines(plot);
  }
  for (const plot of document.querySelectorAll("[data-band-plot]")) {
    dayBand(plot);
  }
  const points = document.getElementById("excursions");
  if (points) {
    scatter(points);
  }
  watchCharts();
  document.body.addEventListener("htmx:afterSettle", watchCharts);
  // Registered after those of price-chart.js, which draw their own markers again on a change of theme.
  onTheme(() => document.querySelectorAll("#trade-chart figure").forEach(mark));
})();
