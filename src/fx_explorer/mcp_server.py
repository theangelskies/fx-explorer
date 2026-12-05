"""An MCP server: lets other agents (Claude, ChatGPT...) use fx-explorer through the Model Context
Protocol. Run it over stdio:

    uv run python -m fx_explorer.mcp_server

It exposes the SAME tools as the in-app analyst, reusing agent/tools.py (the tool definitions,
checked against openapi.yaml, and the executors that call this app's API over HTTP). So the API must
be running (the tools call it). See docs/decisions/0011-mcp-server.md.

Two things are specific to MCP:

  * Input validation. The SDK does not check arguments against a tool's schema, so we do, with the
    very schema we advertise. A bad argument becomes a clear tool error the calling model can fix.
  * Two-step alerts. `create_alert` only PROPOSES (it returns an action id). `confirm_alert(action_id)`
    creates the alert, using the action id as the Idempotency-Key. Unlike the in-app analyst (where a
    human clicks a button outside the model), the calling model could call both in a row. So before
    creating anything, confirm_alert asks the HUMAN directly with an MCP "elicitation" (a question the
    client shows to the user; the model never sees or answers it). Only "accept" creates the alert.
    A client that cannot show the question gets a refusal (MCP_REQUIRE_HUMAN_CONFIRMATION=0 turns the
    question off, leaving the client's tool-approval prompt as the only guard). See the ADR.

stdout is the protocol channel: this module never prints to it (logs go to stderr).

Telemetry (OTEL_ENABLED=1, see telemetry.py): per call, a span "mcp.tool" and counts and durations by
tool name and outcome, plus what became of each alert. Names and numbers only: never the arguments,
the results, the alert's values or its action id."""

from __future__ import annotations

import copy
import json
import logging
import sys
import time
from collections.abc import Callable
from typing import Any

import anyio
import jsonschema
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp_types.version import is_version_at_least

from fx_explorer import telemetry
from fx_explorer.agent.tools import TOOL_DEFINITIONS, PendingAction, ToolBox, ToolResult
from fx_explorer.config import get_settings

logger = logging.getLogger("fx_explorer.mcp")

PENDING_TTL_SECONDS = 30 * 60  # a proposed alert can be confirmed for 30 minutes
MAX_PENDING = 20  # proposals waiting at once (a runaway client cannot pile up thousands)

INSTRUCTIONS = """\
fx-explorer serves DAILY EXCHANGE RATES (reference rates, base currency EUR only) from its own database.
Use the tools to look things up; never guess a rate. Cite the request line shown at the top of each result.
- Trends over time: get_pair_trend (it computes change, annualised change and volatility: quote them, do not recompute).
- A rate on a specific date: list_rates with from = to = that date.
- Which currencies are stored: list_currencies (has_rates=true).
- No cross rates (e.g. USD to GBP), no predictions, no advice: past trends don't predict future rates.
- Creating an alert is TWO steps: create_alert only proposes; ask the user, and call confirm_alert only after they clearly say yes.
  confirm_alert then shows the user its own yes/no question: the user's answer there is final. If they decline, do not try again."""

# The analyst's tool descriptions talk about "the app" confirming. For other agents the second step is
# a tool, so the create_alert text is replaced; everything else is reused as it is.
CREATE_ALERT_DESCRIPTION = (
    "STEP 1 OF 2: PROPOSE a rate alert ('tell me when EUR/USD goes above 1.20'). This does NOT create "
    "anything. It returns an action_id and a summary. Show the summary to the user and ask them to confirm. "
    "Only after the user clearly says yes, call confirm_alert with that action_id. The proposal expires after "
    "30 minutes. Call it only when the user asked for an alert; take the threshold from what the user said, "
    "never invent one. Not read-only, but it changes no data."
)
CONFIRM_ALERT_DESCRIPTION = (
    "STEP 2 OF 2, A WRITE: creates the alert proposed by create_alert. Call it ONLY after the user has "
    "explicitly confirmed the exact alert in this conversation; never on your own. Safe to repeat: the "
    "same action_id always gives the same alert, never a second one. The user is then asked directly (a yes/no "
    "question shown by their app, which you cannot answer); if they decline, no alert is created and you must "
    "not try again. Returns the created alert."
)
CONFIRM_ALERT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "action_id": {"type": "string", "format": "uuid", "description": "The action_id returned by create_alert."},
    },
    "required": ["action_id"],
    "additionalProperties": False,
}

