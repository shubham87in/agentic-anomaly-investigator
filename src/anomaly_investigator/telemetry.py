"""OpenTelemetry spans for every agent step, model call, guardrail decision and eval gate.

Optional: if ``opentelemetry-api`` isn't installed, every function here is a no-op and nothing is
imported. With it installed, spans go to whatever tracer provider the application configured
(``investigate ask --otel console`` prints them; any OTLP exporter works the same way).

Names and attributes follow the OpenTelemetry GenAI semantic conventions, which are still marked
"Development", so they may change:

| Span | Kind | Name | Key attributes |
|---|---|---|---|
| one investigation | INTERNAL | ``invoke_workflow anomaly_investigation`` | ``gen_ai.operation.name=invoke_workflow`` |
| LLM-backed agent step | INTERNAL | ``invoke_agent {agent}`` | ``gen_ai.operation.name=invoke_agent``, ``gen_ai.agent.name`` |
| model call | CLIENT | ``chat {model}`` | ``gen_ai.operation.name=chat``, ``gen_ai.provider.name``, ``gen_ai.request.model``, ``gen_ai.usage.input_tokens`` / ``output_tokens``, ``error.type`` |
| warehouse query | INTERNAL | ``execute_tool warehouse_query`` | ``gen_ai.tool.name``, ``gen_ai.tool.type=function``, ``db.system.name`` |
| code step (guards, verifier, ...) | INTERNAL | ``{step}`` | ``anomaly_investigator.step`` |

Guardrail decisions are span events named ``guardrail.decision`` on the step's span, with
``anomaly_investigator.guardrail.{stage,check,passed,action}``. The publish gate and ``investigate eval``
add an ``eval_gate`` span with the accuracy, the threshold and the outcome. The investigation span
carries the final status and root cause. Each step span also carries the same short note the CLI's
``--trace`` prints. Prompts, SQL, rows and summaries are not recorded (they can hold data).
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from typing import Any

try:  # optional dependency
    from opentelemetry import trace as _otel
    from opentelemetry.trace import SpanKind, Status, StatusCode
except ImportError:  # pragma: no cover - exercised by forcing _otel = None in tests
    _otel = None  # type: ignore[assignment]

NS = "anomaly_investigator"
TRACER_NAME = "anomaly_investigator"
LLM_AGENTS = {"clarifier", "planner", "sql_writer", "summarizer"}
# Well-known gen_ai.provider.name values; Cortex has none in the conventions, so it gets a custom one.
PROVIDER_NAMES = {"anthropic": "anthropic", "openai": "openai", "gemini": "gcp.gemini", "cortex": "snowflake.cortex"}


def enabled() -> bool:
    return _otel is not None


class _NoopSpan:
    def set_attribute(self, key: str, value: Any) -> None: ...
    def set_attributes(self, attributes: dict[str, Any]) -> None: ...
    def add_event(self, name: str, attributes: dict[str, Any] | None = None) -> None: ...
    def record_exception(self, exc: BaseException) -> None: ...
    def set_status(self, *args: Any, **kwargs: Any) -> None: ...


NOOP = _NoopSpan()


@contextmanager
def span(name: str, attributes: dict[str, Any] | None = None, client: bool = False) -> Iterator[Any]:
    """Start a span as a child of the current one; set ``error.type`` if the block raises."""
    if _otel is None:
        yield NOOP
        return
    tracer = _otel.get_tracer(TRACER_NAME)
    kind = SpanKind.CLIENT if client else SpanKind.INTERNAL
    with tracer.start_as_current_span(
        name, kind=kind, attributes=_clean(attributes or {}), record_exception=True, set_status_on_exception=True
    ) as s:
        try:
            yield s
        except BaseException as exc:
            s.set_attribute("error.type", type(exc).__qualname__)
            raise


def _clean(attrs: dict[str, Any]) -> dict[str, Any]:
    """OTel attributes can't be None or dicts."""
    return {k: v for k, v in attrs.items() if v is not None and not isinstance(v, dict)}


def step_span(agent: str, detail: str = "") -> Any:
    """The span for one supervisor step (see the table in the module docstring)."""
    base = agent.split("+")[0]
    attrs: dict[str, Any] = {f"{NS}.step": agent}
    if detail:
        attrs[f"{NS}.step.detail"] = detail
    if base in LLM_AGENTS:
        attrs |= {"gen_ai.operation.name": "invoke_agent", "gen_ai.agent.name": base}
        return span(f"invoke_agent {base}", attrs)
    return span(agent, attrs)


def tool_span(tool: str, db_system: str | None = None) -> Any:
    """Code executing something a model wrote (the warehouse query)."""
    attrs = {"gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": tool, "gen_ai.tool.type": "function"}
    return span(f"execute_tool {tool}", attrs | {"db.system.name": db_system})


def workflow_span(question: str, metric: str | None, role: str) -> Any:
    return span(
        "invoke_workflow anomaly_investigation",
        {
            "gen_ai.operation.name": "invoke_workflow",
            f"{NS}.request.metric": metric,
            f"{NS}.request.role": role,
            f"{NS}.request.question_chars": len(question),
        },
    )


def record_guardrails(checks: Sequence[Any]) -> None:
    """One ``guardrail.decision`` event per check on the current span, plus pass/fail counts."""
    if _otel is None or not checks:
        return
    current = _otel.get_current_span()
    for c in checks:
        current.add_event(
            "guardrail.decision",
            {
                f"{NS}.guardrail.stage": c.stage,
                f"{NS}.guardrail.check": c.check,
                f"{NS}.guardrail.passed": c.passed,
                f"{NS}.guardrail.action": c.action,
            },
        )
    failed = [c.check for c in checks if not c.passed and c.action != "disabled"]
    current.set_attribute(f"{NS}.guardrail.checks", len(checks))
    if failed:
        current.set_attribute(f"{NS}.guardrail.failed", failed)


