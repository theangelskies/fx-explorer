# Error handling: design

One page that connects how every part of fx-explorer deals with things going wrong. The detailed reasons live in the ADRs ([0002](decisions/0002-error-format-problem-details.md) error format, [0006](decisions/0006-idempotent-alert-creation.md) idempotency, [0008](decisions/0008-tool-using-agent.md) agent, [0010](decisions/0010-data-steward-agent.md) steward, [0011](decisions/0011-mcp-server.md) MCP) and in the design docs for the [analyst](agent-design.md), [steward](steward-design.md) and [MCP server](mcp-design.md). When this page and the code disagree, fix one of them on purpose and record why.

## 1. The rules every layer follows

1. **Fail closed on writes.** If something is unclear, nothing is written. A write needs a human's yes, and any doubt (declined, unanswered, a client that cannot ask) means no.
2. **Errors are information, not crashes.** A tool's error goes back to the model as text, so it can fix its call or explain the problem. It does not end the run.
3. **Say what happened and what changed.** Every message for a person says what went wrong and whether anything was changed ("Nothing was changed"). Every message for a model says what to do next ("Fix the arguments and call it again").
4. **Make recovery safe.** Imports, alert confirmations and re-runs are idempotent, so the recovery for almost everything is "run it again".
5. **A bad input is the caller's error, never ours.** Invalid input gets a 4xx with a reason. A 5xx always means a bug or an outage on our side. (Schemathesis found a NUL character causing a 500; it became a clear 422.)
6. **Errors never leak.** No API keys, no stack traces, no raw exception text to clients, and telemetry records only an exception's class name.
7. **One shape per audience.** HTTP clients get Problem Details. Models get tool errors. People at a terminal get a sentence.

## 2. The API: Problem Details

