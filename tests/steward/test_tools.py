"""The steward's tools against a database with planted problems. Each tool must surface its problem."""

import datetime as dt
import json

import pytest

from fx_explorer.repositories.import_runs import ImportRunRepository
from fx_explorer.repositories.rates import RateRepository
from fx_explorer.steward.tools import (
    MAX_REPORT_CHARS, REPORT_SECTIONS, TOOL_DEFINITIONS, WRITE_TOOLS, needs_confirmation, tool_definitions,
    validate_report,
)

from .conftest import REPORT, TODAY

pytestmark = pytest.mark.integration


def data(result):
    assert not result.is_error, result.content
    return json.loads(result.content)


# ------------------------------------------------------------------ coverage


def test_coverage_summary_shows_each_quote_and_the_failed_run(tools, planted):
    out = data(tools.run("coverage_summary", {}))
    assert out["today"] == "2026-04-02" and out["base"] == "EUR"
    by_quote = {q["quote"]: q for q in out["quotes"]}
    assert set(by_quote) == {"USD", "GBP", "JPY"}
    assert by_quote["GBP"]["first_date"] == "2026-03-02" and by_quote["GBP"]["last_date"] == "2026-03-31"
    assert by_quote["GBP"]["days_behind"] == 2                       # 2026-04-02 minus 2026-03-31
    assert by_quote["GBP"]["rows"] == 21 and by_quote["USD"]["rows"] == 20   # USD lacks 03-12 (and nobody has 03-18)
    assert out["latest_import_run"]["status"] == "failed" and "503" in out["latest_import_run"]["error"]
    assert out["failed_runs_last_14_days"] == 1


def test_coverage_names_the_source_of_the_data(tools, planted):
    assert tools.run("coverage_summary", {}).source == "coverage_summary()"


# ------------------------------------------------------------------ import runs


def test_list_import_runs_finds_the_failed_run_and_what_it_was_importing(tools, planted):
    out = data(tools.run("list_import_runs", {"status": "failed"}))
    assert out["count"] == 1
    run = out["runs"][0]
    assert run["id"] == planted["failed_run"] and run["status"] == "failed"
    assert run["asked"] == {"base": "EUR", "quotes": ["USD", "GBP", "JPY"], "from": "2026-03-30", "to": "2026-03-31"}
    assert run["error"].startswith("RetriesExhaustedError")


def test_list_import_runs_without_a_filter_is_newest_first(tools, planted):
    runs = data(tools.run("list_import_runs", {}))["runs"]
    assert [r["status"] for r in runs] == ["failed", "success"]


def test_list_import_runs_since_filters_by_start_date(tools, planted):
    assert data(tools.run("list_import_runs", {"since": "2999-01-01"}))["count"] == 0


# ------------------------------------------------------------------ gaps


def test_find_gaps_tells_a_suspicious_gap_from_a_source_holiday(tools, planted):
    out = data(tools.run("find_gaps", {"quote": "USD", "from": "2026-03-02", "to": "2026-03-31"}))
    assert out["missing_business_days"] == 2
    assert out["missing_for_this_currency_only"] == 1 and out["missing_for_all_currencies"] == 1
    suspicious, holiday = out["days"]                                  # suspicious ones come first
    assert (suspicious["date"], suspicious["scope"], suspicious["weekday"]) == ("2026-03-12", "this_currency_only", "Thu")
    assert suspicious["other_currencies_with_a_rate"] == 2
    assert (holiday["date"], holiday["scope"]) == ("2026-03-18", "all_currencies")


def test_find_gaps_for_a_currency_with_only_the_holiday_gap(tools, planted):
    out = data(tools.run("find_gaps", {"quote": "GBP"}))
    assert [d["date"] for d in out["days"]] == ["2026-03-18"] and out["missing_for_this_currency_only"] == 0


def test_find_gaps_ignores_weekends_and_clamps_to_the_stored_range(tools, planted):
    out = data(tools.run("find_gaps", {"quote": "JPY", "from": "2025-01-01", "to": "2030-01-01"}))
    assert out["checked_from"] == "2026-03-02" and out["checked_to"] == "2026-03-31"
    assert all(d["weekday"] not in ("Sat", "Sun") for d in out["days"])


