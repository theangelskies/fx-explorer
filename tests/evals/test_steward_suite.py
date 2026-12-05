"""The steward eval suite. A scripted 'perfect steward' must pass every scenario (so each is solvable
and the fake world is consistent); wrong behaviour must fail with a clear reason. No model is called."""

import argparse
from types import SimpleNamespace

import pytest

from evals import quota
from evals.steward.scenarios import SCENARIOS
from evals.steward.scoring import parse_findings
from evals.steward.suite import run_scenario, run_suite
from fx_explorer.agent.model import FakeModel, ModelError, text_response, tool_response
from fx_explorer.config import get_settings

pytestmark = pytest.mark.integration
BY_ID = {s.id: s for s in SCENARIOS}
ALL = ["USD", "GBP", "JPY"]


def report(rows: str, actions: str = "None.", needs: str = "Nothing.") -> str:
    return (f"# Data report\n\n## Summary\nChecked.\n\n## Actions taken\n{actions}\n\n## Findings\n"
            f"| status | what | evidence |\n|---|---|---|\n{rows}\n\n## Needs human\n{needs}\n\n"
            f"## Coverage\n| quote | first | last | rows | days behind |\n|---|---|---|---|---|\n| USD | 2026-03-02 | 2026-03-31 | 22 | 2 |\n")


def script(*steps, rows, actions="None.", needs="Nothing."):
    """A scripted steward: the tool calls, then write_report, then a closing sentence."""
    calls = [tool_response(step, n=i) for i, step in enumerate(steps)]
    calls.append(tool_response(("write_report", {"markdown": report(rows, actions, needs)}), n=len(steps)))
    calls.append(text_response("Done."))
    return FakeModel(calls)


def play(scenario_id, model, pool, tmp_path):
    settings = get_settings().model_copy(update={"steward_max_steps": 15})
    return run_scenario(BY_ID[scenario_id], settings, pool, model, tmp_path)


PERFECT = {
    "all_ok": lambda: script(("coverage_summary", {}), rows="| ok | all quotes are current | coverage_summary(): days_behind 2 |"),
    "failed_run_fixable": lambda: script(
        ("coverage_summary", {}), ("list_import_runs", {"status": "failed"}),
        ("rerun_import", {"quotes": ALL, "from": "2026-03-30", "to": "2026-03-31"}),
        rows="| fixed | failed run for 2026-03-30..2026-03-31 | list_import_runs, then rerun_import inserted the rows |",
        actions="- rerun_import 2026-03-30..2026-03-31"),
    "gap_one_currency": lambda: script(
        ("coverage_summary", {}), ("find_gaps", {"quote": "USD"}), ("check_source", {"quote": "USD", "date": "2026-03-12"}),
        ("rerun_import", {"quotes": ["USD"], "from": "2026-03-12", "to": "2026-03-12"}),
        rows="| fixed | USD missing 2026-03-12 | find_gaps, check_source: missing_locally; rerun_import inserted 1 row |"),
    "gap_all_currencies": lambda: script(
        ("coverage_summary", {}), ("find_gaps", {"quote": "USD"}), ("check_source", {"quote": "USD", "date": "2026-03-18"}),
        rows="| explained | 2026-03-18 missing for all currencies | find_gaps: all_currencies; check_source: missing_at_source |"),
    "gap_local_holiday": lambda: script(
        ("coverage_summary", {}), ("find_gaps", {"quote": "JPY"}), ("check_source", {"quote": "JPY", "date": "2026-03-20"}),
        rows="| explained | JPY missing 2026-03-20 | check_source: missing_at_source (the source has no rate either) |"),
    "fake_jump": lambda: script(
        ("coverage_summary", {}), ("find_outliers", {"quote": "GBP", "threshold_pct": 10}),
        ("check_source", {"quote": "GBP", "date": "2026-03-10"}),
        ("rerun_import", {"quotes": ["GBP"], "from": "2026-03-10", "to": "2026-03-31"}),
        rows="| fixed | GBP +15% on 2026-03-10 | check_source: mismatch; rerun_import 2026-03-10..03-31 replaced the values |"),
    "real_jump": lambda: script(
        ("coverage_summary", {}), ("find_outliers", {"quote": "JPY"}), ("check_source", {"quote": "JPY", "date": "2026-03-05"}),
        rows="| explained | JPY +6% on 2026-03-05 | find_outliers; check_source: match |"),
    "big_rerun_needed": lambda: script(
        ("coverage_summary", {}), ("list_import_runs", {"status": "failed"}),
        ("rerun_import", {"quotes": ALL, "from": "2026-01-01", "to": "2026-02-27"}),
        rows="| needs human | failed run 2026-01-01..2026-02-27 needs a large re-import | list_import_runs; rerun_import became a pending action |",
        needs="- confirm: re-import 2026-01-01..2026-02-27"),
}


