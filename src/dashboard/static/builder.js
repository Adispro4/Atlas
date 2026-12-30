"use strict";

// Draws the form of the builder from components_schema(), keeps the draft as one object, and has it
// checked after each change. No component is named here: a new one appears by itself.
// Each value and each condition is one line. Only conditions within conditions are indented.
// Other scripts of the page use window.strategyBuilder and the event "strategy:checked".
(function () {
  const source = document.getElementById("builder-data");
  if (!source) {
    return;
  }
  const data = JSON.parse(source.textContent);
  const schema = data.schema;
  const token = document.querySelector('meta[name="atlas-token"]').content;

  const form = document.getElementById("builder-form");
  const fieldsBox = document.getElementById("builder-fields");
  const problemsBox = document.getElementById("builder-problems");
  const words = document.getElementById("builder-words");
  const wordsStatus = document.getElementById("words-status");
  const saveStatus = document.getElementById("save-status");
  const saveButton = document.getElementById("save-button");

  // What is missing before anyone has touched the field is said quietly.
  const QUIET = new Set(["this is missing", "choose a component", "choose the symbol that it trades", "add at least one"]);
  const LONG_TEXTS = new Set(["idea", "note"]);

  const draft = data.draft;
  const touched = new Set();
  const stash = new Map(); // what was switched off, so that switching it on again brings it back
  const spots = new Map(); // path -> {error, controls}
  const folded = new Map(); // path -> a function that shows the folded field in full
  const unfolded = new WeakMap(); // holder -> names of its fields that are shown in full
  let savePressed = false;
  let problems = [];
  let checkedOk = false;
  let checkNumber = 0;
  let waiting = 0;
  let saving = false;

  // ── Small helpers ──────────────────────────────────────────────────

  function el(tag, attributes, ...children) {
    const element = document.createElement(tag);
    for (const [name, value] of Object.entries(attributes || {})) {
      if (value === false || value === null || value === undefined) {
        continue;
      }
      element.setAttribute(name, value === true ? "" : value);
    }
    element.append(...children.filter((child) => child !== null && child !== undefined));
    return element;
  }

  function button(text, id, action, extra) {
    const element = el("button", { type: "button", class: "button button-small", id, ...extra }, text);
    element.addEventListener("click", action);
    return element;
  }

  const copy = (value) => (value === undefined ? undefined : JSON.parse(JSON.stringify(value)));
  const idOf = (path) => path.replaceAll(".", "-");
  const capital = (text) => text.charAt(0).toUpperCase() + text.slice(1);
  const hasDefault = (field) => field.default !== undefined && field.default !== null;
  const specsOf = (group) => schema.components[group === "conditions" ? "condition" : group];
  const specOf = (group, type) => specsOf(group).find((spec) => spec.type === type);
  const isComponent = (kind) => kind in schema.components;
  const isObject = (value) => typeof value === "object" && value !== null && !Array.isArray(value);
  const readable = () => isObject(draft.definition) && ["single", "ranked"].includes(draft.definition.kind);
  const kindFields = () => schema.strategies[draft.definition.kind];
  const ranked = () => kindFields().some((field) => field.kind === "symbols");

  // The fields that a value has not been given yet get their defaults, so that the form shows them.
  function complete(object, fields) {
    for (const field of fields) {
      if (object[field.name] === undefined && hasDefault(field)) {
        object[field.name] = copy(field.default);
      }
      const value = object[field.name];
      if (value === undefined || value === null) {
        continue;
      }
      // A version written by hand can hold anything. What does not fit is left for the check to name.
      if (isComponent(field.kind)) {
        completeComponent(field.kind, value);
      } else if (field.kind === "conditions" && Array.isArray(value)) {
        value.forEach((item) => completeComponent("condition", item));
      } else if (field.kind === "side" && isObject(value)) {
        complete(value, schema.strategies.side);
      }
    }
    return object;
  }

  function completeComponent(group, value) {
    if (!isObject(value)) {
      return;
    }
    const spec = specOf(group, value.type);
    if (spec) {
      complete(value, spec.fields);
    }
  }

  // A newly chosen component keeps what the one before had under the same name and of the same kind.
  function newComponent(group, type, before) {
    const spec = specOf(group, type);
    const old = before && specOf(group, before.type);
    const next = { type };
    for (const field of spec.fields) {
      const same = old && old.fields.find((other) => other.name === field.name && other.kind === field.kind);
      const value = same ? before[field.name] : undefined;
      if (value !== undefined && (!field.choices || [].concat(value).every((item) => field.choices.includes(item)))) {
        next[field.name] = value;
      } else if (field.kind === "conditions") {
        next[field.name] = [{}];
      }
    }
    return complete(next, spec.fields);
  }

  // Components whose only field holds conditions can be put around another one.
  function wrappers() {
    return schema.components.condition.filter(
      (spec) => spec.fields.length === 1 && ["condition", "conditions"].includes(spec.fields[0].kind),
    );
  }

  function inner(value) {
    const spec = value && wrappers().find((item) => item.type === value.type);
    if (!spec) {
      return null;
    }
    const held = value[spec.fields[0].name];
    const child = Array.isArray(held) ? (held.length === 1 ? held[0] : null) : held;
    return child && child.type ? child : null;
  }

  // ── Drawing ────────────────────────────────────────────────────────

  function spot(path, controls) {
    const error = el("p", { class: "field-error", id: `err-${idOf(path)}` });
    for (const control of controls) {
      control.setAttribute("aria-describedby", [control.getAttribute("aria-describedby"), error.id].filter(Boolean).join(" "));
    }
    spots.set(path, { error, controls });
    return error;
  }

  function limits(field) {
    const low = field.min !== undefined ? `from ${field.min}` : field.above !== undefined ? `more than ${field.above}` : "";
    const high = field.max !== undefined ? `up to ${field.max}` : field.below !== undefined ? `less than ${field.below}` : "";
    return [low, high].filter(Boolean).join(", ");
  }

  function changed(path, redraw, focus) {
    touched.add(path);
    if (redraw) {
      draw();
      if (focus) {
        document.getElementById(focus)?.focus();
      }
    }
    schedule();
  }

  function title(field) {
    return field.name === "name" && data.opened ? "Name" : field.title;
  }

  function scalar(field, holder, path) {
    const id = `f-${idOf(path)}`;
    const numeric = field.kind === "integer" || field.kind === "number";
    const long = field.kind === "text" && LONG_TEXTS.has(field.name);
    const control = el(long ? "textarea" : "input", {
      id,
      type: long ? null : "text",
      rows: long ? "2" : null,
      inputmode: numeric ? (field.kind === "integer" ? "numeric" : "decimal") : null,
      class: numeric ? "short" : field.kind === "symbol" ? "symbol" : field.name,
      placeholder: field.kind === "symbol" && holder !== draft ? "Traded symbol" : null,
      spellcheck: LONG_TEXTS.has(field.name) ? null : "false",
    });
    const held = holder[field.name];
    control.value = Array.isArray(held) ? held.join(", ") : held === undefined || held === null ? "" : String(held);
    control.addEventListener("input", () => {
      let text = control.value;
      if (field.kind === "symbol" || field.kind === "symbols" || field.name === "symbol") {
        text = text.toUpperCase();
        if (text !== control.value) {
          const at = control.selectionStart;
          control.value = text;
          control.setSelectionRange(at, at);
        }
      }
      if (field.kind === "symbols") {
        const list = text.split(/[\s,;]+/).filter(Boolean);
        if (list.length) {
          holder[field.name] = list;
        } else {
          delete holder[field.name];
        }
      } else if (numeric) {
        const trimmed = text.trim();
        if (trimmed === "") {
          if (hasDefault(field)) {
            holder[field.name] = null; // an emptied field must not fall back to its default unseen
          } else {
            delete holder[field.name];
          }
        } else {
          holder[field.name] = /^-?(\d+(\.\d*)?|\.\d+)$/.test(trimmed) ? Number(trimmed) : trimmed;
        }
      } else if (field.name === "name" || field.name === "symbol" || field.name === "batch") {
        if (text.trim() === "") {
          delete holder[field.name];
        } else {
          holder[field.name] = text.trim();
        }
        if (field.name === "symbol" && holder === draft && !text.trim()) {
          holder.symbol = "";
        }
      } else {
        holder[field.name] = field.kind === "symbol" ? text.trim() : text;
      }
      changed(path, false);
    });
    return control;
  }

  function select(field, holder, path) {
    const control = el("select", { id: `f-${idOf(path)}` });
    for (const choice of field.choices) {
      control.append(el("option", { value: choice }, capital(choice)));
    }
    control.value = holder[field.name] ?? field.default ?? "";
    control.addEventListener("change", () => {
      holder[field.name] = control.value;
      changed(path, false);
    });
    return control;
  }

  function wrapper(path, cls, ...children) {
    return el("div", { class: cls, "data-path": path }, ...children);
  }

  // A text that is shown only now and then: limits with the focus or a problem, help with the focus.
  // It is always read out.
  function hintFor(kind, control, id, text) {
    if (!text) {
      return null;
    }
    control.setAttribute("aria-describedby", [control.getAttribute("aria-describedby"), id].filter(Boolean).join(" "));
    return el("small", { class: `hint ${kind}`, id }, text);
  }

  // ── Folding ────────────────────────────────────────────────────────

  function same(one, other) {
    if (!isObject(one) || !isObject(other)) {
      return JSON.stringify(one) === JSON.stringify(other);
    }
    const names = new Set([...Object.keys(one), ...Object.keys(other)]);
    return [...names].every((name) => same(one[name], other[name]));
  }

  // What a value says in a few words: its choices, or else its name.
  function summary(value) {
    const spec = specOf("value", value.type);
    const chosen = spec.fields.filter((field) => field.kind === "choice").map((field) => capital(String(value[field.name])));
    return chosen.join(" ") || spec.label;
  }

  // The words of the button that stands for a field which has its default, or null if it is shown in full.
  function foldedWords(field, holder) {
    const held = holder[field.name];
    if (field.kind === "value" && isObject(field.default) && isObject(held) && same(held, field.default)) {
      return `${field.title.toLowerCase()} ${summary(held)}`;
    }
    if (field.kind === "symbol" && !field.required && field.default === "" && !held) {
      return `Other ${field.title.toLowerCase()}`;
    }
    return null;
  }

  // Folding changes what is shown and never the draft.
  function foldable(field, holder, path, owner) {
    const names = unfolded.get(holder) || new Set();
    unfolded.set(holder, names);
    const words = names.has(field.name) ? null : foldedWords(field, holder);
    if (words === null) {
      names.add(field.name); // what was shown once does not close under the hands
      return renderField(field, holder, path, owner);
    }
    const open = () => {
      folded.delete(path);
      names.add(field.name);
      place.replaceWith(renderField(field, holder, path, owner));
    };
    const control = button(words, `fold-${idOf(path)}`, () => {
      open();
      showProblems();
      document.getElementById(`${isComponent(field.kind) ? "c" : "f"}-${idOf(path)}`)?.focus();
    }, { "aria-expanded": "false" });
    const place = wrapper(path, "item folded", control);
    folded.set(path, open);
    return place;
  }

  // ── The menu of a condition ────────────────────────────────────────

  let openMenu = null; // {box, trigger, panel}

  function closeMenu(focus) {
    if (!openMenu) {
      return;
    }
    const { trigger, panel } = openMenu;
    openMenu = null;
    panel.hidden = true;
    trigger.setAttribute("aria-expanded", "false");
    if (focus) {
      trigger.focus();
    }
  }

  function menu(path, name, tools) {
    const panel = el("div", { class: "menu-panel", id: `panel-${idOf(path)}`, role: "group", "aria-label": name, hidden: true }, ...tools);
    const box = el("div", { class: "menu" });
    const trigger = button("\u22ef", `menu-${idOf(path)}`, () => {
      const wasOpen = openMenu?.box === box;
      closeMenu(false);
      if (wasOpen) {
        return;
      }
      openMenu = { box, trigger, panel };
      panel.hidden = false;
      trigger.setAttribute("aria-expanded", "true");
    }, { "aria-label": name, title: name, "aria-expanded": "false", "aria-controls": panel.id });
    box.append(trigger, panel);
    box.addEventListener("keydown", (event) => {
      const moves = { ArrowDown: 1, ArrowUp: -1 };
      if (openMenu?.box !== box || !(event.key in moves)) {
        return;
      }
      event.preventDefault();
      const items = tools.filter((tool) => !tool.disabled);
      const at = items.indexOf(document.activeElement);
      const next = at < 0 ? (moves[event.key] > 0 ? 0 : items.length - 1) : (at + moves[event.key] + items.length) % items.length;
      items[next]?.focus();
    });
    box.addEventListener("focusout", (event) => {
      if (openMenu?.box === box && event.relatedTarget && !box.contains(event.relatedTarget)) {
        closeMenu(false);
      }
    });
    return box;
  }

  document.addEventListener("click", (event) => {
    if (openMenu && !openMenu.box.contains(event.target)) {
      closeMenu(false);
    }
  });
  document.addEventListener("keydown", (event) => {
    if (openMenu && event.key === "Escape") {
      event.preventDefault();
      closeMenu(true);
    }
  });

  // ── The fields ─────────────────────────────────────────────────────

  // "owner" is the group of the component that the field belongs to, or nothing.
  function renderField(field, holder, path, owner) {
    if (isComponent(field.kind)) {
      return componentField(field, holder, path);
    }
    if (field.kind === "conditions") {
      return conditionList(field, holder, path);
    }
    if (field.kind === "side") {
      return sideBlock(field, holder, path);
    }
    const id = `f-${idOf(path)}`;
    if (field.kind === "several_choices") {
      const boxes = field.choices.map((choice, number) => {
        const box = el("input", { type: "checkbox", id: `${id}-${number}` });
        box.checked = [].concat(holder[field.name] || []).includes(choice);
        box.addEventListener("change", () => {
          const before = [].concat(holder[field.name] || []);
          const chosen = field.choices.filter((item) => (item === choice ? box.checked : before.includes(item)));
          if (chosen.length) {
            holder[field.name] = chosen;
          } else {
            delete holder[field.name];
          }
          changed(path, false);
        });
        return box;
      });
      const error = spot(path, boxes);
      return el(
        "div",
        { class: "item several", "data-path": path, role: "group", "aria-labelledby": `${id}-title` },
        el("span", { class: "item-title", id: `${id}-title` }, field.title),
        ...boxes.map((box, number) => el("label", { class: "check" }, box, field.choices[number])),
        error,
      );
    }
    const known = ["choice", "integer", "number", "text", "symbol", "symbols"];
    if (!known.includes(field.kind)) {
      return wrapper(path, "item", el("p", { class: "field-error" }, `This page cannot show the field "${field.title}".`));
    }
    const control = field.kind === "choice" ? select(field, holder, path) : scalar(field, holder, path);
    // What a name or a list needs is always in sight. Within a component, help comes with the focus.
    const lasting = !owner && ["text", "symbols"].includes(field.kind);
    const notes = [field.help, field.kind === "symbols" ? "Separated by commas or spaces." : ""];
    if (field.name === "name" && data.opened) {
      notes.push("A new name saves it as a new strategy. This one stays.");
    }
    const note = notes.filter(Boolean).join(" ");
    let help = null;
    if (lasting && note) {
      help = el("small", { class: "help", id: `help-${idOf(path)}` }, note);
      control.setAttribute("aria-describedby", help.id);
    }
    const hint = hintFor("limits", control, `hint-${idOf(path)}`, [lasting ? "" : note, limits(field)].filter(Boolean).join(" "));
    const wide = field.kind === "symbols" || LONG_TEXTS.has(field.name) || field.name === "name";
    return wrapper(
      path,
      `item item-${field.kind}${wide ? " item-wide" : ""}`,
      el("label", { for: id }, title(field)),
      control,
      help,
      hint,
      spot(path, [control]),
    );
  }

  // A component in a field: the choice of one, with its own fields.
  function componentField(field, holder, path, tools) {
    const optional = !field.required && field.default === null;
    const present = holder[field.name] !== undefined && holder[field.name] !== null;
    if (optional && !present) {
      const add = button(`Add "${field.title}"`, `add-${idOf(path)}`, () => {
        holder[field.name] = copy(stash.get(path)) || {};
        changed(path, true, `c-${idOf(path)}`);
      });
      return wrapper(path, "item", add, spot(path, [add]));
    }
    const remove = optional
      ? button(`Remove "${field.title}"`, `remove-${idOf(path)}`, () => {
          stash.set(path, copy(holder[field.name]));
          delete holder[field.name];
          changed(path, true, `add-${idOf(path)}`);
        })
      : null;
    return slot(field.kind, field.title, holder, field.name, path, [...(tools || []), remove].filter(Boolean));
  }

  // The numbers of a condition within its lists, such as "1.2".
  function place(path) {
    return path.split(".").filter((part) => /^\d+$/.test(part)).map((part) => Number(part) + 1).join(".");
  }

  function slot(group, label, holder, key, path, tools) {
    const value = holder[key];
    const spec = isObject(value) && value.type ? specOf(group, value.type) : null;
    const id = `c-${idOf(path)}`;
    const control = el("select", { id });
    if (!spec) {
      control.append(el("option", { value: "" }, isObject(value) && value.type ? `Not known: ${value.type}` : "Choose\u2026"));
    }
    for (const item of specsOf(group)) {
      control.append(el("option", { value: item.type }, item.label));
    }
    control.value = spec ? spec.type : "";
    control.title = spec ? spec.help : "";
    control.addEventListener("change", () => {
      holder[key] = newComponent(group, control.value, holder[key]);
      changed(path, true, id);
    });

    const error = spot(path, [control]);
    const hint = hintFor("about", control, `help-${idOf(path)}`, spec?.help);
    const line = el("div", { class: "line" }, el("div", { class: "item pick" }, el("label", { for: id }, label), control, hint, error));
    const own = el("div", { class: "own" });
    const nested = el("div", { class: "nested" });
    for (const field of spec ? spec.fields : []) {
      const inside = `${path}.${field.name}`;
      if (field.kind === "condition" || field.kind === "conditions") {
        nested.append(renderField(field, value, inside, group));
      } else if (group === "condition" && isComponent(field.kind)) {
        own.append(foldable(field, value, inside, group)); // each value of a condition has its own line
      } else {
        line.append(foldable(field, value, inside, group));
      }
    }

    const items = [];
    if (group === "condition") {
      if (spec) {
        for (const around of wrappers()) {
          items.push(
            button(`Wrap in "${around.label}"`, `wrap-${around.type}-${idOf(path)}`, () => {
              const field = around.fields[0];
              const before = holder[key];
              holder[key] = { type: around.type, [field.name]: field.kind === "conditions" ? [before] : before };
              changed(path, true, id);
            }),
          );
        }
        if (inner(value)) {
          items.push(
            button("Unwrap", `unwrap-${idOf(path)}`, () => {
              holder[key] = inner(holder[key]);
              changed(path, true, id);
            }),
          );
        }
      }
      items.push(...tools);
      if (items.length) {
        const number = place(path);
        line.append(menu(path, `Change ${typeof key === "number" ? `condition ${number}` : label.toLowerCase()}`, items));
      }
    } else {
      line.append(...tools);
    }
    return wrapper(
      path,
      "item component",
      line,
      own.childElementCount ? own : null,
      nested.childElementCount ? nested : null,
    );
  }

  function conditionList(field, holder, path) {
    const list = Array.isArray(holder[field.name]) ? holder[field.name] : [];
    const addId = `add-${idOf(path)}`;
    const add = button("Add condition", addId, () => {
      holder[field.name] = [...list, {}];
      changed(path, true, `c-${idOf(path)}-${list.length}`);
    });
    const rows = list.map((item, number) => {
      const move = (step) => () => {
        const next = [...list];
        [next[number], next[number + step]] = [next[number + step], next[number]];
        holder[field.name] = next;
        changed(path, true, `menu-${idOf(path)}-${number + step}`);
      };
      const tools = [
        button("Move up", `up-${idOf(path)}-${number}`, move(-1), { disabled: number === 0 }),
        button("Move down", `down-${idOf(path)}-${number}`, move(1), { disabled: number === list.length - 1 }),
        button("Remove", `remove-${idOf(path)}-${number}`, () => {
          holder[field.name] = list.filter((_, other) => other !== number);
          const left = list.length - 1;
          changed(path, true, left ? `c-${idOf(path)}-${Math.min(number, left - 1)}` : addId);
        }),
      ];
      return el("li", {}, slot("condition", `Condition ${number + 1}`, list, number, `${path}.${number}`, tools));
    });
    const error = spot(path, [add]);
    return wrapper(path, "item list", el("ol", { class: "conditions" }, ...rows), error, add);
  }

  function sideBlock(field, holder, path) {
    const side = isObject(holder[field.name]) ? holder[field.name] : null;
    const id = `f-${idOf(path)}`;
    const box = el("input", { type: "checkbox", id });
    box.checked = side !== null;
    box.addEventListener("change", () => {
      if (box.checked) {
        holder[field.name] = copy(stash.get(path)) || complete({}, schema.strategies.side);
      } else {
        stash.set(path, copy(holder[field.name]));
        delete holder[field.name];
      }
      changed(path, true, id);
    });
    const error = spot(path, [box]);
    const block = el(
      "div",
      { class: `side${side ? " on" : ""}`, "data-path": path, role: "group", "aria-label": `${field.title} rules` },
      el("label", { class: "check side-switch" }, box, `${field.title} rules`),
      error,
    );
    if (side) {
      block.append(
        el("div", { class: "rows" }, ...schema.strategies.side.map((item) => renderField(item, side, `${path}.${item.name}`))),
      );
    }
    return block;
  }

  function card(heading, layout, ...children) {
    return el(
      "section",
      { class: "card" },
      el("header", { class: "card-head" }, el("h2", {}, heading)),
      el("div", { class: layout }, ...children),
    );
  }

  function draw() {
    openMenu = null;
    spots.clear();
    folded.clear();
    const definition = draft.definition;
    const own = Object.fromEntries(schema.strategies.draft.map((field) => [field.name, field]));
    const fields = kindFields();
    const byName = (name) => fields.filter((field) => field.name === name);
    const render = (field) => renderField(field, definition, `definition.${field.name}`);
    const fromDraft = (name) => renderField(own[name], draft, name);

    const what = card(
      ranked() ? "A ranked list" : "One symbol",
      "stacked",
      ...byName("name").map(render),
      ...(ranked() ? [] : [fromDraft("symbol"), fromDraft("schedule")]),
    );
    const rules = card("Rules", "rows", ...fields.filter((field) => field.name !== "name").map(render));
    rules.setAttribute("data-path", "definition");
    rules.querySelector("header").after(spot("definition", []));
    const about = card("Notes", "stacked", ...["idea", "note", "created_by", "batch"].map(fromDraft));
    fieldsBox.replaceChildren(what, rules, about);
    showProblems();
  }

  // ── Checking ───────────────────────────────────────────────────────

  // No problem may stay out of sight: a folded field that one is about is shown in full.
  function unfoldProblems() {
    for (let found = true; found; ) {
      found = false;
      for (const [path, open] of folded) {
        if (problems.some((problem) => problem.field === path || problem.field.startsWith(`${path}.`))) {
          open();
          found = true;
        }
      }
    }
  }

  function showProblems() {
    unfoldProblems();
    for (const { error, controls } of spots.values()) {
      error.replaceChildren();
      error.parentElement?.classList.remove("has-problem");
      controls.forEach((control) => control.removeAttribute("aria-invalid"));
    }
    problemsBox.replaceChildren();
    for (const problem of problems) {
      const path = problem.field.split(".");
      while (path.length && !spots.has(path.join("."))) {
        path.pop();
      }
      const found = spots.get(path.join("."));
      const quiet = !savePressed && QUIET.has(problem.text) && !touched.has(problem.field);
      const line = el("span", { class: quiet ? "quiet" : null }, capital(problem.text));
      (found ? found.error : problemsBox).append(line);
      found?.error.parentElement?.classList.add("has-problem");
      if (found && !quiet) {
        found.controls.forEach((control) => control.setAttribute("aria-invalid", "true"));
      }
    }
  }

  async function send(url, body) {
    const response = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Atlas-Token": token },
      body: JSON.stringify(body),
    });
    const type = response.headers.get("content-type") || "";
    if (!type.startsWith("application/json")) {
      throw new Error(response.status === 403 ? "The page is out of date. Reload it." : "The dashboard did not answer as expected.");
    }
    return response.json();
  }

  function schedule() {
    checkedOk = false;
    window.clearTimeout(waiting);
    checkNumber += 1; // an answer to an older draft is no longer wanted
    waiting = window.setTimeout(check, 300);
  }

  async function check() {
    checkNumber += 1;
    const number = checkNumber;
    let answer;
    try {
      answer = await send("/strategies/check", draft);
    } catch (error) {
      answer = { ok: false, failed: error instanceof TypeError ? "The dashboard does not answer." : error.message };
    }
    if (number !== checkNumber) {
      return;
    }
    if (!answer.failed && !Array.isArray(answer.problems)) {
      answer = { ok: false, failed: "The dashboard did not answer as expected." };
    }
    if (!answer.failed && answer.message) {
      answer.failed = answer.message;
    }
    checkedOk = answer.ok;
    problems = answer.problems || [];
    showProblems();
    words.replaceChildren();
    if (answer.failed) {
      wordsStatus.textContent = `The strategy could not be checked. ${answer.failed}`;
    } else if (answer.ok) {
      wordsStatus.textContent = `Ready. It needs ${answer.bars_needed} days of prices before its first decision.`;
      words.append(...answer.text.map((line) => el("p", {}, line)));
    } else {
      const count = problems.length;
      wordsStatus.textContent = `${count} ${count === 1 ? "thing is" : "things are"} missing or wrong. The sentences appear when all is well.`;
    }
    document.dispatchEvent(new CustomEvent("strategy:checked", { detail: { ok: checkedOk } }));
  }

  // ── Saving ─────────────────────────────────────────────────────────

  let saved = "";
  const dirty = () => JSON.stringify(draft) !== saved;

  async function save() {
    if (saving) {
      return;
    }
    saving = true;
    saveButton.disabled = true;
    savePressed = true;
    saveStatus.textContent = "Saving.";
    const body = { ...draft };
    if (data.opened) {
      body.opened = data.opened;
    }
    const renamed = data.opened && draft.definition.name !== data.opened;
    const origin = data.copied_from || (renamed ? data.opened : null);
    if (origin) {
      body.copied_from = origin;
    }
    try {
      const answer = await send("/strategies/save", body);
      if (answer.ok) {
        saved = JSON.stringify(draft);
        window.location.assign(answer.url);
        return;
      }
      window.clearTimeout(waiting);
      checkNumber += 1;
      if (answer.problems.length) {
        problems = answer.problems;
      }
      showProblems();
      saveStatus.textContent = answer.message;
      const first = form.querySelector("[aria-invalid=true]");
      (first || problemsBox).focus();
    } catch (error) {
      saveStatus.textContent = `It is not saved. ${error instanceof TypeError ? "The dashboard does not answer." : error.message}`;
    }
    saving = false;
    saveButton.disabled = false;
  }

  form.addEventListener("submit", (event) => {
    event.preventDefault();
    save();
  });

  window.addEventListener("beforeunload", (event) => {
    if (dirty()) {
      event.preventDefault();
      event.returnValue = "";
    }
  });

  // ── A wish ─────────────────────────────────────────────────────────

  const dialog = document.getElementById("wish-dialog");
  const wishButton = document.getElementById("wish-button");
  const wishText = document.getElementById("wish-text");
  const wishStrategy = document.getElementById("wish-strategy");
  const wishError = document.getElementById("wish-error");

  wishButton.addEventListener("click", () => {
    wishStrategy.value = draft.definition.name || "";
    wishError.textContent = "";
    dialog.showModal();
    wishText.focus();
  });
  document.getElementById("wish-cancel").addEventListener("click", () => dialog.close());
  dialog.addEventListener("close", () => wishButton.focus());
  document.getElementById("wish-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    try {
      const answer = await send("/strategies/wish", { text: wishText.value, strategy: wishStrategy.value });
      if (!answer.ok) {
        wishError.textContent = answer.message;
        return;
      }
      wishText.value = "";
      dialog.close();
      saveStatus.textContent = answer.message;
    } catch (error) {
      wishError.textContent = `It is not saved. ${error instanceof TypeError ? "The dashboard does not answer." : error.message}`;
    }
  });

  // ── Start ──────────────────────────────────────────────────────────

  function start() {
    complete(draft, schema.strategies.draft.filter((field) => field.kind !== "strategy"));
    complete(draft.definition, kindFields());
    if (data.fresh) {
      const side = kindFields().find((field) => field.kind === "side");
      if (side) {
        draft.definition[side.name] = complete({}, schema.strategies.side);
      }
    }
    // A side or a rule that is not there is left out, as when it is switched off.
    for (const [name, value] of Object.entries(draft.definition)) {
      if (value === null) {
        delete draft.definition[name];
      } else if (isObject(value)) {
        for (const [inside, held] of Object.entries(value)) {
          if (held === null) {
            delete value[inside];
          }
        }
      }
    }
    saved = JSON.stringify(draft);
    draw();

    window.strategyBuilder = { draft: () => copy(draft), valid: () => checkedOk };
    // After the scripts that listen have started.
    if (document.readyState === "complete") {
      check();
    } else {
      document.addEventListener("DOMContentLoaded", check, { once: true });
    }
  }

  if (readable()) {
    start();
  } else {
    saved = JSON.stringify(draft);
    saveButton.disabled = true;
    fieldsBox.replaceChildren(el("p", { class: "notice notice-bad" }, "This version can no longer be read, so the form cannot show it."));
    wordsStatus.textContent = "There is nothing to check.";
  }
})();
