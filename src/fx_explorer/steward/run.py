"""Runs the data steward: the shared agent loop with the steward's tools and prompt.

The loop, model providers, transcript and pending-action logic are the analyst's (agent/loop.py).
This module only chooses the steward's three differences (tool menu, prompt, step limit) and makes
sure a run always leaves a report behind, even when the model could not finish."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from pathlib import Path

from psycopg_pool import ConnectionPool

from fx_explorer.agent.loop import Agent, AgentResult
from fx_explorer.agent.model import Model
from fx_explorer.config import Settings
from fx_explorer.frankfurter.client import FrankfurterClient
from fx_explorer.repositories.coverage import CoverageRepository
from fx_explorer.steward.prompts import build_steward_prompt, task_message
from fx_explorer.steward.tools import (
    StewardContext, StewardToolBox, tool_definitions, write_report_file,
)

REPORT_DIR = Path("docs/data-reports")


@dataclass
class StewardRun:
    result: AgentResult
    toolbox: StewardToolBox
    reports: list[Path]  # report files written (the model's, or the fallback)
    fallback_used: bool  # True: the model did not write a report, so we wrote an "incomplete" one


def run_steward(
    settings: Settings,
    pool: ConnectionPool,
    client: FrankfurterClient,
    model: Model,
    *,
    dry_run: bool = False,
    report_dir: Path = REPORT_DIR,
    today: dt.date | None = None,
) -> StewardRun:
    day = today or dt.date.today()
    ctx = StewardContext(
        pool=pool, client=client, base=settings.default_base, quotes=list(settings.default_quotes),
        report_dir=report_dir, today=lambda: day,
    )
    toolbox = StewardToolBox(ctx, dry_run=dry_run)
    steps = settings.steward_max_steps
    agent = Agent(
        model, toolbox, max_steps=steps,
        tools=tool_definitions(dry_run),
        name="steward",
        system_prompt=lambda: build_steward_prompt(settings.default_base, steps, dry_run, day),
    )
    result = agent.run(task_message(dry_run))
    fallback = False
    if not ctx.report_paths:  # the model never wrote one: leave a clearly marked record anyway
        path = write_report_file(report_dir, day, fallback_report(result, ctx))
        ctx.report_paths.append(path)
        fallback = True
    return StewardRun(result=result, toolbox=toolbox, reports=list(ctx.report_paths), fallback_used=fallback)


def fallback_report(result: AgentResult, ctx: StewardContext) -> str:
    """A report written by the program (not the model) when the run did not finish. It lists what
    was actually done, from the transcript, and says plainly that it is incomplete."""
    why = {
        "max_steps": "the step limit was reached before the model wrote its report",
        "error": f"the language model could not be used ({result.error or 'unknown error'})",
        "refused": "the model declined to run",
    }.get(result.status, "the model finished without writing a report")
    calls = [c for s in result.steps for c in s.tool_calls]
    actions = [f"- `{c.tool}` {c.input or ''}: {c.result_summary[:120]}" for c in calls if c.tool in ("run_incremental_import", "rerun_import")]
    pending = [f"- NOT RUN (needs your confirmation): `{c.tool}` {c.input}" for c in calls if c.status == "pending"]
    coverage = CoverageRepository(ctx.pool).coverage(ctx.base)
    today = ctx.today()
    rows = "\n".join(
        f"| {c.quote} | {c.first_date} | {c.last_date} | {c.rows} | {(today - c.last_date).days} |" for c in coverage
    )
    return (
        f"# Data report {today} (INCOMPLETE)\n\n"
        f"## Summary\nINCOMPLETE RUN: {why}. This report was written by the program, not by the steward, "
        f"from its log. Nothing below has been judged. Run the steward again.\n\n"
        f"## Actions taken\n{chr(10).join(actions) or 'None.'}\n\n"
        f"## Findings\n| status | what | evidence |\n|---|---|---|\n"
        f"| needs human | the steward did not finish | {why} ({len(calls)} tool calls made) |\n\n"
        f"## Needs human\n- Run the steward again, and look at the log in `logs/steward/`.\n"
        f"{chr(10).join(pending)}\n\n"
        f"## Coverage\n| quote | first | last | rows | days behind |\n|---|---|---|---|---|\n{rows}\n"
    )
