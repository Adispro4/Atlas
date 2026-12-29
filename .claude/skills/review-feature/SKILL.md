---
name: review-feature
description: Review a finished Atlas feature or change before merge. Use after implementation tasks are complete.
---

# Review a feature

Review the code itself, not the implementer's summary.

## 1. Run the tools

Run the offline tests for the affected areas (the full offline suite only if this is the last review before the merge, and it has not run since the last code change), `ruff check .`, `ruff format --check .`, `lint-imports`, and coverage where the rules set a target. Quote real results. Run live tests only if Adam asked for them.

## 2. Check that it is connected

Most serious faults found in Atlas so far were parts that passed their own tests but were never joined up.

- Starting from `live.py` or `research.py`, trace the call path to each new component. A component that is built but never called is a blocking fault.
- For each event consumed, find where the consumer is registered and which running task delivers the event, and check that task has started by then.
- For each database read, confirm the table is in the database that connection opens.
- Look for tests that create the missing piece themselves, such as a table, a queue registration or a running dispatcher. They hide wiring faults.
- Confirm an end-to-end test runs the real entry point.

## 3. Check that it is correct

- Every requirement in the spec is met, with a test that would fail without it.
- Types, units and nullability match on both sides of every hand-off.
- `Decimal` for money, no lookahead, UTC timestamps, deterministic strategies.
- Failure paths: bad input, missing data, timeouts, disconnects, restarts, partial fills.
- Schema changes to `live_state.sqlite` or `audit.sqlite` have a migration step and a version increase.

## 4. Report and record

Sort findings into blocking, fix soon, and later. For each give file and line, what goes wrong, and the fix. Say "none" for an empty group.

Fix blocking findings before merge. Add the others to `docs/backlog.md`, remove items this change resolved, and update `docs/roadmap.md`. List anything that made a rule unclear or out of date, so Adam can decide on it.