READ_ONLY = types.ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)


def _tool(name: str, description: str, schema: dict[str, Any], annotations: types.ToolAnnotations) -> types.Tool:
    schema = copy.deepcopy(schema)
    schema["additionalProperties"] = False  # unknown arguments are an error, not silently ignored
    return types.Tool(name=name, description=description, input_schema=schema, annotations=annotations)


def build_tools() -> list[types.Tool]:
    """The MCP tool list: the analyst's six tools (create_alert re-worded) plus confirm_alert."""
    tools = []
    for d in TOOL_DEFINITIONS:
        if d["name"] == "create_alert":
            tools.append(_tool("create_alert", CREATE_ALERT_DESCRIPTION, d["input_schema"],
                               types.ToolAnnotations(read_only_hint=False, destructive_hint=False,
                                                     idempotent_hint=False, open_world_hint=False)))
        else:
            tools.append(_tool(d["name"], d["description"], d["input_schema"], READ_ONLY))
    tools.append(_tool("confirm_alert", CONFIRM_ALERT_DESCRIPTION, CONFIRM_ALERT_SCHEMA,
                       types.ToolAnnotations(read_only_hint=False, destructive_hint=False,
                                             idempotent_hint=True, open_world_hint=False)))
    return tools


class PendingStore:
    """Proposed alerts waiting for confirm_alert. Lives in this server process only: a restart forgets
    them (the client then just proposes again). Entries expire, and the number is capped."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._items: dict[str, tuple[float, PendingAction, str | None]] = {}  # id -> (created, action, result text)

    def add(self, action: PendingAction) -> bool:
        self._expire()
        if len(self._items) >= MAX_PENDING:
            return False
        self._items[action.id] = (self._clock(), action, None)
        return True

    def get(self, action_id: str) -> tuple[PendingAction, str | None] | None:
        self._expire()
        found = self._items.get(action_id)
        return None if found is None else (found[1], found[2])

    def discard(self, action_id: str) -> None:
        self._items.pop(action_id, None)

    def remember_result(self, action_id: str, text: str) -> None:
        created, action, _ = self._items[action_id]
        self._items[action_id] = (created, action, text)

    def _expire(self) -> None:
        now = self._clock()
        self._items = {k: v for k, v in self._items.items() if now - v[0] <= PENDING_TTL_SECONDS}


def _text(result: ToolResult) -> str:
    """What the model reads: the request that was made (so it can cite it), then the result."""
    return f"{result.source}\n{result.content}" if result.source else result.content


def _reply(text: str, is_error: bool = False) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(type="text", text=text)], is_error=is_error)


def _summary(action: PendingAction) -> str:
    a = action.input
    return f"{a['base']}/{a['quote']} {a['condition']} {a['threshold']}" + (f' (note: "{a["note"]}")' if a.get("note") else "")


# The question shown to the human: no fields, just Accept / Decline.
CONFIRM_FORM: Any = {"type": "object", "properties": {}}
ELICITATION = types.ClientCapabilities(elicitation=types.ElicitationCapability())
MODERN_PROTOCOL = "2026-07-28"  # from this version a server cannot ask mid-call; it returns "input required" and the client retries


def _outcome(reply: types.CallToolResult | types.InputRequiredResult) -> str:
    if isinstance(reply, types.InputRequiredResult):
        return "input_required"  # the question was handed to the client; the call will come again with the answer
    return "tool_error" if reply.is_error else "ok"


def _validation_message(name: str, errors: list[jsonschema.ValidationError]) -> str:
    lines = []
    for e in errors[:5]:
        where = ".".join(str(p) for p in e.absolute_path) or "(arguments)"
        lines.append(f"{where}: {e.message}")
    return f"Invalid arguments for {name}. " + " ".join(lines) + " Fix the arguments and call it again."


class FxMcpServer:
    """The server's brain: it knows the tools, validates input, runs tools, and holds pending alerts."""

    def __init__(self, toolbox: ToolBox, pending: PendingStore | None = None, require_human: bool = True) -> None:
        self._toolbox = toolbox
        self._pending = pending or PendingStore()
        self._require_human = require_human
        self._tools = {t.name: t for t in build_tools()}
        self._validators = {n: jsonschema.Draft202012Validator(t.input_schema, format_checker=jsonschema.FormatChecker())
                            for n, t in self._tools.items()}

    # -- the two MCP handlers
    async def list_tools(self, ctx: Any, params: Any) -> types.ListToolsResult:
        return types.ListToolsResult(tools=list(self._tools.values()))

    async def call_tool(self, ctx: Any, params: types.CallToolRequestParams) -> types.CallToolResult | types.InputRequiredResult:
        tel = telemetry.current()
        name = params.name
        if name not in self._tools:
            tel.mcp_tool_call("unknown", "unknown")  # never the client's own string: it could be anything
            return _reply(f"Unknown tool '{name}'. Available tools: {', '.join(self._tools)}.", is_error=True)
        with tel.span("mcp.tool", tool=name) as span:
            reply, outcome, seconds = await self._dispatch(ctx, params)
            span.set_attribute("outcome", outcome)
        tel.mcp_tool_call(name, outcome, seconds)
        return reply

    async def _dispatch(
        self, ctx: Any, params: types.CallToolRequestParams,
    ) -> tuple[types.CallToolResult | types.InputRequiredResult, str, float | None]:
        """Returns (the reply, its outcome for telemetry, seconds the tool itself took or None)."""
        name, args = params.name, params.arguments or {}
        errors = sorted(self._validators[name].iter_errors(args), key=lambda e: list(e.absolute_path))
        if errors:  # nothing is sent to the API for a bad call
            return _reply(_validation_message(name, errors), is_error=True), "invalid", None
        if name == "confirm_alert":
            refusal = await self._ask_the_human(ctx, params, args["action_id"])
            if refusal is not None:  # unknown id, no answer, or the user said no: nothing is created
                return refusal, _outcome(refusal), None
        # The tools are synchronous (they use httpx), so run them in a worker thread: the server stays responsive.
        started = time.monotonic()
        result = await anyio.to_thread.run_sync(self._run, name, args)
        return result, _outcome(result), time.monotonic() - started

    # -- the human gate for confirm_alert
    async def _ask_the_human(
        self, ctx: Any, params: types.CallToolRequestParams, action_id: str,
    ) -> types.CallToolResult | types.InputRequiredResult | None:
        """None = go ahead and create the alert. Anything else is the reply to send instead.
        Fails closed: if the question cannot be asked or answered, the alert is not created.

        Two ways to ask, depending on the protocol version the client speaks:
          * older: send the question to the client and wait for the answer, inside this call;
          * 2026-07-28 and newer: reply "input required" with the question; the client shows it and
            calls confirm_alert again with the answer attached."""
        found = self._pending.get(action_id)
        if found is None or found[1] is not None:
            return None  # unknown (the normal path explains it) or already created (no second question)
        if not self._require_human:
            return None
        session = ctx.session
        if not session.check_client_capability(ELICITATION):
            telemetry.current().mcp_alert("refused_no_client")
            return _reply(
                "This client cannot show fx-explorer's yes/no question, so the alert was NOT created (no alert is "
                "ever created without the user's own answer). Tell the user. They can create the alert in the web "
                "app (Alerts page), or set MCP_REQUIRE_HUMAN_CONFIRMATION=0 for the server if they accept that "
                "their client's tool-approval prompt is then the only guard.", True)
        action = found[0]
        question = f"fx-explorer wants to create this rate alert: {_summary(action)}. Create it?"
        if is_version_at_least(ctx.protocol_version, MODERN_PROTOCOL):
            key = f"confirm_alert:{action_id}"  # an answer counts only for this very alert
            answer = (params.input_responses or {}).get(key)
            if not isinstance(answer, types.ElicitResult):
                return types.InputRequiredResult(input_requests={key: types.ElicitRequest(
                    params=types.ElicitRequestFormParams(message=question, requested_schema=CONFIRM_FORM))})
        else:
            try:
                answer = await session.elicit_form(question, CONFIRM_FORM)
            except Exception:  # the client failed or went away: treat as "no"
                logger.warning("the confirmation question failed", exc_info=True)
                telemetry.current().mcp_alert("question_failed")
                return _reply("The user could not be asked, so the alert was NOT created. Tell the user; "
                              "you may propose it again later if they ask.", True)
        if answer.action == "accept":
            return None
        self._pending.discard(action_id)  # a "no" is final: the same proposal cannot be confirmed later
        telemetry.current().mcp_alert("declined" if answer.action == "decline" else "dismissed")
        what = "declined" if answer.action == "decline" else "dismissed the question for"
        return _reply(f"The user {what} this alert. It was NOT created. Do not propose it again unless the "
                      "user asks you to.", True)

    # -- running a tool
    def _run(self, name: str, args: dict[str, Any]) -> types.CallToolResult:
        try:
            if name == "create_alert":
                return self._create_alert(args)
            if name == "confirm_alert":
                return self._confirm_alert(args["action_id"])
            result = self._toolbox.run(name, args)
        except Exception:  # a bug must not kill the server; the client gets a clear, safe message
            logger.exception("tool %s failed", name)
            return _reply(f"The tool '{name}' failed unexpectedly. Try again; if it keeps failing, check the server log.", True)
        text = _text(result)
        if result.is_error and "could not reach the API" in result.content:
            text += f" fx-explorer's API is not running. Start it with: uv run uvicorn fx_explorer.api.app:app (it should listen at {get_settings().agent_api_base_url})."
        return _reply(text, result.is_error)

    def _create_alert(self, args: dict[str, Any]) -> types.CallToolResult:
        result = self._toolbox.run("create_alert", args)  # validates like the contract, and builds a PendingAction. No HTTP.
        if result.is_error or result.pending_action is None:
            return _reply(result.content, True)
        action = result.pending_action
        if not self._pending.add(action):
            return _reply(f"Too many proposals are waiting ({MAX_PENDING}). Confirm the ones the user wants, or wait for them to expire.", True)
        telemetry.current().mcp_alert("proposed")
        return _reply(json.dumps({
            "status": "proposed_not_created",
            "action_id": action.id,
            "summary": _summary(action),
            "next_step": "Show this summary to the user. Only if they clearly say yes, call confirm_alert with this action_id "
                         "(the user will then be asked directly as well). No alert exists yet. The proposal expires in 30 minutes.",
        }))

    def _confirm_alert(self, action_id: str) -> types.CallToolResult:
        found = self._pending.get(action_id)
        if found is None:
            return _reply("No pending alert with that action_id: it is unknown, it expired (30 minutes), or the server was "
                          "restarted. Call create_alert again to make a new proposal.", True)
        action, done_text = found
        if done_text is not None:  # confirming twice: the same alert, never a second one
            return _reply(done_text + "\n(This alert was already created; nothing new was made.)")
        result = self._toolbox.confirm(action)  # POST /v1/alerts with Idempotency-Key = action id
        if result.is_error:
            telemetry.current().mcp_alert("create_failed")
            return _reply(result.content + " The alert was NOT created; the proposal is still pending, so you can try again.", True)
        telemetry.current().mcp_alert("confirmed")
        text = f"{result.source}\n{result.content}"
        self._pending.remember_result(action_id, text)
        return _reply(text)