Every error response, whatever caused it (our checks, FastAPI's validation, an unknown URL, a database outage, a bug), is `application/problem+json` with `type`, `title`, `status`, `detail` and `instance`, plus `errors: [{field, message}]` for validation problems. Code: [`api/errors.py`](../src/fx_explorer/api/errors.py).

| Type | Status | When |
|---|---|---|
| `invalid-parameters` | 400 | A bad query or path parameter |
| `not-found` | 404 | The thing does not exist |
| `method-not-allowed` | 405 | Wrong HTTP method |
| `idempotency-key-in-use` | 409 | The same key is still being processed |
| `conflict` | 409 | The request clashes with current state (for example confirming an action that was cancelled) |
| `validation-error` | 422 | The request body is invalid |
| `idempotency-key-reused` | 422 | The key was used before with a different request |
| `service-unavailable` | 503 | The database is down, or the AI model could not be used |
| `internal-error` | 500 | A bug. The client sees a generic sentence; the real error goes to the server log |

Three catch-all handlers guarantee the shape: database outages (`PoolTimeout`, `OperationalError`) become 503, anything else unexpected becomes 500 with no details, and framework errors (404, 405) are rewrapped. The web app turns a response that is not a Problem into a friendly "cannot reach the API" state, and it offers Retry on a failed Ask question.

## 3. Layer by layer

### Importer ([`importer.py`](../src/fx_explorer/importer.py), [`frankfurter/client.py`](../src/fx_explorer/frankfurter/client.py))

- **The source is flaky:** the client retries network errors, timeouts, 429 and 5xx up to 3 times with growing waits and a little randomness, honours `Retry-After` (never sleeping more than 60 seconds), and waits 1 second between requests.
- **Bad rows:** rejected rows are counted, not silently dropped. A run with any rejected rows ends as `partial`.
- **A failed run** raises, and is recorded in `import_runs` as `failed` with the error text, so there is always a record.
- **Backfill** splits by calendar year and continues after a failed year, then prints which years failed and the command to re-run each. The exit code is non-zero.
- **Recovery:** re-run the same range. Upserts make it safe.

### Analyst agent ([`agent/loop.py`](../src/fx_explorer/agent/loop.py))

| Situation | Behaviour |
|---|---|
| A tool fails (API error, bad arguments) | The error is returned to the model as the tool result; it can retry or explain |
| The model is unavailable after retries (429, 5xx) | The run ends with status `error` and a safe message ending in "Nothing was changed". Any proposed action is dropped. Over HTTP this is a 503 and nothing is saved. |
| The step limit (8) is reached | Tool calls that did not run get a "not executed" result, so the message history stays valid; status `max_steps` |
| The model refuses or cannot help | Status `refused` |
| Normal end | Status `answered` |

The model provider retries on rate limits and outages with the same backoff ideas as the importer (3 retries, `Retry-After` honoured). A daily request counter lets the evals refuse to start a run that cannot finish.

### Pending actions and alerts ([`api/routes/agent.py`](../src/fx_explorer/api/routes/agent.py))

- A write only creates a pending action. Nothing happens until a person confirms.
- Confirming twice returns the same alert (the action id is the `Idempotency-Key`). Cancelling a confirmed action, or confirming a cancelled one, is a 409.
- A failed confirm leaves the action pending, so trying again is safe.

### Data steward ([`steward/`](../src/fx_explorer/steward))

- **Cannot finish** (quota error, step limit): the program writes a clearly marked **INCOMPLETE** report from the transcript, so a day never passes without a record.
- **Malformed report:** `write_report` rejects a report missing any of the five sections, and the model has to fix it. It never overwrites an existing report.
- **Narrow tools:** unknown arguments are rejected. Imports above 31 days or 365 currency-days are not retried or forced; they become a pending action listed under "Needs human".
- **Evidence over assumption:** a gap for one currency is checked against the source before it is called a problem (NGN holidays are explained, not errors).

### MCP server ([`mcp_server.py`](../src/fx_explorer/mcp_server.py))

- **Tool errors, not protocol errors.** A tool error (`isError`) is shown to the model so it can fix its call. Everything below returns one.
- Unknown tool: lists the valid ones. Bad arguments: checked against the schema, nothing reaches the API. API down: says how to start it. Unexpected bug: logged to stderr, short safe message, the server keeps running.
- **The human gate fails closed:** a decline, a dismissed question, a failing question or a client that cannot ask all mean no alert. A "no" deletes the proposal. See the failure table in [mcp-design.md](mcp-design.md).

### Telemetry ([`telemetry.py`](../src/fx_explorer/telemetry.py))

It must never break the program. Calls are no-ops when it is off, a collector that is down only costs a failed export, `shutdown()` never raises, and a failing span records the exception's class name only.

## 4. What is retried, and what is not

| Call | Retried | How | Not retried |
|---|---|---|---|
| Importer to Frankfurter | network errors, timeouts, 429, 5xx | 3 retries, backoff, `Retry-After` up to 60 s | other 4xx (a real mistake) |
| Agent to the AI model | 429, 5xx, network errors | 3 retries, backoff, `Retry-After` | a daily quota that will not clear for hours (it ends as `error`) |
| Agent tool to our API | no | the model decides whether to call again | |
| Web app to our API | by the person | Retry button | |
| Writes | only safely | the same idempotency key returns the same result | a "no" from a human is final |

## 5. Who sees what, and how they recover

| Symptom | Who sees it | Recovery |
|---|---|---|
| 422 with `errors: [{field, message}]` | API client, web form | Fix the field and send again |
| 503 database down | API client | Start the database, retry |
| 503 "AI model unavailable" on Ask | Web app | Retry later; check the daily quota (resets at 00:00 UTC) |
| Import `failed` or `partial` | `import_runs`, steward report | Re-run the range |
| `FAILED years: ...` after a backfill | Terminal | Run the printed command for each year |
| INCOMPLETE steward report | Report folder | Re-run the steward after fixing the cause |
| "Needs human" in a report | Steward report | Confirm the pending re-run or decide |
| Tool error `invalid` over MCP | The calling model | It fixes its arguments (seen in the `invalid` count on the MCP dashboard) |
| "The API is not running" over MCP | The calling model, then you | Start the API |
| Alert "declined" or "refused_no_client" | You, the MCP dashboard | Create it on the Alerts page, or fix the client |

## 6. What errors never contain

API keys, the OpenRouter or Anthropic key values, a user's question text in telemetry, stack traces, raw exception messages for 5xx, tool arguments in telemetry, and personal data about the people the work serves. Tests check the telemetry and secret rules (`tests/test_telemetry.py`, `tests/agent`).

## 7. How it is tested

- **Contract:** schemathesis sends thousands of generated requests and checks that every error is a valid Problem Details response, with no 500s.
- **API:** tests per problem type, including database-down and unexpected-error handlers.
- **Importer:** respx simulates 429, 5xx and timeouts; retries, backoff, partial and failed runs, and failed backfill years are checked.
- **Agents:** the scripted fake model raises model errors, tool failures and step-limit cases; the steward tests cover the INCOMPLETE report and the report rules.
- **MCP:** invalid arguments, unknown tools, API down, and every branch of the human gate, in both protocol styles and over real stdio.

## 8. Known gaps

- **No rate limit on our own API or MCP server.** Only outgoing calls are throttled. Fine for one local user; add a limiter (with a 429 Problem Details and `Retry-After`) before sharing.
- **The Ask page's Retry** resends the failed question. Which error kinds should hide it (for example validation errors, where retrying cannot help) is not written down.
- **No alerting.** A failed import or a "needs human" report only shows on the dashboard or in the report; nothing notifies you.
- **Proposals are in memory** (MCP), so a restart loses them; the client proposes again.
