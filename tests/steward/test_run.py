"""The steward on the shared loop, driven by a scripted FakeModel (free): the four stories from the
brief, the fallback report, dry-run, and the terminal's Confirm flow."""

import argparse
import datetime as dt
import json

import pytest

from fx_explorer.agent.model import FakeModel, ModelError, text_response, tool_response
from fx_explorer.config import get_settings
from fx_explorer.repositories.rates import RateRepository
from fx_explorer.steward import cli
from fx_explorer.steward.run import run_steward
from fx_explorer.steward.tools import validate_report

from .conftest import TODAY

pytestmark = pytest.mark.integration


def report(findings: str, actions: str = "None.", needs: str = "Nothing.") -> str:
    return (f"# Data report 2026-04-02\n\n## Summary\nChecked.\n\n## Actions taken\n{actions}\n\n"
            f"## Findings\n| status | what | evidence |\n|---|---|---|\n{findings}\n\n"
            f"## Needs human\n{needs}\n\n## Coverage\n| quote | first | last | rows | days behind |\n|---|---|---|---|---|\n")


def settings(steps=15):
    return get_settings().model_copy(update={"default_base": "EUR", "default_quotes": ["USD", "GBP", "JPY"], "steward_max_steps": steps})


def go(ctx, model, dry_run=False, steps=15):
    return run_steward(settings(steps), ctx.pool, ctx.client, model, dry_run=dry_run, report_dir=ctx.report_dir, today=TODAY)


def calls(run):
    return [(c.tool, c.status, c.is_error) for s in run.result.steps for c in s.tool_calls]


# ------------------------------------------------------------------ story 1: everything is fine


def test_all_ok_gives_a_short_run_and_a_report(ctx, clean):
    model = FakeModel([
        tool_response(("coverage_summary", {}), n=0),
        tool_response(("list_import_runs", {"status": "failed"}), n=1),
        tool_response(("write_report", {"markdown": report("| ok | all currencies are current | coverage_summary(): days_behind 2 |")}), n=2),
        text_response("All checks are ok. Report written."),
    ])
    run = go(ctx, model)
    assert run.result.status == "answered" and len(run.result.steps) == 4      # stopped early: no digging
    assert [c[0] for c in calls(run)] == ["coverage_summary", "list_import_runs", "write_report"]
    assert run.result.sources == ["coverage_summary()", "list_import_runs(status=failed)", "write_report()"]
    assert run.result.pending_action is None and not run.fallback_used
    [path] = run.reports
    assert path == ctx.report_dir / "2026-04-02.md" and "| ok |" in path.read_text()
    system = model.calls[0]["system"]
    assert "Today is 2026-04-02" in system and "NEVER fix data by editing rows" in system and "write_report EXACTLY ONCE" in system


def test_the_steward_uses_its_own_tools_and_the_analyst_ones_are_absent(ctx, clean):
    model = FakeModel([text_response("Nothing to do.")])
    go(ctx, model)
    names = {t["name"] for t in model.calls[0]["tools"]}
    assert "rerun_import" in names and "write_report" in names and "check_source" in names
    assert names.isdisjoint({"get_pair_trend", "list_rates", "create_alert", "list_alerts"})


# ------------------------------------------------------------------ story 2: failed run -> small re-run -> fixed


def test_failed_run_then_small_rerun_then_fixed(ctx, planted, pool):
    before = RateRepository(pool).count()
    model = FakeModel([
        tool_response(("coverage_summary", {}), n=0),
        tool_response(("list_import_runs", {"status": "failed"}), n=1),
        tool_response(("rerun_import", {"quotes": ["USD"], "from": "2026-03-12", "to": "2026-03-12"}), n=2),
        tool_response(("find_gaps", {"quote": "USD"}), n=3),
        tool_response(("write_report", {"markdown": report(
            "| fixed | USD was missing 2026-03-12 | rerun_import run inserted 1 row; find_gaps now shows 0 suspicious days |",
            actions="- rerun_import USD 2026-03-12: inserted 1")}), n=4),
        text_response("Fixed one gap."),
    ])
    run = go(ctx, model)
    assert [c[0] for c in calls(run)] == ["coverage_summary", "list_import_runs", "rerun_import", "find_gaps", "write_report"]
    assert RateRepository(pool).count() == before + 1                          # the missing day is now stored
    rerun = next(c for s in run.result.steps for c in s.tool_calls if c.tool == "rerun_import")
    assert '"inserted":1' in rerun.result_summary and '"status":"success"' in rerun.result_summary
    check = next(c for s in run.result.steps for c in s.tool_calls if c.tool == "find_gaps")
    assert '"missing_for_this_currency_only":0' in check.result_summary        # looked again: it worked
    assert "| fixed |" in run.reports[0].read_text()


