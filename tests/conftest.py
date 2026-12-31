import pytest

from bricksentry import Config, Sentry
from bricksentry.backends.duckdb_backend import DuckDBBackend


@pytest.fixture
def backend():
    b = DuckDBBackend()
    b.execute("CREATE SCHEMA sales; CREATE SCHEMA sales_ci")
    b.execute(
        """
        CREATE TABLE sales.orders AS
        SELECT i AS order_id,
               CASE WHEN i % 3 = 0 THEN 'APAC' ELSE 'EMEA' END AS region,
               (i * 1.5)::DOUBLE AS amount,
               'ok' AS status
        FROM range(1, 1001) t(i)
        """
    )
    return b


@pytest.fixture(autouse=True)
def _isolated_store(tmp_path, monkeypatch):
    """Saved assessments go to a temp folder, never the real home directory."""
    monkeypatch.setenv("BRICKSENTRY_STORE", str(tmp_path / "assessments"))
    monkeypatch.setenv("BRICKSENTRY_LEDGER", str(tmp_path / "previews.jsonl"))


@pytest.fixture
def config():
    return Config.from_dict(
        {
            "sandbox_schema": "sandbox",
            "tables": {"sales.orders": {"keys": ["order_id"], "segment_by": ["region"]}},
            "lineage": {
                "type": "static",
                "edges": {
                    "sales.orders": ["sales.daily_revenue", "dashboard:Revenue Overview"],
                    "sales.daily_revenue": ["job:finance_close"],
                },
                "owners": {"sales.daily_revenue": "finance-team", "sales.orders": "sales-eng"},
                "tags": {"sales.daily_revenue": {"certified": "true"}},
            },
        }
    )


@pytest.fixture
def sentry(backend, config):
    return Sentry(config, backend=backend)


@pytest.fixture(autouse=True)
def _fixed_sample(monkeypatch):
    """Sampled diffs use the unsalted hash in tests, so a test can pick rows outside the sample.
    Production salts every sampled diff (see test_0145.py for the salted path)."""
    monkeypatch.setattr("bricksentry.diff._new_sample_salt", lambda: None)


@pytest.fixture(autouse=True)
def _restore_subprocess(monkeypatch):
    """The MCP server wraps subprocess for the programs it starts; undo that after each test."""
    import subprocess

    monkeypatch.setattr(subprocess.Popen, "__init__", subprocess.Popen.__init__)
    monkeypatch.setattr(subprocess, "run", subprocess.run)


TEST_CONFIG = "test-config"


@pytest.fixture(autouse=True)
def _same_config_everywhere(request, monkeypatch):
    """Most tests preview with one Config object and check with another, or write ledger entries by
    hand. They all count as the same config here; tests marked ``real_config_fingerprint`` (and
    tests/test_0158_advisory.py) use the real comparison."""
    if request.node.get_closest_marker("real_config_fingerprint") or "test_0158_advisory" in request.node.nodeid:
        return
    from bricksentry import ledger

    record = ledger.record
    monkeypatch.setattr(ledger, "config_fingerprint", lambda cfg: TEST_CONFIG)
    monkeypatch.setattr(ledger, "record", lambda entry: record({"config": TEST_CONFIG, **entry}))
