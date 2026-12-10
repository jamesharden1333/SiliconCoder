"""OpenTelemetry tracing base for the foundry.

Two design decisions worth stating, because they are what make tracing usable
on this workload rather than decorative:

1. **Every run always gets a local JSONL span sink.** A collector is optional.
   Long mining and review runs happen on machines where standing up an OTLP
   backend is not guaranteed, and a run whose evidence lives only in a remote
   backend cannot be audited later from the run directory. The JSONL sink lands
   next to the run's other artifacts and is enough to compute per-stage latency,
   token spend and verdict distributions offline.

2. **Prompt/completion content is excluded from spans by default.** Guide text
   and teacher prompts are internal material; shipping them into a shared
   tracing backend is a leak that is hard to walk back. ``FOUNDRY_TRACE_CONTENT=1``
   turns it on for local debugging only.
"""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    ConsoleSpanExporter,
    SpanExporter,
    SpanExportResult,
)
from opentelemetry.trace import Span, Status, StatusCode

SERVICE_NAME = "blueprint-foundry"

# Stable attribute names. Dashboards and the controller's threshold checks read
# these, so treat renames as breaking changes.
ATTR_RUN_ID = "foundry.run_id"
ATTR_STAGE = "foundry.stage"
ATTR_AGENT_ROLE = "foundry.agent_role"
ATTR_SOFTWARE = "foundry.software"
ATTR_CHUNK_ID = "foundry.chunk_id"
ATTR_ATOM_COUNT = "foundry.atom_count"
ATTR_OUTCOME = "foundry.outcome"
ATTR_SKIP_REASON = "foundry.skip_reason"
ATTR_ATTEMPT = "foundry.attempt"


@dataclass(frozen=True)
class TelemetryConfig:
    run_id: str
    run_dir: Path
    otlp_endpoint: str = ""
    console: bool = False
    include_content: bool = False

    @classmethod
    def from_env(cls, *, run_id: str, run_dir: Path) -> TelemetryConfig:
        return cls(
            run_id=run_id,
            run_dir=run_dir,
            otlp_endpoint=os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip(),
            console=os.environ.get("FOUNDRY_TRACE_CONSOLE", "0") == "1",
            include_content=os.environ.get("FOUNDRY_TRACE_CONTENT", "0") == "1",
        )


