# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

import json

import pytest

from maintenance_config import archival_settings, parse_archival


@pytest.mark.parametrize(
    "days,batch",
    [(-1, 100), (36501, 100), (True, 100), (1.5, 100), (30, 0), (30, 1001), (30, True)],
)
def test_invalid_scalar_options_are_rejected(days, batch):
    with pytest.raises(ValueError):
        archival_settings(days, batch)


def test_scalar_options_render_native_policy():
    assert archival_settings(0, 100) is None
    assert archival_settings(30, 200) == {
        "enabled": True,
        "retention": "30d",
        "interval_seconds": 300,
        "max_traces_per_pass": 200,
    }


def test_archival_requires_bounded_work():
    raw = {
        "trace_archival": {
            "enabled": True,
            "location": "s3://artifacts/archive",
            "retention": "30d",
            "max_traces_per_pass": 100,
        }
    }
    assert parse_archival(json.dumps(raw)) == raw
    del raw["trace_archival"]["max_traces_per_pass"]
    with pytest.raises(ValueError):
        parse_archival(json.dumps(raw))


@pytest.mark.parametrize("raw", ["null", "[]", "{}", "trace_archival: true"])
def test_invalid_archival_settings(raw):
    with pytest.raises(ValueError):
        parse_archival(raw)


def test_archival_is_disabled_by_default():
    assert parse_archival("") is None


def test_native_archive_keeps_trace_readable(tracking_store, make_trace, tmp_path):
    from mlflow.store.tracking.dbmodels.models import SqlSpan
    from mlflow.utils.workspace_context import ServerWorkspaceContext

    store = tracking_store
    with ServerWorkspaceContext("team"):
        experiment_id = store.create_experiment("traces")
        trace_id = make_trace(store, experiment_id, 1, 1000)
        assert (
            store.archive_traces(
                resolved_trace_archival_location=(tmp_path / "archive").as_uri(),
                broader_retention="30d",
                max_traces_per_pass=1,
            )
            == 1
        )
        assert store.get_trace(trace_id).data.spans[0].name == "retained evidence"
        assert list((tmp_path / "archive").rglob("traces.pb"))
        with store.ManagedSessionMaker() as session:
            assert session.query(SqlSpan).filter_by(trace_id=trace_id).one().content == ""


def test_maintenance_initializes_native_scheduler_stores(
    tracking_store, make_trace, tmp_path, monkeypatch
):
    from mlflow.server import handlers, workspace_helpers
    from mlflow.tracing import trace_archival_config, trace_archival_service
    from mlflow.utils.workspace_context import ServerWorkspaceContext

    import maintenance

    store = tracking_store
    with ServerWorkspaceContext("team"):
        experiment_id = store.create_experiment("scheduled-archive")
        trace_id = make_trace(store, experiment_id, 3, 1000)
    config = tmp_path / "archival.json"
    config.write_text(
        json.dumps(
            {
                "trace_archival": {
                    "enabled": True,
                    "location": (tmp_path / "archive").as_uri(),
                    "retention": "30d",
                    "interval_seconds": 1,
                    "max_traces_per_pass": 1,
                }
            }
        )
    )
    monkeypatch.setenv("MLFLOW_BACKEND_STORE_URI", store.db_uri)
    monkeypatch.setenv("MLFLOW_DEFAULT_ARTIFACT_ROOT", store.artifact_root_uri)
    monkeypatch.setenv("MLFLOW_TRACE_ARCHIVAL_CONFIG", str(config))
    monkeypatch.setattr(handlers, "_tracking_store", None)
    monkeypatch.setattr(handlers, "_model_registry_store", None)
    monkeypatch.setattr(workspace_helpers, "_workspace_store", None)
    monkeypatch.setattr(trace_archival_config, "_TRACE_ARCHIVAL_SERVER_CONFIG_CACHE", None)
    monkeypatch.setattr(trace_archival_service, "_TRACE_ARCHIVAL_SCHEDULER_LAST_RUN_MONOTONIC", 0)
    tracking = maintenance.initialize_stores()
    assert tracking.db_uri == store.db_uri
    assert trace_archival_service.run_trace_archival_scheduler() == 1
    with ServerWorkspaceContext("team"):
        assert tracking.get_trace(trace_id).data.spans[0].name == "retained evidence"
