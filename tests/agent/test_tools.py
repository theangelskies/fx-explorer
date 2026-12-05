"""Tool executor tests. respx fakes the API: nothing here touches the network or the database."""

import json

import httpx
import pytest
import respx

from fx_explorer.agent.tools import (
    API_ERROR, BAD_RESPONSE, INVALID_ARGUMENTS, MAX_ROWS_TO_MODEL, TIMEOUT, UNKNOWN_TOOL, UNREACHABLE, ToolBox,
)

API = "http://api.test"


@pytest.fixture
def api():
    with respx.mock(base_url=API, assert_all_called=False) as router:
        yield router


@pytest.fixture
def tools():
    box = ToolBox(API, timeout_seconds=1)
    yield box
    box.close()


def last_request(route) -> httpx.Request:
    return route.calls.last.request


def problem(status: int, title: str, detail: str, errors=None) -> httpx.Response:
    body = {"type": "/problems/x", "title": title, "status": status, "detail": detail, "instance": "/x"}
    if errors:
        body["errors"] = errors
    return httpx.Response(status, json=body, headers={"content-type": "application/problem+json"})


PAIR = {
    "base": "EUR", "quote": "NGN", "window": "3y", "window_start": "2023-11-27",
    "series_interval": "week", "first_available_date": "2016-01-01", "data_points": 1094,
    "latest": {"rate_date": "2026-11-25", "rate": "1516.74"},
    "previous": {"rate_date": "2026-11-24", "rate": "1524.27"},
    "change_abs": "-7.53", "change_pct": "-0.4940",
    "stats": {"min": "886.61", "max": "1852.8", "avg": "1611.98"},
    "trend": {
        "period_start": "2023-11-27", "period_end": "2026-11-25", "change_abs": "612.65",
        "change_pct": "67.7643", "annualized_change_pct": "18.8556",
        "volatility_annualized_pct": "21.7983", "biggest_rise": {"date": "2024-02-01", "change_pct": "24.7856"},
        "biggest_fall": {"date": "2024-05-22", "change_pct": "-5.4314"},
        "moving_average_30": "1506.95", "moving_average_200": "1549.07",
    },
    "series": [{"date": f"2024-{1 + n // 28:02d}-{1 + n % 28:02d}", "rate": str(900 + n)} for n in range(100)],
}


# ------------------------------------------------------------------ request URLs and params


def test_get_pair_trend_request(api, tools):
    route = api.get("/v1/pairs/EUR/NGN").respond(200, json=PAIR)
    result = tools.run("get_pair_trend", {"base": "EUR", "quote": "NGN", "window": "3y"})
    assert dict(last_request(route).url.params) == {"window": "3y"}
    assert result.source == "GET /v1/pairs/EUR/NGN?window=3y"
    assert result.status == 200 and not result.is_error


def test_get_pair_trend_without_window_sends_no_window(api, tools):
    route = api.get("/v1/pairs/EUR/USD").respond(200, json=PAIR)
    result = tools.run("get_pair_trend", {"base": "EUR", "quote": "USD"})
    assert dict(last_request(route).url.params) == {}
    assert result.source == "GET /v1/pairs/EUR/USD"


def test_list_rates_request(api, tools):
    route = api.get("/v1/rates").respond(200, json={"data": [], "page": {"limit": 5, "next_cursor": None}})
    result = tools.run(
        "list_rates",
        {"base": "EUR", "quotes": ["USD", "GBP"], "from": "2025-03-14", "to": "2025-03-14", "limit": 5},
    )
    assert dict(last_request(route).url.params) == {
        "base": "EUR", "quotes": "USD,GBP", "from": "2025-03-14", "to": "2025-03-14", "limit": "5",
    }
    assert result.source == "GET /v1/rates?base=EUR&quotes=USD,GBP&from=2025-03-14&to=2025-03-14&limit=5"


def test_list_rates_defaults_to_eur_and_30_rows(api, tools):
    route = api.get("/v1/rates").respond(200, json={"data": [], "page": {"limit": 30, "next_cursor": None}})
    tools.run("list_rates", {})
    assert dict(last_request(route).url.params) == {"base": "EUR", "limit": "30"}


# ------------------------------------------------------------------ input checks (the same as over MCP)


