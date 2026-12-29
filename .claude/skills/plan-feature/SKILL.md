---
name: plan-feature
description: Plan a new Atlas feature or a risky change (orders, risk, state, gateway) and write its spec for approval. Use before implementing any large work.
model: opus
effort: high
---

# Plan a feature

Output: `docs/specs/<feature>/spec.md`, approved by Adam. Write no production code during planning.

Planning runs on Opus at high effort. The settings above apply fully when Adam types `/plan-feature`, and only for that turn. If you started this skill yourself, or planning continues over several turns, check that the session is on Opus and high effort, and ask Adam to set `/model opus` and `/effort high` if not.

For critical work (see `CLAUDE.md`), be thorough rather than quick: trace every caller and failure path in the code, and compare at least two designs where the choice matters.

## 1. Gather

- `docs/roadmap.md`: confirm the dependencies are built, and list later features that depend on this one.
- `docs/backlog.md` and `docs/design-notes.md`: find open items this feature touches. Resolve each in the spec or say why it waits.
- The relevant `.claude/rules/` files and requirement IDs in `docs/requirements.md`.
- The actual code of every module this feature reads from or feeds. Do not rely on older specs for signatures.

## 2. Ask

Put open choices to Adam together. For each: the options, the trade-off in a line, and your recommendation. Do not ask what the code or the rules already answer.

For a feature modelled on RealTest, read its public documentation first and separate what it confirms from what you infer.

## 3. Write the spec

One file, as short as the feature allows:

1. **Goal and scope**, including what is left out.
2. **Requirements**: numbered and testable, with failure cases. "WHEN X, the system SHALL Y" is a useful form.
3. **Connections**: a table of every producer and consumer, with file, function, real types and units, and who calls it. Each new component must be reachable from `live.py` or `research.py`; name the exact line or function that will call it. Mark anything not built yet as planned.
4. **Design**: files, signatures, data models, tables and migrations, config keys, thread boundary, error handling.
5. **Safety**: how each relevant rule for orders, precision, data and isolation is met.
6. **Tests**: unit, simulated-broker end-to-end, and live paper tests. Live tests are separate tasks marked `requires_tws`.
7. **Tasks**: ordered checkboxes. Each names its files, its requirements, and the test that proves it, and is small enough for one hand-off. Mark each `[opus]` or `[sonnet]` by the critical list in `CLAUDE.md`; keep critical and other code in separate tasks. The last task is an end-to-end test through the entry point.

Keep the design to today's needs: SQLite, YAML, asyncio and direct imports. No Docker, ORM, event bus, plugin system, or interface with one implementation.

## 4. Get approval

Give Adam a short summary, the choices made and the risks. Wait for a clear yes before implementation starts.
