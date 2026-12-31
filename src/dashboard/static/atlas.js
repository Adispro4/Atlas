"use strict";

// Gives HTMX the token of this page, and says so when the dashboard stops answering.
(function () {
  const token = document.querySelector('meta[name="atlas-token"]').content;
  const instance = document.body.dataset.instance;
  const notices = document.getElementById("notice-area");

  document.body.addEventListener("htmx:configRequest", (event) => {
    event.detail.headers["X-Atlas-Token"] = token;
  });

  function isPoll(event) {
    // Whatever refreshes itself is asked for under /parts/.
    return event.detail.pathInfo.requestPath.startsWith("/parts/");
  }

  // ── Kill switch ─────────────────────────────────────────────────────
  // Plain script without HTMX: the dialog is part of the page, and it needs only one request.

  const KILL_TIMEOUT_MS = 10000;

  function killText(dialog, variant) {
    for (const text of dialog.querySelectorAll("[data-when]")) {
      text.hidden = text.dataset.when !== variant;
    }
  }

  function killReset(dialog) {
    dialog.querySelector("[data-kill-failed]").hidden = true;
    dialog.querySelector("[data-kill-busy]").hidden = true;
    dialog.querySelector("[data-kill-confirm]").disabled = false;
  }

  function killFailed(dialog, message) {
    killReset(dialog);
    dialog.querySelector("[data-kill-message]").textContent = message;
    dialog.querySelector("[data-kill-failed]").hidden = false;
  }

  async function killSend(dialog) {
    const button = dialog.querySelector("[data-kill-confirm]");
    button.disabled = true;
    dialog.querySelector("[data-kill-failed]").hidden = true;
    dialog.querySelector("[data-kill-busy]").hidden = false;
    let response;
    try {
      response = await fetch(dialog.dataset.url, {
        method: "POST",
        headers: { "X-Atlas-Token": token },
        signal: AbortSignal.timeout(KILL_TIMEOUT_MS),
      });
    } catch (error) {
      killFailed(dialog, "The dashboard did not answer, so nobody knows whether the switch is on.");
      return;
    }
    if (response.ok) {
      window.location.assign(dialog.dataset.url);
      return;
    }
    let message = "The switch was not set. Reload the page and try again.";
    try {
      message = (await response.json()).message || message;
    } catch (error) {
      // The answer was not from the kill switch itself, such as for a page that is out of date.
    }
    killFailed(dialog, message);
  }

  document.body.addEventListener("click", (event) => {
    const opener = event.target.closest("[data-kill-open]");
    if (opener) {
      const dialog = document.getElementById(opener.dataset.killOpen);
      killReset(dialog);
      dialog.showModal();
      return;
    }
    const confirm = event.target.closest("[data-kill-confirm]");
    if (confirm) {
      killSend(confirm.closest("dialog"));
    }
  });

  // The texts follow the state that the top bar last showed.
  document.body.addEventListener("htmx:afterSwap", (event) => {
    if (event.detail.target.id !== "status") {
      return;
    }
    for (const item of event.detail.target.querySelectorAll("[data-kill]")) {
      const dialog = document.getElementById(`kill-${item.dataset.kill}`);
      if (dialog) {
        killText(dialog, item.dataset.variant);
      }
    }
  });

  function lost() {
    for (const dialog of document.querySelectorAll(".kill-dialog")) {
      killText(dialog, "unknown");
    }
    document.body.classList.add("lost");
    const status = document.getElementById("status");
    const message = document.createElement("p");
    message.className = "status-lost";
    message.textContent = "Dashboard does not answer";
    status.replaceChildren(message);
    const old = document.createElement("div");
    old.className = "notice notice-bad";
    old.textContent = "Dashboard does not answer. What is shown below is old.";
    notices.replaceChildren(old);
  }

  for (const name of ["htmx:sendError", "htmx:timeout"]) {
    document.body.addEventListener(name, (event) => {
      // A command that got no answer is not the same as a dashboard that is gone.
      if (event.detail.elt.matches("[data-command]")) {
        const note = document.createElement("div");
        note.className = "notice notice-bad";
        note.textContent = "No answer. The command may have been carried out all the same. Look at the state before you try again.";
        notices.replaceChildren(note);
      } else {
        lost();
      }
    });
  }

  document.body.addEventListener("htmx:responseError", (event) => {
    if (isPoll(event)) {
      lost();
    } else {
      // The dashboard's own message about what was not done.
      notices.innerHTML = event.detail.xhr.responseText;
    }
  });

  document.body.addEventListener("htmx:afterSwap", (event) => {
    if (event.detail.target.id !== "status") {
      return;
    }
    const answered = event.detail.target.querySelector("[data-instance]");
    // Another start of the dashboard: this page holds the old token, so it is loaded again.
    if (answered && answered.dataset.instance !== instance) {
      window.location.reload();
      return;
    }
    if (document.body.classList.contains("lost")) {
      document.body.classList.remove("lost");
      notices.replaceChildren();
    }
  });

  // A part that refreshes itself is only drawn again when it has changed, and keeps its scroll
  // positions. HTMX itself keeps the focus of an element that has an id.
  const drawn = new Map();
  let scrolled = [];
  const scrollers = ".table-box, pre[id]";

  // What was typed or ticked in a part that is drawn again stays.
  let typed = [];
  // And what was opened.
  let opened = [];

  function keepTyped(part) {
    return Array.from(part.querySelectorAll("input[id]:not([type=hidden])"))
      .filter((field) => field.value !== field.defaultValue || field.checked !== field.defaultChecked)
      .map((field) => ({ id: field.id, value: field.value, checked: field.checked }));
  }

  document.body.addEventListener("htmx:afterSwap", () => {
    for (const was of typed) {
      const field = document.getElementById(was.id);
      if (field) {
        field.value = was.value;
        field.checked = was.checked;
      }
    }
    typed = [];
    for (const id of opened) {
      const box = document.getElementById(id);
      if (box) {
        box.open = true;
      }
    }
    opened = [];
  });

  document.body.addEventListener("htmx:beforeSwap", (event) => {
    const target = event.detail.target;
    // The answer to a command is shown beside its button, also if it was refused.
    if (target.classList.contains("result")) {
      event.detail.shouldSwap = true;
      event.detail.isError = false;
      return;
    }
    if (!isPoll(event) || target.id === "status" || !event.detail.shouldSwap) {
      return;
    }
    if (drawn.get(target.id) === event.detail.serverResponse) {
      event.detail.shouldSwap = false;
      return;
    }
    drawn.set(target.id, event.detail.serverResponse);
    typed = keepTyped(target);
    opened = Array.from(target.querySelectorAll("details[id][open]"), (box) => box.id);
    scrolled = Array.from(target.querySelectorAll(scrollers), (box) => ({
      part: target.id,
      left: box.scrollLeft,
      top: box.scrollTop,
      // Output that was read to its end stays at its end.
      atEnd: box.tagName === "PRE" && box.scrollTop + box.clientHeight >= box.scrollHeight - 4,
    }));
  });

  document.body.addEventListener("htmx:afterSwap", () => {
    scrolled.forEach((was, index) => {
      const box = document.getElementById(was.part)?.querySelectorAll(scrollers)[index];
      if (box) {
        box.scrollLeft = was.left;
        box.scrollTop = was.atEnd ? box.scrollHeight : was.top;
      }
    });
    scrolled = [];
  });

  for (const output of document.querySelectorAll("pre[id]")) {
    output.scrollTop = output.scrollHeight;
  }

  // Confirmation before an action: a button asks the server for a fragment with a <dialog> and
  // puts it here (hx-target="#dialog-area"). Its form sends the action with confirmed=yes.
  const dialogs = document.createElement("div");
  dialogs.id = "dialog-area";
  document.body.append(dialogs);

  document.body.addEventListener("htmx:afterSwap", (event) => {
    const dialog = event.detail.target === dialogs ? dialogs.querySelector("dialog") : null;
    if (!dialog) {
      return;
    }
    const asker = event.detail.requestConfig.elt;
    dialog.addEventListener("cancel", (cancelled) => {
      if (dialog.dataset.busy) {
        cancelled.preventDefault();
      }
    });
    dialog.addEventListener("close", () => {
      // While its command runs it stays in the page, or the answer would be lost.
      if (dialog.dataset.busy) {
        return;
      }
      dialogs.replaceChildren();
      // The button may have been drawn again meanwhile.
      const button = asker.id ? document.getElementById(asker.id) : null;
      (button || asker.querySelector("button[type=submit]"))?.focus();
    });
    notices.replaceChildren();
    dialog.showModal();
  });

  // A command takes a while: a second click must not send it again.
  document.body.addEventListener("htmx:beforeRequest", (event) => {
    const dialog = event.detail.elt.matches("[data-command]") ? event.detail.elt.closest("dialog") : null;
    if (!dialog) {
      return;
    }
    dialog.dataset.busy = "yes";
    notices.replaceChildren();
    for (const button of dialog.querySelectorAll("button")) {
      button.disabled = true;
    }
  });

  document.body.addEventListener("htmx:afterRequest", (event) => {
    const dialog = event.detail.elt.closest("#dialog-area dialog");
    if (!dialog) {
      return;
    }
    delete dialog.dataset.busy;
    if (dialog.open) {
      dialog.close();
    } else {
      dialogs.replaceChildren();
    }
  });
})();