# ------------------------------------------------------------------ outliers


def test_find_outliers_finds_both_jumps_with_their_values(tools, planted):
    gbp = data(tools.run("find_outliers", {"quote": "GBP", "threshold_pct": 10}))
    assert gbp["total_found"] == 1
    jump = gbp["outliers"][0]
    assert (jump["date"], jump["previous_date"]) == ("2026-03-10", "2026-03-09")
    assert jump["change_pct"].startswith("15.0")                       # +15 %, give or take rounding of the planted rates
    assert float(jump["previous_rate"]) < 0.85 < 0.95 < float(jump["rate"])
    jpy = data(tools.run("find_outliers", {"quote": "JPY"}))                 # default threshold 5 %
    assert [o["date"] for o in jpy["outliers"]] == ["2026-03-05"] and jpy["outliers"][0]["change_pct"].startswith("6.0")


def test_find_outliers_reports_nothing_for_a_quiet_currency(tools, planted):
    out = data(tools.run("find_outliers", {"quote": "USD"}))
    assert out["total_found"] == 0 and out["outliers"] == []


def test_find_outliers_rejects_a_silly_threshold(tools, planted):
    assert "threshold_pct" in tools.run("find_outliers", {"quote": "USD", "threshold_pct": 0}).content


# ------------------------------------------------------------------ check_source


def test_check_source_says_mismatch_for_the_fake_jump(tools, planted):
    out = data(tools.run("check_source", {"quote": "GBP", "date": "2026-03-10"}))
    assert out["status"] == "mismatch" and out["source_rate"] == "0.8405"
    assert float(out["stored_rate"]) > 0.95 and float(out["difference_pct"]) > 10


def test_check_source_says_match_for_the_real_move(tools, planted):
    out = data(tools.run("check_source", {"quote": "JPY", "date": "2026-03-05"}))
    assert out["status"] == "match" and out["stored_rate"] == out["source_rate"]


def test_check_source_says_missing_locally_when_only_the_source_has_the_day(tools, planted):
    out = data(tools.run("check_source", {"quote": "USD", "date": "2026-03-12"}))
    assert out["status"] == "missing_locally" and out["stored_rate"] is None and float(out["source_rate"]) == 1.087


def test_check_source_says_missing_at_source_for_a_non_business_day(tools, planted):
    out = data(tools.run("check_source", {"quote": "USD", "date": "2026-03-14"}))    # a Saturday
    assert out["status"] == "missing_at_source" and out["source_returned_date"] == "2026-03-13"


def test_check_source_when_the_source_has_nothing(tools, planted):
    assert data(tools.run("check_source", {"quote": "USD", "date": "2026-03-18"}))["status"] == "missing_at_source"


def test_check_source_when_the_source_is_down(tools, planted, source):
    source.get("/rates").respond(503, json={"message": "down"})
    result = tools.run("check_source", {"quote": "USD", "date": "2026-03-10"})
    assert result.is_error and "could not ask the source" in result.content


def test_check_source_refuses_the_future_and_bad_input(tools, planted):
    assert "future" in tools.run("check_source", {"quote": "USD", "date": "2026-12-31"}).content
    assert "not a currency code" in tools.run("check_source", {"quote": "dollar!", "date": "2026-03-10"}).content
    assert "must be a date" in tools.run("check_source", {"quote": "USD", "date": "yesterday"}).content


# ------------------------------------------------------------------ imports


def test_incremental_import_runs_and_is_recorded(tools, planted, pool, source):
    out = data(tools.run("run_incremental_import", {}))
    assert out["status"] == "success" and out["range"] == "2026-03-28..2026-04-02"
    assert out["inserted"] > 0 and out["quotes"] == ["USD", "GBP", "JPY"]
    assert RateRepository(pool).latest_date("EUR") == dt.date(2026, 4, 2)
    assert ImportRunRepository(pool).latest()["id"] == out["run_id"]
    # idempotent: the same again changes nothing
    again = data(tools.run("run_incremental_import", {}))
    assert again["inserted"] == 0 and again["updated"] == 0


