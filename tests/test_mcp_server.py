"""The MCP server, tested in memory with the SDK's own Client (and once over real stdio).
The API it calls is faked with httpx.MockTransport: no network, no database."""

import json
import sys
import uuid

import anyio
import httpx
import pytest
from mcp import Client, StdioServerParameters

from fx_explorer.agent.tools import TOOL_DEFINITIONS, ToolBox
from fx_explorer.mcp_server import (
    MAX_PENDING, PENDING_TTL_SECONDS, PendingStore, build_server, build_tools,
)

PAIR = {
    "base": "EUR", "quote": "NGN", "window": "3y", "window_start": "2023-11-27", "series_interval": "week",
    "first_available_date": "2016-01-01", "data_points": 1094, "latest": {"rate_date": "2026-11-25", "rate": "1516.74"},
    "previous": {"rate_date": "2026-11-24", "rate": "1524.27"}, "change_abs": "-7.53", "change_pct": "-0.4940",
    "stats": {"min": "886.61", "max": "1852.8", "avg": "1611.98"},
    "trend": {"period_start": "2023-11-27", "period_end": "2026-11-25", "change_abs": "612.65", "change_pct": "67.7643",
              "annualized_change_pct": "18.8556", "volatility_annualized_pct": "21.7983", "biggest_rise": None,
              "biggest_fall": None, "moving_average_30": "1", "moving_average_200": "1"},
    "series": [{"date": "2023-12-03", "rate": "910.29"}],
}
ALERT = {"id": "7f0c1d6e-0000-4000-8000-000000000001", "base": "EUR", "quote": "USD", "condition": "above",
         "threshold": "1.20", "note": None, "created_at": "2026-12-04T08:00:00Z", "current_rate": "1.0948", "triggered": False}
PAGE = {"limit": 30, "next_cursor": None}
CREATE = {"base": "EUR", "quote": "USD", "condition": "above", "threshold": "1.20"}


