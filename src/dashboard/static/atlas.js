"use strict";

// Gives HTMX the token of this page, and says so when the dashboard stops answering.
(function () {
  const token = document.querySelector('meta[name="atlas-token"]').content;
  const instance = document.body.dataset.instance;
  const notices = document.getElementById("notice-area");
  const polls = ["/parts/status", "/parts/overview"];

  document.body.addEventListener("htmx:configRequest", (event) => {
    event.detail.headers["X-Atlas-Token"] = token;
  });

  function isPoll(event) {
    return polls.includes(event.detail.pathInfo.requestPath);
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
})();
