"""Supervisor: owns state, budget, and every decision to stop, escalate, or publish."""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from .agents import Clarifier, Planner, SQLWriter, Summarizer, Verifier
from .catalog import METRICS, MetricDef, tables_for_role
from .input_guardrails import InputGuardrailConfig, screen_question, screen_retrieved
from .llm import LLM
from .memory import CaseMemory
from .models import AnomalyRequest, Finding, GuardrailCheck, InvestigationResult, Segment, Status, TraceStep
from .output_guardrails import (
    OutputGuardrailConfig,
    check_clarification_quality,
    check_groundedness,
    check_pii_secrets,
    check_summary_quality,
)
from .sops import SOP, retrieve
from .sql_guard import SQLRejected
from .telemetry import TracedLLM, record_gate, record_guardrails, step_span, tool_span, workflow_span
from .warehouse import Warehouse


@dataclass(frozen=True)
class Settings:
    baseline_weeks: int = 4  # same weekday, previous N weeks
    first_level_share: float = 0.6  # top segment must explain this much of the total delta
    child_share: float = 0.7  # a deeper segment must explain this much of its parent
    max_depth: int = 3
    max_queries: int = 15
    min_explained_share: float = 0.6
    eval_gate: float | None = 0.9  # publish only if the last eval run met this accuracy
    eval_report: Path = Path("evals/latest.json")
    input_guardrails: InputGuardrailConfig = field(default_factory=InputGuardrailConfig)
    output_guardrails: OutputGuardrailConfig = field(default_factory=OutputGuardrailConfig)


class Tracer:
    """Records each step for ``result.trace`` and, if OpenTelemetry is installed, as a span."""

    def __init__(self) -> None:
        self.steps: list[TraceStep] = []

    @contextmanager
    def step(self, agent: str, detail: str = "") -> Iterator[list[str]]:
        notes: list[str] = []
        t0 = time.perf_counter()
        with step_span(agent, detail) as span:
            try:
                yield notes
            finally:
                text = "; ".join([detail, *notes]).strip("; ")
                span.set_attribute("anomaly_investigator.step.notes", text)
                self.steps.append(TraceStep(agent=agent, detail=text, ms=round((time.perf_counter() - t0) * 1000, 2)))


