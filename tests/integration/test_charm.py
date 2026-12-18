# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.
#

"""Integration tests for MLflow against the s3-credentials interface in ambient mode."""

import json
import logging
import os
import socket
import subprocess
import time
from pathlib import Path
from random import choices
from secrets import token_urlsafe
from string import ascii_lowercase
from uuid import uuid4

import lightkube
import mlflow
import pytest
import requests
import yaml
from charmed_kubeflow_chisme.testing import (
    ISTIO_BEACON_K8S_APP,
    ISTIO_INGRESS_K8S_APP,
    ISTIO_INGRESS_ROUTE_ENDPOINT,
    ISTIO_K8S_APP,
    assert_alert_rules,
    assert_grafana_dashboards,
    assert_logging,
    assert_metrics_endpoint,
    assert_path_reachable_through_ingress,
    assert_security_context,
    generate_container_securitycontext_map,
    get_alert_rules,
    get_grafana_dashboards,
    get_pod_names,
    integrate_with_service_mesh,
)
from charmed_kubeflow_chisme.testing.s3_integration import deploy_and_assert_s3_integrator
from charms_dependencies import DATA_INTEGRATOR, POSTGRESQL_K8S, S3_INTEGRATOR
from helpers import CurlPod
from lightkube.core.exceptions import ApiError
from lightkube.generic_resource import create_namespaced_resource
from lightkube.models.meta_v1 import ObjectMeta
from lightkube.resources.core_v1 import Namespace
from mlflow.artifacts import download_artifacts
from mlflow.tracking import MlflowClient
from mlflow.utils.crypto import DEFAULT_KEK_PASSPHRASE
from pytest_operator.plugin import OpsTest
from tenacity import Retrying, retry, retry_if_exception_type, stop_after_delay, wait_fixed

# TODO: remove if authentication via IAM charms is implemented in integration tests:
from auth_helpers import IDENTITY_HEADER_NAME, TEST_IDENTITY  # isort:skip

logger = logging.getLogger(__name__)

METADATA = yaml.safe_load(Path("./metadata.yaml").read_text())
CHARM_NAME = METADATA["name"]
CONTAINERS_SECURITY_CONTEXT_MAP = generate_container_securitycontext_map(METADATA)
HTTP_PATH = "/"
TEST_EXPERIMENT_NAME = "test-experiment"

# the MLflow resources counted by the Prometheus exporter:
EXPORTER_METRIC_NAMES = (
    "num_experiments",
    "num_runs",
    "num_registered_models",
    "num_prompts",
    "num_model_versions",
    "num_logged_models",
)
# Only experiments should have populated resources by default
EXPORTER_METRIC_NAMES_WITHOUT_DEFAULT_RESOURCES = tuple(
    name for name in EXPORTER_METRIC_NAMES if name != "num_experiments"
)
SPOOFED_IDENTITY = "spoofed-user-identity"
S3_RELATION_NAME = "s3-credentials"
# label enrolling a namespace's workloads in the Istio ambient mesh:
AMBIENT_DATAPLANE_MODE_LABEL = {"istio.io/dataplane-mode": "ambient"}
MISSING_S3_CREDENTIALS_STATUS_MESSAGE = (
    f"Missing {S3_RELATION_NAME} relation. Please relate to `{S3_RELATION_NAME}`."
)
# the Juju user secret holding the passphrase that MLflow encrypts the API keys it stores with,
# which the charm requires via its config option:
ENCRYPTION_PASSPHRASE_SECRET_NAME = "mlflow-encryption-passphrase"
ENCRYPTION_PASSPHRASE_SECRET_KEY = "passphrase"
ENCRYPTION_PASSPHRASE_CONFIG_OPTION = "encryption-passphrase"
MISSING_ENCRYPTION_PASSPHRASE_STATUS_MESSAGE = (
    f"Missing {ENCRYPTION_PASSPHRASE_CONFIG_OPTION} config"
)
# the passphrases in the secret, before and after rotating it:
ENCRYPTION_PASSPHRASE = token_urlsafe(32)
ROTATED_ENCRYPTION_PASSPHRASE = token_urlsafe(32)
# the charm's own read-only check of the API keys stored by MLflow, run in the tracking server's
# container (whose Pebble service has the same name) to find out which passphrases decrypt them:
ENCRYPTION_CHECK_SCRIPT = Path("./src/encryption_check.py").read_text()
TRACKING_SERVER_CONTAINER_NAME = "mlflow-server"
# an API key stored by MLflow, as for an LLM provider:
TEST_API_KEY = "sk-test-0123456789abcdef"


# A second istio-ingress-k8s instance used to verify multiple-ingress support.
SECOND_INGRESS_APP = "istio-ingress-k8s-alt"
ISTIO_K8S_CHANNEL = "1.31/stable"


async def deploy_istio_charm(
    ops_test: OpsTest, charm: str, *options: str, application_name: str | None = None
):
    """Deploy an Istio charm with the Juju CLI; python-libjuju can't deploy Ubuntu 26.04."""
    app_name = application_name or charm
    name_args = (application_name,) if application_name else ()
    await ops_test.juju(
        "deploy",
        charm,
        *name_args,
        "--channel",
        ISTIO_K8S_CHANNEL,
        "--trust",
        *options,
        check=True,
    )
    await ops_test.model.wait_for_idle(
        apps=[app_name],
        raise_on_blocked=False,
        raise_on_error=False,
        wait_for_active=True,
        timeout=60 * 15,
    )


# Name of the HTTPRoute submitted by mlflow (see charm._ingress_config).
INGRESS_ROUTE_NAME = "http-route"
# Gateway listener section for cleartext HTTP on port 80.
HTTP_SECTION_NAME = "http-80"
# Path matched by the mlflow HTTPRoute.
INGRESS_ROUTE_PATH = HTTP_PATH

# for testing user grants across different MLflow workspaces:
GRANTS_FOR_ADMIN = "admin"
GRANTS_FOR_READ_ONLY = "read-only"
RESOURCE_TYPE_FOR_WORKSPACE = "workspace"
TEST_IDENTITY_ALIAS = f"identity-that-aliases-{TEST_IDENTITY}"
UPSTREAM_WORKSPACE_HEADER_NAME = "X-MLFLOW-WORKSPACE"
WORKSPACE_ROLE_PREFIX_IF_CHARM_MANAGED = "charm-mlflow-client-"
WORKSPACE_WITH_ADMIN_ACCESS_INITIAL = "my-initial-writable-workspace"
WORKSPACE_WITH_ADMIN_ACCESS_FINAL = "my-final-writable-workspace"
WORKSPACE_WITH_READ_ONLY_ACCESS_INITIAL = "my-initial-read-only-workspace"
WORKSPACE_WITH_READ_ONLY_ACCESS_FINAL = "my-final-read-only-workspace"

# Gateway API generic resources, resolved at runtime via lightkube.
HTTPROUTE_RESOURCE = create_namespaced_resource(
    "gateway.networking.k8s.io", "v1", "HTTPRoute", "httproutes"
)
GATEWAY_RESOURCE = create_namespaced_resource(
    "gateway.networking.k8s.io", "v1", "Gateway", "gateways"
)


