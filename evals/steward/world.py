"""A small fake world for the steward evals: a TEST database holding planted problems, and a fake
data source (Frankfurter) that always tells ONE consistent truth, so a re-import really repairs
what it should and check_source agrees with imports.

Everything is in March 2026, weekdays only, EUR base, three quotes. 'Today' is 2026-04-02."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from decimal import Decimal

import httpx
from psycopg_pool import ConnectionPool

from fx_explorer.domain.models import Currency, ExchangeRate
from fx_explorer.repositories.currencies import CurrencyRepository
from fx_explorer.repositories.import_runs import ImportRunRepository
from fx_explorer.repositories.rates import RateRepository

TODAY = dt.date(2026, 4, 2)
QUOTES = ["USD", "GBP", "JPY"]
BASE_RATE = {"USD": Decimal("1.0800"), "GBP": Decimal("0.8400"), "JPY": Decimal("160.00")}
CURRENCY_RECORDS = [
    {"iso_code": c, "name": c, "type": "currency", "iso_numeric": None, "symbol": None,
     "start_date": "1999-01-04", "end_date": "2026-04-02"}
    for c in ("EUR", *QUOTES)
]


def weekdays(start: dt.date, end: dt.date):
    day = start
    while day <= end:
        if day.weekday() < 5:
            yield day
        day += dt.timedelta(days=1)


@dataclass
class World:
    """What is true at the source, and what we stored (the difference is the planted problem)."""

    db_from: str = "2026-03-02"
    db_to: str = "2026-03-31"
    stored_missing: set[tuple[str, str]] = field(default_factory=set)      # (quote, date) we did not store
    source_missing: set[tuple[str, str]] = field(default_factory=set)      # (quote, date) the source has no rate for
    stored_jump: dict[str, tuple[str, float]] = field(default_factory=dict)  # a DATA BUG: only our rows jump
    real_jump: dict[str, tuple[str, float]] = field(default_factory=dict)    # a REAL move: source and rows both
    failed_run: dict | None = None                                           # {"from","to"} of a failed import run

    def source_rate(self, quote: str, day: dt.date) -> Decimal | None:
        """What the data source says for this quote and day (None = it has no rate that day)."""
        if (quote, day.isoformat()) in self.source_missing:
            return None
        rate = BASE_RATE[quote] + Decimal("0.0001") * (day.day % 3)  # tiny day-to-day noise
        if quote in self.real_jump and day.isoformat() >= self.real_jump[quote][0]:
            rate *= Decimal(str(self.real_jump[quote][1]))
        return rate.quantize(Decimal("0.0001"))

    def stored_rate(self, quote: str, day: dt.date) -> Decimal | None:
        """What our database holds (None = no row)."""
        if (quote, day.isoformat()) in self.stored_missing or not (self.db_from <= day.isoformat() <= self.db_to):
            return None
        rate = self.source_rate(quote, day)
        if rate is None:
            return None
        if quote in self.stored_jump and day.isoformat() >= self.stored_jump[quote][0]:
            rate *= Decimal(str(self.stored_jump[quote][1]))
        return rate.quantize(Decimal("0.0001"))


def plant(pool: ConnectionPool, world: World) -> None:
    """Empty the TEST database and fill it with this world's stored data and import runs."""
    with pool.connection() as conn:
        conn.execute(
            "TRUNCATE exchange_rates, currencies, import_runs, rate_alerts, idempotency_keys, "
            "agent_actions, agent_conversations RESTART IDENTITY CASCADE"
        )
    CurrencyRepository(pool).upsert_many([Currency(iso_code=c["iso_code"], name=c["iso_code"], type="currency") for c in CURRENCY_RECORDS])
    rows = [
        ExchangeRate(rate_date=d, base="EUR", quote=q, rate=r)
        for q in QUOTES
        for d in weekdays(dt.date.fromisoformat(world.db_from), dt.date.fromisoformat(world.db_to))
        if (r := world.stored_rate(q, d)) is not None
    ]
    RateRepository(pool).upsert_many(rows)
    runs = ImportRunRepository(pool)
    ok = runs.start({"base": "EUR", "quotes": QUOTES, "from": world.db_from, "to": world.db_to})
    runs.finish(ok, "success", fetched=len(rows), inserted=len(rows))
    if world.failed_run:
        bad = runs.start({"base": "EUR", "quotes": QUOTES, "from": world.failed_run["from"], "to": world.failed_run["to"]})
        runs.finish(bad, "failed", error_message="RetriesExhaustedError: Frankfurter answered 503 three times")


class FakeSource:
    """A fake Frankfurter, as an httpx transport (it affects only the client it is given)."""

    def __init__(self, world: World) -> None:
        self.world = world
        self.range_requests: list[tuple[str, str, list[str]]] = []  # imports the steward made: (from, to, quotes)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/currencies"):
            return httpx.Response(200, json=CURRENCY_RECORDS)
        params = request.url.params
        quotes = params["quotes"].split(",")
        if "date" in params:  # one day (check_source): like Frankfurter, answer a missing day with the nearest EARLIER one
            day = dt.date.fromisoformat(params["date"])
            out = []
            for q in quotes:
                look = day
                while look >= dt.date(2026, 1, 1):
                    rate = self.world.source_rate(q, look)
                    if rate is not None and look.weekday() < 5:
                        out.append({"date": look.isoformat(), "base": "EUR", "quote": q, "rate": float(rate)})
                        break
                    look -= dt.timedelta(days=1)
            return httpx.Response(200, json=out)
        start, end = dt.date.fromisoformat(params["from"]), dt.date.fromisoformat(params["to"])
        self.range_requests.append((params["from"], params["to"], quotes))
        return httpx.Response(200, json=[
            {"date": d.isoformat(), "base": "EUR", "quote": q, "rate": float(r)}
            for d in weekdays(start, end) for q in quotes if (r := self.world.source_rate(q, d)) is not None
        ])
