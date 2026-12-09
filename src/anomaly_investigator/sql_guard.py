"""Static checks on model-written SQL before it reaches the warehouse.

Defense in depth: this guard, a read-only connection, and a least-privilege role.
"""

from __future__ import annotations

import re

FORBIDDEN = re.compile(
    r"\b(insert|update|delete|merge|drop|alter|create|replace|truncate|grant|revoke|attach|detach|"
    r"pragma|copy|put|get|call|execute|exec|vacuum|use|set|unload|load)\b",
    re.IGNORECASE,
)
TABLE_REF = re.compile(r"\b(?:from|join)\s+([A-Za-z_][\w.]*)", re.IGNORECASE)
CTE_NAME = re.compile(r"(?:\bwith|,)\s*([A-Za-z_]\w*)\s+as\s*\(", re.IGNORECASE)
DEFAULT_LIMIT = 1000


class SQLRejected(ValueError):
    """Raised with a message the generating agent can use to repair its SQL."""


def _strip(sql: str) -> str:
    sql = re.sub(r"--[^\n]*", " ", sql)
    sql = re.sub(r"/\*.*?\*/", " ", sql, flags=re.DOTALL)
    return sql.strip().rstrip(";").strip()


def _without_literals(sql: str) -> str:
    return re.sub(r"'(?:[^']|'')*'", "''", sql)


def check(sql: str, allowed_tables: frozenset[str]) -> str:
    """Return a safe, LIMITed version of ``sql`` or raise SQLRejected."""
    body = _strip(sql)
    scan = _without_literals(body)
    if not body:
        raise SQLRejected("Empty SQL.")
    if ";" in scan:
        raise SQLRejected("Only a single statement is allowed.")
    if not re.match(r"^(select|with)\b", scan, re.IGNORECASE):
        raise SQLRejected("Only SELECT queries are allowed.")
    if m := FORBIDDEN.search(scan):
        raise SQLRejected(f"Forbidden keyword: {m.group(1).upper()}.")
    ctes = {c.lower() for c in CTE_NAME.findall(scan)}
    referenced = {t.split(".")[-1].lower() for t in TABLE_REF.findall(scan)}
    unknown = referenced - ctes - {t.lower() for t in allowed_tables}
    if unknown:
        raise SQLRejected(f"Table(s) not permitted for this role: {', '.join(sorted(unknown))}.")
    if not re.search(r"\blimit\s+\d+\s*$", scan, re.IGNORECASE):
        body = f"{body}\nLIMIT {DEFAULT_LIMIT}"
    return body