@pytest.mark.parametrize(
    ("tool", "args", "message"),
    [
        ("get_pair_trend", {"base": "eur", "quote": "NGN"}, "base: 'eur' does not match"),   # no silent upper-casing
        ("get_pair_trend", {"base": "EUR"}, "'quote' is a required property"),
        ("list_rates", {"quotes": "USD,GBP"}, "quotes: 'USD,GBP' is not of type 'array'"),  # no silent splitting
        ("list_rates", {"limit": "5"}, "limit: '5' is not of type 'integer'"),
        ("list_rates", {"from": "yesterday"}, "from: 'yesterday' is not a 'date'"),
        ("get_movers", {"colour": "red"}, "Additional properties are not allowed"),         # unknown argument
        ("list_currencies", {"has_rates": "yes"}, "has_rates: 'yes' is not of type 'boolean'"),
    ],
)
def test_bad_arguments_are_refused_before_any_request(api, tools, tool, args, message):
    result = tools.run(tool, args)
    assert result.is_error and result.error_kind == INVALID_ARGUMENTS
    assert message in result.content and "Fix the arguments" in result.content
    assert len(api.calls) == 0


def test_input_that_is_not_an_object_is_refused(api, tools):
    result = tools.run("get_movers", ["EUR"])
    assert result.error_kind == INVALID_ARGUMENTS and "is not of type 'object'" in result.content
    assert len(api.calls) == 0


def test_get_movers_request(api, tools):
    route = api.get("/v1/movers").respond(200, json={"base": "EUR", "data": []})
    tools.run("get_movers", {"base": "EUR", "limit": 3, "direction": "down"})
    assert dict(last_request(route).url.params) == {"base": "EUR", "limit": "3", "direction": "down"}


def test_list_currencies_request_sends_booleans_as_true_false(api, tools):
    route = api.get("/v1/currencies").respond(200, json={"data": [], "page": {"limit": 50, "next_cursor": None}})
    tools.run("list_currencies", {"q": "naira", "has_rates": True})
    assert dict(last_request(route).url.params) == {"q": "naira", "has_rates": "true"}


def test_list_alerts_request(api, tools):
    route = api.get("/v1/alerts").respond(200, json={"data": [], "page": {"limit": 50, "next_cursor": None}})
    tools.run("list_alerts", {"status": "waiting"})
    assert dict(last_request(route).url.params) == {"status": "waiting"}


# ------------------------------------------------------------------ result trimming


def test_pair_result_is_trimmed_and_renamed(api, tools):
    api.get("/v1/pairs/EUR/NGN").respond(200, json=PAIR)
    out = json.loads(tools.run("get_pair_trend", {"base": "EUR", "quote": "NGN", "window": "3y"}).content)
    assert len(out["series_sample"]) <= 12
    assert out["series_sample"][0] == PAIR["series"][0]
    assert out["series_sample"][-1] == PAIR["series"][-1]
    assert "series" not in out and "series_interval" not in out
    assert out["trend"]["change_pct"] == "67.7643"            # passed through untouched
    assert out["latest_day_change_pct"] == "-0.4940"          # renamed: not the window change
    assert "change_pct" not in out
    assert "data_note" not in out


def test_pair_result_warns_when_data_starts_after_the_window(api, tools):
    late = {**PAIR, "trend": {**PAIR["trend"], "period_start": "2024-06-01"}}
    api.get("/v1/pairs/EUR/NGN").respond(200, json=late)
    out = json.loads(tools.run("get_pair_trend", {"base": "EUR", "quote": "NGN", "window": "3y"}).content)
    assert "2024-06-01" in out["data_note"]


def test_pair_with_a_short_series_is_not_resampled(api, tools):
    short = {**PAIR, "series": PAIR["series"][:5]}
    api.get("/v1/pairs/EUR/NGN").respond(200, json=short)
    out = json.loads(tools.run("get_pair_trend", {"base": "EUR", "quote": "NGN"}).content)
    assert out["series_sample"] == short["series"]


def rate_rows(n):
    return [
        {"rate_date": "2025-03-14", "base": "EUR", "quote": "USD", "rate": "1.0858", "updated_at": "2026-11-26T00:00:00Z"}
    ] * n


