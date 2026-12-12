# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

import json
from unittest.mock import Mock

import pytest
from sqlalchemy.exc import OperationalError

import maintenance


@pytest.fixture
def settings(tmp_path):
    archival = tmp_path / "archival.json"
    archival.write_text(
        json.dumps(
            {
                "trace_archival": {
                    "enabled": True,
                    "location": "s3://artifacts/archive",
                    "retention": "30d",
                    "max_traces_per_pass": 100,
                }
            }
        )
    )
    return str(archival)


def test_configuration_check_does_not_open_stores(settings, monkeypatch):
    monkeypatch.setattr(maintenance, "initialize_stores", Mock(side_effect=AssertionError))
    archival, digest = maintenance.load_settings(settings)
    assert archival["trace_archival"]["enabled"] is True
    assert len(digest) == 64
    monkeypatch.setattr(maintenance, "version", lambda _: "3.16.0")
    with pytest.raises(ValueError, match="tested MLflow version"):
        maintenance.load_settings(settings)


def test_owner_holds_one_lock_across_polls(settings, monkeypatch):
    import sqlalchemy

    engine = Mock()
    engine.dialect.name = "postgresql"
    connection = Mock()
    engine.connect.return_value.__enter__ = Mock(return_value=connection)
    engine.connect.return_value.__exit__ = Mock(return_value=False)
    connection.execute.return_value.scalar.return_value = True
    monkeypatch.setattr(sqlalchemy, "create_engine", lambda _: engine)
    monkeypatch.setenv("MLFLOW_BACKEND_STORE_URI", "postgresql://test")
    monkeypatch.setattr(maintenance, "initialize_stores", Mock)
    from mlflow.tracing import trace_archival_service

    monkeypatch.setattr(
        trace_archival_service, "run_trace_archival_scheduler", Mock(return_value=0)
    )
    # Claim, first pass, second pass, stop. The connection is never replaced.
    stop = Mock()
    stop.is_set.side_effect = [False, False, False, False, True]
    maintenance.serve(settings, stop)
    statements = [str(call.args[0]) for call in connection.execute.call_args_list]
    assert sum("pg_try_advisory_lock" in sql for sql in statements) == 1
    assert statements.count("SELECT 1") == 2
    assert [call.args[0] for call in stop.wait.call_args_list] == [300, 300]
    engine.dispose.assert_called_once()


def test_lost_lock_connection_stops_before_work(settings, monkeypatch):
    import sqlalchemy

    engine = Mock()
    engine.dialect.name = "postgresql"
    connection = Mock()
    engine.connect.return_value.__enter__ = Mock(return_value=connection)
    engine.connect.return_value.__exit__ = Mock(return_value=False)
    acquired = Mock()
    acquired.scalar.return_value = True
    connection.execute.side_effect = [acquired, OperationalError("SELECT 1", {}, Exception())]
    monkeypatch.setattr(sqlalchemy, "create_engine", lambda _: engine)
    monkeypatch.setenv("MLFLOW_BACKEND_STORE_URI", "postgresql://test")
    monkeypatch.setattr(maintenance, "initialize_stores", Mock)
    work = Mock()
    from mlflow.tracing import trace_archival_service

    monkeypatch.setattr(trace_archival_service, "run_trace_archival_scheduler", work)
    stop = Mock()
    stop.is_set.return_value = False
    with pytest.raises(OperationalError):
        maintenance.serve(settings, stop)
    work.assert_not_called()
    engine.dispose.assert_called_once()


def test_non_owner_does_no_work(settings, monkeypatch):
    import sqlalchemy

    engine = Mock()
    engine.dialect.name = "postgresql"
    connection = Mock()
    engine.connect.return_value.__enter__ = Mock(return_value=connection)
    engine.connect.return_value.__exit__ = Mock(return_value=False)
    connection.execute.return_value.scalar.return_value = False
    monkeypatch.setattr(sqlalchemy, "create_engine", lambda _: engine)
    monkeypatch.setenv("MLFLOW_BACKEND_STORE_URI", "postgresql://test")
    work = Mock()
    monkeypatch.setattr(maintenance, "initialize_stores", work)
    stop = Mock()
    stop.is_set.side_effect = [False, True, True]
    maintenance.serve(settings, stop)
    work.assert_not_called()


def test_disabled_archival_does_not_connect(settings, monkeypatch):
    from pathlib import Path

    import sqlalchemy

    Path(settings).write_text("")
    connect = Mock(side_effect=AssertionError)
    monkeypatch.setattr(sqlalchemy, "create_engine", connect)
    maintenance.serve(settings, Mock())
    connect.assert_not_called()
