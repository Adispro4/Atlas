"use strict";

// Draws each element with data-src: candles with volume below, or a line. The JSON of data-src is
// { daily, bars: [{time, open, high, low, close, volume}], markers: [{time, text}], note }
// or { daily, line: [{time, value}], note }. window.priceChart.get(element) gives the chart and its
// series, so that a page can add trades and indicators to it. The element sends "pricechart:drawn" when
// its chart is drawn, and again when it gets new colours. priceChart.start() draws elements added later.
(function () {
  const charts = new Map();
  const dark = window.matchMedia("(prefers-color-scheme: dark)");

  function colour(name) {
    return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  }

  function words(entry, time) {
    if (entry.data.daily) {
      return typeof time === "string" ? time : `${time.year}-${String(time.month).padStart(2, "0")}-${String(time.day).padStart(2, "0")}`;
    }
    const zone = entry.element.dataset.zone || "UTC";
    return new Intl.DateTimeFormat("en-GB", {
      timeZone: zone, day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit",
    }).format(new Date(time * 1000));
  }

  function number(value) {
    return value.toLocaleString("en-GB", { maximumFractionDigits: 4 });
  }

  function theme(entry) {
    const line = colour("--line");
    entry.chart.applyOptions({
      layout: {
        background: { type: "solid", color: colour("--surface") },
        textColor: colour("--muted"),
        panes: { separatorColor: line },
      },
      grid: { vertLines: { color: line }, horzLines: { color: line } },
      rightPriceScale: { borderColor: line },
      timeScale: { borderColor: line },
    });
    if (entry.data.line) {
      entry.main.applyOptions({ color: colour("--accent") });
      return;
    }
    const up = colour("--good");
    const down = colour("--bad");
    entry.main.applyOptions({ upColor: up, downColor: down, wickUpColor: up, wickDownColor: down, borderVisible: false });
    entry.volume.setData(entry.data.bars.filter((bar) => bar.volume !== undefined).map((bar) => ({
      time: bar.time, value: bar.volume, color: (bar.close >= bar.open ? up : down) + "80",
    })));
    if (entry.markers) {
      entry.markers.setMarkers(entry.data.markers.map((marker) => ({
        time: marker.time, position: "aboveBar", shape: "arrowDown", color: colour("--warning"),
      })));
    }
  }

  function legend(entry, time) {
    const points = entry.data.line || entry.data.bars;
    const index = time === undefined ? points.length - 1 : entry.index.get(words(entry, time));
    const point = points[index];
    if (!point) {
      return;
    }
    let text = words(entry, point.time);
    if (entry.data.line) {
      text += `  difference ${number(point.value)}%`;
    } else {
      text += `  open ${number(point.open)}  high ${number(point.high)}  low ${number(point.low)}  close ${number(point.close)}`;
      if (point.volume !== undefined) {
        text += `  volume ${number(point.volume)}`;
      }
      const marked = entry.marked.get(words(entry, point.time));
      if (marked) {
        text += `. ${marked}`;
      }
    }
    entry.element.querySelector("[data-legend]").textContent = text;
  }

  function show(entry, years) {
    const points = entry.data.line || entry.data.bars;
    for (const button of entry.element.querySelectorAll("[data-range]")) {
      button.setAttribute("aria-pressed", String(button.dataset.range === years));
    }
    if (years === "all") {
      entry.chart.timeScale().fitContent();
      return;
    }
    const seconds = (time) => (typeof time === "string" ? Date.parse(time) / 1000 : time);
    const start = seconds(points[points.length - 1].time) - Number(years) * 365.25 * 86400;
    const from = points.findIndex((point) => seconds(point.time) >= start);
    entry.chart.timeScale().setVisibleLogicalRange({ from: from - 0.5, to: points.length - 0.5 });
  }

  function draw(element, data) {
    const library = window.LightweightCharts;
    const box = element.querySelector("[data-box]");
    const entry = { element, data };
    entry.chart = library.createChart(box, {
      autoSize: true,
      timeScale: { minBarSpacing: 0.01, timeVisible: !data.daily },
    });
    if (!data.daily) {
      entry.chart.applyOptions({
        localization: { timeFormatter: (time) => words(entry, time) },
      });
    }
    if (data.line) {
      entry.main = entry.chart.addSeries(library.LineSeries, { lineWidth: 2 });
      entry.main.setData(data.line);
    } else {
      entry.main = entry.chart.addSeries(library.CandlestickSeries, {});
      entry.main.setData(data.bars);
      entry.volume = entry.chart.addSeries(library.HistogramSeries, { priceFormat: { type: "volume" } }, 1);
      entry.chart.panes()[0].setStretchFactor(4);
      entry.chart.panes()[1].setStretchFactor(1);
      entry.markers = library.createSeriesMarkers(entry.main, []);
    }
    const points = data.line || data.bars;
    entry.index = new Map(points.map((point, index) => [words(entry, point.time), index]));
    entry.marked = new Map((data.markers || []).map((marker) => [words(entry, marker.time), marker.text]));
    theme(entry);
    entry.chart.subscribeCrosshairMove((param) => legend(entry, param.time));
    for (const button of element.querySelectorAll("[data-range]")) {
      button.addEventListener("click", () => show(entry, button.dataset.range));
    }
    charts.set(element, entry);
    legend(entry);
    show(entry, "all");
    announce(entry);
  }

  function announce(entry) {
    entry.element.dispatchEvent(new CustomEvent("pricechart:drawn", { bubbles: true }));
  }

  async function load(element) {
    const legendLine = element.querySelector("[data-legend]");
    try {
      const response = await fetch(element.dataset.src, { headers: { Accept: "application/json" } });
      const data = await response.json();
      if (!response.ok) {
        throw new Error(data.error || "The chart could not be loaded.");
      }
      if (!element.isConnected) {
        return;
      }
      element.querySelector("[data-note]").textContent = data.note || "";
      if ((data.line || data.bars).length === 0) {
        legendLine.textContent = "There are no bars to draw.";
        return;
      }
      draw(element, data);
    } catch (error) {
      console.warn(error);
      legendLine.textContent = "The chart could not be loaded.";
    }
  }

  function start() {
    for (const [element, entry] of charts) {
      if (!element.isConnected) {
        entry.chart.remove();
        charts.delete(element);
      }
    }
    for (const element of document.querySelectorAll("[data-src]:not([data-drawn])")) {
      element.dataset.drawn = "yes";
      load(element);
    }
  }

  function repaint() {
    for (const entry of charts.values()) {
      theme(entry);
      announce(entry);
    }
  }

  // A file that is too large is stopped here, before it is sent.
  document.addEventListener("change", (event) => {
    const input = event.target;
    if (input.dataset && input.dataset.maxBytes && input.files.length) {
      const large = input.files[0].size > Number(input.dataset.maxBytes);
      input.setCustomValidity(large ? "This file is too large." : "");
      input.reportValidity();
    }
  });

  window.priceChart = { get: (element) => charts.get(element), start };
  dark.addEventListener("change", repaint);
  new MutationObserver(repaint).observe(document.documentElement, { attributeFilter: ["data-theme"] });
  document.body.addEventListener("htmx:afterSettle", start);
  document.body.addEventListener("htmx:historyRestore", start);
  start();
})();
