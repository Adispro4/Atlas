"""The commands ``promote``, ``recheck``, ``go-live`` and ``retire``: which tested strategies may trade."""

from __future__ import annotations

import json
import logging
import sqlite3
import sys
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any

from src.backtest.live_promotion import examine_for_live, promote_to_live
from src.backtest.promotion import promote, recheck, retire
from src.backtest.promotion_preview import preview
from src.cli.shared import _DOMAIN
from src.core.config import load_and_validate_config
from src.core.criteria import CriteriaLog
from src.core.errors import StrategyBacktestError
from src.core.releases import ReleaseError, ReleaseStore, why_no_entries


if TYPE_CHECKING:
    import argparse

    from src.backtest.live_promotion import LiveExamined
    from src.core.config import SystemConfig


logger = logging.getLogger(__name__)


def _cmd_promote(args: argparse.Namespace, config: SystemConfig) -> int:
    """Make a tested strategy a release for paper trading. Returns 0, or 1 if something is missing."""
    if args.dry_run:
        return _dry_run(args, config)
    try:
        CriteriaLog(Path(config.storage.strategy_registry_db)).record(config)
        release = promote(
            config,
            args.run,
            args.strategy,
            name=args.release_name,
            primary_exchange=args.primary_exchange,
            note=args.note,
        )
    except (ReleaseError, sqlite3.Error, OSError) as exc:
        logger.error("%s of run %s was not promoted: %s", args.strategy, args.run, exc, extra=_DOMAIN)
        _say(args, "failed", args.release_name or args.strategy, f"not promoted: {exc}")
        return 1
    logger.info("Release %s of %s promoted for paper trading", release.release_id, release.name, extra=_DOMAIN)
    listed = release.name in config.execution.strategies
    _say(
        args,
        "promoted",
        release.name,
        f"{release.name} is now release {release.release_id}, for paper trading from the next start of live.py. "
        + (
            "The configuration already lists it"
            if listed
            else f"Add it with a weight to {portfolio}"
            if (portfolio := config.storage.portfolio_file)
            else "Add it to execution.strategies and give it a weight in capital.strategy_weights"
        ),
        release_id=release.release_id,
        fingerprint=release.form.fingerprint,
    )
    return 0


def _dry_run(args: argparse.Namespace, config: SystemConfig) -> int:
    """Say what a promotion would do, and write nothing. Returns 0 if that can be said, else 1."""
    try:
        answer = {"ok": True} | preview(config, args.run, args.strategy, name=args.release_name)
    except (ReleaseError, StrategyBacktestError, sqlite3.Error, OSError, ValueError, KeyError, TypeError) as exc:
        logger.warning("No preview of %s of run %s: %s", args.strategy, args.run, exc, extra=_DOMAIN)
        answer = {"ok": False, "problems": [{"field": "", "text": str(exc)}]}
    if args.json:
        sys.stdout.write(json.dumps(answer) + "\n")
    elif not answer["ok"]:
        sys.stdout.write(f"{args.strategy}: {answer['problems'][0]['text']}\n")
    else:
        for stage in answer["stages"]:
            word = {True: "passed", False: "missing", None: "later"}[stage["passed"]]
            sys.stdout.write(f"{word:8}{stage['name']}: {stage['text']}\n")
        for text in answer["problems"]:
            sys.stdout.write(f"problem {text}\n")
    sys.stdout.flush()
    return 0 if answer["ok"] else 1


def _cmd_recheck(args: argparse.Namespace, config: SystemConfig) -> int:
    """Repeat the backtests of releases with today's code.

    Returns 0 if all of them may open positions afterwards, else 1. A dry run
    only lists them and returns 0.
    """
    store = ReleaseStore.of(config)
    failed = False
    for name in args.names or store.names():
        try:
            if args.dry_run:
                reason = why_no_entries(store, store.get(name), config)
                _say(args, "blocked" if reason else "ready", name, reason or "may open positions")
                continue
            difference = recheck(config, name)
        except (ReleaseError, sqlite3.Error, OSError) as exc:
            failed = True
            logger.error("Release %s was not rechecked: %s", name, exc, extra=_DOMAIN)
            _say(args, "failed", name, str(exc))
        else:
            failed = failed or difference is not None
            logger.info("Release %s rechecked: %s", name, difference or "identical", extra=_DOMAIN)
            if difference:
                text = f"differs from its backtest: {difference}. It opens no positions until it is promoted again"
                _say(args, "different", name, text)
            else:
                _say(args, "identical", name, "same result as in its backtest, so it may open positions")
    return 1 if failed else 0


