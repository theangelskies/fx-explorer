"""    uv run python -m fx_explorer steward [--dry-run] [--verbose] [--dev]

Runs the data steward: a full check of the stored data, then a report in docs/data-reports/.
  --dry-run   read-only: the steward has no import tools (it still writes the report)
  --verbose   print every step (model text, tool, result, tokens)
  --dev       use AGENT_DEV_MODEL
A pending action (an import over the safety limits) asks `Confirm? [y/N]`; only `y` runs it.
Every run is saved as JSON in logs/steward/ (gitignored)."""

from __future__ import annotations

import argparse
import logging
import sys
from collections.abc import Callable
from pathlib import Path

from fx_explorer.agent.cli import print_result, print_steps
from fx_explorer.agent.factory import build_model
from fx_explorer.agent.model import Model, ModelError
from fx_explorer.config import Settings, get_settings
from fx_explorer.db.connection import create_pool
from fx_explorer.frankfurter.client import FrankfurterClient
from fx_explorer.steward.run import REPORT_DIR, run_steward

LOG_DIR = Path("logs/steward")


def add_parser(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("steward", help="run the data steward: check the stored data and write a report")
    p.add_argument("--dry-run", action="store_true", help="read-only: no imports (the report is still written)")
    p.add_argument("--verbose", action="store_true", help="print every step the steward takes")
    p.add_argument("--dev", action="store_true", help="use AGENT_DEV_MODEL")


def run(
    args: argparse.Namespace,
    *,
    settings: Settings | None = None,
    model: Model | None = None,
    pool=None,
    client: FrankfurterClient | None = None,
    input_fn: Callable[[str], str] = input,
    out: Callable[..., None] = print,
    interactive: bool | None = None,
    log_dir: Path = LOG_DIR,
    report_dir: Path = REPORT_DIR,
) -> int:
    settings = settings or get_settings()
    logging.basicConfig(level=logging.WARNING, format="%(levelname)-7s %(name)s: %(message)s")
    if model is None:
        try:
            model = build_model(settings, args.dev)
        except ModelError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2

    own_pool, own_client = pool is None, client is None
    pool = pool or create_pool()
    client = client or FrankfurterClient.from_settings(settings)
    try:
        out(f"Data steward · model {model.name} · {'DRY RUN (read-only)' if args.dry_run else 'live (idempotent imports allowed)'}")
        steward = run_steward(settings, pool, client, model, dry_run=args.dry_run, report_dir=report_dir)
        result = steward.result
        if args.verbose:
            print_steps(out, result)
        print_result(out, result)
        for path in steward.reports:
            out(f"\nReport: {path}" + ("  (INCOMPLETE: written by the program, not the steward)" if steward.fallback_used else ""))
        saved = result.transcript.save(log_dir, {**result.to_dict(), "dry_run": args.dry_run, "reports": [str(p) for p in steward.reports]})
        out(f"(transcript: {saved})")

        action = result.pending_action
        if action is not None:
            plan = action.input
            out(f"\nPending (NOT run): re-import {', '.join(plan['quotes'])} from {plan['from']} to {plan['to']}  [{action.tool}]")
            ask = sys.stdin.isatty() if interactive is None else interactive
            if not ask or args.dry_run:
                out("It is listed in the report under Needs human. Run the steward from a terminal (without --dry-run) to confirm it.")
            elif input_fn("Confirm? [y/N] ").strip().lower() in ("y", "yes"):
                done = steward.toolbox.confirm(action)
                out(("Import finished: " if not done.is_error else "Could not run it: ") + done.content)
                if not done.is_error:
                    out("The report above was written before this import. Run the steward again to refresh it.")
            else:
                steward.toolbox.cancel(action)
                out("Cancelled. Nothing was imported.")
        return 1 if result.status == "error" else 0
    finally:
        if own_client:
            client.close()
        if own_pool:
            pool.close()