def test_rates_result_keeps_only_useful_fields(api, tools):
    api.get("/v1/rates").respond(200, json={"data": rate_rows(1), "page": {"limit": 30, "next_cursor": None}})
    out = json.loads(tools.run("list_rates", {"from": "2025-03-14", "to": "2025-03-14"}).content)
    assert out == {
        "base": "EUR", "count": 1, "more_results_exist": False,
        "rates": [{"date": "2025-03-14", "quote": "USD", "rate": "1.0858"}],
    }


def test_rates_result_is_cut_when_very_long(api, tools):
    api.get("/v1/rates").respond(200, json={"data": rate_rows(150), "page": {"limit": 200, "next_cursor": "abc"}})
    out = json.loads(tools.run("list_rates", {"limit": 200}).content)
    assert len(out["rates"]) == MAX_ROWS_TO_MODEL
    assert "truncated" in out and out["more_results_exist"] is True


def test_empty_rates_say_so(api, tools):
    api.get("/v1/rates").respond(200, json={"data": [], "page": {"limit": 30, "next_cursor": None}})
    out = json.loads(tools.run("list_rates", {"from": "2010-06-01", "to": "2010-06-01"}).content)
    assert out["rates"] == [] and "No stored rates" in out["note"]


def test_movers_result(api, tools):
    api.get("/v1/movers").respond(200, json={"base": "EUR", "data": [{
        "quote": "NGN", "rate_date": "2026-11-25", "rate": "1516.74", "previous_rate_date": "2026-11-24",
        "previous_rate": "1524.27", "change_abs": "-7.53", "change_pct": "-0.4940"}]})
    out = json.loads(tools.run("get_movers", {}).content)
    assert out["movers"] == [{"quote": "NGN", "date": "2026-11-25", "rate": "1516.74",
                              "previous_date": "2026-11-24", "previous_rate": "1524.27", "change_pct": "-0.4940"}]


def test_currencies_result_shows_whether_rates_are_stored(api, tools):
    api.get("/v1/currencies").respond(200, json={"data": [{
        "iso_code": "SEK", "name": "Swedish Krona", "type": "currency", "iso_numeric": "752", "symbol": "kr",
        "start_date": "1949-12-21", "end_date": None, "rates_count": 0, "latest_rate_date": None}],
        "page": {"limit": 50, "next_cursor": None}})
    out = json.loads(tools.run("list_currencies", {"q": "krona"}).content)
    assert out["currencies"] == [{"code": "SEK", "name": "Swedish Krona", "type": "currency",
                                  "rates_count": 0, "latest_rate_date": None}]


def test_alerts_result(api, tools):
    api.get("/v1/alerts").respond(200, json={"data": [{
        "id": "7f0c1d6e-0000-4000-8000-000000000001", "base": "EUR", "quote": "USD", "condition": "above",
        "threshold": "1.2", "note": None, "created_at": "2026-11-26T08:00:00Z", "current_rate": "1.0948",
        "triggered": False}], "page": {"limit": 50, "next_cursor": None}})
    out = json.loads(tools.run("list_alerts", {}).content)
    assert out["alerts"][0]["pair"] == "EUR/USD" and out["alerts"][0]["triggered"] is False


# ------------------------------------------------------------------ errors become readable results


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (problem(404, "Resource not found", "No rates stored for EUR/XYZ."), "Error 404: No rates stored for EUR/XYZ."),
        (problem(400, "Invalid query", "1 parameter is invalid.", [{"field": "from", "message": "Must be a valid date."}]),
         "Error 400: 1 parameter is invalid. from: Must be a valid date."),
        (problem(422, "Invalid body", "2 fields are invalid.", [{"field": "a", "message": "x"}, {"field": "b", "message": "y"}]),
         "Error 422: 2 fields are invalid. a: x b: y"),
        (problem(503, "Unavailable", "database down"), "Error 503: the API or its database is unavailable"),
        (httpx.Response(500, text="<html>oops</html>"), "Error 500: unexpected response from the API."),
    ],
)
def test_problem_responses_become_error_results(api, tools, response, expected):
    api.get("/v1/pairs/EUR/XYZ").mock(return_value=response)
    result = tools.run("get_pair_trend", {"base": "EUR", "quote": "XYZ"})
    assert result.is_error and result.status == response.status_code and result.error_kind == API_ERROR
    assert result.content.startswith(expected)
    assert result.source == "GET /v1/pairs/EUR/XYZ"