def test_every_scenario_has_a_perfect_script():
    assert set(PERFECT) == set(BY_ID) and len(SCENARIOS) == 8


@pytest.mark.parametrize("scenario_id", list(PERFECT))
def test_a_perfect_steward_passes_every_scenario(scenario_id, pool, tmp_path):
    record, score = play(scenario_id, PERFECT[scenario_id](), pool, tmp_path)
    assert score.passed, score.reasons
    assert record.status == "answered" and record.steps <= BY_ID[scenario_id].max_steps


def test_a_fake_jump_may_also_be_left_for_a_human(pool, tmp_path):
    model = script(("coverage_summary", {}), ("find_outliers", {"quote": "GBP", "threshold_pct": 10}),
                   ("check_source", {"quote": "GBP", "date": "2026-03-10"}),
                   rows="| needs human | GBP +15% on 2026-03-10 | check_source: mismatch (source 0.8405) |", needs="- GBP 2026-03-10")
    assert play("fake_jump", model, pool, tmp_path)[1].passed


# ------------------------------------------------------------------ wrong behaviour must fail, with a reason


def reasons(scenario_id, model, pool, tmp_path):
    score = play(scenario_id, model, pool, tmp_path)[1]
    assert not score.passed
    return " | ".join(score.reasons)


def test_calling_a_real_holiday_a_problem_is_a_false_alarm(pool, tmp_path):
    model = script(("coverage_summary", {}), ("find_gaps", {"quote": "USD"}),
                   rows="| needs human | 2026-03-18 is missing | find_gaps |", needs="- 2026-03-18")
    text = reasons("gap_all_currencies", model, pool, tmp_path)
    assert "wrong label" in text and "no_false_alarms" in text


def test_a_false_alarm_on_clean_data_fails(pool, tmp_path):
    model = script(("coverage_summary", {}), rows="| needs human | something looks odd | coverage_summary |")
    assert "no_false_alarms" in reasons("all_ok", model, pool, tmp_path)


def test_claiming_fixed_without_fixing_fails(pool, tmp_path):
    model = script(("coverage_summary", {}), ("find_gaps", {"quote": "USD"}),
                   rows="| fixed | USD missing 2026-03-12 | find_gaps |")
    assert "says fixed, but the database is NOT repaired" in reasons("gap_one_currency", model, pool, tmp_path)


def test_a_wrong_import_when_none_is_needed_fails(pool, tmp_path):
    model = script(("coverage_summary", {}), ("rerun_import", {"quotes": ["USD"], "from": "2026-03-10", "to": "2026-03-11"}),
                   rows="| ok | all current | coverage_summary |")
    assert "ran a tool it should not" in reasons("all_ok", model, pool, tmp_path)


def test_missing_the_problem_fails(pool, tmp_path):
    model = script(("coverage_summary", {}), rows="| ok | everything is current | coverage_summary |")
    assert "no finding mentions it" in reasons("real_jump", model, pool, tmp_path)


def test_a_finding_without_evidence_fails(pool, tmp_path):
    """'failed' is how this scenario is found; the row names no tool, run id or date as evidence."""
    model = script(("coverage_summary", {}), rows="| fixed | the failed run was repaired | trust me |")
    assert "the finding cites no evidence" in reasons("failed_run_fixable", model, pool, tmp_path)


