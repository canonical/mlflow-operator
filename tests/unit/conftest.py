# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

import pytest


@pytest.fixture
def tracking_store(tmp_path, monkeypatch):
    from mlflow.entities import Workspace
    from mlflow.store.tracking.sqlalchemy_workspace_store import WorkspaceAwareSqlAlchemyStore
    from mlflow.store.workspace.sqlalchemy_store import SqlAlchemyStore as WorkspaceStore

    monkeypatch.setenv("MLFLOW_ENABLE_WORKSPACES", "true")
    uri = f"sqlite:///{tmp_path}/tracking.db"
    monkeypatch.setenv("MLFLOW_WORKSPACE_STORE_URI", uri)
    workspace_store = WorkspaceStore(uri)
    workspace_store.create_workspace(Workspace(name="team"))
    workspace_store.create_workspace(Workspace(name="other"))
    store = WorkspaceAwareSqlAlchemyStore(uri, str(tmp_path / "artifacts"))
    return store


def _make_trace(store, experiment_id, trace_number, end_ms):
    from mlflow.entities import Span
    from opentelemetry.proto.trace.v1.trace_pb2 import Span as ProtoSpan
    from opentelemetry.proto.trace.v1.trace_pb2 import Status

    span = Span.from_otel_proto(
        ProtoSpan(
            trace_id=trace_number.to_bytes(16, "big"),
            span_id=trace_number.to_bytes(8, "big"),
            name="retained evidence",
            start_time_unix_nano=(end_ms - 1) * 1_000_000,
            end_time_unix_nano=end_ms * 1_000_000,
            status=Status(code=Status.STATUS_CODE_OK),
        ),
        location_id=experiment_id,
    )
    store.log_spans(experiment_id, [span])
    return span.trace_id


@pytest.fixture
def make_trace():
    return _make_trace
