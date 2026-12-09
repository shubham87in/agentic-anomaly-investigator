"""Local demo warehouse (SQLite, stdlib only) with seeded synthetic data for the fictional
company Nimbus, plus an optional Snowflake backend with the same interface."""

from __future__ import annotations

import os
import random
import sqlite3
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

# Injected incidents. These are the ground truth for the eval suite.
INCIDENTS = {
    "card_outage_emea": date(2026, 10, 14),
    "apac_partner_bulk_deal": date(2026, 11, 3),
    "latam_referral_bots": date(2026, 10, 27),
    "assistant_tracking_bug": date(2026, 11, 18),
}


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
                        if d == INCIDENTS["card_outage_emea"] and region == "EMEA" and pm == "card":
                            n = round(n * 0.1)
                        if d == INCIDENTS["apac_partner_bulk_deal"] and region == "APAC" and ch == "partner":
                            n = n * 5
                        revenue = round(n * price * rng.uniform(0.97, 1.03), 2)
                        orders_rows.append((d.isoformat(), region, product, pm, ch, n, revenue))
                for ver, vw in CLIENT_VERSIONS.items():
                    n = _noisy(rng, 4000 * rw * pw * vw * weekday)
                    if d == INCIDENTS["assistant_tracking_bug"] and product == "assistant" and ver == "5.2":
                        n = round(n * 0.05)
                    dau_rows.append((d.isoformat(), region, product, ver, n))
            for src, sw in SOURCES.items():
                n = _noisy(rng, 200 * rw * sw * weekday)
                if d == INCIDENTS["latam_referral_bots"] and region == "LATAM" and src == "referral":
                    n = n * 10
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


class SnowflakeWarehouse:
    """Same interface on Snowflake. Use a role that only has SELECT on the metric tables."""

    dialect = "snowflake"

    def __init__(self) -> None:
        import snowflake.connector  # optional dependency: pip install '.[snowflake]'

        self._con = snowflake.connector.connect(
            account=os.environ["SNOWFLAKE_ACCOUNT"],
            user=os.environ["SNOWFLAKE_USER"],
            authenticator=os.environ.get("SNOWFLAKE_AUTHENTICATOR", "snowflake"),
            password=os.environ.get("SNOWFLAKE_PASSWORD"),
            role=os.environ.get("SNOWFLAKE_ROLE", "ANOMALY_AGENT_RO"),
            warehouse=os.environ.get("SNOWFLAKE_WAREHOUSE"),
            database=os.environ.get("SNOWFLAKE_DATABASE"),
            schema=os.environ.get("SNOWFLAKE_SCHEMA"),
        )

    def query(self, sql: str) -> list[dict[str, Any]]:
        cur = self._con.cursor()
        try:
            cur.execute(sql)
            cols = [c[0].lower() for c in cur.description]
            return [dict(zip(cols, row)) for row in cur.fetchall()]
        finally:
            cur.close()