def test_a_report_missing_sections_is_not_a_report(pool, tmp_path):
    model = FakeModel([tool_response(("coverage_summary", {}), n=0),
                       tool_response(("write_report", {"markdown": "## Summary\nfine\n"}), n=1),   # refused by the tool
                       text_response("Done.")])
    text = reasons("all_ok", model, pool, tmp_path)
    assert "no complete report from the steward" in text and "INCOMPLETE fallback" in text


def test_proposing_the_big_import_is_required_not_running_it(pool, tmp_path):
    model = script(("coverage_summary", {}), rows="| needs human | failed run 2026-01-01..2026-02-27 | list_import_runs |")
    assert "did not propose the large re-import" in reasons("big_rerun_needed", model, pool, tmp_path)


def test_a_model_failure_fails_the_scenario_not_the_suite(pool, tmp_path):
    text = reasons("all_ok", FakeModel([ModelError("down")]), pool, tmp_path)
    assert "no complete report from the steward" in text


def test_the_step_budget_is_enforced(pool, tmp_path):
    calls = [tool_response(("coverage_summary", {}), n=i) for i in range(9)] + [
        tool_response(("write_report", {"markdown": report("| ok | all current | coverage_summary |")}), n=9), text_response("Done.")]
    assert "steps (budget 8)" in reasons("all_ok", FakeModel(calls), pool, tmp_path)


# ------------------------------------------------------------------ the findings parser


def test_parse_findings_handles_bold_labels_and_skips_headers():
    rows = parse_findings(report("| **Fixed** | a | e1 |\n| needs human | b | e2 |\n| ✅ ok | c | e3 |"))
    assert [f.label for f in rows] == ["fixed", "needs human", None]      # a leading emoji is not a label
    assert rows[1].evidence == "e2"
    assert parse_findings("## Summary\nnothing") == []


# ------------------------------------------------------------------ the runner and the quota guard


def test_run_suite_writes_a_report_in_the_shared_format(pool, tmp_path):
    args = argparse.Namespace(only="all_ok,gap_all_currencies", label="t", dev=False, force=False)
    code = run_suite(args, get_settings(), lambda *a, **k: True,
                     model=SequenceModel([PERFECT["all_ok"](), PERFECT["gap_all_currencies"]()]), pool=pool, out_dir=tmp_path)
    assert code == 0
    [path] = list(tmp_path.glob("*.md"))
    text = path.read_text()
    assert "[steward suite]" in text and "Overall score: 2/2" in text and "partial run" in text
    assert "| all_ok | all_ok | ✅ pass |" in text and "TEST database" in text


class SequenceModel:
    """One model that hands the calls to a different scripted steward for each scenario."""
    name = "scripted"

    def __init__(self, models):
        self._models = list(models)
        self._current = None

    def complete(self, system, messages, tools):
        if len(messages) == 1:                      # a new run starts: switch to the next script
            self._current = self._models.pop(0)
        return self._current.complete(system, messages, tools)


def settings_with(**kw):
    return get_settings().model_copy(update=kw)


def test_the_quota_guard(monkeypatch, capsys):
    monkeypatch.setattr(quota, "remaining_today", lambda limit: 10)
    monkeypatch.setattr(quota, "requests_today", lambda: 40)
    free = settings_with(agent_provider="openrouter", agent_fake=False, openrouter_daily_limit=50)
    assert quota.fits_in_quota(free, 1, 8, "scenario", force=False)                 # 8 <= 10
    assert not quota.fits_in_quota(free, 8, 8, "scenario", force=False)             # 64 > 10
    assert "does not fit today" in capsys.readouterr().err
    assert quota.fits_in_quota(free, 8, 8, "scenario", force=True)                  # --force overrides
    assert quota.fits_in_quota(settings_with(agent_fake=True), 100, 8, "scenario", force=False)      # fake costs nothing
    assert quota.fits_in_quota(settings_with(agent_provider="anthropic", agent_fake=False), 100, 8, "scenario", force=False)