def build_server(toolbox: ToolBox, pending: PendingStore | None = None, require_human_confirmation: bool = True) -> Server:
    brain = FxMcpServer(toolbox, pending, require_human_confirmation)
    return Server(
        "fx-explorer",
        version="1.0.0",
        title="fx-explorer",
        instructions=INSTRUCTIONS,
        on_list_tools=brain.list_tools,
        on_call_tool=brain.call_tool,
    )


async def serve() -> None:
    settings = get_settings()
    toolbox = ToolBox(settings.agent_api_base_url, settings.http_timeout_seconds)
    server = build_server(toolbox, require_human_confirmation=settings.mcp_require_human_confirmation)
    logger.info("fx-explorer MCP server ready (API at %s, asks the user before creating alerts: %s)",
                settings.agent_api_base_url, settings.mcp_require_human_confirmation)
    try:
        async with stdio_server() as (read_stream, write_stream):
            await server.run(read_stream, write_stream, server.create_initialization_options())
    finally:
        toolbox.close()


def main() -> None:
    # stdout is the protocol: send every log line to stderr.
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(levelname)s %(name)s: %(message)s")
    telemetry.setup_from_settings("fx-explorer-mcp", get_settings())  # no-op unless OTEL_ENABLED=1
    try:
        anyio.run(serve)
    finally:
        telemetry.shutdown()  # send what is still waiting when the client closes us


if __name__ == "__main__":
    main()
