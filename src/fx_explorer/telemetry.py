"""OpenTelemetry: traces and metrics for the API, the importer, both agents and the MCP server.

Off by default (OTEL_ENABLED=0). When it is off every call here is a no-op, so tests and normal use
are unaffected. When it is on (OTEL_ENABLED=1) spans and metrics go over OTLP/HTTP to a collector,
by default the local Grafana stack in docker-compose.yml (profile "telemetry"): see README.

What is recorded: names and numbers only (agent, model name, tool name, outcome, counts, durations,
token counts). NEVER the user's question, tool inputs or results, report text, API keys or
exception messages. Every attribute passes through the explicit calls below; nothing is copied
automatically from the data being processed.

How it is used:
    tel = telemetry.current()
    with tel.span("agent.run", agent="analyst", model="x") as span: ...
    tel.model_call(agent, model, seconds, input_tokens, output_tokens)
Short-lived programs (import, steward) must call telemetry.shutdown() before exiting, to flush.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from opentelemetry import metrics, trace
from opentelemetry.trace import Span, Status, StatusCode, Tracer

logger = logging.getLogger(__name__)

SCOPE = "fx_explorer"
# Histogram buckets chosen for what we measure (steps per agent run; seconds per model call or import).
STEP_BUCKETS = [1, 2, 3, 4, 6, 8, 12, 16]
SECONDS_BUCKETS = [0.1, 0.5, 1, 2, 5, 10, 20, 40, 80, 160]


@dataclass
class Telemetry:
    """The tracer and the named metric instruments. A no-op one is used until setup() runs."""

    tracer: Tracer
    agent_runs: Any
    agent_steps: Any
    agent_tool_calls: Any
    agent_tool_errors: Any
    agent_model_latency: Any
    agent_tokens: Any
    import_runs: Any
    import_duration: Any
    import_rows: Any
    mcp_tool_calls: Any
    mcp_tool_duration: Any
    mcp_alert_outcomes: Any
    enabled: bool = False

    # -- spans
    @contextmanager
    def span(self, name: str, **attributes: Any) -> Iterator[Span]:
        """A span. Attributes must be names and numbers only (see the module docstring). If the body
        raises, the span is marked as an error with the exception's CLASS name only (messages can
        hold sensitive text), and the exception continues."""
        with self.tracer.start_as_current_span(
            name, attributes={k: v for k, v in attributes.items() if v is not None},
            record_exception=False, set_status_on_exception=False,
        ) as span:
            try:
                yield span
            except BaseException as exc:
                span.set_status(Status(StatusCode.ERROR, type(exc).__name__))
                raise

    # -- agents (analyst and steward share the loop, so they share these)
    def model_call(self, agent: str, model: str, seconds: float, input_tokens: int, output_tokens: int) -> None:
        base = {"agent": agent, "model": model}
        self.agent_model_latency.record(seconds, base)
        self.agent_tokens.add(input_tokens, {**base, "direction": "input"})
        self.agent_tokens.add(output_tokens, {**base, "direction": "output"})

    def tool_call(self, agent: str, tool: str, is_error: bool) -> None:
        attrs = {"agent": agent, "tool": tool}
        self.agent_tool_calls.add(1, {**attrs, "outcome": "error" if is_error else "ok"})
        if is_error:
            self.agent_tool_errors.add(1, attrs)

    def agent_run_finished(self, agent: str, status: str, steps: int) -> None:
        self.agent_runs.add(1, {"agent": agent, "status": status})
        self.agent_steps.record(steps, {"agent": agent})

    # -- MCP server (a long-lived process: it exports every few seconds while it runs)
    def mcp_tool_call(self, tool: str, outcome: str, seconds: float | None = None) -> None:
        """One MCP tool call. `tool` must be one of OUR tool names (the caller maps anything a client made up
        to "unknown"). Outcomes: ok, tool_error, invalid, unknown, input_required. `seconds` is the time the tool
        itself took, not the time a person took to answer a question."""
        self.mcp_tool_calls.add(1, {"tool": tool, "outcome": outcome})
        if seconds is not None:
            self.mcp_tool_duration.record(seconds, {"tool": tool})

    def mcp_alert(self, outcome: str) -> None:
        """What became of an alert: proposed, confirmed, declined, dismissed, refused_no_client,
        question_failed, create_failed."""
        self.mcp_alert_outcomes.add(1, {"outcome": outcome})

    # -- importer
    def import_finished(self, status: str, seconds: float, inserted: int = 0, updated: int = 0,
                        unchanged: int = 0, rejected: int = 0) -> None:
        self.import_runs.add(1, {"status": status})
        self.import_duration.record(seconds, {"status": status})
        for outcome, n in (("inserted", inserted), ("updated", updated), ("unchanged", unchanged), ("rejected", rejected)):
            if n:
                self.import_rows.add(n, {"outcome": outcome})


def _instruments(meter: Any, tracer: Tracer, enabled: bool) -> Telemetry:
    return Telemetry(
        tracer=tracer,
        agent_runs=meter.create_counter("fx.agent.runs", unit="{run}", description="Agent runs, by agent and final status"),
        agent_steps=meter.create_histogram("fx.agent.steps_per_run", unit="{step}", description="Model calls per agent run",
                                           explicit_bucket_boundaries_advisory=STEP_BUCKETS),
        agent_tool_calls=meter.create_counter("fx.agent.tool_calls", unit="{call}", description="Tool calls, by agent, tool and outcome"),
        agent_tool_errors=meter.create_counter("fx.agent.tool_errors", unit="{call}", description="Tool calls that returned an error"),
        agent_model_latency=meter.create_histogram("fx.agent.model_latency", unit="s", description="Time of one model call",
                                                   explicit_bucket_boundaries_advisory=SECONDS_BUCKETS),
        agent_tokens=meter.create_counter("fx.agent.tokens", unit="{token}", description="Tokens used, by direction"),
        import_runs=meter.create_counter("fx.import.runs", unit="{run}", description="Import runs, by status"),
        import_duration=meter.create_histogram("fx.import.duration", unit="s", description="Duration of one import run",
                                               explicit_bucket_boundaries_advisory=SECONDS_BUCKETS),
        import_rows=meter.create_counter("fx.import.rows", unit="{row}", description="Rows handled by imports, by outcome"),
        mcp_tool_calls=meter.create_counter("fx.mcp.tool_calls", unit="{call}", description="MCP tool calls, by tool and outcome"),
        mcp_tool_duration=meter.create_histogram("fx.mcp.tool_duration", unit="s", description="Time an MCP tool took to run",
                                                 explicit_bucket_boundaries_advisory=SECONDS_BUCKETS),
        mcp_alert_outcomes=meter.create_counter("fx.mcp.alert_outcomes", unit="{alert}", description="What became of alerts proposed over MCP"),
        enabled=enabled,
    )


def _noop() -> Telemetry:
    return _instruments(metrics.NoOpMeterProvider().get_meter(SCOPE), trace.NoOpTracer(), enabled=False)


_current: Telemetry = _noop()
_providers: list[Any] = []  # the SDK providers we created, so shutdown() can flush them


def current() -> Telemetry:
    return _current


def setup(
    service_name: str,
    endpoint: str = "http://localhost:4318",
    metric_interval_seconds: float = 10,
    *,
    span_exporter: Any | None = None,
    metric_reader: Any | None = None,
) -> Telemetry:
    """Turn telemetry on for this process. `span_exporter` and `metric_reader` are for tests (in-memory);
    normally both go to the OTLP/HTTP collector at `endpoint`. Returns the active Telemetry."""
    global _current
    if _current.enabled:
        return _current  # already on (setup is safe to call twice)
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor

    resource = Resource.create({"service.name": service_name, "deployment.environment": "local"})
    tracer_provider = TracerProvider(resource=resource)
    if span_exporter is None:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        tracer_provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=f"{endpoint.rstrip('/')}/v1/traces", timeout=3)))
    else:
        tracer_provider.add_span_processor(SimpleSpanProcessor(span_exporter))
    if metric_reader is None:
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
        from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader

        metric_reader = PeriodicExportingMetricReader(
            OTLPMetricExporter(endpoint=f"{endpoint.rstrip('/')}/v1/metrics", timeout=3),
            export_interval_millis=int(metric_interval_seconds * 1000),
        )
    meter_provider = MeterProvider(resource=resource, metric_readers=[metric_reader])
    _providers[:] = [tracer_provider, meter_provider]
    _current = _instruments(meter_provider.get_meter(SCOPE), tracer_provider.get_tracer(SCOPE), enabled=True)
    _current.tracer_provider = tracer_provider  # type: ignore[attr-defined]  # for the FastAPI instrumentation
    _current.meter_provider = meter_provider  # type: ignore[attr-defined]
    logger.info("telemetry on: service %s -> %s", service_name, endpoint)
    return _current


def setup_from_settings(service_name: str, settings: Any) -> Telemetry:
    """Turn telemetry on if OTEL_ENABLED=1; otherwise leave the no-op in place."""
    if not settings.otel_enabled:
        return _current
    return setup(service_name, settings.otel_endpoint, settings.otel_metric_interval_seconds)


def shutdown() -> None:
    """Flush everything not yet sent and turn telemetry off. Short-lived programs call this last.
    Never raises: a collector that is down must not break the program."""
    global _current
    for provider in _providers:
        try:
            provider.shutdown()
        except Exception:  # pragma: no cover
            logger.warning("telemetry shutdown failed", exc_info=True)
    _providers.clear()
    _current = _noop()


# URL attributes that could carry text derived from a user's question (the analyst's tools put it in the
# query string: ?q=naira&from=...). We keep the path and drop the query.
_URL_ATTRIBUTES = ("http.url", "http.target", "url.full", "url.query")


def _scrub_query(span: Span, scope: dict[str, Any]) -> None:
    if not span.is_recording():
        return
    path = scope.get("path", "")
    span.set_attribute("http.target", path)
    span.set_attribute("url.path", path)
    for name in ("http.url", "url.full"):
        span.set_attribute(name, f"{scope.get('scheme', 'http')}://{scope.get('server', ('localhost', 0))[0]}{path}")
    span.set_attribute("url.query", "")


def instrument_fastapi(app: Any) -> bool:
    """Trace and measure every request of a FastAPI app (route, status code, duration), if telemetry is on.
    Returns True if it was instrumented."""
    if not _current.enabled:
        return False
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

    FastAPIInstrumentor.instrument_app(
        app, tracer_provider=_providers[0], meter_provider=_providers[1],
        server_request_hook=_scrub_query, excluded_urls="/openapi.yaml,/docs",
    )
    return True
