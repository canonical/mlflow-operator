# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Fixtures shared by the unit tests."""

from unittest.mock import patch

import pytest
from ops.testing import Harness

from charm import MlflowCharm

MODEL_NAME = "testing"
WORKLOAD_CONTAINER_NAME = "mlflow-server"
EXPORTER_CONTAINER_NAME = "mlflow-prometheus-exporter"


@pytest.fixture(scope="function")
def harness() -> Harness:
    """Create and return Harness for testing."""

    harness = Harness(MlflowCharm)

    harness.set_model_name(MODEL_NAME)

    harness.set_leader(True)

    harness.set_can_connect(WORKLOAD_CONTAINER_NAME, True)
    harness.set_can_connect(EXPORTER_CONTAINER_NAME, True)

    # Make python3 runs noop unless tests specifically override it with their own MagicMock
    harness.handle_exec(WORKLOAD_CONTAINER_NAME, ["python3"], result=0)

    return harness


@pytest.fixture(autouse=True)
def _patch_kubernetes_service_patch():
    """Stub out the lightkube-backed KubernetesServicePatch for every unit test."""
    with patch(
        "charm.KubernetesServicePatch",
        lambda x, y, service_name, service_type, refresh_event: None,
    ):
        yield
