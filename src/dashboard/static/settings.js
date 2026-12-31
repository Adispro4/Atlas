"use strict";

// The Settings page: locks the fields of strategies that are not paused, and moves strategies up and down.
(function () {
  function sync() {
    const state = document.getElementById("settings-locks");
    const form = document.querySelector("form[data-settings]");
    if (!state || !form) {
      return;
    }
    const locked = new Set(JSON.parse(state.dataset.locked));
    const isLocked = (name) => (name === "*" ? locked.size > 0 : locked.has(name));
    // Only the lock changes. What was typed stays.
    for (const field of form.querySelectorAll("[data-lock]")) {
      field.disabled = isLocked(field.dataset.lock);
    }
    for (const note of form.querySelectorAll("[data-lock-note]")) {
      note.hidden = !isLocked(note.dataset.lockNote);
    }
    document.getElementById("settings-stale").hidden = state.dataset.stamp === form.elements.stamp.value;
  }

  function ends(list) {
    const rows = list.querySelectorAll("[data-row]");
    rows.forEach((row, index) => {
      row.querySelector('[data-move="up"]').disabled = index === 0;
      row.querySelector('[data-move="down"]').disabled = index === rows.length - 1;
    });
  }

  document.addEventListener("click", (event) => {
    const button = event.target.closest("[data-move]");
    if (!button) {
      return;
    }
    const row = button.closest("[data-row]");
    const list = row.parentElement;
    if (button.dataset.move === "up" && row.previousElementSibling) {
      list.insertBefore(row, row.previousElementSibling);
    } else if (button.dataset.move === "down" && row.nextElementSibling) {
      list.insertBefore(row.nextElementSibling, row);
    }
    ends(list);
    // A moved button loses the focus. At an end it is switched off, so the other one gets it.
    (button.disabled ? row.querySelector("[data-move]:not(:disabled)") : button)?.focus();
  });

  document.addEventListener("htmx:afterSettle", sync);
  sync();
})();
