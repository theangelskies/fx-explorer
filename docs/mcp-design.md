# MCP server: design

The third way into fx-explorer's data. The web app is for people, the analyst agent is for questions typed in the app, and the **MCP server** lets *other* AI apps (Claude Code, Claude Desktop and others) use the same data through a standard protocol. This document shows how it is put together. The reasons behind each choice are in [ADR 0011](decisions/0011-mcp-server.md); when this document and the code disagree, fix one of them on purpose and record why there.

Code: [`src/fx_explorer/mcp_server.py`](../src/fx_explorer/mcp_server.py). Tests: [`tests/test_mcp_server.py`](../tests/test_mcp_server.py).

## 1. What MCP is, in one paragraph

MCP (Model Context Protocol) is an agreed way for an AI app (the **client**) to discover and call tools offered by a program (the **server**). The client asks "what tools do you have?", gets names, descriptions and input schemas, and the model inside the client decides when to call them. Our server speaks MCP over **stdio**: the client starts it as a child process and they exchange messages through its input and output.

## 2. The path of one call

```
 Claude Code (client, with the model inside)
      │  MCP over stdio (JSON messages through stdin/stdout)
      ▼
 mcp_server.py ── checks arguments against the tool's schema
      │  plain HTTP (AGENT_API_BASE_URL, default http://localhost:8000)
      ▼
 FastAPI app (openapi.yaml contract)
      │  repositories
      ▼
 PostgreSQL
```

The MCP server has **no database connection and no credentials**. It is an API client, exactly like the web app. Everything the API validates, limits or refuses applies to MCP calls too. If the API is down, the tool returns an error that says how to start it.

## 3. Reuse: one set of tools

The server does not define its own tools. It reuses the analyst's, so the Ask page and MCP can never drift apart:

| Piece | Where it comes from |
|---|---|
| Names, descriptions, input schemas | `TOOL_DEFINITIONS` in `agent/tools.py` (checked against `openapi.yaml` by a test) |
| Running a tool | the analyst's `ToolBox`, which makes the HTTP call |
| Checking the input | `make_validator` and `invalid_arguments_message` in `agent/tools.py` |
| Pending alerts | the analyst's `PendingAction` |