class JsonlSpanExporter(SpanExporter):
    """Append finished spans to ``<run_dir>/spans.jsonl``, one JSON per line."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._path.parent.mkdir(parents=True, exist_ok=True)
        # BatchSpanProcessor exports from a background thread; appends must be
        # serialized or lines interleave and the file stops being parseable.
        self._lock = threading.Lock()

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        try:
            payload = "".join(
                json.dumps(self._as_row(span), ensure_ascii=False) + "\n" for span in spans
            )
            with self._lock, self._path.open("a", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
        except Exception:  # noqa: BLE001 - tracing must never break the run
            return SpanExportResult.FAILURE
        return SpanExportResult.SUCCESS

    @staticmethod
    def _as_row(span: ReadableSpan) -> dict[str, Any]:
        context = span.get_span_context()
        duration_ns = (
            (span.end_time - span.start_time)
            if span.end_time is not None and span.start_time is not None
            else None
        )
        return {
            "name": span.name,
            "trace_id": format(context.trace_id, "032x") if context else "",
            "span_id": format(context.span_id, "016x") if context else "",
            "parent_span_id": (
                format(span.parent.span_id, "016x") if span.parent is not None else None
            ),
            "kind": span.kind.name if span.kind is not None else None,
            "start_time_ns": span.start_time,
            "end_time_ns": span.end_time,
            "duration_ms": (duration_ns / 1_000_000) if duration_ns is not None else None,
            "status": span.status.status_code.name if span.status is not None else None,
            "status_description": span.status.description if span.status is not None else None,
            "attributes": dict(span.attributes or {}),
            "events": [
                {"name": event.name, "attributes": dict(event.attributes or {})}
                for event in (span.events or ())
            ],
        }

    def force_flush(self, timeout_millis: int = 30_000) -> bool:  # noqa: ARG002
        return True

    def shutdown(self) -> None:
        return None


_provider: TracerProvider | None = None
_global_provider_set = False


def setup_telemetry(config: TelemetryConfig) -> TracerProvider:
    """Install the tracer provider and instrument every Pydantic AI agent."""
    global _provider, _global_provider_set

    resource = Resource.create(
        {
            "service.name": SERVICE_NAME,
            "service.version": "0.1.0",
            ATTR_RUN_ID: config.run_id,
        }
    )
    provider = TracerProvider(resource=resource)

    # 2s schedule keeps a long run observable while it is still running; the
    # default 5s makes tailing spans.jsonl feel stalled.
    provider.add_span_processor(
        BatchSpanProcessor(
            JsonlSpanExporter(config.run_dir / "spans.jsonl"),
            schedule_delay_millis=2_000,
        )
    )
    if config.otlp_endpoint:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    if config.console:
        provider.add_span_processor(BatchSpanProcessor(ConsoleSpanExporter()))

    # The OTel global can only be set once per process; a second call is
    # ignored with a warning. Set it for third-party instrumentation that reads
    # the global, but never depend on it — see tracer().
    if not _global_provider_set:
        trace.set_tracer_provider(provider)
        _global_provider_set = True
    _provider = provider

    from pydantic_ai import Agent, InstrumentationSettings

    Agent.instrument_all(
        InstrumentationSettings(
            tracer_provider=provider,
            include_content=config.include_content,
            include_binary_content=False,
        )
    )
    return provider


def shutdown_telemetry() -> None:
    """Flush pending spans. Must run before the process exits or the tail of
    the run is missing from spans.jsonl."""
    global _provider
    if _provider is not None:
        _provider.force_flush()
        _provider.shutdown()
        _provider = None


def tracer() -> trace.Tracer:
    """Tracer for the currently configured run.

    Resolved from this module's provider rather than the OTel global, because
    the global is write-once per process: a second run in the same process
    would otherwise keep emitting into the first run's spans.jsonl.
    """
    if _provider is not None:
        return _provider.get_tracer(SERVICE_NAME)
    return trace.get_tracer(SERVICE_NAME)


@contextmanager
def stage_span(name: str, **attributes: Any) -> Iterator[Span]:
    """Span for one pipeline stage (L0 mine, L1 compose, L2 propose, ...)."""
    with tracer().start_as_current_span(f"foundry.stage.{name}") as span:
        span.set_attribute(ATTR_STAGE, name)
        _set(span, attributes)
        yield span


@contextmanager
def agent_span(role: str, **attributes: Any) -> Iterator[Span]:
    """Span for one agent invocation, wrapping the model spans underneath."""
    with tracer().start_as_current_span(f"foundry.agent.{role}") as span:
        span.set_attribute(ATTR_AGENT_ROLE, role)
        _set(span, attributes)
        yield span


def record_outcome(span: Span, outcome: str, *, error: BaseException | None = None) -> None:
    """Tag a span with the business outcome, separate from transport status.

    A skipped chunk is a successful call with an empty result; an endpoint
    failure is not. Collapsing the two is what makes acceptance rates
    untrustworthy, so ``foundry.outcome`` is recorded independently of the
    span's OTel status.
    """
    span.set_attribute(ATTR_OUTCOME, outcome)
    if error is not None:
        span.record_exception(error)
        span.set_status(Status(StatusCode.ERROR, f"{type(error).__name__}: {error}"))


def _set(span: Span, attributes: dict[str, Any]) -> None:
    for key, value in attributes.items():
        if value is None:
            continue
        span.set_attribute(key if key.startswith("foundry.") else f"foundry.{key}", value)
