# 0011. An MCP server for the analyst's tools

- **Status:** Accepted
- **Date:** 2026-12-04

The architecture, diagrams and failure cases are in [../mcp-design.md](../mcp-design.md); this record keeps the reasoning.

## Context

Other agents (Claude Code, Claude Desktop, ChatGPT and others) can use tools through the **Model Context Protocol (MCP)**. fx-explorer already has six well-described tools for its analyst agent ([ADR 0008](0008-tool-using-agent.md)), each backed by one endpoint of the API and checked against `openapi.yaml`. Exposing them over MCP lets other agents use the app's data without building a second integration.

### What I checked before building (research summary)

Mostly community guides came back from web searches (I could not read modelcontextprotocol.io itself), so facts about the SDK were checked against the installed package.

1. **SDK version matters.** The current SDK is `mcp` **2.x**; `FastMCP` (`mcp.server.fastmcp`) no longer exists and the high-level class is `MCPServer` (`from mcp.server import MCPServer`). Many guides still show `FastMCP`. Verified by installing mcp 2.3.0 and reading its README ([SDK docs](https://py.sdk.modelcontextprotocol.io/)).
2. **Descriptions decide whether a model picks the right tool.** Vague or overlapping descriptions are the most common cause of wrong calls: say what it does, when to use it, what it returns and its limits ([The New Stack: 15 best practices](https://thenewstack.io/15-best-practices-for-building-mcp-servers-in-production/), [Peter Steinberger](https://steipete.me/posts/2025/mcp-best-practices)).
3. **Two kinds of errors.** A protocol error ends the call; a *tool execution* error (`isError: true`) is shown to the model, which can read the message and retry. So bad input should return a clear tool error ([Microsoft MCP security guide: schema and errors](https://microsoft.github.io/mcp-azure-security-guide/adoption/build/schema-and-errors/)).
4. **stdio rule: stdout is the protocol.** Anything printed there corrupts the stream, so logs go to stderr (same sources).
5. **Validate inputs yourself.** Verified on mcp 2.3.0: the low-level server accepts a schema but does **not** reject arguments that violate it (`{"base": "eur"}` and `{}` went straight through), and an unknown tool gives a bare "Internal server error".
6. **Tool annotations** (`readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint`) let clients decide when to ask for approval ([SDK types](https://py.sdk.modelcontextprotocol.io/)).
7. **Keep results small** and bounded (compact JSON, row limits, timeouts), because they go into another model's context.
8. **Security:** an MCP server hands actions to a model, and the host's approval prompt is the human gate. Descriptions and results from other servers are untrusted input.

## Decision

1. **`src/fx_explorer/mcp_server.py`**, using the official `mcp` SDK, **stdio** transport (`python -m fx_explorer.mcp_server`). It uses the SDK's low-level `Server`, so the **same JSON Schemas** the analyst uses (checked against `openapi.yaml`) are both advertised and used for validation. Nothing is copied or re-derived from Python signatures.
2. **Seven tools:** the analyst's six (`get_pair_trend`, `list_rates`, `get_movers`, `list_currencies`, `list_alerts`, `create_alert`) plus `confirm_alert`. Executors are the analyst's `ToolBox`, so they call **this app's API over HTTP**: the API must be running. Only `create_alert`'s description is re-written (the analyst's says "the app confirms"); the schemas also forbid unknown arguments.
3. **We validate every call** against the tool's schema before running it. A bad call returns a clear tool error ("`base: 'eur' does not match '^[A-Z]{3,4}$'`. Fix the arguments and call it again.") and **nothing reaches the API**. An unknown tool lists the available ones.
4. **Two-step alerts.** `create_alert` only returns a proposal (`action_id` and a summary). `confirm_alert(action_id)` creates the alert with `Idempotency-Key = action_id` (ADR 0006), so repeating it returns the same alert. Proposals live in the server's memory: they **expire after 30 minutes**, at most **20** wait at once, and a restart forgets them (the client just proposes again).
5. **Annotations:** reads are `readOnlyHint`; `create_alert` and `confirm_alert` are not read-only (and not destructive: they only add an alert); `confirm_alert` is idempotent. Descriptions of the two say "STEP 1 OF 2" / "STEP 2 OF 2, A WRITE" and tell the model to confirm with the user.
6. **Server instructions** (sent at connect time) give the rules once: reference rates, EUR base, cite the request line, no predictions, no cross rates, alerts are two steps.
7. **Logging to stderr only**; tools run in a worker thread so a slow API call does not block the server.
8. **The data steward's tools are NOT exposed.** They run imports and read internals; they must stay on my machine behind ADR 0010's limits.

## Alternatives considered

- **High-level `MCPServer` with one typed Python function per tool.** More idiomatic (the SDK would validate with pydantic), but it needs the six schemas written a second time as Python signatures, and then a test to keep them equal to the contract-checked ones. Reusing the schema objects was simpler and keeps one source of truth.
- **HTTP transport** (Streamable HTTP). Needed for remote or shared use; for a local single-user app stdio is simpler and has no network or auth surface.
- **A single `create_alert` tool that creates immediately**, relying on the client's approval prompt. Rejected: the two steps cost little and make the summary visible before anything is written.
- **MCP elicitation as the only guard.** Attractive, but client support varies, so it could not be the *only* thing. It was first left out and later added, with a refusal for clients that cannot ask (see "Update: closing the weak spot").

## Consequences

- **Easier:** other agents get the same, tested, contract-checked tools; one place defines them.
- **The honest weak spot (closed by the update below; kept here as the original reasoning).** In the in-app analyst the confirmation is a button a human presses, *outside* the model. Over MCP, the calling model could call `create_alert` and `confirm_alert` back to back without asking. What protects the user is: the tool descriptions and server instructions, the annotations, **and the client's own tool-approval prompt**. So: in Claude Code leave `confirm_alert` on "ask" (the default for non-read-only tools) and do not auto-approve it. The damage of a mistake is small (one extra rate alert, deletable with `DELETE /v1/alerts/{id}`) and no data is edited.
- **Harder / costs:** a long-lived process with in-memory proposals; the API must be running; `jsonschema` is used directly (it is a hard requirement of `mcp` itself, so it is always installed with it).
- **Remember:** if `agent/tools.py` changes a tool, the MCP server changes with it (a test checks that the advertised schemas equal the analyst's).

## Update (05/12/2026): closing the weak spot

**Problem.** Over MCP the calling model could call `create_alert` and then `confirm_alert` back to back. The only human gate was the client's tool-approval prompt, which a user may have switched to "always allow".

**Decision.** `confirm_alert` now asks **the human directly** before anything is written, using MCP *elicitation*: the server sends a yes/no question ("fx-explorer wants to create this rate alert: EUR/USD above 1.20. Create it?") to the client, which shows it to the person. The calling model never sees or answers it. Only **Accept** creates the alert.

- **Fails closed.** Decline, dismiss, a client error or a client that cannot show questions: no alert is created and the tool says so.
- **A "no" is final.** The proposal is deleted, so the model cannot confirm it later. The tool result tells the model not to propose it again unless the user asks.
- **Two protocol styles.** Clients on older versions of MCP get the question over the open connection, inside the call. Clients on version 2026-07-28 or newer cannot be asked mid-call, so the server replies "input required" with the question, and the client calls `confirm_alert` again with the answer attached (the answer is tied to that one `action_id`). Both are tested, also over real stdio.
- **No second question.** Confirming an alert that was already created repeats the first result without asking again; an unknown `action_id` does not ask anything.
- **Opt-out.** `MCP_REQUIRE_HUMAN_CONFIRMATION=0` skips the question for a client that cannot show it. Then the client's approval prompt is the only guard again, as before. The default is on.

**What this does not cover.** A client that auto-accepts questions on the user's behalf would defeat it; that is the client's trust boundary, not ours. The damage of a mistake stays small (one extra alert, deletable with `DELETE /v1/alerts/{id}`).
