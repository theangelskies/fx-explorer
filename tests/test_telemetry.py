"""Telemetry: spans and metrics go to in-memory exporters (no collector needed).
The most important tests are the privacy ones: names and numbers only, never the user's text."""

import datetime as dt
import json

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from fx_explorer import telemetry
from fx_explorer.agent.loop import Agent
from fx_explorer.agent.model import FakeModel, ModelError, text_response, tool_response
from fx_explorer.agent.prompts import CurrencyContext
from fx_explorer.agent.tools import ToolBox
from fx_explorer.api.app import create_app
from fx_explorer.frankfurter.client import FrankfurterClient
from fx_explorer.importer import Importer
from fx_explorer.repositories.currencies import CurrencyRepository
from fx_explorer.repositories.import_runs import ImportRunRepository
from fx_explorer.repositories.rates import RateRepository

SECRET_QUESTION = "SECRET-QUESTION-how did my private salary account move 12345?"


@pytest.fixture
def otel():
    """Telemetry ON with in-memory exporters; OFF again afterwards."""
    spans, reader = InMemorySpanExporter(), InMemoryMetricReader()
    telemetry.shutdown()
    telemetry.setup("test-service", span_exporter=spans, metric_reader=reader)
    yield SimpleNamespace(spans=spans, reader=reader)
    telemetry.shutdown()


class SimpleNamespace:
    def __init__(self, **kw):
        self.__dict__.update(kw)

    def finished(self):
        return {s.name: [x for x in self.spans.get_finished_spans() if x.name == s.name] for s in self.spans.get_finished_spans()}

    def metrics(self) -> dict[str, list]:
        """metric name -> its data points"""
        out: dict[str, list] = {}
        data = self.reader.get_metrics_data()
        for rm in (data.resource_metrics if data else []):
            for sm in rm.scope_metrics:
                for m in sm.metrics:
                    out[m.name] = list(m.data.data_points)
        return out


def points(metrics, name):
    return {tuple(sorted(p.attributes.items())): p for p in metrics[name]}


def agent_with(model, api_handler=None, name="analyst"):
    handler = api_handler or (lambda r: httpx.Response(200, json={"base": "EUR", "data": []}))
    toolbox = ToolBox("http://api.test", client=httpx.Client(base_url="http://api.test", transport=httpx.MockTransport(handler)))
    currencies = CurrencyContext(toolbox)
    currencies._text, currencies._fetched_at = "  - NGN (Naira)", float("inf")
    return Agent(model, toolbox, max_steps=5, currencies=currencies, name=name)


def all_attribute_values(otel) -> list[str]:
    """Every value in every span attribute, event, status, resource and metric attribute, as text."""
    seen: list[str] = []
    for span in otel.spans.get_finished_spans():
        seen += [str(v) for v in span.attributes.values()]
        seen += [span.name, str(span.status.description or "")]
        for event in span.events:
            seen += [event.name] + [str(v) for v in (event.attributes or {}).values()]
        seen += [str(v) for v in span.resource.attributes.values()]
    for plist in otel.metrics().values():
        for p in plist:
            seen += [str(v) for v in p.attributes.values()]
    return seen


# ------------------------------------------------------------------ off by default


def test_telemetry_is_a_no_op_until_it_is_set_up():
    telemetry.shutdown()
    tel = telemetry.current()
    assert tel.enabled is False
    with tel.span("x", a=1) as span:
        span.set_attribute("b", 2)
    tel.model_call("analyst", "m", 0.1, 1, 1)
    tel.tool_call("analyst", "t", True)
    tel.agent_run_finished("analyst", "answered", 1)
    tel.import_finished("success", 1.0, 5)
    assert telemetry.instrument_fastapi(object()) is False                 # nothing to instrument


def test_setup_twice_is_harmless_and_shutdown_turns_it_off(otel):
    first = telemetry.current()
    assert first.enabled and telemetry.setup("again", span_exporter=InMemorySpanExporter()) is first
    telemetry.shutdown()
    assert telemetry.current().enabled is False


# ------------------------------------------------------------------ the agent loop


