"use strict";

// The details of a row are loaded when it is opened. The list is drawn again every 15 seconds, and
// an opened row stays open. Its details are asked for again when the list has changed.
(function () {
  const loaded = new Map(); // id of a row -> the box with its details
  let open = [];

  async function load(row) {
    const box = row.querySelector(".signal-more");
    loaded.set(row.id, box);
    try {
      const response = await fetch(row.dataset.signal, { headers: { "HX-Request": "true" }, signal: AbortSignal.timeout(10000) });
      // The answer is a part made by the server, which escapes all text of the databases and the log.
      box.innerHTML = await response.text();
      if (!response.ok) {
        loaded.delete(row.id);
      }
    } catch (error) {
      box.textContent = "The details could not be loaded. Close the row and open it again.";
      loaded.delete(row.id);
    }
  }

  // "toggle" does not bubble, so it is caught on the way down.
  document.addEventListener("toggle", (event) => {
    const row = event.target;
    if (row.matches && row.matches("details[data-signal]") && row.open && !loaded.has(row.id)) {
      load(row);
    }
  }, true);

  document.addEventListener("htmx:beforeSwap", (event) => {
    if (event.detail.target.id === "signals") {
      open = Array.from(event.detail.target.querySelectorAll("details[open]"), (row) => row.id);
    }
  });

  document.addEventListener("htmx:afterSwap", (event) => {
    if (event.detail.target.id !== "signals") {
      return;
    }
    for (const id of open) {
      const row = document.getElementById(id);
      if (row) {
        const box = loaded.get(id);
        if (box) {
          row.querySelector(".signal-more").replaceWith(box);
        }
        row.open = true;
        // The list has changed, so the details may have too. What they showed stays until the answer is there.
        load(row);
      }
    }
  });
})();