def test_timeout_becomes_an_error_result(api, tools):
    api.get("/v1/movers").mock(side_effect=httpx.ReadTimeout("slow"))
    result = tools.run("get_movers", {})
    assert result.is_error and "did not answer in time" in result.content and result.error_kind == TIMEOUT


def test_connection_failure_becomes_an_error_result(api, tools):
    api.get("/v1/movers").mock(side_effect=httpx.ConnectError("refused"))
    result = tools.run("get_movers", {})
    assert result.is_error and "could not reach the API" in result.content and result.error_kind == UNREACHABLE


def test_unknown_tool_is_an_error_not_an_exception(tools):
    result = tools.run("drop_database", {})
    assert "unknown tool" in result.content and result.error_kind == UNKNOWN_TOOL


@pytest.mark.parametrize(
    "body",
    [
        {"data": [{"date": "2025-03-14", "quote": "USD", "rate": "1.0858"}], "page": {"next_cursor": None}},  # field renamed
        {"rates": []},                                                                                     # wrong shape
        [1, 2, 3],                                                                                         # not an object
    ],
)
def test_an_unexpected_api_answer_is_not_blamed_on_the_arguments(api, tools, body):
    # Before: a KeyError from reading the API's answer was reported as "missing required argument
    # 'rate_date'", so the model would start changing arguments that were fine.
    api.get("/v1/rates").respond(200, json=body)
    result = tools.run("list_rates", {"from": "2025-03-14", "to": "2025-03-14"})
    assert result.is_error and result.error_kind == BAD_RESPONSE and result.status == 200
    assert "not in your arguments" in result.content and "argument '" not in result.content
    assert result.source.startswith("GET /v1/rates")


def test_an_answer_that_is_not_json_is_a_bad_response(api, tools):
    api.get("/v1/movers").respond(200, text="<html>proxy page</html>")
    result = tools.run("get_movers", {})
    assert result.is_error and result.error_kind == BAD_RESPONSE


# ------------------------------------------------------------------ create_alert never calls the API


def test_create_alert_only_creates_a_pending_action(api, tools):
    result = tools.run(
        "create_alert",
        {"base": "EUR", "quote": "USD", "condition": "above", "threshold": "1.20", "note": "trip"},
    )
    assert len(api.calls) == 0                       # not a single HTTP request
    action = result.pending_action
    assert action is not None and action.status == "pending" and action.tool == "create_alert"
    assert action.input == {"base": "EUR", "quote": "USD", "condition": "above", "threshold": "1.20", "note": "trip"}
    assert "NOT EXECUTED" in result.content and action.id in result.content
    assert result.status is None and result.source is None


def test_same_currency_alert_is_refused_like_any_other_bad_argument(api, tools):
    result = tools.run("create_alert", {"base": "EUR", "quote": "EUR", "condition": "above", "threshold": "1.2"})
    assert result.error_kind == INVALID_ARGUMENTS and result.pending_action is None
    assert result.content.startswith("Invalid arguments for create_alert. quote: must be different from base.")
    assert "Fix the arguments" in result.content and len(api.calls) == 0


def test_schema_problems_are_reported_before_the_same_currency_rule(tools):
    # Lower-case codes fail the schema first; the base != quote rule only ever sees valid codes.
    result = tools.run("create_alert", {"base": "eur", "quote": "eur", "condition": "above", "threshold": "1.2"})
    assert "base: 'eur' does not match" in result.content and "different from base" not in result.content


def test_the_proposal_keeps_the_input_as_given_with_note_filled_in(tools):
    action = tools.run("create_alert", {"base": "EUR", "quote": "USDT", "condition": "below",
                                        "threshold": "0.95"}).pending_action
    assert action.input == {"base": "EUR", "quote": "USDT", "condition": "below", "threshold": "0.95", "note": None}