def test_an_agent_run_makes_nested_spans_and_metrics(otel):
    model = FakeModel([tool_response(("get_movers", {"base": "EUR"})), text_response("Nothing moved.")])
    model.name = "vendor/some-model"
    agent_with(model).run("How did the rates move?")

    spans = {s.name: s for s in otel.spans.get_finished_spans()}
    run, step, tool = spans["agent.run"], spans["agent.step"], spans["agent.tool"]
    assert run.attributes["agent"] == "analyst" and run.attributes["model"] == "vendor/some-model"
    assert (run.attributes["status"], run.attributes["steps"]) == ("answered", 2)
    assert run.attributes["input_tokens"] == 200 and run.attributes["output_tokens"] == 50
    steps = [s for s in otel.spans.get_finished_spans() if s.name == "agent.step"]
    assert sorted(s.attributes["step"] for s in steps) == [1, 2] and steps[0].attributes["stop_reason"] in ("tool_use", "end_turn")
    assert tool.attributes["tool"] == "get_movers" and tool.attributes["outcome"] == "ok" and tool.attributes["http_status"] == 200
    # the tree: run > step > tool
    assert tool.parent.span_id in {s.context.span_id for s in steps}
    assert all(s.parent.span_id == run.context.span_id for s in steps)

    m = otel.metrics()
    assert points(m, "fx.agent.runs")[(("agent", "analyst"), ("status", "answered"))].value == 1
    hist = points(m, "fx.agent.steps_per_run")[(("agent", "analyst"),)]
    assert (hist.count, hist.sum) == (1, 2)
    assert points(m, "fx.agent.tool_calls")[(("agent", "analyst"), ("outcome", "ok"), ("tool", "get_movers"))].value == 1
    assert "fx.agent.tool_errors" not in m
    latency = points(m, "fx.agent.model_latency")[(("agent", "analyst"), ("model", "vendor/some-model"))]
    assert latency.count == 2                                              # one per model call
    tokens = points(m, "fx.agent.tokens")
    assert tokens[(("agent", "analyst"), ("direction", "input"), ("model", "vendor/some-model"))].value == 200
    assert tokens[(("agent", "analyst"), ("direction", "output"), ("model", "vendor/some-model"))].value == 50


def test_tool_errors_are_counted(otel):
    def broken(request):
        return httpx.Response(503, json={"title": "x", "status": 503, "detail": "down"})

    model = FakeModel([tool_response(("get_movers", {})), text_response("The API is down.")])
    agent_with(model, broken).run("q")
    tool = next(s for s in otel.spans.get_finished_spans() if s.name == "agent.tool")
    assert tool.attributes["outcome"] == "error" and tool.attributes["http_status"] == 503
    m = otel.metrics()
    assert points(m, "fx.agent.tool_errors")[(("agent", "analyst"), ("tool", "get_movers"))].value == 1


def test_a_failed_model_call_is_a_run_with_status_error(otel):
    agent_with(FakeModel([ModelError("The AI model is unavailable (HTTP 429).")])).run("q")
    run = next(s for s in otel.spans.get_finished_spans() if s.name == "agent.run")
    assert run.attributes["status"] == "error"
    assert points(otel.metrics(), "fx.agent.runs")[(("agent", "analyst"), ("status", "error"))].value == 1


def test_the_steward_is_labelled_as_the_steward(otel, pool):
    from tests.steward.conftest import plant

    from fx_explorer.config import get_settings
    from fx_explorer.steward.run import run_steward

    plant(pool, problems=False)
    client = FrankfurterClient("https://api.test/v2", request_delay_seconds=0, sleep=lambda s: None,
                               transport=httpx.MockTransport(lambda r: httpx.Response(200, json=[])))
    report = ("## Summary\nok\n## Actions taken\nNone\n## Findings\n| ok | fine | x |\n## Needs human\nNothing\n## Coverage\n| q |\n")
    model = FakeModel([tool_response(("coverage_summary", {})), tool_response(("write_report", {"markdown": report}), n=1), text_response("Done.")])
    import tempfile
    from pathlib import Path

    settings = get_settings().model_copy(update={"default_base": "EUR", "default_quotes": ["USD", "GBP", "JPY"]})
    run_steward(settings, pool, client, model, report_dir=Path(tempfile.mkdtemp()), today=dt.date(2026, 4, 2))
    runs = [s for s in otel.spans.get_finished_spans() if s.name == "agent.run"]
    assert [s.attributes["agent"] for s in runs] == ["steward"]
    tools = {s.attributes["tool"] for s in otel.spans.get_finished_spans() if s.name == "agent.tool"}
    assert tools == {"coverage_summary", "write_report"}
    assert points(otel.metrics(), "fx.agent.runs")[(("agent", "steward"), ("status", "answered"))].value == 1


# ------------------------------------------------------------------ privacy


def test_no_question_tool_input_or_exception_text_reaches_telemetry(otel):
    handler = lambda r: httpx.Response(200, json={"base": "EUR", "data": [{"quote": "SECRET-RESULT-777"}]})  # noqa: E731
    model = FakeModel([
        tool_response(("list_rates", {"base": "EUR", "quotes": ["SECRETQUOTE"], "from": "2026-01-01"}), text="SECRET-MODEL-TEXT"),
        text_response("SECRET-ANSWER-999"),
    ])
    agent_with(model, handler).run(SECRET_QUESTION)
    seen = " | ".join(all_attribute_values(otel))
    for secret in ("SECRET-QUESTION", "private salary", "SECRETQUOTE", "SECRET-MODEL-TEXT", "SECRET-ANSWER", "SECRET-RESULT", "12345"):
        assert secret not in seen, secret
    assert "analyst" in seen and "list_rates" in seen                         # but the useful names ARE there


