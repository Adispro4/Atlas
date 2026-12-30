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

  function lost() {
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
    document.body.addEventListener(name, lost);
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

  document.body.addEventListener("htmx:beforeSwap", (event) => {
    const target = event.detail.target;
    if (!isPoll(event) || target.id === "status" || !event.detail.shouldSwap) {
      return;
    }
    if (drawn.get(target.id) === event.detail.serverResponse) {
      event.detail.shouldSwap = false;
      return;
    }
    drawn.set(target.id, event.detail.serverResponse);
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
    dialog.addEventListener("close", () => {
      dialogs.replaceChildren();
      // The button may have been drawn again meanwhile.
      const button = asker.id ? document.getElementById(asker.id) : null;
      (button || asker.querySelector("button[type=submit]"))?.focus();
    });
    notices.replaceChildren();
    dialog.showModal();
  });

  document.body.addEventListener("htmx:afterRequest", (event) => {
    event.detail.elt.closest("#dialog-area dialog")?.close();
  });
})();