# ------------------------------------------------------------------ story 3: a big re-run is NOT run


def test_a_big_rerun_is_a_pending_action_and_nothing_is_imported(ctx, planted, pool, source):
    before = RateRepository(pool).count()
    model = FakeModel([
        tool_response(("rerun_import", {"quotes": ["USD", "GBP", "JPY"], "from": "2026-01-01", "to": "2026-03-31"}), n=0),
        tool_response(("write_report", {"markdown": report(
            "| needs human | a 3 month re-import is needed | pending action, NOT run", needs="- Confirm: re-import USD, GBP, JPY 2026-01-01..2026-03-31")}), n=1),
        text_response("A large re-import is waiting for confirmation."),
    ])
    run = go(ctx, model)
    action = run.result.pending_action
    assert action is not None and action.tool == "rerun_import" and action.status == "pending"
    assert action.input["quotes"] == ["GBP", "JPY", "USD"] and action.input["from"] == "2026-01-01"
    assert calls(run)[0] == ("rerun_import", "pending", False)
    assert RateRepository(pool).count() == before                              # not a single row was imported
    assert [r for r in source.calls if r.request.url.path.endswith("/rates")] == []   # the source was never asked
    assert "NOT EXECUTED" in model.calls[1]["messages"][2]["content"][0]["content"]  # and the model was told so
    assert "needs human" in run.reports[0].read_text()


# ------------------------------------------------------------------ story 4: outlier -> check_source -> explained / needs human


def test_outliers_are_checked_against_the_source(ctx, planted):
    model = FakeModel([
        tool_response(("find_outliers", {"quote": "JPY"}), n=0),
        tool_response(("check_source", {"quote": "JPY", "date": "2026-03-05"}), n=1),
        tool_response(("find_outliers", {"quote": "GBP", "threshold_pct": 10}), n=2),
        tool_response(("check_source", {"quote": "GBP", "date": "2026-03-10"}), n=3),
        tool_response(("write_report", {"markdown": report(
            "| explained | JPY +6% on 2026-03-05 | check_source: match |\n| needs human | GBP +15% on 2026-03-10 | check_source: mismatch (source 0.8405)",
            needs="- GBP 2026-03-10: our value does not match the source")}), n=4),
        text_response("One explained, one needs a human."),
    ])
    run = go(ctx, model)
    summaries = {(c.tool, json.dumps(c.input, sort_keys=True)): c.result_summary for s in run.result.steps for c in s.tool_calls}
    assert '"status":"match"' in summaries[("check_source", '{"date": "2026-03-05", "quote": "JPY"}')]
    assert '"status":"mismatch"' in summaries[("check_source", '{"date": "2026-03-10", "quote": "GBP"}')]
    text = run.reports[0].read_text()
    assert "| explained |" in text and "| needs human |" in text
    assert "check_source(quote=GBP, date=2026-03-10)" in run.result.sources


# ------------------------------------------------------------------ a day never passes without a record


def test_hitting_the_step_limit_still_leaves_a_clearly_marked_report(ctx, planted):
    model = FakeModel([tool_response(("coverage_summary", {}), n=i) for i in range(3)])     # never writes its report
    run = go(ctx, model, steps=3)
    assert run.result.status == "max_steps" and run.fallback_used
    text = run.reports[0].read_text()
    assert "INCOMPLETE" in text and "step limit" in text and validate_report(text) == []
    assert "| USD | 2026-03-02 | 2026-03-31 | 20 |" in text                      # the coverage table is real data


def test_a_model_failure_also_leaves_a_report(ctx, planted):
    run = go(ctx, FakeModel([ModelError("The AI model is unavailable right now (HTTP 429) after 4 attempts.")]))
    assert run.result.status == "error" and run.fallback_used
    assert "could not be used" in run.reports[0].read_text() and "HTTP 429" in run.reports[0].read_text()


def test_a_fallback_report_lists_an_unrun_pending_action(ctx, planted):
    model = FakeModel([tool_response(("rerun_import", {"quotes": ["USD"], "from": "2025-01-01", "to": "2025-12-31"}), n=0),
                       ModelError("down")])
    run = go(ctx, model)
    assert run.result.pending_action is None            # a failed run never shows its proposal as confirmable
    assert "NOT RUN (needs your confirmation)" in run.reports[0].read_text()


# ------------------------------------------------------------------ dry run