def test_a_span_records_only_the_exception_class_never_its_message(otel):
    with pytest.raises(ValueError):
        with telemetry.current().span("x") as span:
            raise ValueError("password=hunter2 sk-or-v1-abcdef")
    [span] = otel.spans.get_finished_spans()
    assert span.status.status_code.name == "ERROR" and span.status.description == "ValueError"
    assert span.events == ()                                                   # no recorded exception event
    assert "hunter2" not in " ".join(all_attribute_values(otel)) and "sk-or" not in " ".join(all_attribute_values(otel))


# ------------------------------------------------------------------ the importer


BASE = "https://api.test/v2"
CURRENCIES = [{"iso_code": c, "name": c, "type": "currency", "iso_numeric": None, "symbol": None,
               "start_date": "1999-01-04", "end_date": "2026-11-20"} for c in ("EUR", "USD", "GBP")]


@pytest.fixture
def importer(pool):
    with respx.mock(base_url=BASE, assert_all_called=False) as api:
        api.get("/currencies").mock(return_value=httpx.Response(200, json=CURRENCIES))
        client = FrankfurterClient(BASE, request_delay_seconds=0, sleep=lambda s: None)
        yield Importer(client, CurrencyRepository(pool), RateRepository(pool), ImportRunRepository(pool)), api
        client.close()


@pytest.mark.integration
def test_an_import_records_a_span_duration_and_row_counts(otel, importer):
    imp, api = importer
    api.get("/rates").mock(return_value=httpx.Response(200, json=[
        {"date": "2026-11-19", "base": "EUR", "quote": "USD", "rate": 1.1}, {"date": "2026-11-20", "base": "EUR", "quote": "USD", "rate": 1.0989},
        {"date": "2026-11-20", "base": "EUR", "quote": "GBP", "rate": -1}]))                 # one bad record: rejected
    imp.run("EUR", ["USD", "GBP"], start=dt.date(2026, 11, 19), end=dt.date(2026, 11, 20))
    imp.run("EUR", ["USD", "GBP"], start=dt.date(2026, 11, 19), end=dt.date(2026, 11, 20))   # again: nothing new
    span = next(s for s in otel.spans.get_finished_spans() if s.name == "import.run")
    assert span.attributes["base"] == "EUR" and span.attributes["quotes"] == 2 and span.attributes["status"] == "partial"
    assert (span.attributes["inserted"], span.attributes["rejected"]) == (2, 1)
    m = otel.metrics()
    rows = {dict(k)["outcome"]: p.value for k, p in points(m, "fx.import.rows").items()}
    assert rows == {"inserted": 2, "unchanged": 2, "rejected": 2}
    assert points(m, "fx.import.runs")[(("status", "partial"),)].value == 2
    assert points(m, "fx.import.duration")[(("status", "partial"),)].count == 2


@pytest.mark.integration
def test_a_failed_import_is_a_failed_run_in_telemetry(otel, importer):
    imp, api = importer
    api.get("/rates").respond(422, json={"message": "invalid currency: XXX"})
    with pytest.raises(Exception):
        imp.run("EUR", ["USD"], date=dt.date(2026, 11, 20))
    span = next(s for s in otel.spans.get_finished_spans() if s.name == "import.run")
    assert span.status.status_code.name == "ERROR" and span.status.description == "ApiError"   # the class, not the message
    assert "invalid currency" not in " ".join(all_attribute_values(otel))
    assert points(otel.metrics(), "fx.import.runs")[(("status", "failed"),)].value == 1


# ------------------------------------------------------------------ the API


@pytest.mark.integration
def test_api_requests_make_server_spans_and_duration_metrics_without_query_strings(otel, pool):
    app = create_app(pool=pool)
    with TestClient(app) as client:
        assert client.get("/v1/health").status_code == 200
        client.get("/v1/currencies", params={"q": "SECRETWORD", "limit": 5})
    spans = [s for s in otel.spans.get_finished_spans() if "currencies" in s.name or "health" in s.name]
    names = {s.name for s in spans}
    assert any("/v1/currencies" in n for n in names) and any("/v1/health" in n for n in names)
    currencies = next(s for s in spans if "/v1/currencies" in s.name)
    assert currencies.attributes.get("http.status_code", currencies.attributes.get("http.response.status_code")) == 200
    assert "SECRETWORD" not in " ".join(all_attribute_values(otel))              # the query string is scrubbed
    names_m = otel.metrics()
    assert any(n.startswith("http.server") for n in names_m), list(names_m)       # request duration metrics exist


