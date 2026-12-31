"use strict";

// The form of the ranges: the values of each range and the number of combinations, as they are typed.
(function () {
  const form = document.getElementById("search-form");
  if (!form) {
    return;
  }
  const most = Number(form.dataset.most);
  const rows = Array.from(form.querySelectorAll(".number-row"));
  const total = document.getElementById("combinations");
  const number = (value) => value.toLocaleString("en-GB", { maximumFractionDigits: 6 });

  // The values that from, to and step make, or null while they do not fit.
  function values(row) {
    const [from, to, step] = ["from", "to", "step"].map((part) => {
      const text = row.querySelector(`[data-part="${part}"]`).value.trim().replace(",", ".");
      return text === "" ? NaN : Number(text);
    });
    if (![from, to, step].every(Number.isFinite) || step <= 0 || to < from) {
      return null;
    }
    const count = Math.floor((to - from) / step + 1e-9) + 1;
    return count > most ? { count } : { count, list: Array.from({ length: count }, (_, i) => from + i * step) };
  }

  function update() {
    let combinations = 1;
    let ranges = 0;
    let complete = true;
    for (const row of rows) {
      const ticked = row.querySelector('input[type="checkbox"]').checked;
      const tie = row.querySelector("select");
      const tied = ticked && tie.value !== "";
      for (const input of row.querySelectorAll("[data-part]")) {
        input.disabled = tied;
      }
      const note = row.querySelector("[data-values]");
      note.textContent = "";
      if (tied) {
        note.textContent = "Takes the values of the number that it is tied to.";
      } else if (ticked) {
        ranges += 1;
        const found = values(row);
        if (!found) {
          complete = false;
        } else {
          combinations *= found.count;
          if (found.count < 3) {
            note.textContent = `${found.count} value${found.count === 1 ? "" : "s"}: a range needs at least 3.`;
          } else if (found.list) {
            const list = found.count > 8 ? [...found.list.slice(0, 4), null, ...found.list.slice(-2)] : found.list;
            note.textContent = `${found.count} values: ${list.map((v) => (v === null ? "…" : number(v))).join(", ")}`;
          }
        }
      }
    }
    if (ranges === 0) {
      total.textContent = "Nothing is ticked yet.";
    } else if (!complete) {
      total.textContent = "Give from, to and step for each ticked number.";
    } else {
      const over = combinations > most ? ` At most ${number(most)} are possible.` : "";
      total.textContent = `${number(combinations)} combinations.${over}`;
    }
    total.classList.toggle("field-error", complete && combinations > most);
  }

  form.addEventListener("input", () => {
    update();
    document.getElementById("estimate").textContent = "";
  });
  form.addEventListener("change", update);
  form.addEventListener("submit", (event) => event.preventDefault());
  update();
})();
