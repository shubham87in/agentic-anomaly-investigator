"""Local demo warehouse (SQLite, stdlib only) with seeded synthetic data for the fictional
company Nimbus, plus an optional Snowflake backend with the same interface."""

from __future__ import annotations

import os
import random
import sqlite3
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Protocol

START = date(2026, 9, 1)
DAYS = 91  # through 2026-11-30

REGIONS = {"NA": 1.0, "EMEA": 0.7, "APAC": 0.5, "LATAM": 0.3}
PRODUCTS = {"core": (0.5, 120.0), "assistant": (0.3, 60.0), "analytics": (0.2, 200.0)}
PAYMENT_METHODS = {"card": 0.6, "invoice": 0.25, "paypal": 0.15}
CHANNELS = {"web": 0.5, "sales": 0.3, "partner": 0.2}
SOURCES = {"organic": 0.4, "paid_search": 0.3, "referral": 0.15, "social": 0.15}
CLIENT_VERSIONS = {"5.0": 0.25, "5.1": 0.35, "5.2": 0.4}


@dataclass(frozen=True)
class Incident:
    """One injected incident: on ``day``, rows of ``table`` matching every ``segment`` filter get
    their ``measures`` multiplied by ``factor``. An empty segment hits every row (a diffuse change
    with no single driver)."""

    day: date
    table: str
    segment: dict[str, str]
    factor: float
    measures: tuple[str, ...]
    description: str

    def hits(self, d: date, row: dict[str, str]) -> bool:
        return d == self.day and all(row.get(k) == v for k, v in self.segment.items())


ORDERS, SIGNUPS, DAU = "fct_orders_daily", "fct_signups_daily", "fct_dau_daily"

# Injected incidents. These are the ground truth for the eval suite (evals/golden_cases.yaml
# references them by name, and tests check every expected root cause against this table).
INCIDENTS: dict[str, Incident] = {
    "card_outage_emea": Incident(
        date(2026, 10, 14),
        ORDERS,
        {"region": "EMEA", "payment_method": "card"},
        0.1,
        ("orders",),
        "Card payment provider outage in EMEA",
    ),
    "apac_partner_bulk_deal": Incident(
        date(2026, 11, 3),
        ORDERS,
        {"region": "APAC", "channel": "partner"},
        5,
        ("orders",),
        "One-off bulk deal through an APAC partner",
    ),
    "latam_referral_bots": Incident(
        date(2026, 10, 27),
        SIGNUPS,
        {"region": "LATAM", "source": "referral"},
        10,
        ("signups",),
        "Bot sign-ups through a LATAM referral link",
    ),
    "assistant_tracking_bug": Incident(
        date(2026, 11, 18),
        DAU,
        {"product": "assistant", "client_version": "5.2"},
        0.05,
        ("dau",),
        "Telemetry bug in the assistant on client 5.2",
    ),
    "na_invoice_billing_outage": Incident(
        date(2026, 11, 13),
        ORDERS,
        {"region": "NA", "payment_method": "invoice"},
        0.1,
        ("orders",),
        "Invoicing system outage in NA",
    ),
    "apac_paypal_analytics_double_charge": Incident(
        date(2026, 10, 10),
        ORDERS,
        {"region": "APAC", "product": "analytics", "payment_method": "paypal"},
        8,
        ("orders",),
        "Checkout retry bug duplicating PayPal orders for analytics in APAC",
    ),
    "analytics_price_misconfig": Incident(
        date(2026, 11, 9),
        ORDERS,
        {"product": "analytics"},
        2,
        ("revenue",),
        "Analytics list price doubled by a config error (order counts unaffected)",
    ),
    "na_paid_search_paused": Incident(
        date(2026, 10, 5),
        SIGNUPS,
        {"region": "NA", "source": "paid_search"},
        0,
        ("signups",),
        "NA paid-search campaigns paused by an expired card",
    ),
    "signup_page_slowdown": Incident(
        date(2026, 11, 12),
        SIGNUPS,
        {},
        0.7,
        ("signups",),
        "Sign-up page slowdown hitting every region and source evenly",
    ),
    "client_5_0_crash": Incident(
        date(2026, 11, 1),
        DAU,
        {"client_version": "5.0"},
        0.3,
        ("dau",),
        "Crash on launch in client 5.0 across every region and product",
    ),
}


def _apply(table: str, measure: str, d: date, row: dict[str, str], value: float) -> float:
    for inc in INCIDENTS.values():
        if inc.table == table and measure in inc.measures and inc.hits(d, row):
            value = value * inc.factor
    return value


class Warehouse(Protocol):
    dialect: str

    def query(self, sql: str) -> list[dict[str, Any]]: ...


