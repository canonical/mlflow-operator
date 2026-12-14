# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

import json

import pytest

from archival_config import archival_settings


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


def test_native_periodic_task_initializes_stores_and_archives(
    tracking_store, make_trace, tmp_path, monkeypatch
):
    import os
    import subprocess
    import sys

    from mlflow.server.constants import ARTIFACT_ROOT_ENV_VAR, BACKEND_STORE_URI_ENV_VAR
    from mlflow.store.tracking.dbmodels.models import SqlSpan
    from mlflow.utils.workspace_context import ServerWorkspaceContext

    store = tracking_store
    with ServerWorkspaceContext("team"):
        experiment_id = store.create_experiment("scheduled-archive")
        trace_id = make_trace(store, experiment_id, 3, 1000)
    config = tmp_path / "archival.json"
    settings = archival_settings(30, 1)
    settings["location"] = (tmp_path / "archive").as_uri()
    config.write_text(json.dumps({"trace_archival": settings}))
    monkeypatch.setenv(BACKEND_STORE_URI_ENV_VAR, store.db_uri)
    monkeypatch.setenv(ARTIFACT_ROOT_ENV_VAR, store.artifact_root_uri)
    monkeypatch.setenv("MLFLOW_TRACE_ARCHIVAL_CONFIG", str(config))
    # A fresh consumer resolves stores from the environment set by `mlflow server`.
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
from huey import MemoryHuey
from mlflow.server.jobs.utils import register_periodic_tasks
huey = MemoryHuey()
register_periodic_tasks(huey)
task = next(t for t in huey._registry.periodic_tasks if t.name == 'trace_archival_scheduler')
task.execute()
""",
        ],
        env=os.environ.copy(),
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert list((tmp_path / "archive").rglob("traces.pb"))
    with ServerWorkspaceContext("team"):
        assert store.get_trace(trace_id).data.spans[0].name == "retained evidence"
        with store.ManagedSessionMaker() as session:
            assert session.query(SqlSpan).filter_by(trace_id=trace_id).one().content == ""
