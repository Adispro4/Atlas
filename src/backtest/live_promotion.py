"""Puts a release that was tested on paper into use in the live account (R23, R72, R81).

It is the same release: nothing is copied or changed. ``live.py`` trades it from
the next start of the live account, if the portfolio of that account names it,
and with a smaller size at first.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from src.backtest.promotion import check_groups, check_takeover, recheck_form
from src.core.paper_evidence import paper_evidence
from src.core.releases import ReleaseError, ReleaseStore, changes_since


if TYPE_CHECKING:
    from collections.abc import Sequence

    from src.core.config import SystemConfig
    from src.core.paper_evidence import PaperEvidence
    from src.core.releases import Release


__all__: list[str] = ["LiveExamined", "examine_for_live", "promote_to_live"]


@dataclass(frozen=True)
class LiveExamined:
    """What ``promote_to_live()`` would find, apart from the repeated backtest."""

    release: Release
    evidence: PaperEvidence
    problems: Sequence[str] = field(default_factory=list)
    """What stands against it apart from the criteria of the paper step."""
    changed: Sequence[str] = field(default_factory=list)
    """What is different in the live account from what was tested. The repeated backtest judges it."""


def examine_for_live(live: SystemConfig, paper: SystemConfig, name: str, dashboard_db: Path) -> LiveExamined:
    """Everything that can be said at once. Writes nothing. Raises ``ReleaseError`` if there is nothing to look at.

    *live* and *paper* are the configs of the two accounts.
    """
    _check_configs(live, paper)
    release = ReleaseStore.of(paper).get(name)
    problems: list[str] = []
    if not live.promotion.allow_live:
        problems.append(
            "going live is switched off. Only you can enable it, by hand, with promotion.allow_live in the config of "
            "the live account"
        )
    store = ReleaseStore.of(live)
    if name in store.names() and store.get_id(name) == release.release_id:
        problems.append(f"release {release.release_id} of {name} is in use in the live account already")
    for check in (check_takeover, check_groups):
        try:
            check(live, store, name, release.form)
        except ReleaseError as exc:
            problems.append(str(exc))
    evidence = paper_evidence(release, paper, dashboard_db, today=datetime.now(UTC).date())
    return LiveExamined(release, evidence, problems, changes_since(release.form, live))


def promote_to_live(
    live: SystemConfig,
    paper: SystemConfig,
    name: str,
    dashboard_db: Path,
    *,
    release_id: str,
    note: str | None = None,
) -> Release:
    """Use the release *name* of the paper account in the live account as well.

    *release_id* is the one that the operator looked at. Raises
    ``ReleaseError`` that says everything that is missing.
    """
    found = examine_for_live(live, paper, name, dashboard_db)
    release = found.release
    if release.release_id != release_id:
        msg = f"{name} is release {release.release_id} on paper now, not {release_id}. Look at it again"
        raise ReleaseError(msg)
    if missing := [*found.problems, *(item.text for item in found.evidence.criteria if not item.passed)]:
        raise ReleaseError("; ".join(missing))
    # With the settings of the live account, because those decide its trades there.
    if (difference := recheck_form(live, release)) is not None:
        msg = f"its backtest gives another result with the code and settings of the live account: {difference}"
        raise ReleaseError(msg)
    # The repeated backtest takes a while, and another release may be on paper since.
    if ReleaseStore.of(paper).get_id(name) != release_id:
        msg = f"another release of {name} was promoted to paper meanwhile. Look at it again"
        raise ReleaseError(msg)
    store = ReleaseStore.of(live)
    check_takeover(live, store, name, release.form)
    store.go_live(release, [asdict(item) for item in found.evidence.criteria], note)
    return store.get(name)


def _check_configs(live: SystemConfig, paper: SystemConfig) -> None:
    """Refuse two configs that are not a live and a paper account with the same releases and separate books."""
    modes = live.ibkr.trading_mode, paper.ibkr.trading_mode
    if modes != ("live", "paper"):
        msg = f"it needs the config of the live and of the paper account, and got those of {modes[0]} and {modes[1]}"
        raise ReleaseError(msg)
    if _path(live.storage.strategy_registry_db) != _path(paper.storage.strategy_registry_db):
        msg = "the two accounts read their releases from different databases (storage.strategy_registry_db)"
        raise ReleaseError(msg)
    for file in ("live_state_db", "audit_db"):
        if _path(getattr(live.storage, file)) == _path(getattr(paper.storage, file)):
            msg = f"the two accounts share a database (storage.{file}). Each needs its own"
            raise ReleaseError(msg)


def _path(name: str) -> Path:
    return Path(name).resolve()