class FakeApi:
    """Records every request our API would have received, and answers from a small table."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.post_status = 201

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if request.method == "POST" and path == "/v1/alerts":
            if self.post_status != 201:
                body = {"type": "/problems/x", "title": "t", "status": self.post_status, "detail": "No rates are stored for EUR/USD."}
                return httpx.Response(self.post_status, json=body, headers={"content-type": "application/problem+json"})
            return httpx.Response(201, json=ALERT)
        if path == "/v1/pairs/EUR/NGN":
            return httpx.Response(200, json=PAIR)
        if path == "/v1/rates":
            return httpx.Response(200, json={"data": [{"rate_date": "2025-03-14", "base": "EUR", "quote": "USD", "rate": "1.0858", "updated_at": "x"}], "page": PAGE})
        if path == "/v1/movers":
            return httpx.Response(200, json={"base": "EUR", "data": []})
        if path == "/v1/currencies":
            return httpx.Response(200, json={"data": [], "page": PAGE})
        if path == "/v1/alerts":
            return httpx.Response(200, json={"data": [ALERT], "page": PAGE})
        return httpx.Response(404, json={"type": "/problems/not-found", "title": "Resource not found", "status": 404,
                                         "detail": f"No rates stored for {path}.", "instance": path},
                              headers={"content-type": "application/problem+json"})


def session(fn, api=None, pending=None):
    """Run `fn(client, api)` against a fresh in-memory server."""
    api = api or FakeApi()
    toolbox = ToolBox("http://api.test", client=httpx.Client(base_url="http://api.test", transport=httpx.MockTransport(api)))
    server = build_server(toolbox, pending)

    async def main():
        async with Client(server) as client:
            return await fn(client, api)

    return anyio.run(main)


def call(name, args, api=None, pending=None):
    async def fn(client, api):
        return await client.call_tool(name, args)

    return session(fn, api, pending)


def text(result) -> str:
    return result.content[0].text


# ------------------------------------------------------------------ listing


def test_the_server_lists_the_analysts_tools_plus_confirm_alert():
    async def fn(client, api):
        return (await client.list_tools()).tools

    tools = {t.name: t for t in session(fn)}
    assert set(tools) == {"get_pair_trend", "list_rates", "get_movers", "list_currencies", "list_alerts", "create_alert", "confirm_alert"}
    for t in tools.values():
        assert len(t.description) > 80, t.name                          # written for a model: when, what, limits
        assert t.input_schema["additionalProperties"] is False


def test_server_instructions_are_sent_to_the_client():
    async def fn(client, api):
        return client.instructions

    instructions = session(fn)
    assert "EUR" in instructions and "TWO steps" in instructions and "don't predict" in instructions


def test_reads_are_marked_read_only_and_writes_are_not():
    tools = {t.name: t for t in build_tools()}
    for name in ("get_pair_trend", "list_rates", "get_movers", "list_currencies", "list_alerts"):
        assert tools[name].annotations.read_only_hint is True
    for name in ("create_alert", "confirm_alert"):
        assert tools[name].annotations.read_only_hint is False and tools[name].annotations.destructive_hint is False
    assert tools["confirm_alert"].annotations.idempotent_hint is True
    assert "STEP 2 OF 2" in tools["confirm_alert"].description and "explicitly confirmed" in tools["confirm_alert"].description
    assert "does NOT create" in tools["create_alert"].description


def test_the_advertised_schemas_are_the_analysts_contract_checked_ones():
    """Reuse, not a copy: the same properties, required fields, enums and patterns as agent/tools.py."""
    ours = {t.name: t for t in build_tools()}
    for d in TOOL_DEFINITIONS:
        schema = ours[d["name"]].input_schema
        assert schema["properties"] == d["input_schema"]["properties"] and schema["required"] == d["input_schema"]["required"]
    assert ours["confirm_alert"].input_schema["required"] == ["action_id"]


# ------------------------------------------------------------------ the read tools: happy paths


@pytest.mark.parametrize(
    ("tool", "args", "path", "params", "source"),
    [
        ("get_pair_trend", {"base": "EUR", "quote": "NGN", "window": "3y"}, "/v1/pairs/EUR/NGN", {"window": "3y"}, "GET /v1/pairs/EUR/NGN?window=3y"),
        ("list_rates", {"base": "EUR", "quotes": ["USD"], "from": "2025-03-14", "to": "2025-03-14"}, "/v1/rates",
         {"base": "EUR", "quotes": "USD", "from": "2025-03-14", "to": "2025-03-14", "limit": "30"}, "GET /v1/rates?base=EUR&quotes=USD&from=2025-03-14&to=2025-03-14&limit=30"),
        ("get_movers", {"base": "EUR", "limit": 3}, "/v1/movers", {"base": "EUR", "limit": "3"}, "GET /v1/movers?base=EUR&limit=3"),
        ("list_currencies", {"q": "naira", "has_rates": True}, "/v1/currencies", {"q": "naira", "has_rates": "true"}, "GET /v1/currencies?q=naira&has_rates=true"),
        ("list_alerts", {"status": "waiting"}, "/v1/alerts", {"status": "waiting"}, "GET /v1/alerts?status=waiting"),
    ],
)
def test_each_read_tool_calls_the_api_and_returns_compact_text_with_its_source(tool, args, path, params, source):
    api = FakeApi()
    result = call(tool, args, api)
    assert result.is_error is False
    request = api.requests[0]
    assert request.method == "GET" and request.url.path == path and dict(request.url.params) == params
    first, _, body = text(result).partition("\n")
    assert first == source                                               # so the calling model can cite it
    json.loads(body)                                                     # the rest is compact JSON


def test_a_trend_result_is_trimmed_for_the_calling_model():
    body = json.loads(text(call("get_pair_trend", {"base": "EUR", "quote": "NGN", "window": "3y"})).split("\n", 1)[1])
    assert body["trend"]["change_pct"] == "67.7643" and "series" not in body and body["latest_day_change_pct"] == "-0.4940"


# ------------------------------------------------------------------ the read tools: error paths


def test_an_api_error_becomes_a_tool_error_with_the_problem_text():
    result = call("get_pair_trend", {"base": "EUR", "quote": "XYZ"})
    assert result.is_error is True and "Error 404" in text(result) and "No rates stored" in text(result)


def test_an_unreachable_api_says_how_to_start_it():
    def down(request):
        raise httpx.ConnectError("refused")

    toolbox = ToolBox("http://api.test", client=httpx.Client(base_url="http://api.test", transport=httpx.MockTransport(down)))
    server = build_server(toolbox)

    async def main():
        async with Client(server) as client:
            return await client.call_tool("get_movers", {})

    result = anyio.run(main)
    assert result.is_error is True and "could not reach the API" in text(result) and "uv run uvicorn" in text(result)


@pytest.mark.parametrize(
    ("tool", "args", "message"),
    [
        ("get_pair_trend", {"base": "eur", "quote": "NGN"}, "base"),                         # pattern: capitals only
        ("get_pair_trend", {"base": "EUR", "quote": "NGN", "window": "10y"}, "window"),       # not in the enum
        ("get_pair_trend", {"base": "EUR"}, "'quote' is a required property"),
        ("list_rates", {"limit": 9999}, "limit"),                                            # above the maximum
        ("list_rates", {"from": "yesterday"}, "from"),                                       # not a date
        ("get_movers", {"direction": "sideways"}, "direction"),
        ("list_alerts", {"status": "done"}, "status"),
        ("list_currencies", {"has_rates": "yes"}, "has_rates"),                              # not a boolean
        ("get_movers", {"colour": "red"}, "Additional properties"),                          # unknown argument
        ("confirm_alert", {}, "'action_id' is a required property"),
        ("confirm_alert", {"action_id": "not-a-uuid"}, "action_id"),
    ],
)
def test_bad_arguments_are_a_clear_tool_error_and_nothing_reaches_the_api(tool, args, message):
    api = FakeApi()
    result = call(tool, args, api)
    assert result.is_error is True and message in text(result) and "Fix the arguments" in text(result)
    assert api.requests == []


def test_an_unknown_tool_is_a_helpful_tool_error():
    result = call("delete_everything", {})
    assert result.is_error is True and "Unknown tool" in text(result) and "get_pair_trend" in text(result)


# ------------------------------------------------------------------ the two-step alert


def test_create_alert_only_proposes():
    api = FakeApi()
    result = call("create_alert", {**CREATE, "note": "trip"}, api)
    body = json.loads(text(result))
    assert result.is_error is False and body["status"] == "proposed_not_created"
    assert body["summary"] == 'EUR/USD above 1.20 (note: "trip")' and uuid.UUID(body["action_id"])
    assert "No alert exists yet" in body["next_step"] and "confirm_alert" in body["next_step"]
    assert api.requests == []                                            # nothing was sent to the API


def test_confirm_alert_creates_it_with_the_action_id_as_idempotency_key():
    async def fn(client, api):
        proposal = json.loads(text(await client.call_tool("create_alert", CREATE)))
        confirmed = await client.call_tool("confirm_alert", {"action_id": proposal["action_id"]})
        return proposal, confirmed, api

    proposal, confirmed, api = session(fn)
    assert confirmed.is_error is False
    [post] = api.requests
    assert post.method == "POST" and post.url.path == "/v1/alerts"
    assert post.headers["Idempotency-Key"] == proposal["action_id"]
    assert json.loads(post.content) == {**CREATE, "note": None}
    first, _, body = text(confirmed).partition("\n")
    assert first == "POST /v1/alerts" and json.loads(body)["id"] == ALERT["id"]


def test_confirming_twice_returns_the_same_alert_and_sends_one_request():
    async def fn(client, api):
        action_id = json.loads(text(await client.call_tool("create_alert", CREATE)))["action_id"]
        one = await client.call_tool("confirm_alert", {"action_id": action_id})
        two = await client.call_tool("confirm_alert", {"action_id": action_id})
        return one, two, api

    one, two, api = session(fn)
    assert two.is_error is False and "already created" in text(two) and ALERT["id"] in text(two)
    assert len([r for r in api.requests if r.method == "POST"]) == 1


def test_an_unknown_action_id_cannot_create_anything():
    api = FakeApi()
    result = call("confirm_alert", {"action_id": str(uuid.uuid4())}, api)
    assert result.is_error is True and "No pending alert" in text(result) and "create_alert again" in text(result)
    assert api.requests == []


def test_a_failed_confirm_leaves_the_proposal_pending_so_it_can_be_retried():
    async def fn(client, api):
        action_id = json.loads(text(await client.call_tool("create_alert", CREATE)))["action_id"]
        api.post_status = 422
        failed = await client.call_tool("confirm_alert", {"action_id": action_id})
        api.post_status = 201
        retried = await client.call_tool("confirm_alert", {"action_id": action_id})
        return failed, retried, api

    failed, retried, api = session(fn)
    assert failed.is_error is True and "NOT created" in text(failed) and "No rates are stored" in text(failed)
    assert retried.is_error is False and ALERT["id"] in text(retried)
    keys = {r.headers["Idempotency-Key"] for r in api.requests if r.method == "POST"}
    assert len(keys) == 1                                                # the same key on the retry


def test_an_invalid_proposal_is_refused_before_anything_is_stored():
    result = call("create_alert", {**CREATE, "quote": "EUR"})
    assert result.is_error is True and "different from base" in text(result)


def test_proposals_expire():
    now = [0.0]
    pending = PendingStore(clock=lambda: now[0])

    async def fn(client, api):
        action_id = json.loads(text(await client.call_tool("create_alert", CREATE)))["action_id"]
        now[0] = PENDING_TTL_SECONDS + 1
        return await client.call_tool("confirm_alert", {"action_id": action_id})

    result = session(fn, pending=pending)
    assert result.is_error is True and "expired" in text(result)


def test_the_number_of_waiting_proposals_is_capped():
    async def fn(client, api):
        results = [await client.call_tool("create_alert", CREATE) for _ in range(MAX_PENDING + 1)]
        return results

    results = session(fn)
    assert all(not r.is_error for r in results[:MAX_PENDING]) and results[-1].is_error is True
    assert "Too many proposals" in text(results[-1])


def test_pending_alerts_do_not_survive_a_new_server():
    pending_a = PendingStore()
    proposal = json.loads(text(call("create_alert", CREATE, pending=pending_a)))
    result = call("confirm_alert", {"action_id": proposal["action_id"]}, pending=PendingStore())    # a fresh process
    assert result.is_error is True and "No pending alert" in text(result)


# ------------------------------------------------------------------ over real stdio


def test_the_real_server_speaks_mcp_over_stdio_and_keeps_stdout_clean():
    """Starts `python -m fx_explorer.mcp_server` as a subprocess, like Claude would. If anything
    printed to stdout, the protocol would break and this would fail."""
    params = StdioServerParameters(command=sys.executable, args=["-m", "fx_explorer.mcp_server"])

    async def main():
        async with Client(params) as client:
            tools = (await client.list_tools()).tools
            unknown = await client.call_tool("confirm_alert", {"action_id": str(uuid.uuid4())})
            return [t.name for t in tools], unknown

    names, unknown = anyio.run(main)
    assert "get_pair_trend" in names and "confirm_alert" in names and len(names) == 7
    assert unknown.is_error is True and "No pending alert" in text(unknown)