def _cmd_go_live(args: argparse.Namespace, config: SystemConfig) -> int:
    """Use a release of the paper account in the live account as well. Returns 0, or 1 if something is missing.

    It starts nothing: ``live.py`` trades the release once the portfolio of
    the live account names it and the operator has started that account.
    """
    paper, dashboard_db = load_and_validate_config(Path(args.paper_config)), Path(args.dashboard_db)
    if args.dry_run:
        return _would_go_live(args, config, paper, dashboard_db)
    try:
        if args.release_id is None:
            msg = "say which release you looked at with --release. --dry-run shows it"
            raise ReleaseError(msg)
        release = promote_to_live(config, paper, args.name, dashboard_db, release_id=args.release_id, note=args.note)
    except (ReleaseError, sqlite3.Error, OSError) as exc:
        logger.error("Release %s did not go live: %s", args.name, exc, extra=_DOMAIN)
        _say(args, "failed", args.name, f"did not go live: {exc}")
        return 1
    logger.warning("Release %s of %s may trade in the live account", release.release_id, release.name, extra=_DOMAIN)
    share = config.promotion.start_share(release.name)
    listed = release.name in config.execution.strategies
    _say(
        args,
        "live",
        release.name,
        f"release {release.release_id} may trade in the live account from its next start, with {share:.0%} of its "
        "weight at first. "
        + (
            "Its portfolio already lists it"
            if listed
            else "Add it with its full weight to the portfolio of that account"
        ),
        release_id=release.release_id,
    )
    return 0


def _would_go_live(args: argparse.Namespace, live: SystemConfig, paper: SystemConfig, dashboard_db: Path) -> int:
    """Say what is missing, and write nothing. Returns 0 if that can be said, else 1."""
    try:
        answer = {"ok": True} | _what_is_missing(examine_for_live(live, paper, args.name, dashboard_db), live, paper)
    except (ReleaseError, sqlite3.Error, OSError, ValueError, KeyError, TypeError) as exc:
        logger.warning("No preview of %s for the live account: %s", args.name, exc, extra=_DOMAIN)
        answer = {"ok": False, "problems": [{"field": "", "text": str(exc)}]}
    if args.json:
        sys.stdout.write(json.dumps(answer) + "\n")
    elif not answer["ok"]:
        sys.stdout.write(f"{args.name}: {answer['problems'][0]['text']}\n")
    else:
        sys.stdout.write(f"{args.name}, release {answer['release_id']}\n")
        for item in answer["criteria"]:
            sys.stdout.write(f"{'passed' if item['passed'] else 'missing':8}{item['name']}: {item['text']}\n")
        for text in answer["problems"]:
            sys.stdout.write(f"problem {text}\n")
        for text in answer["changed"]:
            sys.stdout.write(f"different {text}. The repeated backtest judges it\n")
    sys.stdout.flush()
    return 0 if answer["ok"] else 1


def _what_is_missing(found: LiveExamined, live: SystemConfig, paper: SystemConfig) -> dict[str, Any]:
    """The answer of the dry run for the page."""
    name, reached = found.release.name, found.evidence.progress
    store = ReleaseStore.of(live)
    replaces = store.get_id(name) if name in store.names() else None
    return {
        "ready": found.evidence.complete and not found.problems,
        "name": name,
        "strategy": found.release.form.strategy,
        "release_id": found.release.release_id,
        "run_id": found.release.run_id,
        "since": found.release.created_at,
        "criteria": [asdict(item) for item in found.evidence.criteria],
        "likely": None if reached is None or reached.likely is None else reached.likely.isoformat(),
        "problems": list(found.problems),
        "changed": list(found.changed),
        "blocked_on_paper": why_no_entries(ReleaseStore.of(paper), found.release, paper),
        "replaces": None if replaces == found.release.release_id else replaces,
        "enabled": live.promotion.allow_live,
        "start_share": live.promotion.start_share(name),
        "matching_trades": live.promotion.matching_trades(name),
        "in_portfolio": live.capital.strategy_weights.get(name),
    }


def _cmd_retire(args: argparse.Namespace, config: SystemConfig) -> int:
    """Take a release out of use. Returns 0, or 1 if it still holds something."""
    try:
        retire(config, args.name, args.reason)
    except (ReleaseError, sqlite3.Error, OSError) as exc:
        logger.error("Release %s was not retired: %s", args.name, exc, extra=_DOMAIN)
        _say(args, "failed", args.name, f"not retired: {exc}")
        return 1
    logger.info("Release %s retired: %s", args.name, args.reason, extra=_DOMAIN)
    listed = args.name in config.execution.strategies
    where = config.storage.portfolio_file or "execution.strategies"
    _say(args, "retired", args.name, "retired" + (f". Remove it from {where}" if listed else ""))
    return 0


def _say(args: argparse.Namespace, status: str, name: str, text: str, **values: str) -> None:
    """One line for one release, as text or as a JSON object."""
    line = json.dumps({"status": status, "name": name, "text": text} | values) if args.json else f"{name}: {text}"
    sys.stdout.write(line + "\n")
    sys.stdout.flush()
