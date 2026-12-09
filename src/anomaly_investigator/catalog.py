"""Metric catalog and access policy: the only tables and columns agents may touch."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class MetricDef:
    name: str
    table: str
    measure: str
    dimensions: tuple[str, ...]
    description: str


METRICS: dict[str, MetricDef] = {
    "revenue": MetricDef(
        "revenue",
        "fct_orders_daily",
        "revenue",
        ("region", "product", "payment_method", "channel"),
        "Gross booked revenue in USD per day",
    ),
    "orders": MetricDef(
        "orders",
        "fct_orders_daily",
        "orders",
        ("region", "product", "payment_method", "channel"),
        "Number of completed orders per day",
    ),
    "signups": MetricDef(
        "signups",
        "fct_signups_daily",
        "signups",
        ("region", "source"),
        "New account sign-ups per day",
    ),
    "dau": MetricDef(
        "dau",
        "fct_dau_daily",
        "dau",
        ("region", "product", "client_version"),
        "Daily active users",
    ),
}

# Role-based access: which tables a role may query. Enforced before any SQL runs.
ROLE_TABLES: dict[str, frozenset[str]] = {
    "analyst": frozenset({"fct_orders_daily", "fct_signups_daily", "fct_dau_daily"}),
    "marketing": frozenset({"fct_signups_daily"}),
    "product": frozenset({"fct_dau_daily", "fct_signups_daily"}),
}


def tables_for_role(role: str) -> frozenset[str]:
    return ROLE_TABLES.get(role, frozenset())