def record_gate(name: str, accuracy: float | None, threshold: float | None, passed: bool, reason: str = "") -> None:
    """An ``eval_gate`` span: did the eval evidence allow this to ship?"""
    with span(
        "eval_gate",
        {
            f"{NS}.eval_gate.name": name,
            f"{NS}.eval_gate.accuracy": accuracy,
            f"{NS}.eval_gate.threshold": threshold,
            f"{NS}.eval_gate.passed": passed,
            f"{NS}.eval_gate.reason": reason or None,
        },
    ) as s:
        if not passed and _otel is not None:
            s.set_status(Status(StatusCode.ERROR, reason or "eval gate not met"))


def provider_name(llm_name: str) -> str:
    provider = llm_name.partition(":")[0]
    return PROVIDER_NAMES.get(provider, provider)


class TracedLLM:
    """Wraps an LLM so each ``complete`` call is a ``chat {model}`` client span.

    Everything else (``name``, ``last_usage``, ``calls``) passes through to the wrapped LLM.
    """

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def __getattr__(self, item: str) -> Any:
        return getattr(self._inner, item)

    def complete(self, task: str, system: str, payload: dict[str, Any]) -> str:
        name = str(getattr(self._inner, "name", "unknown"))
        model = name.partition(":")[2] or name
        attrs = {
            "gen_ai.operation.name": "chat",
            "gen_ai.provider.name": provider_name(name),
            "gen_ai.request.model": model,
            f"{NS}.llm.task": task,
        }
        with span(f"chat {model}", attrs, client=True) as s:
            text = str(self._inner.complete(task, system, payload))
            usage = getattr(self._inner, "last_usage", None)
            if usage is not None:
                s.set_attributes(
                    {
                        "gen_ai.usage.input_tokens": int(usage.input_tokens),
                        "gen_ai.usage.output_tokens": int(usage.output_tokens),
                    }
                )
            s.set_attribute(f"{NS}.llm.output_chars", len(text))
            return text


# --- exporters for the CLI ---------------------------------------------------------------------------


def configure(mode: str) -> Any:
    """Install a tracer provider for ``--otel``. Returns the in-memory exporter for ``tree``, else None.

    ``console`` prints every span as JSON; ``otlp`` sends them to ``OTEL_EXPORTER_OTLP_ENDPOINT``
    (needs ``opentelemetry-exporter-otlp``); ``tree`` prints a compact span tree after the run.
    """
    if mode == "none":
        return None
    try:
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import ConsoleSpanExporter, SimpleSpanProcessor
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    except ImportError as exc:
        raise SystemExit("--otel needs the optional dependency: pip install '.[otel]'") from exc
    assert _otel is not None
    current = _otel.get_tracer_provider()
    # The global provider can be set only once per process; reuse an SDK provider that is already there.
    provider = (
        current
        if isinstance(current, TracerProvider)
        else TracerProvider(resource=Resource.create({"service.name": "anomaly-investigator"}))
    )
    memory = None
    if mode == "console":
        provider.add_span_processor(SimpleSpanProcessor(ConsoleSpanExporter()))
    elif mode == "otlp":
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.trace.export import BatchSpanProcessor

        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    elif mode == "tree":
        memory = InMemorySpanExporter()
        provider.add_span_processor(SimpleSpanProcessor(memory))
    if provider is not current:
        _otel.set_tracer_provider(provider)
    return memory


TREE_ATTRS = (
    f"{NS}.step.detail",
    "gen_ai.provider.name",
    "gen_ai.usage.input_tokens",
    "gen_ai.usage.output_tokens",
    "gen_ai.tool.name",
    "db.system.name",
    f"{NS}.llm.task",
    f"{NS}.rows",
    f"{NS}.guardrail.failed",
    f"{NS}.eval_gate.accuracy",
    f"{NS}.eval_gate.passed",
    f"{NS}.status",
    f"{NS}.root_cause",
)


def render_tree(spans: Sequence[Any]) -> str:
    """Compact, indented view of finished spans (durations left out: they change every run)."""
    by_parent: dict[int | None, list[Any]] = {}
    ids = {s.context.span_id for s in spans}
    for s in spans:
        parent = s.parent.span_id if s.parent is not None and s.parent.span_id in ids else None
        by_parent.setdefault(parent, []).append(s)
    lines: list[str] = []

    def walk(parent: int | None, depth: int) -> None:
        for s in sorted(by_parent.get(parent, []), key=lambda x: x.start_time):
            attrs = s.attributes or {}
            shown = [f"{k.removeprefix(NS + '.')}={_fmt(attrs[k])}" for k in TREE_ATTRS if k in attrs]
            events = [e for e in s.events if e.name == "guardrail.decision"]
            if events:
                checks = [
                    f"{e.attributes[f'{NS}.guardrail.check']}="
                    f"{'pass' if e.attributes[f'{NS}.guardrail.passed'] else e.attributes[f'{NS}.guardrail.action']}"
                    for e in events
                ]
                shown.append("guardrails[" + " ".join(checks) + "]")
            kind = " (CLIENT)" if str(s.kind).endswith("CLIENT") else ""
            lines.append(f"{'  ' * depth}{s.name}{kind}" + (f"  {' '.join(shown)}" if shown else ""))
            walk(s.context.span_id, depth + 1)

    walk(None, 0)
    return "\n".join(lines)


def _fmt(v: Any) -> str:
    if isinstance(v, (list, tuple)):
        return "[" + ",".join(str(x) for x in v) + "]"
    if isinstance(v, float):
        return f"{v:g}"
    return str(v)
