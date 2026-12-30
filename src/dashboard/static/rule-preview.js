"use strict";

// "Where the rules were true" in the builder, drawn into <section id="rule-preview">. The page gives
// window.strategyBuilder = { draft: () => object, valid: () => boolean } and sends "strategy:checked" on
// document, with detail.ok, after each check. The calculation is research.py's: POST /strategies/preview.
(function () {
  const section = document.getElementById("rule-preview");
  if (!section) {
    return;
  }
  const version = new URL(document.currentScript.src).search;
  const MOSTLY = 0.6;
  let shownFor = null; // what the preview on the page was made of
  let busy = false;

  // ── What the section needs ────────────────────────────────────────────────

  const style = document.createElement("link");
  style.rel = "stylesheet";
  style.href = `/static/rule-preview.css${version}`;
  document.head.append(style);

  function script(path, ready) {
    return new Promise((resolve, reject) => {
      if (ready()) {
        resolve();
        return;
      }
      let element = document.querySelector(`script[src^="${path}"]`);
      if (!element) {
        element = document.createElement("script");
        element.src = path + version;
        element.async = false;
        document.head.append(element);
      }
      element.addEventListener("load", () => resolve());
      element.addEventListener("error", () => {
        element.remove();
        reject(new Error(`${path} could not be loaded`));
      });
    });
  }

  async function chartScripts() {
    await script("/static/vendor/lightweight-charts-5.4.0.min.js", () => window.LightweightCharts);
    await script("/static/price-chart.js", () => window.priceChart);
  }

  // ── The parts of the section ──────────────────────────────────────────────

  function make(tag, attributes = {}, ...children) {
    const element = document.createElement(tag);
    for (const [name, value] of Object.entries(attributes)) {
      element.setAttribute(name, value);
    }
    element.append(...children);
    return element;
  }

  function paragraph(text, name = "") {
    return make("p", name ? { class: name } : {}, text);
  }

  const button = make("button", { type: "button", class: "button" }, "Show on the chart");
  const status = make("p", { class: "muted", role: "status" });
  const result = make("div", { class: "rp-result" });
  section.classList.add("card");
  section.replaceChildren(
    make("div", { class: "rp-head" }, make("h2", {}, "Where the rules were true"), button),
    status,
    result,
  );

  // ── Words ─────────────────────────────────────────────────────────────────

  const count = (value) => value.toLocaleString("en-GB");
  const days = (value) => `${count(value)} ${value === 1 ? "day" : "days"}`;
  const date = (day) => new Date(`${day}T00:00:00Z`).toLocaleDateString("en-GB", {
    timeZone: "UTC", day: "numeric", month: "short", year: "numeric",
  });

  function share(part, whole) {
    const percent = Math.round((part / whole) * 100);
    return part > 0 && percent === 0 ? "under 1%" : `${percent}%`;
  }

  const RULES = { long: "The rule to buy", short: "The rule to sell short" };

  function sentences(preview) {
    const lines = [];
    const warnings = [];
    const sides = Object.entries(preview.sides);
    for (const [side, found] of sides) {
      const opened = found.opens.length;
      lines.push(`${RULES[side]} was true on ${count(opened)} of ${days(preview.days)}, ${share(opened, preview.days)}.`);
      if (opened === 0) {
        warnings.push(`${RULES[side]} was never true. As it stands, the strategy would never ${side === "long" ? "buy" : "sell short"}.`);
      } else if (opened > MOSTLY * preview.days) {
        warnings.push(`${RULES[side]} was true on more than 60% of days, so it hardly picks any out.`);
      }
      if (found.closes !== null) {
        const name = sides.length > 1 ? `The closing rule of the ${side} position` : "The closing rule";
        lines.push(`${name} was true on ${days(found.closes.length)}, ${share(found.closes.length, preview.days)}.`);
        if (found.closes.length === 0) {
          warnings.push(`${name} was never true.`);
        }
      }
    }
    if (preview.both.length) {
      lines.push(`On ${days(preview.both.length)} the rules to buy and to sell short were both true. It opens nothing on those.`);
    }
    return { lines, warnings };
  }

  // ── The chart ─────────────────────────────────────────────────────────────

  const KINDS = [
    { side: "long", list: "opens", name: "Buy", shape: "arrowUp", position: "belowBar", colour: "--accent", css: "rp-long", sign: "▲", hover: "Rule to buy true" },
    { side: "short", list: "opens", name: "Sell short", shape: "arrowDown", position: "aboveBar", colour: "--warning", css: "rp-short", sign: "▼", hover: "Rule to sell short true" },
    { side: "long", list: "closes", name: "Closing rule (long)", shape: "circle", position: "aboveBar", colour: "--text", css: "rp-close-long", sign: "●", hover: "Closing rule of the long position true" },
    { side: "short", list: "closes", name: "Closing rule (short)", shape: "circle", position: "belowBar", colour: "--muted", css: "rp-close-short", sign: "●", hover: "Closing rule of the short position true" },
  ];

  function chartFigure(symbol) {
    const query = new URLSearchParams({ provider: "ibkr", symbol, bar_size: "1 day", sec_type: "STK" });
    const ranges = make("div", { class: "switch", role: "group", "aria-label": "Period shown" });
    for (const [value, label] of [["1", "1Y"], ["5", "5Y"], ["all", "All"]]) {
      ranges.append(make("button", { type: "button", "data-range": value, "aria-pressed": String(value === "all") }, label));
    }
    return make(
      "figure",
      { class: "chart", "data-src": `/data/bars?${query}`, "data-zone": "" },
      make("div", { class: "chart-bar" }, make("p", { class: "chart-legend", "data-legend": "" }, "Loading the chart."), ranges),
      make("div", { class: "chart-box", "data-box": "", role: "img", "aria-label": `Price chart of ${symbol} with the days on which the rules were true` }),
      make("p", { class: "muted", "data-note": "" }),
    );
  }

  // The first day of each run of days in a row on which the chart has a bar.
  function firsts(list, index) {
    const places = list.map((day) => index.get(day)).filter((place) => place !== undefined);
    return places.filter((place, number) => number === 0 || places[number - 1] !== place - 1);
  }

  function mark(figure, kinds) {
    const entry = window.priceChart.get(figure);
    if (!entry) {
      return;
    }
    const bars = entry.data.bars;
    const index = new Map(bars.map((bar, place) => [bar.time, place]));
    const markers = [];
    for (const kind of kinds) {
      if (!kind.box.checked) {
        continue;
      }
      const colour = getComputedStyle(document.documentElement).getPropertyValue(kind.colour).trim();
      for (const place of firsts(kind.days, index)) {
        const size = kind.shape === "circle" ? 0.6 : 1; // the closing rules are often true
        markers.push({ time: bars[place].time, position: kind.position, shape: kind.shape, color: colour, size });
      }
    }
    markers.sort((one, other) => one.time.localeCompare(other.time));

    // The findings of the Data page are left out: their arrows would read as rules of this strategy.
    entry.data.markers = [];
    entry.markers.setMarkers([]);
    entry.marked.clear();
    for (const kind of kinds) {
      for (const day of kind.box.checked ? kind.days : []) {
        const before = entry.marked.get(day);
        entry.marked.set(day, before ? `${before}. ${kind.hover}` : kind.hover);
      }
    }
    entry.ruleMarkers ??= window.LightweightCharts.createSeriesMarkers(entry.main, []);
    entry.ruleMarkers.setMarkers(markers);
  }

  function chart(preview) {
    const figure = chartFigure(preview.symbol);
    const legend = make("fieldset", { class: "rp-kinds" }, make("legend", { class: "hidden" }, "Marks on the chart"));
    const kinds = [];
    for (const kind of KINDS) {
      const list = preview.sides[kind.side]?.[kind.list];
      if (!list) {
        continue;
      }
      const box = make("input", { type: "checkbox" });
      box.checked = true;
      box.addEventListener("change", () => mark(figure, kinds));
      legend.append(make("label", {}, box, make("span", { class: kind.css, "aria-hidden": "true" }, kind.sign), kind.name));
      kinds.push({ ...kind, days: list, box });
    }
    let first = true;
    figure.addEventListener("pricechart:drawn", () => {
      mark(figure, kinds);
      // All years at once would bury the prices under the marks.
      if (first && window.priceChart.get(figure).data.bars.length > 300) {
        figure.querySelector('[data-range="1"]').click();
      }
      first = false;
    });
    return [legend, figure, paragraph("Where a rule was true on several days in a row, only the first is marked.", "muted")];
  }

  // ── A ranked list ─────────────────────────────────────────────────────────

  function table(preview) {
    const day = date(preview.last_day);
    const heads = [
      ["Symbol"], ["Days it qualified", "rp-number"], ["Value", "rp-number"],
      [`Qualifies on ${day}`], [`Would be held`],
    ];
    const counts = new Map(preview.symbols.map((item) => [item.symbol, item]));
    const rows = preview.ranking.map((row) => {
      const found = counts.get(row.symbol);
      const qualified = found.days ? `${count(found.qualified)} of ${count(found.days)}, ${share(found.qualified, found.days)}` : "too few prices";
      const value = row.value === null ? (row.missing || "not known") : row.value.toLocaleString("en-GB", { maximumFractionDigits: 4 });
      return make(
        "tr", {}, make("td", {}, row.symbol), make("td", { class: "rp-number" }, qualified),
        make("td", { class: "rp-number" }, value), make("td", {}, row.qualifies ? "Yes" : "No"),
        make("td", {}, row.held ? "Yes" : "No"),
      );
    });
    return make(
      "div", { class: "table-box" },
      make(
        "table", { "aria-label": `Ranking on ${day}` },
        make("thead", {}, make("tr", {}, ...heads.map(([text, name]) => make("th", { scope: "col", class: name || "" }, text)))),
        make("tbody", {}, ...rows),
      ),
    );
  }

  function ranked(preview) {
    const held = preview.ranking.filter((row) => row.held).length;
    const parts = [
      paragraph(
        `On ${date(preview.last_day)} it would hold ${held} of the ${preview.hold} it may hold, if it ranked on that day.`
        + (held ? " Those are at the top." : ""),
      ),
      paragraph(`The value is what it ranks by: ${preview.ranked_by}.`, "muted"),
    ];
    if (preview.symbols.every((item) => item.qualified === 0)) {
      parts.push(paragraph("No symbol ever qualified. As it stands, the strategy would never buy.", "notice"));
    }
    parts.push(table(preview));
    return parts;
  }

  // ── Showing it ────────────────────────────────────────────────────────────

  function period(preview) {
    return paragraph(
      `Counted from ${date(preview.first_day)} to ${date(preview.last_day)}, ${count(preview.days)} trading days. `
      + "Earlier days are left out, because there were too few prices to decide.",
      "muted",
    );
  }

  async function show(preview) {
    const note = paragraph(preview.note, "muted");
    if (preview.first_day === null) {
      result.replaceChildren(paragraph("There are not enough stored prices yet to check these rules on any day.", "notice"), note);
      return;
    }
    if (preview.kind === "ranked") {
      result.replaceChildren(period(preview), ...ranked(preview), note);
      return;
    }
    const { lines, warnings } = sentences(preview);
    result.replaceChildren(
      ...lines.map((line) => paragraph(line)),
      ...warnings.map((text) => paragraph(text, "notice")),
      period(preview),
      note,
    );
    try {
      await chartScripts();
    } catch (error) {
      console.warn(error);
      note.before(paragraph("The chart could not be loaded. Reload the page and try again.", "notice notice-bad"));
      return;
    }
    note.before(...chart(preview));
    window.priceChart.start();
  }

  function subject() {
    const draft = window.strategyBuilder.draft();
    return JSON.stringify([draft.definition, draft.symbol, draft.schedule]);
  }

  function refresh(valid) {
    button.disabled = busy || !valid;
    const old = shownFor !== null && subject() !== shownFor;
    result.classList.toggle("rp-old", old);
    const warning = result.querySelector("[data-old]");
    if (old && !warning) {
      const notice = paragraph("Out of date: the strategy has changed since. Show it again.", "notice");
      notice.setAttribute("data-old", "");
      result.prepend(notice);
    } else if (!old && warning) {
      warning.remove();
    }
  }

  async function ask() {
    const asked = subject();
    const body = JSON.stringify(window.strategyBuilder.draft());
    busy = true;
    button.disabled = true;
    status.textContent = "Checking the rules on the stored prices.";
    let answer = null;
    try {
      const response = await fetch("/strategies/preview", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          Accept: "application/json",
          "X-Atlas-Token": document.querySelector('meta[name="atlas-token"]').content,
        },
        body,
      });
      answer = await response.json();
    } catch (error) {
      console.warn(error);
    }
    busy = false;
    status.textContent = "";
    if (answer?.ok) {
      shownFor = asked;
      await show(answer.preview);
    } else {
      const problems = answer?.problems ?? [{ field: "", text: "The dashboard did not answer as expected. Reload the page and try again." }];
      shownFor = null;
      result.replaceChildren(...problems.map((problem) => paragraph(problem.field && problem.field !== "symbol" ? `${problem.field}: ${problem.text}` : problem.text, "notice notice-bad")));
    }
    refresh(window.strategyBuilder.valid());
  }

  button.addEventListener("click", ask);
  document.addEventListener("strategy:checked", (event) => refresh(event.detail.ok));
  button.disabled = !window.strategyBuilder?.valid();
})();
