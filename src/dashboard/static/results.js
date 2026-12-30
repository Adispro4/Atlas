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

  async function curves(element) {
    const note = document.getElementById("curves-note");
    const data = await fetchJson(element, note);
    if (!data) {
      return;
    }
    // With "equal" every line is a run of its own, as on the page that compares runs.
    if ((!data.portfolio && !data.equal) || data.strategies.length + (data.portfolio ? 1 : 0) === 0 || data.days.length === 0) {
      note.textContent = "There are no values to draw.";
      return;
    }
    const state = { show: "return", hover: null, pinned: new Set() };
    const lines = data.portfolio ? [...data.strategies, data.portfolio] : data.strategies;
    const portfolio = data.portfolio ? lines.length - 1 : -1;
    const holding = data.holding || {};
    const legend = document.getElementById("curve-legend");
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
      || (data.equal && state.hover === null && state.pinned.size === 0);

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
        if (lit(index) && lines.length > 1) {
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
      const held = holding[scope];
      if (held) {
        const common = {
          x: data.days, name: plain(held.name), type: "scatter", mode: data.days.length > 1 ? "lines" : "markers",
          line: { width: 2, color: index === portfolio ? colour("--muted") : tone(index), dash: "dash" }, meta: portfolio,
        };
        traces.push({ ...common, y: held[state.show], hovertemplate: `%{y:${format}}${unit}<extra>${plain(held.name)}</extra>` });
        traces.push({ ...common, y: held.drawdown, yaxis: "y2", hovertemplate: `drawdown %{y:.2f}%<extra>${plain(held.name)}</extra>` });
      }
      showScope(scope, index, held);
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
      window.Plotly.react(element, traces, layout, options);
      for (const button of keys.children) {
        button.setAttribute("aria-pressed", String(state.pinned.has(Number(button.dataset.index))));
      }
    }

    // The legend of the compared pair, and the table beside holding of the same choice.
    function showScope(scope, index, held) {
      for (const table of document.querySelectorAll("#beside-holding [data-scope]")) {
        table.hidden = table.dataset.scope !== scope;
      }
      if (!legend) {
        return;
      }
      legend.replaceChildren();
      if (!held) {
        return;
      }
      const solid = index === portfolio ? "legend-portfolio" : `key-${index}`;
      const dashed = index === portfolio ? "legend-portfolio-holding" : `key-${index}`;
      for (const [kind, name, style] of [[solid, lines[index].name, ""], [dashed, held.name, " key-line-dashed"]]) {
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

    const keys = document.getElementById("curve-keys");
    data.strategies.forEach((line, index) => {
      const button = document.createElement("button");
      button.type = "button";
      button.className = `button key key-${index}`;
      button.dataset.index = String(index);
      const mark = document.createElement("span");
      mark.className = "key-line";
      mark.setAttribute("aria-hidden", "true");
      button.append(mark, line.name);
      button.addEventListener("click", () => pin(index));
      button.addEventListener("focus", () => hover(index));
      button.addEventListener("blur", () => hover(null));
      button.addEventListener("mouseenter", () => hover(index));
      button.addEventListener("mouseleave", () => hover(null));
      keys.append(button);
    });
    for (const button of document.querySelectorAll("[data-curve]")) {
      button.addEventListener("click", () => {
        state.show = button.dataset.curve;
        for (const other of document.querySelectorAll("[data-curve]")) {
          other.setAttribute("aria-pressed", String(other === button));
        }
        draw();
      });
    }
    if (data.equal) {
      note.textContent = "Each line is the return of one run since its own start. Point at a name below to light one run.";
    } else {
      note.textContent = data.strategies.length
        ? "The strong line is the portfolio. Point at a faint line, or press a name below, to light a strategy."
        : "";
    }
    draw();
    if (data.strategies.length) {
      element.on("plotly_hover", (event) => hover(nearest(event)));
      element.on("plotly_unhover", () => hover(null));
      element.on("plotly_click", (event) => {
        const index = nearest(event);
        if (index !== null) {
          pin(index);
        }
      });
    }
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

  const plot = document.getElementById("curves");
  if (plot) {
    curves(plot);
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