class Investigator:
    def __init__(
        self,
        llm: LLM,
        warehouse: Warehouse,
        sops: list[SOP],
        memory: CaseMemory | None = None,
        settings: Settings | None = None,
    ) -> None:
        self.llm = llm
        self.wh = warehouse
        self.sops = sops
        self.memory = memory or CaseMemory()
        self.s = settings or Settings()
        self.verifier = Verifier(warehouse)
        self._vocab: dict[str, dict[str, set[str]]] = {}

    @property
    def _llm(self) -> LLM:
        """``self.llm`` with every call recorded as a `chat {model}` span (follows reassignment of ``llm``)."""
        return TracedLLM(self.llm)

    def run(self, req: AnomalyRequest) -> InvestigationResult:
        with workflow_span(req.question, req.metric, req.requested_by_role) as span:
            result = self._run(req)
            span.set_attributes(
                {
                    "anomaly_investigator.status": result.status.value,
                    "anomaly_investigator.steps": len(result.trace),
                    "anomaly_investigator.guardrail.failed_total": sum(
                        1 for g in result.guardrails if not g.passed and g.action != "disabled"
                    ),
                }
            )
            if result.finding:
                span.set_attribute(
                    "anomaly_investigator.root_cause", [f"{k}={v}" for k, v in result.finding.root_cause.items()]
                )
            return result

    def _run(self, req: AnomalyRequest) -> InvestigationResult:
        trace = Tracer()
        guards: list[GuardrailCheck] = []

        def done(status: Status, **kw: Any) -> InvestigationResult:
            return InvestigationResult(status=status, request=req, trace=trace.steps, guardrails=guards, **kw)

        with trace.step("input_guard") as notes:
            q_checks = screen_question(req.question, req.metric, self.s.input_guardrails)
            guards.extend(q_checks)
            record_guardrails(q_checks)
            notes.append(" ".join(f"{c.check}={'pass' if c.passed else 'FAIL'}" for c in q_checks))
        refused = [c for c in q_checks if not c.passed]
        if refused:
            return done(Status.REFUSED, reason=" ".join(c.detail for c in refused))

        with trace.step("clarifier") as notes:
            parsed = Clarifier(self._llm).run(req)
            notes.append(parsed if isinstance(parsed, str) else f"{parsed.metric} @ {parsed.anomaly_date}")
        if isinstance(parsed, str):
            with trace.step("output_guard", "clarification") as notes:
                question, pii = check_pii_secrets(parsed, self.s.output_guardrails, field="clarifying question")
                quality = check_clarification_quality(question, self.s.output_guardrails)
                guards.extend([pii, quality])
                record_guardrails([pii, quality])
                notes.append(f"pii_secrets={_flag(pii)} refusal_quality={_flag(quality)}")
            failed = [c.detail for c in (pii, quality) if not c.passed]
            if failed:
                return done(Status.NEEDS_HUMAN_REVIEW, clarification=question, reason="; ".join(failed))
            return done(Status.NEEDS_CLARIFICATION, clarification=question)
        metric = METRICS[parsed.metric]

        with trace.step("authorizer", f"role={req.requested_by_role}"):
            allowed = tables_for_role(req.requested_by_role)
        if metric.table not in allowed:
            return done(Status.DENIED, reason=f"Role '{req.requested_by_role}' cannot read {metric.table}.")

        with trace.step("retriever") as notes:
            sop = retrieve(self.sops, metric.name, req.question)
            similar = self.memory.similar(metric.name)
            priors = self.memory.dimension_priors(metric.name)
            notes.append(f"sop={sop.name if sop else None}; similar_cases={len(similar)}")

        with trace.step("input_guard", "retrieved context") as notes:
            if sop is not None:
                sop_check = screen_retrieved(sop.body, f"sop:{sop.name}", self.s.input_guardrails)
                guards.append(sop_check)
                record_guardrails([sop_check])
                notes.append(f"sop={'pass' if sop_check.passed else sop_check.action}")
                if sop_check.action == "review":
                    return done(Status.NEEDS_HUMAN_REVIEW, reason=sop_check.detail)
                if sop_check.action == "drop_sop":
                    sop = None  # fall back to catalog dimensions and the default threshold
            kept = []
            for i, case in enumerate(similar):
                mem_check = screen_retrieved(case, f"memory:{i}", self.s.input_guardrails)
                if not mem_check.passed:
                    guards.append(mem_check)
                    record_guardrails([mem_check])
                    continue
                kept.append(case)
            notes.append(f"memory_dropped={len(similar) - len(kept)}")
            similar = kept

        d = parsed.anomaly_date
        baseline = [d - timedelta(weeks=w) for w in range(1, self.s.baseline_weeks + 1)]
        with trace.step("verifier", "totals") as notes:
            current, base = self.verifier.totals(metric, d, baseline, {})
            pct = (current - base) / base * 100 if base else 0.0
            notes.append(f"current={current:.2f} baseline={base:.2f} pct={pct:.1f}")
        threshold = sop.min_pct_change if sop else 5.0
        if abs(pct) < threshold:
            return done(
                Status.NO_ANOMALY,
                similar_cases=similar,
                reason=f"{metric.name} moved {pct:.1f}%, inside the ±{threshold}% band for this metric.",
            )

        with trace.step("planner") as notes:
            order = Planner(self._llm).run(metric, sop, priors, similar)
            notes.append(f"order={order}")

        try:
            path = self._drill_down(metric, d, baseline, current - base, order, allowed, trace)
        except SQLRejected as exc:
            return done(Status.FAILED, similar_cases=similar, reason=str(exc))
        if not path:
            return done(
                Status.NEEDS_HUMAN_REVIEW,
                similar_cases=similar,
                reason="No single segment explains the change; a human should look.",
            )

        root = {s.dimension: s.value for s in path}
        explained = path[-1].delta / (current - base)
        with trace.step("verifier", "independent recomputation") as notes:
            checks = self._verify(metric, d, baseline, root, (current, base), path[-1])
            verified = all(c.endswith("ok") for c in checks)
            notes.extend(checks)

        finding = Finding(
            metric=metric.name,
            anomaly_date=d,
            current=round(current, 2),
            baseline=round(base, 2),
            delta=round(current - base, 2),
            pct_change=round(pct, 1),
            root_cause=root,
            path=path,
            explained_share=round(explained, 3),
            verified=verified,
            checks=checks,
        )
        facts = {
            "metric": metric.name,
            "anomaly_date": d.isoformat(),
            "current": finding.current,
            "baseline": finding.baseline,
            "delta": finding.delta,
            "pct_change": finding.pct_change,
            "root_cause": root,
            "explained_share_pct": round(explained * 100, 1),
        }
        with trace.step("summarizer") as notes:
            summary, unsupported = Summarizer(self._llm).run(facts)
            notes.append(f"unsupported_numbers={unsupported}")

        with trace.step("output_guard", "summary") as notes:
            cfg = self.s.output_guardrails
            summary, pii = check_pii_secrets(summary, cfg)
            vocab = self._vocabulary(metric) if cfg.groundedness else {}
            grounded = check_groundedness(summary, finding, vocab, [d, *baseline], cfg)
            quality = check_summary_quality(summary, cfg)
            out_checks = [pii, grounded, quality]
            guards.extend(out_checks)
            record_guardrails(out_checks)
            notes.append(" ".join(f"{c.check}={_flag(c)}" for c in out_checks))

        reasons = []
        if not verified:
            reasons.append("verification failed")
        reasons += [c.detail for c in out_checks if not c.passed]
        if unsupported:
            reasons.append(f"summary cites unsupported numbers {unsupported}")
        if explained < self.s.min_explained_share:
            reasons.append("low explained share")
        if reasons:
            return done(
                Status.NEEDS_HUMAN_REVIEW,
                finding=finding,
                summary=summary,
                similar_cases=similar,
                reason="; ".join(reasons),
            )

        gate = self._gate()
        if gate:
            return done(Status.NEEDS_HUMAN_REVIEW, finding=finding, summary=summary, similar_cases=similar, reason=gate)

        self.memory.add(finding, summary)
        return done(Status.COMPLETED, finding=finding, summary=summary, similar_cases=similar)

    # --- steps --------------------------------------------------------------------------

    def _drill_down(
        self,
        m: MetricDef,
        d: date,
        baseline: list[date],
        total_delta: float,
        order: list[str],
        allowed: frozenset[str],
        trace: Tracer,
    ) -> list[Segment]:
        writer = SQLWriter(self._llm, self.wh.dialect)
        filters: dict[str, str] = {}
        path: list[Segment] = []
        parent_delta = total_delta
        remaining = list(order)
        queries = 0
        for depth in range(self.s.max_depth):
            best: Segment | None = None
            for dim in remaining:
                if queries >= self.s.max_queries:
                    break
                spec = {
                    "table": m.table,
                    "measure": m.measure,
                    "dimension": dim,
                    "filters": filters,
                    "anomaly_date": d.isoformat(),
                    "baseline_dates": [b.isoformat() for b in baseline],
                }
                with trace.step("sql_writer+executor", f"depth={depth} dim={dim}") as notes:
                    sql = writer.run(spec, allowed)
                    with tool_span("warehouse_query", self.wh.dialect) as tool:
                        rows = self.wh.query(sql)
                        tool.set_attribute("anomaly_investigator.rows", len(rows))
                    queries += 1
                    notes.append(f"rows={len(rows)} rejections_so_far={len(writer.rejections)}")
                for r in rows:
                    cur, base = float(r["current_value"] or 0), float(r["baseline_value"] or 0)
                    share = (cur - base) / parent_delta if parent_delta else 0.0
                    if best is None or share > best.share_of_parent_delta:
                        best = Segment(
                            dimension=dim,
                            value=str(r["segment"]),
                            current=round(cur, 2),
                            baseline=round(base, 2),
                            delta=round(cur - base, 2),
                            share_of_parent_delta=round(share, 3),
                        )
            needed = self.s.first_level_share if depth == 0 else self.s.child_share
            if best is None or best.share_of_parent_delta < needed:
                break
            path.append(best)
            filters[best.dimension] = best.value
            parent_delta = best.delta
            remaining.remove(best.dimension)
        return path

    def _verify(
        self,
        m: MetricDef,
        d: date,
        baseline: list[date],
        root: dict[str, str],
        totals: tuple[float, float],
        leaf: Segment,
    ) -> list[str]:
        checks = []
        again = self.verifier.per_day(m, d, baseline, {})
        checks.append(f"total recomputed per-day: {'ok' if Verifier.agree(totals, again) else 'MISMATCH'}")
        slice_a = self.verifier.totals(m, d, baseline, root)
        slice_b = self.verifier.per_day(m, d, baseline, root)
        agree = Verifier.agree(slice_a, slice_b) and Verifier.agree(slice_a, (leaf.current, leaf.baseline), 0.01)
        checks.append(f"root-cause slice matches drill-down: {'ok' if agree else 'MISMATCH'}")
        return checks

    def _vocabulary(self, m: MetricDef) -> dict[str, set[str]]:
        if m.table not in self._vocab:
            self._vocab[m.table] = self.verifier.dimension_values(m)
        return {dim: vals for dim, vals in self._vocab[m.table].items() if dim in m.dimensions}

    def _gate(self) -> str | None:
        if self.s.eval_gate is None:
            return None
        if not self.s.eval_report.exists():
            reason = "No eval report found; run `make eval` before publishing results."
            record_gate("publish", None, self.s.eval_gate, False, reason)
            return reason
        acc = json.loads(self.s.eval_report.read_text()).get("accuracy", 0.0)
        if acc < self.s.eval_gate:
            reason = f"Last eval accuracy {acc:.0%} is below the {self.s.eval_gate:.0%} publish gate."
            record_gate("publish", acc, self.s.eval_gate, False, reason)
            return reason
        record_gate("publish", acc, self.s.eval_gate, True)
        return None


def _flag(check: GuardrailCheck) -> str:
    if check.action == "disabled":
        return "off"
    return "pass" if check.passed else check.action.upper()
