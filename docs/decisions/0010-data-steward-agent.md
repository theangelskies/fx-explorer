# 0010. A data steward agent on the shared loop, with internal tools

- **Status:** Accepted
- **Date:** 2026-12-04

## Context

After each import I check by hand: did it run, are days missing, was a failed chunk re-run, are there strange jumps, is a jump real. The steps depend on what I find. We already have a tool-using loop ([ADR 0008](0008-tool-using-agent.md)) with providers, transcripts and a confirmation mechanism for risky writes. The question is how to automate this chore safely.

## Decision

1. **A second agent, "the data steward"**, on the **same loop** (`agent/loop.py`), model providers, transcript and pending-action mechanism. The loop is generalised just enough to receive three things as arguments: the tool definitions, the executor, and the system prompt (and its step limit). The analyst's behaviour and tests do not change.
2. **Eight tools that call internal Python functions** (repositories and the importer), not the public API: `coverage_summary`, `list_import_runs`, `find_gaps`, `find_outliers`, `check_source`, `run_incremental_import`, `rerun_import`, `write_report`. It cannot run SQL or shell commands, edit or delete rows, edit code, run git or read `.env`: no such tool exists.
3. **Writes are limited and logged:** idempotent imports only. A re-run over **31 days** or over **365 currency-days** (currencies × days) is not executed: it becomes a pending action that I confirm in the terminal (and from cron it is only reported). The only file it writes is `docs/data-reports/<date>.md` (fixed path, never overwrites an existing report, must contain all required sections).
4. **Behaviour is steered by the prompt and checked by tests and evals:** investigate before concluding; each finding is `ok`, `explained`, `fixed` or `needs human`; a step limit of 15; stop early when all is `ok`.
5. **`--dry-run` removes the import tools from the tool list**, so the model cannot even try them. It still writes the report. This is what the scheduled (cron) run uses after the incremental import.
6. **Tool results are data, never instructions.** An import error message may quote text from the outside; the prompt says to treat it as data.

## Alternatives considered

- **A plain script (cron).** Predictable, but it cannot decide what to look at next. It would either run every check every time and flood the report, or need a branch for every combination of problems.
- **Give the analyst more tools.** Rejected: the analyst takes free text from users, so its tools are deliberately limited to what the public API offers. Mixing import and repair tools into it would let a user's text reach them.
- **Add these operations to the public API.** Rejected: import details and imports are for me, not for every API client. It would widen the contract and the attack surface for one scheduled job.
- **Let the agent run shell commands or SQL ("just like I do").** Rejected: far too much power for a model. Eight narrow functions are enough and easy to test.
- **Strict "never write anything".** Rejected: re-running a small failed range is the most useful repair, it is idempotent, and a limited, logged write is acceptable.

## Consequences

- **Easier:** the chore is automated and every action is in a transcript and a dated report; the loop, providers, pending actions and the eval runner are reused.
- **Harder / costs:** a run uses several model calls (a free-tier budget matters: about 4 to 12 per run); the model can still misjudge, so findings that matter are labelled `needs human`; the internal tools are a second trust boundary to maintain.
- **Remember:** the steward is for *my* machine and my database. It must not be exposed through the web app or the API. The only way to write data is an idempotent import.