def test_a_small_rerun_runs(tools, planted, source):
    out = data(tools.run("rerun_import", {"quotes": ["USD"], "from": "2026-03-12", "to": "2026-03-12"}))
    assert out["status"] == "success" and out["range"] == "2026-03-12..2026-03-12"
    assert out["inserted"] == 1                                         # the missing USD day is now stored
    gaps = data(tools.run("find_gaps", {"quote": "USD"}))
    assert gaps["missing_for_this_currency_only"] == 0


def test_a_rerun_over_31_days_is_a_pending_action_and_does_nothing(tools, planted, pool, source):
    runs_before = len(ImportRunRepository(pool).list_runs())
    calls_before = source.calls.call_count
    result = tools.run("rerun_import", {"quotes": ["USD"], "from": "2026-01-01", "to": "2026-03-31"})
    assert not result.is_error and result.pending_action is not None
    assert "NOT EXECUTED" in result.content and result.pending_action.status == "pending"
    assert result.pending_action.input == {"base": "EUR", "quotes": ["USD"], "from": "2026-01-01", "to": "2026-03-31"}
    assert source.calls.call_count == calls_before                      # the source was not asked
    assert len(ImportRunRepository(pool).list_runs()) == runs_before    # no import_runs row either


def test_a_stale_incremental_import_becomes_a_pending_action(ctx, planted, source):
    from fx_explorer.steward.tools import StewardToolBox

    ctx.today = lambda: dt.date(2026, 9, 1)                             # data is 5 months behind
    result = StewardToolBox(ctx).run("run_incremental_import", {})
    assert result.pending_action is not None and result.pending_action.tool == "run_incremental_import"


def test_confirming_a_pending_import_runs_it_once(tools, planted, pool, source):
    action = tools.run("rerun_import", {"quotes": ["USD", "GBP"], "from": "2026-01-01", "to": "2026-02-15"}).pending_action
    result = tools.confirm(action)
    assert not result.is_error and action.status == "confirmed"
    assert json.loads(result.content)["inserted"] > 0
    again = tools.confirm(action)                                       # a double click does nothing
    assert again.is_error and "already confirmed" in again.content
    cancelled = tools.run("rerun_import", {"quotes": ["USD"], "from": "2025-01-01", "to": "2025-12-31"}).pending_action
    tools.cancel(cancelled)
    assert "already cancelled" in tools.confirm(cancelled).content


def test_a_failing_source_makes_a_failed_run_not_a_crash(tools, planted, pool, source):
    source.get("/rates").respond(500, json={"message": "boom"})
    result = tools.run("rerun_import", {"quotes": ["USD"], "from": "2026-03-12", "to": "2026-03-12"})
    assert result.is_error and "recorded as a failed run" in result.content
    assert ImportRunRepository(pool).latest()["status"] == "failed"


@pytest.mark.parametrize(
    ("days", "quotes", "needs"),
    [(31, 1, False), (32, 1, True), (31, 11, False), (31, 12, True), (1, 365, False), (1, 366, True), (60, 1, True)],
)
def test_the_confirmation_limits(days, quotes, needs):
    assert needs_confirmation(days, quotes) is needs


def test_rerun_validates_its_input(tools, planted):
    assert "unknown quote" in tools.run("rerun_import", {"quotes": ["XYZ"], "from": "2026-03-01", "to": "2026-03-02"}).content
    assert "must not be after" in tools.run("rerun_import", {"quotes": ["USD"], "from": "2026-03-05", "to": "2026-03-01"}).content
    assert "future" in tools.run("rerun_import", {"quotes": ["USD"], "from": "2026-03-05", "to": "2026-12-01"}).content


# ------------------------------------------------------------------ the report file


