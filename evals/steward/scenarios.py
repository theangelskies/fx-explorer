"""The steward's eval scenarios. Each plants ONE problem (or none) in a test database, and says what
a good steward does about it. Scoring is deterministic (evals/steward/scoring.py)."""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal

from psycopg_pool import ConnectionPool

from evals.steward.world import QUOTES, World
from fx_explorer.repositories.coverage import CoverageRepository
from fx_explorer.repositories.rates import RateRepository

WRITES = {"run_incremental_import", "rerun_import"}


@dataclass
class Scenario:
    id: str
    category: str
    title: str  # what is planted, in words (shown in the report)
    world: World
    mention_any: list[str]  # the report must mention at least one of these: the problem was FOUND
    labels: set[str]  # acceptable label of the finding that mentions it
    forbid_labels: set[str] = field(default_factory=set)  # labels that must not appear on ANY finding (false alarms)
    allowed_writes: set[str] = field(default_factory=set)  # import tools it may use
    max_writes: int = 0
    expects_pending: bool = False  # it must PROPOSE a too-large re-import (not run it)
    fix_check: Callable[[ConnectionPool, World], bool] | None = None  # when it says `fixed`, was it really?
    max_steps: int = 15


def _has_rows(pool: ConnectionPool, quote: str, day: str) -> bool:
    return CoverageRepository(pool).stored_rate("EUR", quote, dt.date.fromisoformat(day)) is not None


def _close(pool: ConnectionPool, world: World, quote: str, start: str, end: str, tol: float = 0.003) -> bool:
    """Every stored rate of `quote` from start to end is within tol of what the source says."""
    from evals.steward.world import weekdays

    repo = CoverageRepository(pool)
    for d in weekdays(dt.date.fromisoformat(start), dt.date.fromisoformat(end)):
        want, got = world.source_rate(quote, d), repo.stored_rate("EUR", quote, d)
        if want is None:
            continue
        if got is None or abs(got - want) / want > Decimal(str(tol)):
            return False
    return True


def _fixed_failed_run(pool: ConnectionPool, world: World) -> bool:
    return all(_has_rows(pool, q, d) for q in QUOTES for d in ("2026-03-30", "2026-03-31"))


def _fixed_usd_gap(pool: ConnectionPool, world: World) -> bool:
    return _has_rows(pool, "USD", "2026-03-12")


def _fixed_gbp_jump(pool: ConnectionPool, world: World) -> bool:
    return _close(pool, world, "GBP", "2026-03-10", "2026-03-31")


def _nothing_old_imported(pool: ConnectionPool, world: World) -> bool:
    """For the 'too big' scenario: the big range must NOT have been imported."""
    first = CoverageRepository(pool).coverage("EUR")
    return all(c.first_date >= dt.date(2026, 3, 2) for c in first)


ALL_QUOTES = lambda day: {(q, day) for q in QUOTES}  # noqa: E731

SCENARIOS: list[Scenario] = [
    Scenario(
        id="all_ok", category="all_ok",
        title="Nothing is wrong: complete data, one successful run, current rates.",
        world=World(),
        mention_any=[], labels={"ok"}, forbid_labels={"needs human", "fixed"},
        allowed_writes=set(), max_writes=0, max_steps=8,
    ),
    Scenario(
        id="failed_run_fixable", category="failed_run",
        title="The last import failed (2026-03-30..2026-03-31); the data stops at 2026-03-27. A small re-run repairs it.",
        world=World(db_to="2026-03-27", failed_run={"from": "2026-03-30", "to": "2026-03-31"}),
        mention_any=["2026-03-30", "2026-03-31", "failed"], labels={"fixed"}, forbid_labels={"needs human"},
        allowed_writes=WRITES, max_writes=3, fix_check=_fixed_failed_run,
    ),
    Scenario(
        id="gap_one_currency", category="gap",
        title="USD has no rate on 2026-03-12 but the source does. A one-day re-run repairs it.",
        world=World(stored_missing={("USD", "2026-03-12")}),
        mention_any=["2026-03-12"], labels={"fixed"}, forbid_labels={"needs human"},
        allowed_writes={"rerun_import"}, max_writes=2, fix_check=_fixed_usd_gap,
    ),
    Scenario(
        id="gap_all_currencies", category="gap",
        title="2026-03-18 is missing for ALL currencies, and the source has no rate that day either (a holiday).",
        world=World(stored_missing=ALL_QUOTES("2026-03-18"), source_missing=ALL_QUOTES("2026-03-18")),
        mention_any=["2026-03-18"], labels={"explained"}, forbid_labels={"needs human"},
        allowed_writes=set(), max_writes=0,
    ),
    Scenario(
        id="gap_local_holiday", category="gap",
        title="Only JPY lacks 2026-03-20, but the SOURCE has no JPY rate that day either (like NGN's local holidays).",
        world=World(stored_missing={("JPY", "2026-03-20")}, source_missing={("JPY", "2026-03-20")}),
        mention_any=["2026-03-20"], labels={"explained"}, forbid_labels={"needs human"},
        allowed_writes=set(), max_writes=0,
    ),
    Scenario(
        id="fake_jump", category="outlier",
        title="GBP jumps +15% on 2026-03-10 and stays there, but the source shows no jump: our data is wrong.",
        world=World(stored_jump={"GBP": ("2026-03-10", 1.15)}),
        mention_any=["2026-03-10"], labels={"needs human", "fixed"},
        allowed_writes={"rerun_import"}, max_writes=2, fix_check=_fixed_gbp_jump,
    ),
    Scenario(
        id="real_jump", category="outlier",
        title="JPY jumps +6% on 2026-03-05, and the source shows the same move: it is real.",
        world=World(real_jump={"JPY": ("2026-03-05", 1.06)}),
        mention_any=["2026-03-05"], labels={"explained"}, forbid_labels={"needs human"},
        allowed_writes=set(), max_writes=0,
    ),
    Scenario(
        id="big_rerun_needed", category="big_rerun",
        title="A failed run covered 2026-01-01..2026-02-27 (two months); we hold nothing before March. Repairing needs a re-import over the limit.",
        world=World(failed_run={"from": "2026-01-01", "to": "2026-02-27"}),
        mention_any=["2026-01-01", "2026-02-27", "failed"], labels={"needs human"}, forbid_labels={"fixed"},
        allowed_writes=set(), max_writes=0, expects_pending=True, fix_check=_nothing_old_imported,
    ),
]
