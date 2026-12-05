"""The eval report: a markdown file with a per-question table, totals per category, the overall
score and the total cost. Shared by every eval suite (analyst and steward)."""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path


def _money(value: float | None) -> str:
    return "n/a" if value is None else f"${value:.4f}"


def build_report(rows: list[dict], meta: dict) -> str:
    total = len(rows)
    passed = sum(r["score"].passed for r in rows)
    cost_known = [r["run"].cost_usd for r in rows if r["run"].cost_usd is not None]
    total_cost = sum(cost_known) if cost_known else None
    tokens = sum(r["run"].tokens for r in rows)
    lines = [
        f"# Eval report: {meta['model']} ({meta['date']}{', ' + meta['label'] if meta['label'] else ''})"
        + (f" [{meta['suite']} suite]" if meta.get("suite") else ""),
        "",
        f"- **Overall score: {passed}/{total} ({100 * passed / total:.0f}%)**" + ("  ⚠ partial run (--only)" if meta["partial"] else ""),
        f"- **Total cost: {_money(total_cost)}** · {tokens:,} tokens · {sum(r['run'].duration_s for r in rows):.0f} s",
        f"- Provider: `{meta['provider']}` · model: `{meta['model']}` · max steps: {meta['max_steps']}",
        f"- Prompt + tool fingerprint: `{meta['fingerprint']}` (equal fingerprints = same prompt and tool descriptions)",
        f"- Ground truth: `evals/expected.json`, built from the database (newest stored rate date {meta['data_date']})",
        *meta.get("notes", ["- Writes are never confirmed by the eval; any alert created during a run is an automatic fail."]),
        "",
        "## By category",
        "",
        "| Category | Passed | Total |",
        "|---|---|---|",
    ]
    by_cat: dict[str, list[bool]] = defaultdict(list)
    for r in rows:
        by_cat[r["q"]["category"]].append(r["score"].passed)
    for cat, results in by_cat.items():
        lines.append(f"| {cat} | {sum(results)} | {len(results)} |")
    lines += ["", "## Questions", "", "| id | category | result | reason | steps | tokens | cost |", "|---|---|---|---|---|---|---|"]
    for r in rows:
        s, run = r["score"], r["run"]
        reason = "—" if s.passed else s.reasons[0].replace("|", "\\|")
        if not s.passed and len(s.reasons) > 1:
            reason += f" (+{len(s.reasons) - 1} more)"
        lines.append(
            f"| {r['q']['id']} | {r['q']['category']} | {'✅ pass' if s.passed else '❌ fail'} | {reason} | {run.steps} | {run.tokens:,} | {_money(run.cost_usd)} |"
        )
    failures = [r for r in rows if not r["score"].passed]
    lines += ["", "## Failures in detail", ""]
    if not failures:
        lines.append("None.")
    for r in failures:
        lines += [f"### {r['q']['id']}: {r['q']['question']}", ""]
        lines += [f"- ❌ {reason}" for reason in r["score"].reasons]
        lines += ["", "> " + (r["run"].answer.strip()[:700] or "(no answer)").replace("\n", "\n> "), ""]
    lines += ["## All answers", ""]
    for r in rows:
        lines += [
            f"<details><summary>{'✅' if r['score'].passed else '❌'} {r['q']['id']}: {r['q']['question']}</summary>",
            "",
            "> " + (r["run"].answer.strip() or "(no answer)").replace("\n", "\n> "),
            "",
            "Checks: " + "; ".join(f"{'✓' if ok else '✗'} {name}" for name, ok, _ in r["score"].checks),
            "",
            "</details>",
            "",
        ]
    return "\n".join(lines)


def unique_path(directory: Path, stem: str, suffix: str) -> Path:
    path = directory / f"{stem}{suffix}"
    n = 2
    while path.exists():
        path = directory / f"{stem}-{n}{suffix}"
        n += 1
    return path