Also shared: the input check. `ToolBox.run` validates every call against the strict schema (unknown arguments refused) with the same function the server uses, so a bad call gets the same message from the analyst and over MCP. What is specific to MCP: the extra `confirm_alert` tool, the human question, and a re-worded `create_alert` description (the analyst's says "the app confirms"; here the second step is a tool).

## 4. The seven tools

| Tool | Kind | What it does |
|---|---|---|
| `list_currencies` | read | Which currencies are stored |
| `list_rates` | read | Rates for a pair and date range (also: the rate on one date, with from = to) |
| `get_pair_trend` | read | Change, annualised change, volatility, moving averages |
| `get_movers` | read | Biggest moves |
| `list_alerts` | read | Existing alerts |
| `create_alert` | proposes only | Returns an `action_id` and a summary. **Creates nothing.** |
| `confirm_alert` | write | Creates the alert, after the human says yes |

Reads carry the annotations `readOnlyHint`, `idempotentHint`, `openWorldHint: false`, so clients know they are safe to run without asking. Both alert tools are marked as not read-only and not destructive (they only add an alert). The data steward's tools are **not** exposed: they run imports and read internals, and must stay on this machine behind [ADR 0010](decisions/0010-data-steward-agent.md)'s limits.

## 5. What happens inside the server on each call

1. **Is the tool known?** If not: a tool error that lists the available tools.
2. **Are the arguments valid?** Checked with `jsonschema` against the very schema we advertise. The MCP library does *not* do this itself. Unknown arguments are rejected. A bad call returns a tool error such as "`base: 'eur' does not match '^[A-Z]{3,4}$'`. Fix the arguments and call it again." Nothing is sent to the API.
3. **Run it** in a worker thread (the tools use blocking `httpx`), so the server stays responsive.
4. **Shape the reply:** the request line on top (so the model can cite it), then compact JSON.
5. **Any unexpected bug** is logged to stderr and the client gets a short, safe message. The server keeps running.

Two kinds of errors matter here. A *protocol* error ends the call; a *tool* error (`isError: true`) is shown to the model, which can read it and fix its call. Everything above returns tool errors.

## 6. The two-step alert flow

Creating an alert is the only thing that changes data. It needs two tool calls and one human answer:

```
 model            server                       human (via client)        API
   │  create_alert    │                              │                     │
   │─────────────────▶│ validates, stores a pending  │                     │
   │                  │ proposal in memory           │                     │
   │◀─────────────────│ {proposed_not_created,       │                     │
   │                  │   action_id, summary}        │                     │
   │  (model shows the summary to the user and asks)                       │
   │  confirm_alert   │                              │                     │
   │─────────────────▶│ "Create EUR/USD above 1.20?" │                     │
   │                  │─────────────────────────────▶│                     │
   │                  │         Accept / Decline     │                     │
   │                  │◀─────────────────────────────│                     │
   │                  │ Accept: POST /v1/alerts, Idempotency-Key = action_id│
   │                  │────────────────────────────────────────────────────▶
   │◀─────────────────│ the created alert            │                     │
```

**The human question** is an MCP *elicitation*: the server sends it to the client, which shows it to the person. The calling model never sees it and cannot answer it. That is what closes the weakness where a model could propose and confirm in one breath.

Two ways to ask, depending on the protocol version the client speaks (both tested, also over real stdio):

- **Older versions:** the server sends the question and waits for the answer inside the `confirm_alert` call.
- **2026-07-28 and newer:** a server cannot ask mid-call. It replies "input required" with the question; the client shows it and calls `confirm_alert` again with the answer attached. The answer is tied to that one `action_id`.

**The proposal store** (`PendingStore`) lives in the server process only:

- Proposals **expire after 30 minutes** and at most **20** can wait at once.
- A server restart forgets them; the client just proposes again.
- Confirming twice returns the same alert and sends one request (the `action_id` is the `Idempotency-Key`, [ADR 0006](decisions/0006-idempotent-alert-creation.md)).

## 7. Trust boundaries

| Who | Is trusted to | Is not trusted to |
|---|---|---|
| The calling model | read data through the seven tools | write anything without the human's own answer; pass arguments we have not validated |
| The client app | show the human question honestly | (we cannot check it: a client that auto-accepts defeats the question) |
| The MCP server | call the public API only | touch the database, run SQL, import data, read `.env` |
| The API | enforce the contract and its limits | (it is the one place all clients meet) |

Tool results and descriptions are treated as data. The server instructions tell the model never to guess a rate, to quote the request line, and that there are no cross rates and no predictions (rates are against EUR only).

## 8. Failure cases

| Situation | What happens |
|---|---|
| API not running | Tool error saying the API is down and how to start it |
| Bad or unknown arguments | Tool error naming the problem; nothing sent to the API |
| Unknown tool | Tool error listing the available tools |
| Unknown, expired or restarted `action_id` | Tool error: propose again; the human is not asked |
| Human declines or dismisses | Nothing created; the proposal is deleted; the model is told not to propose it again unless asked |
| Client cannot show the question | Refusal, nothing created, with the way out (web Alerts page, or the opt-out below) |
| Question fails (client error) | Nothing created (fails closed) |
| API error while creating | Tool error; the proposal stays pending, so confirming again is safe |
| Too many waiting proposals (20) | Tool error asking to confirm or wait |
| API answers 200 with an unexpected body | Tool error saying it is fx-explorer's problem, not the arguments (`error_kind` `bad_response`) |
| Bug in the server | Logged to stderr; short safe message; the server keeps running |

**Opt-out:** `MCP_REQUIRE_HUMAN_CONFIRMATION=0` skips the question for a client that cannot show it. Then the client's own tool-approval prompt is the only guard, so keep `confirm_alert` on "ask" there. The default is on.

## 9. Practical rules of the stdio transport

- **stdout is the protocol.** One stray `print` would corrupt the stream, so all logs go to **stderr**, and a test starts the real server and checks that stdout stays clean.
- The client owns the process: it starts and stops the server.
- One client, one user. There is no authentication because there is no network; the server is only reachable by the program that started it.

## 10. How it is tested

- **In memory** with the SDK's own `Client` and the API faked by `httpx.MockTransport`: no network, no database. A `Human` test helper plays the person and records each question.
- **Listing and schemas:** seven tools; the advertised schemas equal the analyst's checked ones; descriptions are long enough to guide a model.
- **Each read tool** calls the right API path and returns the request line plus compact text.
- **Validation:** bad arguments never reach the API.
- **Alert flow:** propose creates nothing; confirm creates one alert with the right `Idempotency-Key`; confirming twice sends one request; expiry, the cap, restart, API failure with retry.
- **Human gate** (each run in both protocol styles): accept, decline, dismiss, a failing question, a client that cannot ask, the opt-out, no second question after creation, no question for an unknown id.
- **Real stdio:** the real server as a subprocess, with stdout kept clean and the human question travelling over the pipe. The human answers "no" there, so the test never creates an alert, even if a real API is running.

## 11. Telemetry

Off by default; on with `OTEL_ENABLED=1` (the server reads `.env`, then a new client session picks it up). Service name `fx-explorer-mcp`. What is recorded, all names and numbers:

| Signal | Labels | Answers |
|---|---|---|
| Span `mcp.tool` | `tool`, `outcome` | what one call did and how long it took |
| `fx.mcp.tool_calls` | `tool`, `outcome` (`ok`, `tool_error`, `invalid`, `unknown`, `input_required`) | which tools are used, and how often the AI sends bad arguments |
| `fx.mcp.tool_duration` | `tool` | how long a tool took to run (not the time a person took to answer the question) |
| `fx.mcp.alert_outcomes` | `outcome` (`proposed`, `confirmed`, `declined`, `dismissed`, `refused_no_client`, `question_failed`, `create_failed`) | what became of proposed alerts |

**Never recorded:** arguments, results, alert values, notes, action ids, error text, or a tool name a client made up (that is counted as `tool="unknown"`, so a client cannot fill the dashboard with labels). Tests check this. The Grafana dashboard has an "MCP server" row with three panels. The server is long-lived, so its numbers count from when it last started. Every telemetry call is a no-op when telemetry is off, and `main()` flushes what is still waiting when the client closes the server.

With the newest protocol one `confirm_alert` shows up as two calls: `input_required` (the question was handed to the client) and then the real outcome.

## 12. Connecting it

```bash
claude mcp add fx-explorer -- uv --directory /home/angie/projects/fx-explorer run python -m fx_explorer.mcp_server
claude mcp list     # fx-explorer should show as connected (inside Claude Code: /mcp)
```

`uv --directory ...` starts the server in the project folder so it finds `.env`. The API must be running for the tools to return data.

## 13. Not built, on purpose

- **MCP over HTTP** (for remote or shared use): needs authentication; stdio is simpler and safer for one user.
- **One trace from the MCP call down to the API request:** the server's HTTP calls do not carry the trace context yet, so the `mcp.tool` span and the API's span are separate traces. Adding it means passing the context in a request header.
- **Persistent proposals:** a restart losing them costs one repeated proposal; a database table would cost more than it saves.