class _PortForward:
    """Context manager wrapping a `kubectl port-forward` to the tracking server's K8s Service."""

    def __init__(self, namespace: str, port: str, charm_name: str = CHARM_NAME):
        self._charm_name = charm_name
        self._namespace = namespace
        self._port = port
        self._process = None

    def __enter__(self) -> str:
        self._process = subprocess.Popen(
            [
                "kubectl",
                "-n",
                self._namespace,
                "port-forward",
                f"svc/{self._charm_name}",
                f"{self._port}:{self._port}",
            ]
        )
        self._wait_until_forwarded_local_port_accepts_connections()
        return f"http://localhost:{self._port}"

    def __exit__(self, *exc):
        if self._process is not None:
            self._process.terminate()

    @retry(
        stop=stop_after_delay(60),
        wait=wait_fixed(0.2),
        retry=retry_if_exception_type(ConnectionError),
        reraise=True,
    )
    def _wait_until_forwarded_local_port_accepts_connections(self) -> None:
        """Block until the forwarded local port accepts connections."""
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.settimeout(1)
            if probe.connect_ex(("localhost", int(self._port))) != 0:
                raise ConnectionError(
                    f"port-forward to svc/{self._charm_name}:{self._port} was not ready in time"
                )


async def _get_application_status(ops_test: OpsTest):
    """Return the status of the charm's application, as reported by Juju.

    Unlike `Application.status`, which python-libjuju derives locally from the units when the
    charm does not set any, this is the status that Juju itself derives for the application.
    """
    full_status = await ops_test.model.get_status()
    return full_status.applications[CHARM_NAME].status


def _tracking_server_waypoint_principal(namespace: str) -> str:
    """SPIFFE principal of the platform waypoint proxy, for the tracking server restriction.

    Only the platform waypoint proxy is listed: it is the identity mlflow's ztunnel sees for
    in-mesh traffic. Ingress traffic is already permitted by the L4
    AuthorizationPolicy that istio-ingress-k8s creates for the backend when related, so the ingress
    gateway's principal is not needed here.
    """
    # the waypoint's service account is `<model>-<beacon-app>-waypoint`:
    waypoint_service_account = f"{namespace}-{ISTIO_BEACON_K8S_APP}-waypoint"
    return f"cluster.local/ns/{namespace}/sa/{waypoint_service_account}"


