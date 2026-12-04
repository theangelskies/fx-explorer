"""Runs the steward's scenarios with a real model and scores them.

    uv run python evals/run.py --suite steward --label baseline
    uv run python evals/run.py --suite steward --only all_ok,gap_one_currency

Each scenario plants one problem in the TEST database, fakes the data source, runs the steward for
real (a real model call per step), and scores the outcome deterministically. Your real database is
never touched: the suite refuses to run unless TEST_DATABASE_URL points to a database ending in _test."""

from __future__ import annotations

import datetime as dt
import json
import re
import tempfile
import time
from pathlib import Path

from alembic import command
from alembic.config import Config

from evals.report import _money, build_report, unique_path
from evals.scoring import RunRecord, Score
from evals.steward.scenarios import SCENARIOS, Scenario
from evals.steward.scoring import score_scenario
from evals.steward.world import QUOTES, TODAY, FakeSource, plant
from fx_explorer.agent.factory import build_model
from fx_explorer.agent.loop import AgentResult
from fx_explorer.agent.model import Model, ModelError
from fx_explorer.config import Settings
from fx_explorer.db.connection import create_pool
from fx_explorer.frankfurter.client import FrankfurterClient
from fx_explorer.steward.prompts import STEWARD_PROMPT
from fx_explorer.steward.run import run_steward
from fx_explorer.steward.tools import TOOL_DEFINITIONS

ROOT = Path(__file__).resolve().parents[2]
CALLS_PER_SCENARIO = 8  # a rough average, for the quota estimate


def fingerprint() -> str:
    import hashlib

    material = STEWARD_PROMPT + json.dumps([(t["name"], t["description"], t["input_schema"]) for t in TOOL_DEFINITIONS], sort_keys=True)
    return hashlib.sha256(material.encode()).hexdigest()[:8]


def test_pool(settings: Settings):
    """A pool on the TEST database, migrated. Refuses anything that is not clearly a test database."""
    url = settings.test_database_url
    if url == settings.database_url or not url.rsplit("/", 1)[-1].endswith("_test"):
        raise SystemExit("Refusing to run: TEST_DATABASE_URL must be a different database whose name ends in _test.")
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    command.upgrade(cfg, "head")
    return create_pool(url)


def to_record(result: AgentResult, report: str) -> RunRecord:
    return RunRecord(
        answer=report or result.answer, status=result.status, error=result.error,
        pending_action=None if result.pending_action is None else dict(result.pending_action.input),
        tool_calls=[{"tool": c.tool, "request": c.request, "status": c.status, "is_error": c.is_error}
                    for s in result.steps for c in s.tool_calls],
        steps=len(result.steps),
        tokens=result.usage.input_tokens + result.usage.output_tokens + result.usage.cache_read_tokens,
        cost_usd=result.cost_usd, duration_s=result.duration_ms / 1000,
    )


def run_scenario(scenario: Scenario, settings: Settings, pool, model: Model, report_dir: Path) -> tuple[RunRecord, Score]:
    plant(pool, scenario.world)
    source = FakeSource(scenario.world)
    client = FrankfurterClient("https://api.test/v2", request_delay_seconds=0, sleep=lambda s: None, transport=source.transport())
    try:
        steward_settings = settings.model_copy(update={"default_base": "EUR", "default_quotes": list(QUOTES)})
        run = run_steward(steward_settings, pool, client, model, dry_run=False, report_dir=report_dir / scenario.id, today=TODAY)
    finally:
        client.close()
    report = run.reports[0].read_text() if run.reports else ""
    fixed_ok = scenario.fix_check(pool, scenario.world) if scenario.fix_check else None
    record = to_record(run.result, report)
    return record, score_scenario(scenario, record, report, run.fallback_used, fixed_ok)


def run_suite(args, settings: Settings, fits_in_quota, *, model: Model | None = None, pool=None, out_dir: Path | None = None) -> int:
    scenarios = SCENARIOS
    if args.only:
        wanted = set(args.only.split(","))
        unknown = wanted - {s.id for s in SCENARIOS}
        if unknown:
            raise SystemExit(f"unknown scenario ids: {', '.join(sorted(unknown))}. Known: {', '.join(s.id for s in SCENARIOS)}")
        scenarios = [s for s in SCENARIOS if s.id in wanted]
    if model is None and not fits_in_quota(settings, len(scenarios), CALLS_PER_SCENARIO, "scenario", args.force):
        return 3
    if model is None:
        try:
            model = build_model(settings, args.dev)
        except ModelError as exc:
            print(f"Error: {exc}")
            return 2
    own_pool = pool is None
    pool = pool or test_pool(settings)

    rows: list[dict] = []
    print(f"Steward suite · model {model.name} · {len(scenarios)} scenarios (test database, fake data source)\n")
    scratch = Path(tempfile.mkdtemp(prefix="steward-eval-"))
    try:
        for sc in scenarios:
            started = time.monotonic()
            record, score = run_scenario(sc, settings, pool, model, scratch)
            rows.append({"q": {"id": sc.id, "category": sc.category, "question": sc.title}, "run": record, "score": score})
            print(f"{'PASS' if score.passed else 'FAIL'} {sc.id:<20} {record.steps:>2} steps {record.tokens:>7} tokens {time.monotonic() - started:5.1f}s"
                  + ("" if score.passed else f"  <- {score.reasons[0]}"))
    finally:
        if own_pool:
            pool.close()

    date = dt.date.today().isoformat()
    slug = re.sub(r"[^A-Za-z0-9.]+", "-", model.name).strip("-")
    stem = f"{date}-steward-{slug}" + (f"-{args.label}" if args.label else "")
    meta = {
        "date": date, "model": model.name, "label": args.label, "suite": "steward",
        "provider": "fake" if settings.agent_fake else settings.agent_provider, "max_steps": settings.steward_max_steps,
        "fingerprint": fingerprint(), "data_date": TODAY.isoformat(), "partial": bool(args.only),
        "notes": [
            "- Runs on the TEST database with planted problems and a fake data source: your real data is never touched.",
            "- Deterministic scoring (`evals/steward/scoring.py`): found the problem, right label, only allowed actions, asked before a big re-run, all report sections, steps used. The 'answer' shown is the steward's report.",
        ],
    }
    out_dir = out_dir or ROOT / "evals" / "results"
    out_dir.mkdir(parents=True, exist_ok=True)
    path = unique_path(out_dir, stem, ".md")
    path.write_text(build_report(rows, meta) + "\n")
    passed = sum(r["score"].passed for r in rows)
    costs = [r["run"].cost_usd for r in rows if r["run"].cost_usd is not None]
    print(f"\nScore {passed}/{len(rows)} · cost {_money(sum(costs) if costs else None)} · report: {path}")
    return 0