@pytest.mark.integration
def test_the_api_works_the_same_with_telemetry_off(pool):
    telemetry.shutdown()
    with TestClient(create_app(pool=pool)) as client:
        assert client.get("/v1/health").status_code == 200


# ------------------------------------------------------------------ short-lived commands flush


def test_the_command_line_flushes_telemetry_even_when_the_command_fails(monkeypatch):
    from fx_explorer import __main__ as cli

    calls = []
    monkeypatch.setattr(telemetry, "setup_from_settings", lambda service, settings: calls.append(("setup", service)))
    monkeypatch.setattr(telemetry, "shutdown", lambda: calls.append(("shutdown",)))
    monkeypatch.setattr(cli, "_main", lambda argv=None: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError):
        cli.main(["steward", "--dry-run"])
    assert calls == [("setup", "fx-explorer-steward"), ("shutdown",)]


# ------------------------------------------------------------------ the MCP server


from tests.test_mcp_server import CREATE, Human, session  # noqa: E402  (helpers for the MCP tests below)


def mcp_calls(otel, *calls, human=None):
    """Make MCP tool calls against an in-memory server (API faked), with telemetry on. Returns the results."""
    async def fn(client, api):
        return [await client.call_tool(name, args) for name, args in calls]

    return session(fn, human=human)


def test_an_mcp_tool_call_is_a_span_a_count_and_a_duration(otel):
    mcp_calls(otel, ("list_currencies", {}))
    span = next(s for s in otel.spans.get_finished_spans() if s.name == "mcp.tool")
    assert span.attributes["tool"] == "list_currencies" and span.attributes["outcome"] == "ok"
    m = otel.metrics()
    assert points(m, "fx.mcp.tool_calls")[(("outcome", "ok"), ("tool", "list_currencies"))].value == 1
    assert points(m, "fx.mcp.tool_duration")[(("tool", "list_currencies"),)].count == 1


def test_bad_arguments_and_unknown_tools_are_counted_without_the_clients_own_text(otel):
    mcp_calls(otel, ("list_rates", {"base": "eur"}), ("SECRET-TOOL-NAME-12345", {}))
    calls = points(otel.metrics(), "fx.mcp.tool_calls")
    assert calls[(("outcome", "invalid"), ("tool", "list_rates"))].value == 1
    assert calls[(("outcome", "unknown"), ("tool", "unknown"))].value == 1     # never the made-up name
    assert "fx.mcp.tool_duration" not in otel.metrics()                         # no work was done, so no duration


def test_alert_outcomes_are_counted_for_a_yes_and_for_a_no(otel):

    for answer in ("accept", "decline"):
        async def fn(client, api, answer=answer):
            action_id = json.loads((await client.call_tool("create_alert", CREATE)).content[0].text)["action_id"]
            await client.call_tool("confirm_alert", {"action_id": action_id})

        session(fn, human=Human(answer))
    outcomes = {dict(k)["outcome"]: p.value for k, p in points(otel.metrics(), "fx.mcp.alert_outcomes").items()}
    assert outcomes == {"proposed": 2, "confirmed": 1, "declined": 1}


def test_no_alert_values_ids_or_notes_reach_mcp_telemetry(otel):

    async def fn(client, api):
        proposal = json.loads((await client.call_tool("create_alert", {**CREATE, "note": "SECRET-NOTE-private-salary"})).content[0].text)
        await client.call_tool("confirm_alert", {"action_id": proposal["action_id"]})
        return proposal["action_id"]

    action_id = session(fn, human=Human("accept"))
    seen = []
    for span in otel.spans.get_finished_spans():
        seen += [str(v) for v in span.attributes.values()] + [span.name, str(span.status.description or "")]
    for name, pts in otel.metrics().items():
        for p in pts:
            seen += [str(v) for v in p.attributes.values()]
    blob = " ".join(seen)
    for secret in ("SECRET-NOTE", action_id, "1.20", "USD"):
        assert secret not in blob


def test_the_mcp_server_starts_and_flushes_telemetry_even_if_it_crashes(monkeypatch):
    from fx_explorer import mcp_server

    calls = []
    monkeypatch.setattr(telemetry, "setup_from_settings", lambda service, settings: calls.append(("setup", service)))
    monkeypatch.setattr(telemetry, "shutdown", lambda: calls.append(("shutdown",)))
    monkeypatch.setattr(mcp_server.anyio, "run", lambda fn: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError):
        mcp_server.main()
    assert calls == [("setup", "fx-explorer-mcp"), ("shutdown",)]
