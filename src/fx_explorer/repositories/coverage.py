"""Read-only data-quality queries for the data steward (docs/steward-design.md). SQL lives here.

Everything here only SELECTs. The steward never edits or deletes rows."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from psycopg_pool import ConnectionPool


@dataclass(frozen=True)
class QuoteCoverage:
    quote: str
    first_date: date
    last_date: date
    rows: int


@dataclass(frozen=True)
class MissingDay:
    day: date
    others_with_rate: int  # how many OTHER currencies have a rate on this date


@dataclass(frozen=True)
class Outlier:
    day: date
    previous_day: date
    previous_rate: Decimal
    rate: Decimal
    change_pct: Decimal


class CoverageRepository:
    def __init__(self, pool: ConnectionPool) -> None:
        self._pool = pool

    def coverage(self, base: str) -> list[QuoteCoverage]:
        """Per quote: first date, last date, row count."""
        with self._pool.connection() as conn:
            rows = conn.execute(
                "SELECT quote, min(rate_date), max(rate_date), count(*) FROM exchange_rates "
                "WHERE base = %s GROUP BY quote ORDER BY quote",
                (base,),
            ).fetchall()
        return [QuoteCoverage(q, first, last, n) for q, first, last, n in rows]

    def count_other_quotes(self, base: str, quote: str) -> int:
        """How many other currencies have any stored rate (to tell 'only this one' from 'all')."""
        with self._pool.connection() as conn:
            return conn.execute(
                "SELECT count(DISTINCT quote) FROM exchange_rates WHERE base = %s AND quote <> %s",
                (base, quote),
            ).fetchone()[0]

    def missing_business_days(self, base: str, quote: str, start: date, end: date) -> list[MissingDay]:
        """Monday-to-Friday dates in start..end with no stored rate for this quote, each with the
        number of OTHER currencies that DO have a rate that day. isodow 1..5 = Mon..Fri."""
        with self._pool.connection() as conn:
            rows = conn.execute(
                """
                SELECT d::date,
                       (SELECT count(DISTINCT o.quote) FROM exchange_rates o
                         WHERE o.base = %(base)s AND o.rate_date = d::date AND o.quote <> %(quote)s)
                FROM generate_series(%(start)s::date, %(end)s::date, interval '1 day') AS d
                WHERE extract(isodow FROM d) < 6
                  AND NOT EXISTS (SELECT 1 FROM exchange_rates e
                                   WHERE e.base = %(base)s AND e.quote = %(quote)s AND e.rate_date = d::date)
                ORDER BY d
                """,
                {"base": base, "quote": quote, "start": start, "end": end},
            ).fetchall()
        return [MissingDay(day, others) for day, others in rows]

    def outliers(
        self, base: str, quote: str, start: date, end: date, threshold_pct: Decimal, limit: int = 20
    ) -> tuple[list[Outlier], int]:
        """Day-to-day moves (versus the previous STORED rate) of at least threshold_pct, biggest
        first. Returns (the top `limit`, how many there are in total)."""
        sql = """
            WITH d AS (
                SELECT rate_date, rate,
                       lag(rate) OVER w AS prev_rate, lag(rate_date) OVER w AS prev_date
                FROM exchange_rates
                WHERE base = %(base)s AND quote = %(quote)s
                  AND rate_date BETWEEN %(start)s::date - 10 AND %(end)s
                WINDOW w AS (ORDER BY rate_date)
            ), big AS (
                SELECT rate_date, prev_date, prev_rate, rate, (rate / prev_rate - 1) * 100 AS pct
                FROM d
                WHERE prev_rate IS NOT NULL AND rate_date >= %(start)s
                  AND abs(rate / prev_rate - 1) * 100 >= %(threshold)s
            )
            SELECT rate_date, prev_date, prev_rate, rate, pct, count(*) OVER () AS total
            FROM big ORDER BY abs(pct) DESC, rate_date LIMIT %(limit)s
        """
        with self._pool.connection() as conn:
            rows = conn.execute(
                sql, {"base": base, "quote": quote, "start": start, "end": end,
                      "threshold": threshold_pct, "limit": limit},
            ).fetchall()
        total = rows[0][5] if rows else 0
        return [Outlier(r[0], r[1], r[2], r[3], r[4]) for r in rows], total

    def stored_rate(self, base: str, quote: str, day: date) -> Decimal | None:
        with self._pool.connection() as conn:
            row = conn.execute(
                "SELECT rate FROM exchange_rates WHERE base = %s AND quote = %s AND rate_date = %s",
                (base, quote, day),
            ).fetchone()
        return None if row is None else row[0]
