"""Case memory: past investigations, stored so agents start from what worked before."""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

from .models import Finding


class CaseMemory:
    def __init__(self, path: Path | str = ":memory:") -> None:
        if isinstance(path, Path):
            path.parent.mkdir(parents=True, exist_ok=True)
        self._con = sqlite3.connect(str(path))
        self._con.execute(
            """CREATE TABLE IF NOT EXISTS cases (
                   id INTEGER PRIMARY KEY, metric TEXT, anomaly_date TEXT,
                   root_cause TEXT, summary TEXT, created_at TEXT)"""
        )

    def add(self, finding: Finding, summary: str) -> None:
        self._con.execute(
            "INSERT INTO cases (metric, anomaly_date, root_cause, summary, created_at) VALUES (?,?,?,?,?)",
            (
                finding.metric,
                finding.anomaly_date.isoformat(),
                json.dumps(finding.root_cause),
                summary,
                datetime.now(UTC).isoformat(),
            ),
        )
        self._con.commit()

    def similar(self, metric: str, limit: int = 3) -> list[str]:
        rows = self._con.execute(
            "SELECT anomaly_date, root_cause FROM cases WHERE metric = ? ORDER BY id DESC LIMIT ?",
            (metric, limit),
        ).fetchall()
        return [f"{d}: {', '.join(f'{k}={v}' for k, v in json.loads(rc).items())}" for d, rc in rows]

    def dimension_priors(self, metric: str) -> list[str]:
        """Dimensions that explained past anomalies of this metric, most frequent first."""
        counts: Counter[str] = Counter()
        for (rc,) in self._con.execute("SELECT root_cause FROM cases WHERE metric = ?", (metric,)):
            counts.update(json.loads(rc).keys())
        return [d for d, _ in counts.most_common()]