def _check_stored_api_keys(namespace: str, passphrases: dict[str, str]) -> dict:
    """Return the KEK versions of the API keys stored by MLflow and which passphrases decrypt them.

    Runs the charm's own check script in the tracking server's container, in the context of its
    Pebble service, so that the script gets the server's environment (e.g. the database URI).
    """
    pod_name = get_pod_names(namespace, CHARM_NAME)[0]
    result = subprocess.run(
        [
            "kubectl",
            "-n",
            namespace,
            "exec",
            pod_name,
            "-c",
            TRACKING_SERVER_CONTAINER_NAME,
            "--",
            "/charm/bin/pebble",
            "exec",
            "--context",
            TRACKING_SERVER_CONTAINER_NAME,
            "--env",
            f"PASSPHRASES={json.dumps(passphrases)}",
            "--",
            "python3",
            "-c",
            ENCRYPTION_CHECK_SCRIPT,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    # the result is printed on the last line, after any logs:
    return json.loads(result.stdout.strip().splitlines()[-1])


def _store_api_key(tracking_server_url: str, name: str) -> None:
    """Store an API key, as for an LLM provider, through the tracking server."""
    response = requests.post(
        f"{tracking_server_url}/api/3.0/mlflow/gateway/secrets/create",
        json={
            "secret_name": name,
            "secret_value": {"api_key": TEST_API_KEY},
            "provider": "openai",
        },
        # TODO: remove if authentication via IAM charms is implemented in integration tests:
        headers={IDENTITY_HEADER_NAME: TEST_IDENTITY},
    )
    assert response.status_code == 200, response.text


@pytest.fixture(scope="session")
def lightkube_client() -> lightkube.Client:
    client = lightkube.Client(field_manager=CHARM_NAME)
    return client


@pytest.fixture(scope="function")
def out_of_mesh_namespace(lightkube_client: lightkube.Client) -> str:
    """Create a namespace that is not enrolled in the ambient mesh, cleaned up after the test."""
    namespace = f"mlflow-outsider-{''.join(choices(ascii_lowercase, k=6))}"
    lightkube_client.create(Namespace(metadata=ObjectMeta(name=namespace)))
    yield namespace
    try:
        lightkube_client.delete(Namespace, namespace)
    except ApiError:
        pass


@pytest.fixture
def curl_pod(request) -> CurlPod:
    """Yield a curl pod in the namespace given by the named fixture, deleting it afterwards."""
    namespace = request.getfixturevalue(request.param)
    with CurlPod(namespace) as pod:
        yield pod


async def assert_ui_is_accessible(ops_test: OpsTest):
    """Verify that UI is accessible through the ingress gateway."""
    await assert_path_reachable_through_ingress(
        http_path=HTTP_PATH,
        # TODO: remove if authentication via IAM charms is implemented in integration tests:
        headers={IDENTITY_HEADER_NAME: TEST_IDENTITY},
        namespace=ops_test.model.name,
        expected_content_type="text/html",
        expected_response_text="MLflow",
    )


@pytest.fixture(scope="module")
def in_mesh_namespace(lightkube_client: lightkube.Client) -> str:
    """Create a namespace enrolled in the ambient mesh, cleaned up after the test module."""
    namespace = f"mlflow-mesh-{str(uuid4()).split('-')[0]}"  # first portion of uuid
    lightkube_client.create(
        Namespace(metadata=ObjectMeta(name=namespace, labels=AMBIENT_DATAPLANE_MODE_LABEL))
    )
    yield namespace
    try:
        lightkube_client.delete(Namespace, namespace)
    except ApiError:
        pass


class TestCharm:
    @staticmethod
    def generate_random_string(length: int = 4):
        """Returns a random string of lower case alphabetic characters and given length."""
        return "".join(choices(ascii_lowercase, k=length))

    async def test_mesh_and_ingress_integrations(self, ops_test: OpsTest):
        """Setup Istio in ambient mode to include MLflow and any subsidiary charms in the mesh.

        The tracking server is also restricted to in-mesh source principals here, so the rest of
        the ambient suite exercises the charm under that authorization policy.
        """
        await deploy_istio_charm(ops_test, ISTIO_K8S_APP, "--config", "platform=")
        await deploy_istio_charm(ops_test, ISTIO_INGRESS_K8S_APP)
        await deploy_istio_charm(ops_test, ISTIO_BEACON_K8S_APP, "--config", "model-on-mesh=true")
        await integrate_with_service_mesh(CHARM_NAME, ops_test.model)
        # restrict the tracking server to the platform waypoint's identity (in-mesh traffic); the
        # ingress gateway is allowed separately by istio-ingress-k8s's own L4 policy:
        await ops_test.model.applications[CHARM_NAME].set_config(
            {
                "istio_waypoint_principal": _tracking_server_waypoint_principal(
                    ops_test.model_name
                ),
            }
        )

        await ops_test.model.wait_for_idle(
            apps=[CHARM_NAME],
            status="blocked",
            raise_on_blocked=False,
            raise_on_error=False,
            timeout=600,
            idle_period=60,
        )

        # the service-mesh gate is satisfied; the charm must now block on the next missing
        # prerequisite in the pipeline (s3-credentials), not on service-mesh:
        unit = ops_test.model.applications[CHARM_NAME].units[0]
        assert unit.workload_status == "blocked"
        assert unit.workload_status_message == MISSING_S3_CREDENTIALS_STATUS_MESSAGE

    @pytest.mark.abort_on_fail
    async def test_add_s3_and_db_relation_expect_active(self, ops_test: OpsTest):
        """With S3 and the database related, the charm still requires the encryption passphrase,
        and gets active once it is configured."""
        await deploy_and_assert_s3_integrator(
            ops_test.model, add_ca_chain=True, s3_integrator=S3_INTEGRATOR
        )
        await ops_test.model.deploy(
            POSTGRESQL_K8S.charm,
            channel=POSTGRESQL_K8S.channel,
            series="jammy",
            config=POSTGRESQL_K8S.config,
            trust=POSTGRESQL_K8S.trust,
        )
        await ops_test.model.wait_for_idle(
            apps=[S3_INTEGRATOR.charm, POSTGRESQL_K8S.charm],
            status="active",
            raise_on_blocked=False,
            raise_on_error=False,
            timeout=1200,
        )
        await ops_test.model.integrate(
            f"{S3_INTEGRATOR.charm}:{S3_RELATION_NAME}", f"{CHARM_NAME}:{S3_RELATION_NAME}"
        )
        await ops_test.model.integrate(POSTGRESQL_K8S.charm, CHARM_NAME)

        unit = ops_test.model.applications[CHARM_NAME].units[0]
        await ops_test.model.block_until(
            lambda: unit.workload_status_message == MISSING_ENCRYPTION_PASSPHRASE_STATUS_MESSAGE,
            timeout=600,
        )
        assert unit.workload_status == "blocked"
        # the unit's status propagates to the application:
        application_status = await _get_application_status(ops_test)
        assert application_status.status == "blocked"
        assert application_status.info == MISSING_ENCRYPTION_PASSPHRASE_STATUS_MESSAGE

        # configuring the passphrase in a Juju user secret granted to the charm:
        secret_uri = await ops_test.model.add_secret(
            name=ENCRYPTION_PASSPHRASE_SECRET_NAME,
            data_args=[f"{ENCRYPTION_PASSPHRASE_SECRET_KEY}={ENCRYPTION_PASSPHRASE}"],
        )
        await ops_test.model.grant_secret(ENCRYPTION_PASSPHRASE_SECRET_NAME, CHARM_NAME)
        await ops_test.model.applications[CHARM_NAME].set_config(
            {ENCRYPTION_PASSPHRASE_CONFIG_OPTION: secret_uri}
        )

        await ops_test.model.wait_for_idle(
            apps=[CHARM_NAME],
            status="active",
            raise_on_blocked=False,
            raise_on_error=False,
            timeout=600,
            idle_period=60,
        )
        assert unit.workload_status == "active"
        assert (await _get_application_status(ops_test)).status == "active"

    @pytest.mark.abort_on_fail
    async def test_rotation_keeps_stored_api_key_decryptable(self, ops_test: OpsTest):
        """An API key stored through the tracking server is encrypted with the configured
        passphrase and, once the secret is updated with a new one, is migrated to it, while the
        restarted server stores new API keys with it."""
        config = await ops_test.model.applications[CHARM_NAME].get_config()
        tracking_server_port = config["mlflow_port"]["value"]

        with _PortForward(ops_test.model_name, tracking_server_port) as tracking_server_url:
            _store_api_key(tracking_server_url, "api-key-before-rotation")

        # stored with the configured passphrase rather than MLflow's default one:
        assert _check_stored_api_keys(
            ops_test.model_name,
            {"configured": ENCRYPTION_PASSPHRASE, "default": DEFAULT_KEK_PASSPHRASE},
        ) == {"versions": [1], "decrypting": ["configured"]}

        await ops_test.model.update_secret(
            name=ENCRYPTION_PASSPHRASE_SECRET_NAME,
            data_args=[f"{ENCRYPTION_PASSPHRASE_SECRET_KEY}={ROTATED_ENCRYPTION_PASSPHRASE}"],
        )
        await ops_test.model.wait_for_idle(
            apps=[CHARM_NAME],
            status="active",
            raise_on_blocked=False,
            raise_on_error=False,
            timeout=600,
            idle_period=60,
        )

        passphrases = {
            "previous": ENCRYPTION_PASSPHRASE,
            "rotated": ROTATED_ENCRYPTION_PASSPHRASE,
        }
        expected = {"versions": [2], "decrypting": ["rotated"]}

        # Check the migrated key before a new key can satisfy the assertion on its own.
        assert _check_stored_api_keys(ops_test.model_name, passphrases) == expected

        with _PortForward(ops_test.model_name, tracking_server_port) as tracking_server_url:
            _store_api_key(tracking_server_url, "api-key-after-rotation")

        assert _check_stored_api_keys(ops_test.model_name, passphrases) == expected

    @pytest.mark.parametrize("container_name", list(CONTAINERS_SECURITY_CONTEXT_MAP.keys()))
    async def test_container_security_context(
        self,
        ops_test: OpsTest,
        lightkube_client: lightkube.Client,
        container_name: str,
    ):
        """Test that the security context is correctly set for charms and their workloads.

        Verify that all pods' and containers' specs define the expected security contexts, with
        particular emphasis on user IDs and group IDs.
        """
        pod_name = get_pod_names(ops_test.model.name, CHARM_NAME)[0]
        assert_security_context(
            lightkube_client,
            pod_name,
            container_name,
            CONTAINERS_SECURITY_CONTEXT_MAP,
            ops_test.model.name,
        )

    async def test_alert_rules(self, ops_test: OpsTest):
        """Test check charm alert rules and rules defined in relation data bag."""
        app = ops_test.model.applications[CHARM_NAME]
        alert_rules = get_alert_rules()
        logger.info("found alert_rules: %s", alert_rules)
        await assert_alert_rules(app, alert_rules)

    async def test_grafana_dashboards(self, ops_test: OpsTest):
        """Test Grafana dashboards are defined in relation data bag."""
        app = ops_test.model.applications[CHARM_NAME]
        dashboards = get_grafana_dashboards()
        logger.info("found dashboards: %s", dashboards)
        await assert_grafana_dashboards(app, dashboards)

    async def test_metrics_endpoint(self, ops_test: OpsTest):
        """Test metrics_endpoints are defined in relation data bag and their accessibility.

        This function gets all the metrics_endpoints from the relation data bag, checks if
        they are available from the grafana-agent-k8s charm and finally compares them with the
        ones provided to the function.

        Only the exporter is scraped, as it also re-exposes the tracking server's traffic metrics.
        """
        app = ops_test.model.applications[CHARM_NAME]
        await assert_metrics_endpoint(app, metrics_port=8000, metrics_path="/metrics")

    async def test_logging(self, ops_test: OpsTest):
        """Test logging is defined in relation data bag."""
        app = ops_test.model.applications[CHARM_NAME]
        await assert_logging(app)

    @retry(stop=stop_after_delay(300), wait=wait_fixed(10))
    @pytest.mark.abort_on_fail
    async def test_can_connect_exporter_and_get_metrics(self, ops_test: OpsTest):
        """The exporter serves the MLflow resource counts and the tracking server's traffic metrics.

        At this point no MLflow resource has been created yet, apart from the default experiment.
        """
        config = await ops_test.model.applications[CHARM_NAME].get_config()
        exporter_port = config["mlflow_prometheus_exporter_port"]["value"]
        # while port-forwarding the metrics exporter for ease of access:
        with _PortForward(ops_test.model_name, exporter_port) as metrics_exporter_url:
            response = requests.get(f"{metrics_exporter_url}/metrics")
        assert response.status_code == 200
        metric_lines = response.text.splitlines()

        # the counts per workspace are reported, proving that the exporter authenticates as the
        # metrics reader and that the latter can list the workspaces
        for metric_name in EXPORTER_METRIC_NAMES:
            assert any(
                line.startswith(f'mlflow_workspace_metric{{metric_name="{metric_name}",')
                for line in metric_lines
            ), f"No per-workspace {metric_name} reported"

        # the deployment-level totals are reported, which only happens for a count successfully
        # collected in every workspace, proving that the metrics reader can read all of them
        for metric_name in EXPORTER_METRIC_NAMES:
            assert any(
                line.startswith(f'mlflow_metric{{metric_name="{metric_name}"}} ')
                for line in metric_lines
            ), f"No deployment-level {metric_name} reported"
        for metric_name in EXPORTER_METRIC_NAMES_WITHOUT_DEFAULT_RESOURCES:
            assert f'mlflow_metric{{metric_name="{metric_name}"}} 0.0' in metric_lines

        # the tracking server's traffic metrics are re-exposed
        assert any(line.startswith("mlflow_http_request_total{") for line in metric_lines)

    @pytest.mark.abort_on_fail
    async def test_deploy_data_integrator(self, ops_test: OpsTest):
        """Deploy a data-integrator instance, for user grants in subsequent tests."""
        await ops_test.model.deploy(
            DATA_INTEGRATOR.charm,
            channel=DATA_INTEGRATOR.channel,
            config=DATA_INTEGRATOR.config,
            trust=DATA_INTEGRATOR.trust,
        )
        await ops_test.model.wait_for_idle(
            apps=[DATA_INTEGRATOR.charm], status="blocked", timeout=600, idle_period=60
        )

    @pytest.mark.abort_on_fail
    async def test_configure_workspace_grants_of_user(self, ops_test: OpsTest):
        """Configure workspace grants for the test user by relating data-integrator."""
        await ops_test.model.applications[DATA_INTEGRATOR.charm].set_config(
            {
                "entity-name": TEST_IDENTITY,
                "entity-permissions": json.dumps(
                    [
                        {
                            "resource_type": RESOURCE_TYPE_FOR_WORKSPACE,
                            "resource_name": WORKSPACE_WITH_ADMIN_ACCESS_INITIAL,
                            "privileges": [GRANTS_FOR_ADMIN],
                        },
                        {
                            "resource_type": RESOURCE_TYPE_FOR_WORKSPACE,
                            "resource_name": WORKSPACE_WITH_READ_ONLY_ACCESS_INITIAL,
                            "privileges": [GRANTS_FOR_READ_ONLY],
                        },
                    ]
                ),
            }
        )
        await ops_test.model.integrate(
            f"{DATA_INTEGRATOR.charm}:mlflow", f"{CHARM_NAME}:mlflow-client"
        )

        await ops_test.model.wait_for_idle(
            apps=[CHARM_NAME, DATA_INTEGRATOR.charm], status="active", timeout=600, idle_period=60
        )

    @pytest.mark.abort_on_fail
    async def test_get_credentials_returns_correct_grants(self, ops_test: OpsTest):
        """The requirer's get-credentials action returns the provisioned workspace grants."""
        unit = ops_test.model.applications[DATA_INTEGRATOR.charm].units[0]
        action = await unit.run_action("get-credentials")
        result = await action.wait()

        assert result.results.get("ok") in (True, "True")
        mlflow_credentials = result.results["mlflow"]
        assert mlflow_credentials["username"] == TEST_IDENTITY
        assert json.loads(mlflow_credentials["grants"]) == {
            WORKSPACE_WITH_ADMIN_ACCESS_INITIAL: GRANTS_FOR_ADMIN,
            WORKSPACE_WITH_READ_ONLY_ACCESS_INITIAL: GRANTS_FOR_READ_ONLY,
        }

    @pytest.mark.abort_on_fail
    async def test_configured_workspace_grants_are_defined(self, ops_test: OpsTest):
        """The configured workspace grants are defined for the test user."""
        config = await ops_test.model.applications[CHARM_NAME].get_config()
        tracking_server_port = config["mlflow_port"]["value"]

        # while port-forwarding the tracking server for ease of access:
        with _PortForward(ops_test.model_name, tracking_server_port) as tracking_server_url:
            current_user = requests.get(
                f"{tracking_server_url}/api/2.0/mlflow/users/current",
                headers={IDENTITY_HEADER_NAME: TEST_IDENTITY},
            )
            assert current_user.status_code == 200
            assert current_user.json()["user"]["username"] == TEST_IDENTITY

            # asserting workspace grants are correctly defined:
            roles = requests.get(
                f"{tracking_server_url}/api/3.0/mlflow/users/roles/list",
                params={"username": TEST_IDENTITY},
                headers={IDENTITY_HEADER_NAME: TEST_IDENTITY},
            )
            assert roles.status_code == 200
            charm_managed_workspace_roles = [
                role
                for role in roles.json()["roles"]
                if role["name"].startswith(WORKSPACE_ROLE_PREFIX_IF_CHARM_MANAGED)
            ]
            for role in charm_managed_workspace_roles:
                role_permissions = role["permissions"]
                role_workspace = role["workspace"]
                for permission in role_permissions:
                    if role_workspace == WORKSPACE_WITH_ADMIN_ACCESS_INITIAL:
                        assert permission["permission"] == "MANAGE"
                    elif role_workspace == WORKSPACE_WITH_READ_ONLY_ACCESS_INITIAL:
                        assert permission["permission"] == "READ"
                    else:
                        assert False, f"Unexpected workspace '{role_workspace}' in granted roles."

    @pytest.mark.abort_on_fail
    @pytest.mark.parametrize(
        "selected_workspace,is_write_operation,expected_response_status_code",
        [
            (WORKSPACE_WITH_ADMIN_ACCESS_INITIAL, False, 200),
            (WORKSPACE_WITH_ADMIN_ACCESS_INITIAL, True, 200),
            (WORKSPACE_WITH_READ_ONLY_ACCESS_INITIAL, False, 200),
            (WORKSPACE_WITH_READ_ONLY_ACCESS_INITIAL, True, 403),
        ],
    )
    async def test_configured_workspace_grants_take_effect(
        self,
        ops_test: OpsTest,
        selected_workspace: str,
        is_write_operation: bool,
        expected_response_status_code: int,
    ):
        """The configured workspace grants take effect for the test user."""
        config = await ops_test.model.applications[CHARM_NAME].get_config()
        tracking_server_port = config["mlflow_port"]["value"]

        # while port-forwarding the tracking server for ease of access:
        with _PortForward(ops_test.model_name, tracking_server_port) as tracking_server_url:
            request_headers = {
                UPSTREAM_WORKSPACE_HEADER_NAME: selected_workspace,
                # TODO: remove if authentication via IAM charms is implemented in integration
                # tests:
                IDENTITY_HEADER_NAME: TEST_IDENTITY,
            }
            if is_write_operation:
                response = requests.post(
                    f"{tracking_server_url}/api/2.0/mlflow/experiments/create",
                    # NOTE: the resulting experiment is actually created only once (when write
                    # requests and with admin grants), so the write request does not need to be
                    # idempotent:
                    json={"name": "experiment-to-test-grants-take-effect"},
                    headers=request_headers,
                )
            else:
                response = requests.get(
                    f"{tracking_server_url}/api/2.0/mlflow/experiments/search",
                    params={"max_results": 100},
                    headers=request_headers,
                )
            assert response.status_code == expected_response_status_code, response.text

    @pytest.mark.abort_on_fail
    async def test_update_workspace_grants_of_user(self, ops_test: OpsTest):
        """Update workspace grants for the test user by reconfiguring data-integrator."""
        await ops_test.model.applications[DATA_INTEGRATOR.charm].set_config(
            {
                "entity-name": TEST_IDENTITY,
                "entity-permissions": json.dumps(
                    [
                        {
                            "resource_type": RESOURCE_TYPE_FOR_WORKSPACE,
                            "resource_name": WORKSPACE_WITH_ADMIN_ACCESS_FINAL,
                            "privileges": [GRANTS_FOR_ADMIN],
                        },
                        {
                            "resource_type": RESOURCE_TYPE_FOR_WORKSPACE,
                            "resource_name": WORKSPACE_WITH_READ_ONLY_ACCESS_FINAL,
                            "privileges": [GRANTS_FOR_READ_ONLY],
                        },
                    ]
                ),
            }
        )
        await ops_test.model.wait_for_idle(
            apps=[CHARM_NAME, DATA_INTEGRATOR.charm], status="active", timeout=600, idle_period=60
        )

    @pytest.mark.abort_on_fail
    async def test_get_credentials_returns_updated_grants(self, ops_test: OpsTest):
        """The requirer's get-credentials action returns the updated workspace grants."""
        unit = ops_test.model.applications[DATA_INTEGRATOR.charm].units[0]
        action = await unit.run_action("get-credentials")
        result = await action.wait()

        assert result.results.get("ok") in (True, "True")
        mlflow_credentials = result.results["mlflow"]
        assert mlflow_credentials["username"] == TEST_IDENTITY
        assert json.loads(mlflow_credentials["grants"]) == {
            WORKSPACE_WITH_ADMIN_ACCESS_FINAL: GRANTS_FOR_ADMIN,
            WORKSPACE_WITH_READ_ONLY_ACCESS_FINAL: GRANTS_FOR_READ_ONLY,
        }

    @pytest.mark.abort_on_fail
    async def test_updated_workspace_grants_are_defined(self, ops_test: OpsTest):
        """The updated workspace grants are defined for the test user."""
        config = await ops_test.model.applications[CHARM_NAME].get_config()
        tracking_server_port = config["mlflow_port"]["value"]

        # while port-forwarding the tracking server for ease of access:
        with _PortForward(ops_test.model_name, tracking_server_port) as tracking_server_url:
            current_user = requests.get(
                f"{tracking_server_url}/api/2.0/mlflow/users/current",
                headers={IDENTITY_HEADER_NAME: TEST_IDENTITY},
            )
            assert current_user.status_code == 200
            assert current_user.json()["user"]["username"] == TEST_IDENTITY

            # asserting workspace grants are correctly defined:
            roles = requests.get(
                f"{tracking_server_url}/api/3.0/mlflow/users/roles/list",
                params={"username": TEST_IDENTITY},
                headers={IDENTITY_HEADER_NAME: TEST_IDENTITY},
            )
            assert roles.status_code == 200
            charm_managed_workspace_roles = [
                role
                for role in roles.json()["roles"]
                if role["name"].startswith(WORKSPACE_ROLE_PREFIX_IF_CHARM_MANAGED)
            ]
            for role in charm_managed_workspace_roles:
                role_permissions = role["permissions"]
                role_workspace = role["workspace"]
                for permission in role_permissions:
                    if role_workspace == WORKSPACE_WITH_ADMIN_ACCESS_FINAL:
                        assert permission["permission"] == "MANAGE"
                    elif role_workspace == WORKSPACE_WITH_READ_ONLY_ACCESS_FINAL:
                        assert permission["permission"] == "READ"
                    else:
                        assert False, f"Unexpected workspace '{role_workspace}' in granted roles."

    @pytest.mark.abort_on_fail
    async def test_workspace_grant_tier_change_takes_effect(self, ops_test: OpsTest):
        """A user's tier change within a retained workspace takes effect, leaving no stale grants.

        A tier change reuses the same charm-owned role, so the reconcile must reset that role's
        permissions to exactly the new tier: downgrading from admin to read-only must revoke the
        write access there, and re-upgrading back to admin must restore it.
        """
        config = await ops_test.model.applications[CHARM_NAME].get_config()
        tracking_server_port = config["mlflow_port"]["value"]

        async def _set_writable_workspace_tier(tier: str) -> None:
            await ops_test.model.applications[DATA_INTEGRATOR.charm].set_config(
                {
                    "entity-name": TEST_IDENTITY,
                    "entity-permissions": json.dumps(
                        [
                            {
                                "resource_type": RESOURCE_TYPE_FOR_WORKSPACE,
                                "resource_name": WORKSPACE_WITH_ADMIN_ACCESS_FINAL,
                                "privileges": [tier],
                            },
                            {
                                "resource_type": RESOURCE_TYPE_FOR_WORKSPACE,
                                "resource_name": WORKSPACE_WITH_READ_ONLY_ACCESS_FINAL,
                                "privileges": [GRANTS_FOR_READ_ONLY],
                            },
                        ]
                    ),
                }
            )
            await ops_test.model.wait_for_idle(
                apps=[CHARM_NAME, DATA_INTEGRATOR.charm],
                status="active",
                timeout=600,
                idle_period=60,
            )

        def _create_experiment(experiment_name: str):
            with _PortForward(ops_test.model_name, tracking_server_port) as tracking_server_url:
                return requests.post(
                    f"{tracking_server_url}/api/2.0/mlflow/experiments/create",
                    json={"name": experiment_name},
                    headers={
                        UPSTREAM_WORKSPACE_HEADER_NAME: WORKSPACE_WITH_ADMIN_ACCESS_FINAL,
                        IDENTITY_HEADER_NAME: TEST_IDENTITY,
                    },
                )

        # the user starts as admin on the writable workspace, as left by the grant-update tests:
        response = _create_experiment("experiment-before-tier-downgrade")
        assert response.status_code == 200, response.text

        # downgrading that workspace to read-only must revoke the granted write access there:
        await _set_writable_workspace_tier(GRANTS_FOR_READ_ONLY)
        response = _create_experiment("experiment-after-tier-downgrade")
        assert response.status_code == 403, response.text

        # re-upgrading back to admin must restore the write access (and the final grant state):
        await _set_writable_workspace_tier(GRANTS_FOR_ADMIN)
        response = _create_experiment("experiment-after-tier-reupgrade")
        assert response.status_code == 200, response.text

    @pytest.mark.abort_on_fail
    async def test_can_create_experiment_with_mlflow_library_via_port_forward(
        self, ops_test: OpsTest
    ):
        """Create an experiment with the MLflow client through kubectl port-forward."""
        config = await ops_test.model.applications[CHARM_NAME].get_config()
        mlflow_port = config["mlflow_port"]["value"]
        # while port-forwarding the tracking server for ease of access:
        with _PortForward(ops_test.model_name, mlflow_port) as tracking_server_url:
            response = requests.get(
                tracking_server_url,
                # TODO: remove if authentication via IAM charms is implemented in integration tests:
                headers={IDENTITY_HEADER_NAME: TEST_IDENTITY},
            )
            assert response.status_code == 200
            client = MlflowClient(tracking_uri=tracking_server_url)
            mlflow.set_workspace(WORKSPACE_WITH_ADMIN_ACCESS_FINAL)
            try:
                client.create_experiment(TEST_EXPERIMENT_NAME)
                all_experiments = client.search_experiments()
            finally:
                mlflow.set_workspace(None)
            assert (
                len(list(filter(lambda e: e.name == TEST_EXPERIMENT_NAME, all_experiments))) == 1
            )

    @pytest.mark.abort_on_fail
    @pytest.mark.parametrize("identity", [TEST_IDENTITY, "newly-seen-identity"])
    async def test_user_identity_and_grants_before_aliases(self, ops_test: OpsTest, identity: str):
        """Test the MLflow user's associated identity and grants before configuring aliases.

        Assert the MLflow user is always associated to the expected identity, and that it has the
        expected tenant RBAC when the identity is the one preconfigured by the charm while it has
        no grants when the identity is a newly seen one.
        """
        # port-forwarding the tracking server:
        config = await ops_test.model.applications[CHARM_NAME].get_config()
        mlflow_port = config["mlflow_port"]["value"]
        # while port-forwarding the tracking server for ease of access:
        with _PortForward(ops_test.model_name, mlflow_port) as tracking_server_url:
            # getting information about the current, implicitly authenticated MLflow user:
            current_user_response = requests.get(
                f"{tracking_server_url}/api/2.0/mlflow/users/current",
                # TODO: remove if authentication via IAM charms is implemented in integration tests:
                headers={IDENTITY_HEADER_NAME: identity},
            )
            assert current_user_response.status_code == 200
            current_user_username = current_user_response.json()["user"]["username"]

            # asserting the current MLflow user corresponds to the expected external identity:
            assert current_user_username == identity

            # getting roles for the current MLflow user:
            current_roles_response = requests.get(
                f"{tracking_server_url}/api/3.0/mlflow/users/roles/list",
                params={"username": current_user_username},
                # TODO: remove if authentication via IAM charms is implemented in integration tests:
                headers={IDENTITY_HEADER_NAME: identity},  # same as requested user
            )
            assert current_roles_response.status_code == 200
            user_roles = current_roles_response.json()["roles"]

            charm_managed_workspace_roles = [
                role
                for role in user_roles
                if role["name"].startswith(WORKSPACE_ROLE_PREFIX_IF_CHARM_MANAGED)
            ]
            # when the identity is the test identity the charm preconfigured:
            if identity == TEST_IDENTITY:
                # asserting the MLflow user is granted only the expected tenants (workspaces):
                for role in charm_managed_workspace_roles:
                    assert role["workspace"] in (
                        WORKSPACE_WITH_ADMIN_ACCESS_FINAL,
                        WORKSPACE_WITH_READ_ONLY_ACCESS_FINAL,
                    )
            # when the identity is a newly seen one:
            else:
                # asserting the MLflow user has no grants:
                assert charm_managed_workspace_roles == []

    @pytest.mark.abort_on_fail
    async def test_configure_identity_aliases(self, ops_test: OpsTest):
        """Test that the charm gets active after configuring valid identity aliases."""
        await ops_test.model.applications[CHARM_NAME].set_config(
            # configuring a single identity alias to the one the charm preconfigured:
            {"identity_aliases": f"{TEST_IDENTITY_ALIAS}: {TEST_IDENTITY}\n"}
        )

        await ops_test.model.wait_for_idle(
            apps=[CHARM_NAME],
            status="active",
            raise_on_blocked=False,
            raise_on_error=False,
            timeout=60 * 10,
            idle_period=60,
        )
        assert ops_test.model.applications[CHARM_NAME].units[0].workload_status == "active"

    @pytest.mark.abort_on_fail
    @pytest.mark.parametrize(
        "identity", [TEST_IDENTITY, TEST_IDENTITY_ALIAS, "newly-seen-identity"]
    )
    async def test_user_identity_and_grants_after_aliases(self, ops_test: OpsTest, identity: str):
        """Test the MLflow user's associated identity and grants after configuring aliases.

        Assert the MLflow user is always associated to the expected identity, and that it has the
        expected tenant RBAC when the identity is either the one preconfigured by the charm or an
        alias of its, while it has no grants when the identity is a newly seen one with no aliases.
        """
        # port-forwarding the tracking server:
        config = await ops_test.model.applications[CHARM_NAME].get_config()
        mlflow_port = config["mlflow_port"]["value"]
        # while port-forwarding the tracking server for ease of access:
        with _PortForward(ops_test.model_name, mlflow_port) as tracking_server_url:
            # getting information about the current, implicitly authenticated MLflow user:
            current_user_response = requests.get(
                f"{tracking_server_url}/api/2.0/mlflow/users/current",
                # TODO: remove if authentication via IAM charms is implemented in integration tests:
                headers={IDENTITY_HEADER_NAME: identity},
            )
            assert current_user_response.status_code == 200
            current_user_username = current_user_response.json()["user"]["username"]

            # asserting the current MLflow user corresponds to the expected external identity:
            if identity == TEST_IDENTITY_ALIAS:
                assert current_user_username == TEST_IDENTITY  # because aliasing another identity
            else:
                assert current_user_username == identity

            # getting roles for the current MLflow user:
            current_roles_response = requests.get(
                f"{tracking_server_url}/api/3.0/mlflow/users/roles/list",
                params={"username": current_user_username},
                # TODO: remove if authentication via IAM charms is implemented in integration tests:
                headers={IDENTITY_HEADER_NAME: identity},  # same as requested user
            )
            assert current_roles_response.status_code == 200
            user_roles = current_roles_response.json()["roles"]

            charm_managed_workspace_roles = [
                role
                for role in user_roles
                if role["name"].startswith(WORKSPACE_ROLE_PREFIX_IF_CHARM_MANAGED)
            ]
            # when the identity is the test identity the charm preconfigured or an alias of its:
            if identity in (TEST_IDENTITY, TEST_IDENTITY_ALIAS):
                # asserting the MLflow user is granted only the expected tenants (workspaces):
                for role in charm_managed_workspace_roles:
                    assert role["workspace"] in (
                        WORKSPACE_WITH_ADMIN_ACCESS_FINAL,
                        WORKSPACE_WITH_READ_ONLY_ACCESS_FINAL,
                    )
            # when the identity is a newly seen one:
            else:
                # asserting the MLflow user has no grants:
                assert charm_managed_workspace_roles == []

    @pytest.mark.abort_on_fail
    async def test_configure_in_mesh_namespace_identity_alias(
        self, ops_test: OpsTest, in_mesh_namespace: str
    ):
        """Alias the verified in-mesh namespace identity to the provisioned MLflow user."""
        await ops_test.model.applications[CHARM_NAME].set_config(
            {
                "identity_aliases": (
                    f"{TEST_IDENTITY_ALIAS}: {TEST_IDENTITY}\n"
                    f"{in_mesh_namespace}: {TEST_IDENTITY}\n"
                )
            }
        )
        await ops_test.model.wait_for_idle(
            apps=[CHARM_NAME],
            status="active",
            raise_on_blocked=False,
            raise_on_error=False,
            timeout=600,
            idle_period=60,
        )
        assert ops_test.model.applications[CHARM_NAME].units[0].workload_status == "active"

    @retry(stop=stop_after_delay(600), wait=wait_fixed(10))
    @pytest.mark.abort_on_fail
    async def test_ui_is_accessible(self, lightkube_client, ops_test: OpsTest):
        """Verify that UI is accessible through the ingress gateway."""
        await assert_ui_is_accessible(ops_test)

    @retry(
        stop=stop_after_delay(300),
        wait=wait_fixed(10),
        retry=retry_if_exception_type(subprocess.CalledProcessError),
        reraise=True,
    )
    @pytest.mark.parametrize("curl_pod", ["in_mesh_namespace"], indirect=True)
    @pytest.mark.abort_on_fail
    async def test_can_create_experiment_from_in_mesh_namespace(self, ops_test: OpsTest, curl_pod):
        """Use the aliased in-mesh namespace identity to authenticate and create an experiment."""
        config = await ops_test.model.applications[CHARM_NAME].get_config()
        mlflow_port = config["mlflow_port"]["value"]
        experiment_name = f"{TEST_EXPERIMENT_NAME}-{self.generate_random_string(6)}"
        tracking_uri = f"http://{CHARM_NAME}.{ops_test.model_name}.svc.cluster.local:{mlflow_port}"
        workspace_header = f"{UPSTREAM_WORKSPACE_HEADER_NAME}: {WORKSPACE_WITH_ADMIN_ACCESS_FINAL}"

        curl_pod.curl(
            "--fail-with-body", "-sS", "--retry", "30", "--retry-delay", "5",
            "-X", "POST", f"{tracking_uri}/api/2.0/mlflow/experiments/create",
            "-H", workspace_header,
            "-H", "Content-Type: application/json",
            "-d", json.dumps({"name": experiment_name}),
        )  # fmt: skip
        current_user = json.loads(
            curl_pod.curl(
                "--fail-with-body", "-sS", f"{tracking_uri}/api/2.0/mlflow/users/current"
            ).stdout
        )
        experiment = json.loads(
            curl_pod.curl(
                "--fail-with-body", "-sS", "-G",
                "-H", workspace_header,
                f"{tracking_uri}/api/2.0/mlflow/experiments/get-by-name",
                "--data-urlencode", f"experiment_name={experiment_name}",
            ).stdout  # fmt: skip
        )

        assert current_user["user"]["username"] == TEST_IDENTITY
        assert experiment["experiment"]["name"] == experiment_name

    @retry(
        stop=stop_after_delay(300),
        wait=wait_fixed(10),
        retry=retry_if_exception_type(subprocess.CalledProcessError),
        reraise=True,
    )
    @pytest.mark.parametrize("curl_pod", ["in_mesh_namespace"], indirect=True)
    @pytest.mark.abort_on_fail
    async def test_in_mesh_namespace_identity_header_cannot_be_spoofed(
        self, ops_test: OpsTest, curl_pod
    ):
        """Replace a client-supplied identity with the verified in-mesh namespace identity."""
        config = await ops_test.model.applications[CHARM_NAME].get_config()
        mlflow_port = config["mlflow_port"]["value"]
        tracking_uri = f"http://{CHARM_NAME}.{ops_test.model_name}.svc.cluster.local:{mlflow_port}"

        result = curl_pod.curl(
            "--fail-with-body", "-sS", "--retry", "30", "--retry-delay", "5",
            "-H", f"{IDENTITY_HEADER_NAME}: {SPOOFED_IDENTITY}",
            f"{tracking_uri}/api/2.0/mlflow/users/current",
        )  # fmt: skip

        current_user = json.loads(result.stdout)
        assert current_user["user"]["username"] == TEST_IDENTITY
        assert current_user["user"]["username"] != SPOOFED_IDENTITY

    @pytest.mark.abort_on_fail
    async def test_deploy_and_relate_second_ingress(self, ops_test: OpsTest):
        """Deploy a second istio-ingress-k8s and relate it to mlflow.

        mlflow must accept more than one istio-ingress-route relation without
        erroring, so it should remain active after the second ingress is related.
        """
        await deploy_istio_charm(
            ops_test, ISTIO_INGRESS_K8S_APP, application_name=SECOND_INGRESS_APP
        )

        await ops_test.model.integrate(
            f"{SECOND_INGRESS_APP}:{ISTIO_INGRESS_ROUTE_ENDPOINT}",
            f"{CHARM_NAME}:{ISTIO_INGRESS_ROUTE_ENDPOINT}",
        )
        await ops_test.model.wait_for_idle(
            [CHARM_NAME, SECOND_INGRESS_APP],
            status="active",
            raise_on_blocked=False,
            raise_on_error=False,
            timeout=60 * 10,
            idle_period=30,
        )

        assert ops_test.model.applications[CHARM_NAME].units[0].workload_status == "active"

    @retry(stop=stop_after_delay(120), wait=wait_fixed(2), reraise=True)
    @pytest.mark.abort_on_fail
    async def test_httproute_attached_to_second_gateway(
        self, ops_test: OpsTest, lightkube_client: lightkube.Client
    ):
        """Verify the HTTPRoute for the second ingress is created and bound to its Gateway.

        The istio-ingress-k8s charm names each route
        ``{source_app}-{route_name}-httproute-{section}-{ingress_app}`` and binds it to a
        Gateway named after the ingress application via ``parentRefs``. We assert that the
        route created for the second ingress is attached to the *second* Gateway (not the
        first) and routes the mlflow path to the mlflow backend.
        """
        namespace = ops_test.model.name

        expected_route_name = (
            f"{CHARM_NAME}-{INGRESS_ROUTE_NAME}-httproute-{HTTP_SECTION_NAME}-{SECOND_INGRESS_APP}"
        )

        # The second Gateway should exist, named after the second ingress application.
        lightkube_client.get(GATEWAY_RESOURCE, name=SECOND_INGRESS_APP, namespace=namespace)

        httproute = lightkube_client.get(
            HTTPROUTE_RESOURCE, name=expected_route_name, namespace=namespace
        )

        parent_refs = httproute.spec["parentRefs"]
        assert len(parent_refs) == 1
        # The route must be attached to the SECOND gateway, not the first.
        assert parent_refs[0]["name"] == SECOND_INGRESS_APP
        assert parent_refs[0]["sectionName"] == HTTP_SECTION_NAME

        # And it must route the mlflow path to the mlflow backend.
        rule = httproute.spec["rules"][0]
        assert rule["matches"][0]["path"]["value"] == INGRESS_ROUTE_PATH
        assert rule["backendRefs"][0]["name"] == CHARM_NAME

    @retry(stop=stop_after_delay(600), wait=wait_fixed(10))
    @pytest.mark.abort_on_fail
    async def test_ui_is_accessible_after_second_ingress(
        self, lightkube_client, ops_test: OpsTest
    ):
        """Verify the UI is still accessible through the ingress after the second ingress."""
        await assert_ui_is_accessible(ops_test)

    @pytest.mark.abort_on_fail
    async def test_server_can_access_artifacts_in_non_proxy_mode_for_ui(self, ops_test: OpsTest):
        """The tracking server can access artifacts also in non-proxy mode for calls by the UI."""
        config = await ops_test.model.applications[CHARM_NAME].get_config()
        tracking_server_port = config["mlflow_port"]["value"]
        experiment_name = f"{TEST_EXPERIMENT_NAME}-non-proxy-{self.generate_random_string(6)}"
        request_headers = {
            UPSTREAM_WORKSPACE_HEADER_NAME: WORKSPACE_WITH_ADMIN_ACCESS_FINAL,
            # TODO: remove if authentication via IAM charms is implemented in integration tests:
            IDENTITY_HEADER_NAME: TEST_IDENTITY,
        }

        # while port-forwarding the tracking server for ease of access:
        with _PortForward(ops_test.model_name, tracking_server_port) as tracking_server_url:
            experiment = requests.post(
                f"{tracking_server_url}/api/2.0/mlflow/experiments/create",
                json={"name": experiment_name},
                headers=request_headers,
            )
            assert experiment.status_code == 200, experiment.text
            run = requests.post(
                f"{tracking_server_url}/api/2.0/mlflow/runs/create",
                json={"experiment_id": experiment.json()["experiment_id"]},
                headers=request_headers,
            )
            assert run.status_code == 200, run.text
            run_info = run.json()["run"]["info"]
            assert run_info["artifact_uri"].startswith("s3://"), run_info["artifact_uri"]

            artifacts = requests.get(
                # NOTE: this endpoint is called (only) by the UI:
                f"{tracking_server_url}/ajax-api/2.0/mlflow/artifacts/list",
                params={"run_id": run_info["run_id"]},
                headers=request_headers,
            )
            assert artifacts.status_code == 200, artifacts.text

    @pytest.mark.abort_on_fail
    async def test_enable_proxy_mode_expect_active(self, ops_test: OpsTest):
        """Enabling serve_artifacts (proxy mode) must keep the charm active."""
        await ops_test.model.applications[CHARM_NAME].set_config({"serve_artifacts": "true"})
        await ops_test.model.wait_for_idle(
            apps=[CHARM_NAME],
            status="active",
            raise_on_blocked=False,
            raise_on_error=False,
            timeout=60 * 10,
            idle_period=60,
        )
        assert ops_test.model.applications[CHARM_NAME].units[0].workload_status == "active"

    @retry(stop=stop_after_delay(600), wait=wait_fixed(10))
    @pytest.mark.abort_on_fail
    async def test_ui_is_accessible_in_proxy_mode(self, lightkube_client, ops_test: OpsTest):
        """The tracking server UI must remain reachable after switching to proxy mode."""
        await assert_ui_is_accessible(ops_test)

    @pytest.mark.abort_on_fail
    async def test_client_logs_and_fetches_artifact_via_tracking_server(self, ops_test: OpsTest):
        """A client without object-storage access must round-trip artifacts in proxy mode.

        With serve_artifacts enabled, artifacts are proxied through the tracking server, so a
        client that only knows the tracking URI (and has no S3 credentials) must be able to
        complete a full artifact round-trip.
        """
        config = await ops_test.model.applications[CHARM_NAME].get_config()
        mlflow_port = config["mlflow_port"]["value"]
        mlflow_subprocess = subprocess.Popen(
            [
                "kubectl",
                "-n",
                f"{ops_test.model_name}",
                "port-forward",
                f"svc/{CHARM_NAME}",
                f"{mlflow_port}:{mlflow_port}",
            ]
        )
        time.sleep(10)  # Must wait for port-forward

        # Scrub any object-storage access from the environment so that a successful artifact
        # round-trip can only be served by the tracking server acting as a proxy.
        object_storage_env_vars = [
            "AWS_ACCESS_KEY_ID",
            "AWS_SECRET_ACCESS_KEY",
            "MLFLOW_S3_ENDPOINT_URL",
            "MLFLOW_TRACKING_URI",
        ]
        saved_env_vars = {key: os.environ.pop(key, None) for key in object_storage_env_vars}
        proxy_multipart_env_vars = {
            "MLFLOW_ENABLE_PROXY_MULTIPART_DOWNLOAD": "false",
            "MLFLOW_ENABLE_PROXY_MULTIPART_UPLOAD": "false",
        }
        saved_multipart_env_vars = {key: os.environ.get(key) for key in proxy_multipart_env_vars}
        os.environ.update(proxy_multipart_env_vars)
        try:
            tracking_uri = f"http://localhost:{mlflow_port}"
            mlflow.set_tracking_uri(tracking_uri)
            mlflow.set_workspace(WORKSPACE_WITH_ADMIN_ACCESS_FINAL)

            experiment_name = f"{TEST_EXPERIMENT_NAME}-proxy-{self.generate_random_string(6)}"
            experiment_id = mlflow.create_experiment(experiment_name)
            artifact_name = "proxied-artifact.txt"
            artifact_content = f"proxied-{self.generate_random_string(8)}"

            with mlflow.start_run(experiment_id=experiment_id) as run:
                mlflow.log_text(artifact_content, artifact_name)
                run_id = run.info.run_id

            client = MlflowClient(tracking_uri=tracking_uri)
            logged_artifacts = {artifact.path for artifact in client.list_artifacts(run_id)}
            assert artifact_name in logged_artifacts

            downloaded_path = download_artifacts(artifact_uri=f"runs:/{run_id}/{artifact_name}")
            assert Path(downloaded_path).read_text() == artifact_content
        finally:
            mlflow.set_workspace(None)
            for key, value in saved_env_vars.items():
                if value is not None:
                    os.environ[key] = value
            for key, value in saved_multipart_env_vars.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
            mlflow_subprocess.terminate()

    @pytest.mark.parametrize("curl_pod", ["out_of_mesh_namespace"], indirect=True)
    @pytest.mark.abort_on_fail
    async def test_out_of_mesh_pod_cannot_reach_tracking_server(
        self, ops_test: OpsTest, out_of_mesh_namespace: str, curl_pod
    ):
        """A pod outside the mesh must be denied access to the restricted tracking server.

        `istio_waypoint_principal` is set during the mesh integration, so only in-mesh source
        identities may reach the tracking server. A pod in a namespace that is not part of the mesh
        presents no identity, so the mesh must reject its connection at L4. The positive path
        (legitimate sources still reach the server) is covered by `test_ui_is_accessible` and
        `test_can_create_experiment_from_in_mesh_namespace`.
        """
        config = await ops_test.model.applications[CHARM_NAME].get_config()
        mlflow_port = config["mlflow_port"]["value"]
        model_name = ops_test.model_name
        tracking_url = f"http://{CHARM_NAME}.{model_name}.svc.cluster.local:{mlflow_port}/"

        logger.info(
            "probing tracking server %s from out-of-mesh namespace %s (expecting an L4 denial)",
            tracking_url,
            out_of_mesh_namespace,
        )

        # Retry to let the authorization policy reach the ztunnel.
        for attempt in Retrying(stop=stop_after_delay(300), wait=wait_fixed(15), reraise=True):
            with attempt:
                result = curl_pod.curl(
                    "-sS", "-o", "/dev/null", "-w", "http_code=%{http_code}",
                    "--max-time", "15", tracking_url,
                    check=False,
                )  # fmt: skip
                exit_code, stderr = result.returncode, result.stderr
                # the ztunnel resets the denied L4 connection, so curl exits 56 ("Recv failure:
                # Connection reset by peer"); anything else (0 = reached the server, or a
                # pod/kubectl error) is retried until the policy is enforced.
                assert exit_code == 56, (
                    "expected the out-of-mesh pod's connection to be reset at L4 (curl exit 56), "
                    f"but curl exited with {exit_code} (stderr: {stderr.strip()})"
                )

    @pytest.mark.abort_on_fail
    async def test_removing_relation_revokes_workspace_grants(self, ops_test: OpsTest):
        """Removing the relation prunes the user roles, revoking the user's workspace grants."""
        await ops_test.model.applications[CHARM_NAME].remove_relation(
            "mlflow-client", f"{DATA_INTEGRATOR.charm}:mlflow"
        )
        await ops_test.model.wait_for_idle(apps=[CHARM_NAME], status="active", timeout=600)

        config = await ops_test.model.applications[CHARM_NAME].get_config()
        tracking_server_port = config["mlflow_port"]["value"]

        # while port-forwarding the tracking server for ease of access:
        with _PortForward(ops_test.model_name, tracking_server_port) as tracking_server_url:

            @retry(stop=stop_after_delay(60), wait=wait_fixed(5), reraise=True)
            def _assert_workspace_grants_revoked():
                roles = requests.get(
                    f"{tracking_server_url}/api/3.0/mlflow/users/roles/list",
                    params={"username": TEST_IDENTITY},
                    headers={IDENTITY_HEADER_NAME: TEST_IDENTITY},
                )
                assert roles.status_code == 200
                charm_managed_workspace_roles = [
                    role
                    for role in roles.json()["roles"]
                    if role["name"].startswith(WORKSPACE_ROLE_PREFIX_IF_CHARM_MANAGED)
                ]
                for role in charm_managed_workspace_roles:
                    assert role["workspace"] not in (
                        WORKSPACE_WITH_ADMIN_ACCESS_INITIAL,
                        WORKSPACE_WITH_READ_ONLY_ACCESS_INITIAL,
                        WORKSPACE_WITH_ADMIN_ACCESS_FINAL,
                        WORKSPACE_WITH_READ_ONLY_ACCESS_FINAL,
                    )

            _assert_workspace_grants_revoked()