def test_write_report_writes_to_the_fixed_place(tools, ctx):
    out = data(tools.run("write_report", {"markdown": REPORT}))
    assert out["file"] == "data-reports/2026-04-02.md"
    assert (ctx.report_dir / "2026-04-02.md").read_text().startswith("# Data report")
    assert ctx.report_paths == [ctx.report_dir / "2026-04-02.md"]


def test_a_second_report_never_overwrites_the_first(tools, ctx):
    tools.run("write_report", {"markdown": REPORT})
    tools.run("write_report", {"markdown": REPORT.replace("All fine.", "Second.")})
    assert (ctx.report_dir / "2026-04-02.md").read_text().count("All fine.") == 1
    assert "Second." in (ctx.report_dir / "2026-04-02-2.md").read_text()


def test_the_model_cannot_choose_the_path(tools, ctx, tmp_path):
    result = tools.run("write_report", {"markdown": REPORT, "path": "../../evil.md"})
    assert result.is_error and "unknown argument" in result.content
    assert not list(tmp_path.rglob("evil.md")) and not ctx.report_dir.exists()
    assert set(next(t for t in TOOL_DEFINITIONS if t["name"] == "write_report")["input_schema"]["properties"]) == {"markdown"}


def test_a_report_without_the_required_sections_is_refused(tools, ctx):
    result = tools.run("write_report", {"markdown": "## Summary\nAll fine.\n"})
    assert result.is_error and "missing the '## Actions taken' section" in result.content
    assert not ctx.report_dir.exists()


def test_report_validation():
    assert validate_report(REPORT) == []
    assert "out of order" in " ".join(validate_report(REPORT.replace("## Summary", "## Coverage x").replace("## Coverage\n", "## Summary\n")))
    assert any("too long" in p for p in validate_report(REPORT + "x" * MAX_REPORT_CHARS))
    assert validate_report("   ") == ["the report is empty"]
    assert len(REPORT_SECTIONS) == 5


# ------------------------------------------------------------------ the menu and dry-run


def test_dry_run_has_no_import_tools_and_refuses_them(dry_tools, planted, source):
    names = {t["name"] for t in tool_definitions(dry_run=True)}
    assert names.isdisjoint(WRITE_TOOLS) and "write_report" in names and "coverage_summary" in names
    calls_before = source.calls.call_count
    result = dry_tools.run("rerun_import", {"quotes": ["USD"], "from": "2026-03-12", "to": "2026-03-12"})
    assert result.is_error and "dry run" in result.content and source.calls.call_count == calls_before


def test_confirm_is_refused_in_dry_run(dry_tools, tools, planted):
    action = tools.run("rerun_import", {"quotes": ["USD"], "from": "2025-01-01", "to": "2025-12-31"}).pending_action
    assert "cannot be run here" in dry_tools.confirm(action).content


def test_every_tool_has_a_handler_and_a_strict_schema(tools):
    for tool in TOOL_DEFINITIONS:
        assert tool["description"].strip() and tool["input_schema"]["additionalProperties"] is False
        assert set(tool["input_schema"]["required"]) <= set(tool["input_schema"]["properties"])
    assert {t["name"] for t in TOOL_DEFINITIONS} == set(tools._handlers)


def test_unknown_tools_and_arguments_are_errors_not_crashes(tools, planted):
    assert "unknown tool" in tools.run("delete_rows", {}).content
    assert "unknown tool" in tools.run("run_sql", {"sql": "DROP TABLE exchange_rates"}).content
    assert "unknown argument" in tools.run("coverage_summary", {"quote": "USD"}).content
    assert "missing required argument" in tools.run("find_gaps", {}).content


def test_the_steward_never_changes_existing_rows(tools, planted, pool):
    """Reading tools and a report leave every stored rate exactly as it was."""
    before = RateRepository(pool).count()
    for name, args in [("coverage_summary", {}), ("find_gaps", {"quote": "USD"}), ("find_outliers", {"quote": "GBP"}),
                       ("check_source", {"quote": "GBP", "date": "2026-03-10"}), ("list_import_runs", {})]:
        tools.run(name, args)
    assert RateRepository(pool).count() == before