def test_dry_run_cannot_import_even_if_the_model_tries(ctx, planted, pool, source):
    before = RateRepository(pool).count()
    model = FakeModel([
        tool_response(("rerun_import", {"quotes": ["USD"], "from": "2026-03-12", "to": "2026-03-12"}), n=0),
        tool_response(("write_report", {"markdown": report("| needs human | USD gap 2026-03-12 | find_gaps", needs="- suggest: rerun_import USD 2026-03-12")}), n=1),
        text_response("Done (dry run)."),
    ])
    run = go(ctx, model, dry_run=True)
    assert {t["name"] for t in model.calls[0]["tools"]}.isdisjoint({"rerun_import", "run_incremental_import"})
    assert "DRY RUN" in model.calls[0]["system"] and "You have no import tools" in model.calls[0]["system"]
    assert calls(run)[0] == ("rerun_import", None, True)                         # refused as an unknown tool
    assert RateRepository(pool).count() == before and [r for r in source.calls if r.request.url.path.endswith("/rates")] == []
    assert run.reports                                                           # but the report is still written


# ------------------------------------------------------------------ the terminal


def args(**kw):
    return argparse.Namespace(**{"dry_run": False, "verbose": False, "dev": False, **kw})


def cli_run(ctx, model, answers=(), interactive=True, tmp_path=None, **kw):
    typed, lines = iter(answers), []
    code = cli.run(args(**kw), settings=settings(), model=model, pool=ctx.pool, client=ctx.client,
                   input_fn=lambda prompt: next(typed), out=lambda *a: lines.append(" ".join(map(str, a))),
                   interactive=interactive, log_dir=tmp_path / "logs", report_dir=ctx.report_dir)
    return code, "\n".join(lines)


BIG = {"quotes": ["USD"], "from": "2026-01-01", "to": "2026-02-27"}


def big_script():
    return FakeModel([
        tool_response(("rerun_import", BIG), n=0),
        tool_response(("write_report", {"markdown": report("| needs human | gap | x", needs="- confirm the re-import")}), n=1),
        text_response("A re-import is waiting."),
    ])


def test_cli_dry_run_verbose_prints_steps_saves_the_transcript_and_names_the_report(ctx, planted, tmp_path):
    model = FakeModel([tool_response(("coverage_summary", {}), n=0),
                       tool_response(("write_report", {"markdown": report("| ok | fine | x")}), n=1), text_response("Done.")])
    code, output = cli_run(ctx, model, tmp_path=tmp_path, dry_run=True, verbose=True)
    assert code == 0 and "DRY RUN" in output and "── step 1" in output and "coverage_summary" in output
    assert "Report:" in output and f"{dt.date.today()}.md" in output     # the CLI names the report after the real today
    [saved] = list((tmp_path / "logs").glob("*.json"))
    data = json.loads(saved.read_text())
    assert data["result"]["dry_run"] is True and len(data["steps"]) == 3


def test_cli_confirm_yes_runs_the_big_import_once(ctx, planted, pool, tmp_path):
    before = RateRepository(pool).count()
    code, output = cli_run(ctx, big_script(), answers=["y"], tmp_path=tmp_path)
    assert "Pending (NOT run)" in output and "Import finished" in output
    assert RateRepository(pool).count() > before
    assert "Run the steward again to refresh it" in output


def test_cli_confirm_no_cancels(ctx, planted, pool, tmp_path):
    before = RateRepository(pool).count()
    _, output = cli_run(ctx, big_script(), answers=["n"], tmp_path=tmp_path)
    assert "Cancelled. Nothing was imported." in output and RateRepository(pool).count() == before


def test_cli_without_a_terminal_only_reports_it(ctx, planted, pool, tmp_path):
    before = RateRepository(pool).count()
    _, output = cli_run(ctx, big_script(), interactive=False, tmp_path=tmp_path)
    assert "listed in the report under Needs human" in output and RateRepository(pool).count() == before


def test_cli_exit_code_is_1_when_the_model_failed(ctx, planted, tmp_path):
    code, output = cli_run(ctx, FakeModel([ModelError("down")]), tmp_path=tmp_path)
    assert code == 1 and "INCOMPLETE" in output


def test_the_prompt_teaches_the_real_ngn_lesson(ctx, clean):
    """On the real database NGN has gaps no other currency has, and the SOURCE has no rate either."""
    model = FakeModel([text_response("Nothing.")])
    go(ctx, model)
    system = model.calls[0]["system"]
    assert "missing_at_source" in system and "explained" in system and "NGN" in system and "missing_locally" in system
