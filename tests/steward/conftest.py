"""A test database with PLANTED PROBLEMS, and a fake data source (Frankfurter), for the steward.

Planted in March 2026 (weekdays only; EUR is the base; today = 2026-04-02):
  * USD has no rate on Thu 2026-03-12            -> missing for THIS currency only (suspicious)
  * nobody has a rate on Wed 2026-03-18          -> missing for ALL currencies (a source holiday)
  * GBP jumps +15 % on 2026-03-10 and stays      -> the source says 0.8405: a FAKE jump (mismatch)
  * JPY jumps +6 % on 2026-03-05 and stays       -> the source agrees: a REAL move (match)
  * one successful and one FAILED import run
"""

import datetime as dt
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
import respx

from fx_explorer.domain.models import Currency, ExchangeRate
from fx_explorer.frankfurter.client import FrankfurterClient
from fx_explorer.repositories.currencies import CurrencyRepository
from fx_explorer.repositories.import_runs import ImportRunRepository
from fx_explorer.repositories.rates import RateRepository
from fx_explorer.steward.tools import StewardContext, StewardToolBox

SOURCE = "https://api.test/v2"
TODAY = dt.date(2026, 4, 2)
START, END = dt.date(2026, 3, 2), dt.date(2026, 3, 31)
BASE_RATE = {"USD": Decimal("1.0800"), "GBP": Decimal("0.8400"), "JPY": Decimal("160.00")}
CURRENCY_RECORDS = [
    {"iso_code": c, "name": c, "type": "currency", "iso_numeric": None, "symbol": None,
     "start_date": "1999-01-04", "end_date": "2026-04-02"}
    for c in ("EUR", "USD", "GBP", "JPY")
]


def weekdays(start: dt.date, end: dt.date):
    day = start
    while day <= end:
        if day.weekday() < 5:
            yield day
        day += dt.timedelta(days=1)


def planted_rate(quote: str, day: dt.date, problems: bool = True) -> Decimal | None:
    """What the database holds for this quote and day (None = no row). problems=False: a clean one."""
    if problems and (day == dt.date(2026, 3, 18) or (quote == "USD" and day == dt.date(2026, 3, 12))):
        return None
    wiggle = Decimal("0.0001") * (day.day % 3)  # tiny, harmless day-to-day noise
    rate = BASE_RATE[quote] + wiggle
    if problems and quote == "GBP" and day >= dt.date(2026, 3, 10):
        rate *= Decimal("1.15")  # the fake +15 % jump
    if problems and quote == "JPY" and day >= dt.date(2026, 3, 5):
        rate *= Decimal("1.06")  # the real +6 % move
    return rate.quantize(Decimal("0.0001"))


def plant(pool, problems: bool = True) -> dict:
    CurrencyRepository(pool).upsert_many(
        [Currency(iso_code=c["iso_code"], name=c["iso_code"], type="currency") for c in CURRENCY_RECORDS]
    )
    rows = [
        ExchangeRate(rate_date=d, base="EUR", quote=q, rate=r)
        for q in BASE_RATE for d in weekdays(START, END) if (r := planted_rate(q, d, problems)) is not None
    ]
    RateRepository(pool).upsert_many(rows)
    runs = ImportRunRepository(pool)
    ok = runs.start({"base": "EUR", "quotes": ["USD", "GBP", "JPY"], "from": "2026-03-02", "to": "2026-03-31"})
    runs.finish(ok, "success", fetched=60, inserted=60)
    bad = None
    if problems:
        bad = runs.start({"base": "EUR", "quotes": ["USD", "GBP", "JPY"], "from": "2026-03-30", "to": "2026-03-31"})
        runs.finish(bad, "failed", error_message="RetriesExhaustedError: 3 retries, last status 503")
    return {"ok_run": ok, "failed_run": bad}


@pytest.fixture
def planted(pool):
    return plant(pool, problems=True)


@pytest.fixture
def clean(pool):
    """The same data without any problem: for the 'everything is fine' story."""
    return plant(pool, problems=False)


@pytest.fixture
def source():
    """A fake Frankfurter. check_source questions get the answers listed here; /rates ranges
    (imports) are answered with the planted base rates."""
    answers = {  # (quote, date) -> the source's record, or "nearest-earlier" for a non-business day
        ("GBP", "2026-03-10"): "0.8405",   # the source disagrees with our +15 % jump: a fake jump
        ("JPY", "2026-03-05"): str(planted_rate("JPY", dt.date(2026, 3, 5))),  # the source agrees: real
        ("USD", "2026-03-12"): "1.0870",   # the source HAS the day we are missing
    }

    def rates(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        quotes = params["quotes"].split(",")
        if "date" in params:
            day = params["date"]
            quote = quotes[0]
            if (quote, day) in answers:
                return httpx.Response(200, json=[{"date": day, "base": "EUR", "quote": quote, "rate": float(answers[(quote, day)])}])
            if day == "2026-03-14":  # a Saturday: Frankfurter answers with the nearest earlier day
                return httpx.Response(200, json=[{"date": "2026-03-13", "base": "EUR", "quote": quote, "rate": 1.08}])
            return httpx.Response(200, json=[])
        start, end = dt.date.fromisoformat(params["from"]), dt.date.fromisoformat(params["to"])
        return httpx.Response(200, json=[
            {"date": d.isoformat(), "base": "EUR", "quote": q, "rate": float(BASE_RATE[q])}
            for d in weekdays(start, end) for q in quotes
        ])

    with respx.mock(base_url=SOURCE, assert_all_called=False) as mock:
        mock.get("/currencies").mock(return_value=httpx.Response(200, json=CURRENCY_RECORDS))
        mock.get("/rates").mock(side_effect=rates)
        yield mock


@pytest.fixture
def ctx(pool, planted, source, tmp_path):
    client = FrankfurterClient(SOURCE, request_delay_seconds=0, sleep=lambda s: None)
    yield StewardContext(pool=pool, client=client, base="EUR", quotes=["USD", "GBP", "JPY"],
                         report_dir=tmp_path / "data-reports", today=lambda: TODAY)
    client.close()


@pytest.fixture
def tools(ctx):
    return StewardToolBox(ctx)


@pytest.fixture
def dry_tools(ctx):
    return StewardToolBox(ctx, dry_run=True)


REPORT = """# Data report

## Summary
All fine.

## Actions taken
None.

## Findings
| status | what | evidence |
|---|---|---|
| ok | nothing | coverage_summary |

## Needs human
Nothing.

## Coverage
| quote | first | last | rows |
|---|---|---|---|
"""