def _noisy(rng: random.Random, base: float, sd: float = 0.08) -> int:
    return max(0, round(rng.gauss(base, base * sd)))


def seed(path: Path) -> Path:
    """Create the demo warehouse. Deterministic: same seed, same data."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    rng = random.Random(42)
    con = sqlite3.connect(path)
    con.executescript(
        """
        CREATE TABLE fct_orders_daily (date TEXT, region TEXT, product TEXT, payment_method TEXT,
            channel TEXT, orders INTEGER, revenue REAL);
        CREATE TABLE fct_signups_daily (date TEXT, region TEXT, source TEXT, signups INTEGER);
        CREATE TABLE fct_dau_daily (date TEXT, region TEXT, product TEXT, client_version TEXT, dau INTEGER);
        """
    )
    orders_rows, signup_rows, dau_rows = [], [], []
    for i in range(DAYS):
        d = START + timedelta(days=i)
        weekday = 0.8 if d.weekday() >= 5 else 1.0
        for region, rw in REGIONS.items():
            for product, (pw, price) in PRODUCTS.items():
                for pm, pmw in PAYMENT_METHODS.items():
                    for ch, chw in CHANNELS.items():
                        n = _noisy(rng, 60 * rw * pw * pmw * chw * weekday + 1)
                        row = {"region": region, "product": product, "payment_method": pm, "channel": ch}
                        n = round(_apply(ORDERS, "orders", d, row, n))
                        revenue = round(_apply(ORDERS, "revenue", d, row, n * price * rng.uniform(0.97, 1.03)), 2)
                        orders_rows.append((d.isoformat(), region, product, pm, ch, n, revenue))
                for ver, vw in CLIENT_VERSIONS.items():
                    n = _noisy(rng, 4000 * rw * pw * vw * weekday)
                    row = {"region": region, "product": product, "client_version": ver}
                    n = round(_apply(DAU, "dau", d, row, n))
                    dau_rows.append((d.isoformat(), region, product, ver, n))
            for src, sw in SOURCES.items():
                n = _noisy(rng, 200 * rw * sw * weekday)
                n = round(_apply(SIGNUPS, "signups", d, {"region": region, "source": src}, n))
                signup_rows.append((d.isoformat(), region, src, n))
    con.executemany("INSERT INTO fct_orders_daily VALUES (?,?,?,?,?,?,?)", orders_rows)
    con.executemany("INSERT INTO fct_signups_daily VALUES (?,?,?,?)", signup_rows)
    con.executemany("INSERT INTO fct_dau_daily VALUES (?,?,?,?,?)", dau_rows)
    con.commit()
    con.close()
    return path


class SQLiteWarehouse:
    """Opens the database read-only: a second line of defense behind the SQL guard."""

    dialect = "sqlite"

    def __init__(self, path: Path) -> None:
        self.path = path

    def query(self, sql: str) -> list[dict[str, Any]]:
        con = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in con.execute(sql).fetchall()]
        finally:
            con.close()


def connect_snowflake(role: str | None = None) -> Any:
    """Open a Snowflake connection from the ``SNOWFLAKE_*`` environment variables.

    Shared by the warehouse backend and the Cortex LLM provider. ``role`` overrides
    ``SNOWFLAKE_ROLE`` (the Cortex provider uses ``SNOWFLAKE_CORTEX_ROLE`` when it is set).
    """
    import snowflake.connector  # optional dependency: pip install '.[snowflake]'

    return snowflake.connector.connect(
        account=os.environ["SNOWFLAKE_ACCOUNT"],
        user=os.environ["SNOWFLAKE_USER"],
        authenticator=os.environ.get("SNOWFLAKE_AUTHENTICATOR", "snowflake"),
        password=os.environ.get("SNOWFLAKE_PASSWORD"),
        role=role or os.environ.get("SNOWFLAKE_ROLE", "ANOMALY_AGENT_RO"),
        warehouse=os.environ.get("SNOWFLAKE_WAREHOUSE"),
        database=os.environ.get("SNOWFLAKE_DATABASE"),
        schema=os.environ.get("SNOWFLAKE_SCHEMA"),
    )


class SnowflakeWarehouse:
    """Same interface on Snowflake. Use a role that only has SELECT on the metric tables."""

    dialect = "snowflake"

    def __init__(self) -> None:
        self._con = connect_snowflake()

    def query(self, sql: str) -> list[dict[str, Any]]:
        cur = self._con.cursor()
        try:
            cur.execute(sql)
            cols = [c[0].lower() for c in cur.description]
            return [dict(zip(cols, row)) for row in cur.fetchall()]
        finally:
            cur.close()