def test_each_pending_action_gets_its_own_id(tools):
    args = {"base": "EUR", "quote": "USD", "condition": "above", "threshold": "1.2"}
    assert tools.run("create_alert", args).pending_action.id != tools.run("create_alert", args).pending_action.id


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"quote": "EUR"}, "different from base"),          # the one rule a schema cannot express
        ({"condition": "over"}, "condition: 'over' is not one of"),
        ({"threshold": "1,5"}, "threshold: '1,5' does not match"),
        ({"threshold": "0"}, "threshold: '0' does not match"),
        ({"threshold": "1e3"}, "threshold: '1e3' does not match"),
        ({"threshold": 1.2}, "threshold: 1.2 is not of type 'string'"),
        ({"note": "x" * 201}, "is too long"),
        ({"colour": "red"}, "Additional properties are not allowed"),
        ({"quote": ""}, "quote: '' does not match"),
        ({"base": "eur"}, "base: 'eur' does not match"),
    ],
)
def test_invalid_alerts_are_rejected_before_anything_is_proposed(api, tools, change, message):
    args = {"base": "EUR", "quote": "USD", "condition": "above", "threshold": "1.2", **change}
    result = tools.run("create_alert", args)
    assert result.is_error and result.pending_action is None and message in result.content
    assert result.error_kind == INVALID_ARGUMENTS
    assert len(api.calls) == 0


# ------------------------------------------------------------------ confirm / cancel (the only real write)

ALERT = {"id": "7f0c1d6e-0000-4000-8000-000000000001", "base": "EUR", "quote": "USD", "condition": "above",
         "threshold": "1.2", "note": None, "created_at": "2026-11-28T08:00:00Z", "current_rate": "1.0948",
         "triggered": False}


def pending(tools):
    return tools.run("create_alert", {"base": "EUR", "quote": "USD", "condition": "above", "threshold": "1.20"}).pending_action


def test_confirm_posts_with_the_action_id_as_idempotency_key(api, tools):
    route = api.post("/v1/alerts").respond(201, json=ALERT)
    action = pending(tools)
    result = tools.confirm(action)
    request = last_request(route)
    assert request.headers["Idempotency-Key"] == action.id
    assert json.loads(request.content) == {"base": "EUR", "quote": "USD", "condition": "above", "threshold": "1.20", "note": None}
    assert result.status == 201 and not result.is_error and not result.replayed
    assert json.loads(result.content)["id"] == ALERT["id"]
    assert action.status == "confirmed"


def test_confirming_twice_sends_nothing_the_second_time(api, tools):
    route = api.post("/v1/alerts").respond(201, json=ALERT)
    action = pending(tools)
    tools.confirm(action)
    again = tools.confirm(action)
    assert again.is_error and "already confirmed" in again.content
    assert route.call_count == 1


def test_a_retry_with_the_same_key_is_reported_as_a_replay(api, tools):
    api.post("/v1/alerts").respond(201, json=ALERT, headers={"Idempotent-Replayed": "true"})
    assert tools.confirm(pending(tools)).replayed is True


def test_a_network_failure_keeps_the_action_pending_so_confirm_can_be_retried(api, tools):
    route = api.post("/v1/alerts")
    route.side_effect = [httpx.ConnectError("down"), httpx.Response(201, json=ALERT)]
    action = pending(tools)
    first = tools.confirm(action)
    assert first.is_error and action.status == "pending" and "confirm again" in first.content
    assert first.error_kind == UNREACHABLE
    assert tools.confirm(action).status == 201
    keys = {c.request.headers["Idempotency-Key"] for c in route.calls}
    assert keys == {action.id}                      # same key on the retry: can never double-create


def test_api_rejection_becomes_an_error_and_nothing_is_confirmed(api, tools):
    api.post("/v1/alerts").mock(return_value=problem(422, "Invalid", "1 field is invalid.", [{"field": "quote", "message": "Unknown currency."}]))
    action = pending(tools)
    result = tools.confirm(action)
    assert result.is_error and result.status == 422 and "quote: Unknown currency." in result.content
    assert action.status == "pending"


def test_a_cancelled_action_can_never_be_confirmed(api, tools):
    route = api.post("/v1/alerts").respond(201, json=ALERT)
    action = pending(tools)
    tools.cancel(action)
    assert action.status == "cancelled"
    assert "already cancelled" in tools.confirm(action).content
    assert route.call_count == 0
