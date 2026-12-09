from pathlib import Path

import pytest

from anomaly_investigator import Investigator, Settings
from anomaly_investigator.llm import MockLLM
from anomaly_investigator.sops import load_sops
from anomaly_investigator.warehouse import SQLiteWarehouse, seed

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="session")
def warehouse(tmp_path_factory):
    return SQLiteWarehouse(seed(tmp_path_factory.mktemp("wh") / "nimbus.db"))


@pytest.fixture
def make_investigator(warehouse):
    def _make(llm=None, **settings):
        settings.setdefault("eval_gate", None)
        return Investigator(llm or MockLLM(), warehouse, load_sops(ROOT / "sops"), settings=Settings(**settings))

    return _make
