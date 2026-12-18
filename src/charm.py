#!/usr/bin/env python3
# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

import json
import logging
import secrets
from pathlib import Path
from typing import List, Optional, TypedDict
from urllib.parse import urlparse

import botocore.exceptions
import yaml
from canonical_service_mesh.enums import Action
from canonical_service_mesh.k8s.resource_manager import (
    KubernetesResourceManager,
    PolicyResourceManager,
)
from canonical_service_mesh.k8s.types.istio import AuthorizationPolicy
from canonical_service_mesh.models.istio import (
    AuthorizationPolicySpec,
    From,
    Operation,
    Rule,
    Source,
    To,
    WorkloadSelector,
)
from charmed_kubeflow_chisme.exceptions import ErrorWithStatus
from charmed_kubeflow_chisme.pebble import update_layer
from charmlibs.interfaces.istio_ingress_route import (
    BackendRef,
    HTTPPathMatch,
    HTTPRoute,
    HTTPRouteMatch,
    IstioIngressRouteConfig,
    IstioIngressRouteRequirer,
    Listener,
    PathModifier,
    PathModifierType,
    ProtocolType,
    URLRewriteFilter,
    URLRewriteSpec,
)
from charmlibs.interfaces.service_mesh import MeshType, ServiceMeshConsumer, UnitPolicy
from charms.data_platform_libs.v0.data_interfaces import DatabaseRequires
from charms.grafana_k8s.v0.grafana_dashboard import GrafanaDashboardProvider
from charms.kubeflow_dashboard.v0.kubeflow_dashboard_links import (
    DashboardLink,
    KubeflowDashboardLinksRequirer,
)
from charms.loki_k8s.v1.loki_push_api import LogForwarder
from charms.observability_libs.v1.kubernetes_service_patch import KubernetesServicePatch
from charms.prometheus_k8s.v0.prometheus_scrape import MetricsEndpointProvider
from dpcharmlibs.interfaces import (
    RequirerCommonModel,
    ResourceProviderEventHandler,
    ResourceProviderModel,
)
from jinja2 import Template
from lightkube import Client
from lightkube.generic_resource import GenericNamespacedResource, create_namespaced_resource
from lightkube.models.core_v1 import ServicePort
from lightkube.models.meta_v1 import ObjectMeta
from object_storage import S3Requirer
from ops import ModelError, SecretNotFoundError, SecretRemoveEvent, main
from ops.charm import CharmBase
from ops.model import ActiveStatus, BlockedStatus, MaintenanceStatus, Relation, WaitingStatus
from ops.pebble import ExecError, Layer

from services.s3 import S3BucketWrapper
from utils import SecretKeyMissingError, SecretNotGrantedError, get_user_secret_value

INGRESS_RELATION_NAME = "istio-ingress-route"
# TODO: parametrize as per https://github.com/canonical/mlflow-operator/issues/521
INGRESS_PATH_MATCHED_PREFIX = "/"
INGRESS_PATH_REWRITTEN_PREFIX = "/"
METRICS_RELATION_NAME = "metrics-endpoint"
METRICS_PATH = "/metrics"
SERVICE_MESH_RELATION_NAME = "service-mesh"
SERVICE_MESH_RELATION_REQUIRED_MESSAGE = (
    f"Missing {SERVICE_MESH_RELATION_NAME} relation. "
    f"Please relate to `{SERVICE_MESH_RELATION_NAME}`."
)
SERVICE_MESH_WAYPOINT_PRINCIPAL_REQUIRED_STATUS_MESSAGE = "Missing istio_waypoint_principal config"
SERVICE_MESH_WAYPOINT_PRINCIPAL_REQUIRED_LOG_MESSAGE = (
    "The service-mesh relation is present but config 'istio_waypoint_principal' is not set. "
    "Set it to the SPIFFE principal of the platform namespace's waypoint proxy."
)
TRAFFIC_EXTENSION_TEMPLATE_PATH = "src/service_mesh/traffic-extension.yaml.j2"
TrafficExtension = create_namespaced_resource(
    "extensions.istio.io",
    "v1alpha1",
    "TrafficExtension",
    "trafficextensions",
)
# path inside the workload container where the artifact store's TLS CA bundle is written to be then
# referenced by the AWS_CA_BUNDLE environment variable, so that the tracking server can trust the
# store's TLS certificate - NOTE: under Pebble's home directory, writable by the non-root user:
S3_CA_BUNDLE_CONTAINER_PATH = "/var/lib/pebble/default/s3-ca-bundle.pem"

SCHEMA_OUT_OF_DATE_MARKER = "MLFLOW_SCHEMA_OUT_OF_DATE"
# read-only snippet run in the workload container to detect whether the tracking database schema is
# outdated with respect to the deployed MLflow version, based on this exception being raised by
# running `_verify_schema` directly:
# https://github.com/mlflow/mlflow/blob/v3.15.1/mlflow/store/db/utils.py#L127-L134
# NOTE:
# - it is and it has to be idempotent and read-only
# - it relies on MLflow's own schema verification, which raises a stable error instructing to run
#   `mlflow db upgrade` when the schema is out of date while treating any other outcome
#   (up-to-date, empty/uninitialised or undeterminable state) as "not out of date"
# - it is necessary as the `mlflow` CLI does not provide any read-only command to achieve the same
#   result (`mlflow db upgrade` is not read-only)
SCHEMA_CHECK_SNIPPET = f"""\
import sys
from mlflow.store.db.utils import _verify_schema, create_sqlalchemy_engine_with_retry

engine = create_sqlalchemy_engine_with_retry(sys.argv[1])
try:
    _verify_schema(engine)
except Exception as exc:
    message = str(exc).lower()
    if 'Detected out-of-date database schema'.lower() in message:
        print('{SCHEMA_OUT_OF_DATE_MARKER}')
        sys.exit(0)
    raise
"""

# directory inside the workload container where the charm writes the RBAC/auth files it owns: the
# rendered basic_auth.ini and the custom authentication module's files - NOTE: under Pebble's home
# directory, writable by the non-root user:
AUTH_CONFIG_DIR = "/var/lib/pebble/default/auth"
AUTH_CONFIG_CONTAINER_PATH = f"{AUTH_CONFIG_DIR}/basic_auth.ini"
AUTH_MODULE_NAME = "custom_userid_header_auth"
AUTH_MODULE_CONTAINER_PATH = f"{AUTH_CONFIG_DIR}/{AUTH_MODULE_NAME}.py"
AUTH_MODULE_SOURCE_PATH = "src/auth/custom_userid_header_auth.py"
AUTH_CONFIG_TEMPLATE_PATH = "src/auth/basic_auth.ini.j2"
AUTHORIZATION_FUNCTION = f"{AUTH_MODULE_NAME}:authenticate_request"

# username of the charm's MLflow super-admin - NOTE: it contains an underscore and it does not
# contain any "@" so that it can never collide with a K8s namespace name (DNS-1123) or an IAM
# email, which are the possible identity value kinds set by external entities:
MLFLOW_SUPER_ADMIN_USERNAME = "mlflow_charm_super_admin"
# username of the charm's read-only MLflow user, used by the Prometheus exporter to collect metrics
# from the tracking server (same reserved-naming rationale as the super-admin's):
MLFLOW_METRICS_READER_USERNAME = "mlflow_charm_metrics_reader"
MLFLOW_METRICS_READER_TIER = "read-only"

# label of the application-scoped Juju secret holding the auto-generated RBAC credentials (the
# Flask secret key and the super-admin password), kept stable across restarts and identical across
# replicas:
AUTH_SECRET_LABEL = "mlflow-auth-credentials"
# label of the application-scoped Juju secret holding the auto-generated credentials of the
# read-only metrics reader user, used by the Prometheus exporter:
AUTH_METRICS_SECRET_LABEL = "mlflow-metrics-auth-credentials"

# config option for the Juju user secret that holds the passphrase, with which MLflow encrypts
# the API keys it stores (e.g. of LLM providers), and the key under which the secret holds it:
ENCRYPTION_PASSPHRASE_CONFIG_OPTION = "encryption-passphrase"
ENCRYPTION_PASSPHRASE_SECRET_KEY = "passphrase"
ENCRYPTION_PASSPHRASE_REQUIRED_STATUS_MESSAGE = (
    f"Missing {ENCRYPTION_PASSPHRASE_CONFIG_OPTION} config"
)
ENCRYPTION_PASSPHRASE_REQUIRED_LOG_MESSAGE = (
    f"Config '{ENCRYPTION_PASSPHRASE_CONFIG_OPTION}' is not set. Set it to the URI of a Juju "
    "secret granted to this application and holding the passphrase under the "
    f"'{ENCRYPTION_PASSPHRASE_SECRET_KEY}' key."
)
# messages for when the secret cannot provide the passphrase, to fill in with `str.format`:
ENCRYPTION_PASSPHRASE_SECRET_NOT_FOUND_STATUS_MESSAGE = "Secret {secret_id} not found"
ENCRYPTION_PASSPHRASE_SECRET_NOT_GRANTED_STATUS_MESSAGE = (
    "Secret {secret_id} not granted, run: juju grant-secret {secret_id} {app_name}"
)
ENCRYPTION_PASSPHRASE_SECRET_KEY_MISSING_STATUS_MESSAGE = (
    f"Secret {{secret_id}} has no '{ENCRYPTION_PASSPHRASE_SECRET_KEY}' key"
)
ENCRYPTION_PASSPHRASE_SECRET_UNREADABLE_STATUS_MESSAGE = (
    "Failed to read secret {secret_id}. Check the unit logs and act accordingly."
)
ENCRYPTION_PASSPHRASE_SECRET_UNREADABLE_LOG_MESSAGE = "Failed to read secret {secret_id}: {error}"
# label of the application-scoped Juju secret in which the charm records the passphrase that the
# tracking server uses, which differs from the one in the user secret until the charm has migrated
# the stored API keys to the latter:
ENCRYPTION_PASSPHRASE_IN_USE_SECRET_LABEL = "mlflow-encryption-passphrase-in-use"
ENCRYPTION_PASSPHRASE_NOT_SET_UP_STATUS_MESSAGE = (
    "Waiting for the encryption passphrase to be set up"
)

# peer relation whose application data stores the charm's internal state
PEER_RELATION_NAME = "mlflow-peers"
# key for where the version of the key encryption key (KEK) is stored
KEK_VERSION_PEER_DATA_KEY = "kek-version"
PEER_RELATION_MISSING_STATUS_MESSAGE = f"Waiting for {PEER_RELATION_NAME} relation"
# KEK version that MLflow uses when MLFLOW_CRYPTO_KEK_VERSION is not set, as per:
# https://github.com/mlflow/mlflow/blob/v3.15.1/mlflow/utils/crypto.py#L162-L163
DEFAULT_KEK_VERSION = 1
# passphrase that MLflow uses when MLFLOW_CRYPTO_KEK_PASSPHRASE is not set, as per:
# https://github.com/mlflow/mlflow/blob/v3.15.1/mlflow/utils/crypto.py#L30
DEFAULT_KEK_PASSPHRASE = "mlflow-default-kek-passphrase-for-development-only"

# read-only check run in the tracking server's container to find the KEK versions of the API keys
# stored by MLflow and which passphrases decrypt them:
ENCRYPTION_CHECK_SOURCE_PATH = "src/encryption_check.py"

# Status and log messages for the rotation of the passphrase
ENCRYPTION_PASSPHRASE_ROTATION_STATUS_MESSAGE = (
    "Rotating the encryption passphrase, the tracking server is stopped"
)
ENCRYPTION_PASSPHRASE_ROTATION_FAILED_STATUS_MESSAGE = (
    "Failed to rotate the encryption passphrase. Check the unit logs and act accordingly."
)
ENCRYPTION_PASSPHRASE_ROTATION_FAILED_LOG_MESSAGE = (
    "Migrating the stored API keys to the new encryption passphrase ('mlflow crypto rotate-kek') "
    "failed with exit code {exit_code}, so nothing was changed. Make sure that the database is "
    "reachable and that the current passphrase is the one the stored API keys are encrypted with."
)
STORED_API_KEYS_CHECK_FAILED_STATUS_MESSAGE = "Could not check the stored API keys; will retry."
STORED_API_KEYS_CHECK_FAILED_LOG_MESSAGE = (
    "Could not check the API keys stored by MLflow (e.g. as the database is not reachable yet): "
    "exit code {exit_code}"
)
STORED_API_KEYS_SEVERAL_KEK_VERSIONS_STATUS_MESSAGE = (
    "Stored API keys have several KEK versions. Check the unit logs and act accordingly."
)
STORED_API_KEYS_SEVERAL_KEK_VERSIONS_LOG_MESSAGE = (
    "The API keys stored by MLflow have several KEK versions ({versions}), which does not happen "
    "in regular operation and which the charm cannot handle."
)
STORED_API_KEYS_DEFAULT_PASSPHRASE_STATUS_MESSAGE = (
    "Stored API keys use MLflow's default passphrase. Check the unit logs and act accordingly."
)
STORED_API_KEYS_DEFAULT_PASSPHRASE_LOG_MESSAGE = (
    "The API keys stored by MLflow are encrypted with MLflow's default passphrase, e.g. as they "
    "were stored before the charm managed the passphrase. To migrate them to your passphrase, "
    f"first update the secret with MLflow's default passphrase ('{DEFAULT_KEK_PASSPHRASE}'), "
    "wait for the unit to be active, and then update the secret with your passphrase."
)
STORED_API_KEYS_UNDECRYPTABLE_STATUS_MESSAGE = (
    "Stored API keys cannot be decrypted with the configured passphrase. Check the unit logs and "
    "act accordingly."
)
STORED_API_KEYS_UNDECRYPTABLE_LOG_MESSAGE = (
    "None of the passphrases decrypts the API keys stored by MLflow: neither the one in use, nor "
    "the latest one in the secret, nor MLflow's default one. This can happen after restoring the "
    "database from a backup: update the secret with the passphrase that was in use when the "
    "backup was taken."
)

S3_RELATION_NAME = "s3-credentials"

RELATION_ENDPOINT_FOR_BACKEND_STORE_DB = "relational-db"

MLFLOW_CLIENT_RELATION_ENDPOINT = "mlflow-client"
MLFLOW_CLIENT_DEFAULT_TIER = "edit"
# `resource_type` values an mlflow-client requirer can set on each `entity-permissions` entry:
MLFLOW_CLIENT_WORKSPACE_RESOURCE_TYPE = "workspace"  # workspace-wide grant type
MLFLOW_CLIENT_SUPER_ADMIN_RESOURCE_TYPE = "super-admin"  # cross-workspace, super-admin grant type
# the access tiers accepted on a workspace grant (kept in sync with the reconcile script's TIERS):
MLFLOW_CLIENT_TIERS = frozenset({"read-only", "member", "edit", "admin"})

# the RBAC reconcile script the charm runs in the tracking server's container for any mlflow-client
# requirers over the whole desired set of user grants across workspaces, passed as a JSON argument:
MLFLOW_CLIENT_RECONCILE_SOURCE_PATH = "src/mlflow_client_reconcile.py"


# Normalized artifact store data returned by MlflowCharm._get_artifact_store_data
#  for the `s3` interface
class ArtifactStoreData(TypedDict):
    access_key: str
    secret_key: str
    host: str
    port: int
    secure: bool
    region: str
    bucket: str
    tls_ca_chain: Optional[List[str]]


# Result of the read-only check of the API keys stored by MLflow, returned by
# MlflowCharm._check_stored_api_keys
class StoredApiKeys(TypedDict):
    versions: List[int]
    decrypting: List[str]


class MlflowCharm(CharmBase):
    """A Juju Charm for MLFlow."""

    def __init__(self, *args):
        super().__init__(*args)

        self.logger = logging.getLogger(__name__)
        self._tracking_server_port = int(self.model.config["mlflow_port"])
        self._service_name = self.model.app.name
        self._namespace = self.model.name
        self._exporter_port = int(self.model.config["mlflow_prometheus_exporter_port"])
        self._container_name = "mlflow-server"
        self._exporter_container_name = "mlflow-prometheus-exporter"
        self._backend_store_database_name = "mlflow"
        self._container = self.unit.get_container(self._container_name)
        self._exporter_container = self.unit.get_container(self._exporter_container_name)
        self.backend_store_database = DatabaseRequires(
            self,
            relation_name=RELATION_ENDPOINT_FOR_BACKEND_STORE_DB,
            database_name=self._backend_store_database_name,
        )

        self.framework.observe(self.on.upgrade_charm, self._on_upgrade_charm)
        self.framework.observe(self.on.config_changed, self._on_event)
        self.framework.observe(self.on.mlflow_server_pebble_ready, self._on_pebble_ready)

        for rel in self.model.relations.keys():
            self.framework.observe(self.on[rel].relation_changed, self._on_event)
        self._create_service()

        self.framework.observe(self.on.update_status, self._on_event)
        self.framework.observe(self.on.secret_changed, self._on_event)
        self.framework.observe(self.on.secret_remove, self._on_secret_remove)
        self.framework.observe(self.on[PEER_RELATION_NAME].relation_created, self._on_event)
        self.framework.observe(self.backend_store_database.on.database_created, self._on_event)
        self.framework.observe(self.backend_store_database.on.endpoints_changed, self._on_event)
        self.framework.observe(
            self.on.relational_db_relation_broken,
            self._on_backend_store_relation_removed,
        )

        self.framework.observe(self.on.remove, self._remove_authorization_policies)

        self.framework.observe(
            self.on[SERVICE_MESH_RELATION_NAME].relation_broken,
            self._remove_authorization_policies,
        )

        self.framework.observe(self.on.remove, self._remove_identity_traffic_extension)

        self.framework.observe(
            self.on[SERVICE_MESH_RELATION_NAME].relation_broken,
            self._remove_identity_traffic_extension,
        )

        # Log forwarding to Loki
        self._logging = LogForwarder(charm=self)

        # Prometheus related config
        # NOTE: only the exporter is scraped, as it also re-exposes the tracking server's traffic
        # metrics, whose own `/metrics` endpoint requires authentication and is not reachable by
        # the metrics consumer through the service mesh:
        self.prometheus_provider = MetricsEndpointProvider(
            charm=self,
            relation_name="metrics-endpoint",
            jobs=[
                {
                    "metrics_path": METRICS_PATH,
                    "static_configs": [{"targets": ["*:{}".format(self._exporter_port)]}],
                }
            ],
        )
        self.dashboard_provider = GrafanaDashboardProvider(
            charm=self,
            relation_name="grafana-dashboard",
        )

        # add link in kubeflow-dashboard sidebar
        self.kubeflow_dashboard_sidebar = KubeflowDashboardLinksRequirer(
            charm=self,
            relation_name="dashboard-links",
            dashboard_links=[
                DashboardLink(
                    text="MLflow",
                    link=INGRESS_PATH_MATCHED_PREFIX,
                    type="item",
                    icon="device:data-usage",
                    location="external",
                )
            ],
        )

        # for an ambient-mode service mesh:

        self._mesh = ServiceMeshConsumer(
            self,
            policies=[
                # allow the related metrics consumer (e.g. the OpenTelemetry collector) to reach
                # the Prometheus exporter port; the mesh generates the authorization policy from
                # this relation:
                UnitPolicy(
                    relation=METRICS_RELATION_NAME,
                    ports=[int(self._exporter_port)],
                ),
            ],
        )

        self.ambient_mode_ingress = IstioIngressRouteRequirer(
            self, relation_name=INGRESS_RELATION_NAME
        )

        self.framework.observe(
            self.ambient_mode_ingress.on.ready, self._on_ambient_mode_ingress_ready
        )

        # s3-credentials relation_changed events are already observed by the
        # generic loop above; only its relation_broken event needs to be observed here.
        self.framework.observe(self.on[S3_RELATION_NAME].relation_broken, self._on_event)

        self.s3 = S3Requirer(self, relation_name=S3_RELATION_NAME)

        # provider for mlflow-client relations, provisioning users grants across workspaces:
        self.mlflow_client_provider = ResourceProviderEventHandler(
            self, MLFLOW_CLIENT_RELATION_ENDPOINT, RequirerCommonModel
        )
        self.framework.observe(
            self.on[MLFLOW_CLIENT_RELATION_ENDPOINT].relation_broken,
            self._on_mlflow_client_relation_broken,
        )

    @property
    def container(self):
        """Return container."""
        return self._container

    @property
    def exporter_container(self):
        """Return container."""
        return self._exporter_container

    @property
    def _ingress_config(self):
        if self.ambient_mode_ingress.tls_enabled:
            http_listener = Listener(
                port=443,  # expecting ingress traffic over HTTPS via the default port: 443
                protocol=ProtocolType.HTTP,  # expecting ingress traffic via HTTP
                # NOTE: listener name auto-generated by the charm
            )
        else:
            http_listener = Listener(
                port=80,  # expecting ingress traffic to come through the default HTTP port: 80
                protocol=ProtocolType.HTTP,  # expecting ingress traffic via HTTP
                # NOTE: listener name auto-generated by the charm
            )

        return IstioIngressRouteConfig(
            model=self._namespace,  # NOTE: requirer's namespace, where target services live
            listeners=[http_listener],
            http_routes=[
                # resource of kind `HTTPRoute.gateway.networking.k8s.io`:
                # https://gateway-api.sigs.k8s.io/reference/spec/#httproute
                HTTPRoute(
                    name="http-route",
                    listener=http_listener,
                    matches=[
                        HTTPRouteMatch(path=HTTPPathMatch(value=INGRESS_PATH_MATCHED_PREFIX))
                    ],
                    filters=[
                        URLRewriteFilter(
                            urlRewrite=URLRewriteSpec(
                                path=PathModifier(
                                    type=PathModifierType.ReplacePrefixMatch,
                                    value=INGRESS_PATH_REWRITTEN_PREFIX,
                                )
                            )
                        )
                    ],
                    backends=[
                        BackendRef(service=self._service_name, port=self._tracking_server_port)
                    ],
                ),
            ],
        )

    @property
    def _policy_resource_manager(self) -> PolicyResourceManager:
        """Create and return PolicyResourceManager, used to manage authorization policies."""
        return PolicyResourceManager(
            charm=self,
            lightkube_client=Client(field_manager=f"{self.app.name}-{self.model.name}"),
            labels={
                "app.kubernetes.io/instance": f"{self.app.name}-{self.model.name}",
                # The manager selects and cleans up policies using this ownership scope.
                "kubernetes-resource-handler-scope": f"{self.app.name}-tracking-server-access",
            },
            logger=self.logger,
        )

    @property
    def _traffic_extension_resource_manager(self) -> KubernetesResourceManager:
        """Create and return the manager of the charm's TrafficExtension resources."""
        return KubernetesResourceManager(
            labels={
                "app.kubernetes.io/instance": f"{self.app.name}-{self.model.name}",
                # The manager selects and cleans up resources using this ownership scope.
                "kubernetes-resource-handler-scope": f"{self.app.name}-identity-traffic-extension",
            },
            resource_types={TrafficExtension},
            lightkube_client=Client(field_manager=f"{self.app.name}-{self.model.name}"),
            logger=self.logger,
        )

    def _create_service(self):
        """Create k8s service based on charm's config."""
        tracking_server_port_definition = ServicePort(
            self._tracking_server_port,
            name=f"{self.app.name}",
        )
        metrics_exporter_port_definition = ServicePort(
            self._exporter_port,
            name=f"{self.app.name}-prometheus-exporter",
        )

        self.service_patcher = KubernetesServicePatch(
            self,
            [tracking_server_port_definition, metrics_exporter_port_definition],
            service_type="ClusterIP",
            service_name=self._service_name,
            refresh_event=self.on.config_changed,
        )

    @property
    def service_environment(self):
        """Return environment variables based on model configuration."""
        return self._generate_environment()

    @property
    def _mlflow_server_layer(self) -> Layer:
        """Create and return Pebble framework layer."""

        layer_config = {
            "summary": "mlflow-server layer",
            "description": "Pebble config layer for mlflow-server",
            "services": {
                self._container_name: {
                    "override": "replace",
                    "summary": "Entrypoint of mlflow-server image",
                    # running the tracking server while enabling RBAC via the "basic-auth" app:
                    "command": "mlflow server --app-name basic-auth",
                    "startup": "enabled",
                    "environment": self.service_environment,  # defaults `mlflow server` CLI options
                }
            },
        }

        return Layer(layer_config)

    @property
    def _mlflow_exporter_layer(self) -> Layer:
        """Create and return Pebble framework layer."""
        # the exporter queries the tracking server over in-pod localhost, without the identity
        # header, so it authenticates via Basic auth as the charm's read-only metrics reader, whose
        # credentials the MLflow client reads from these environment variables:
        metrics_credentials = self._get_or_create_auth_metric_secrets()

        layer_config = {
            "summary": "mlflow-prometheus-exporter layer",
            "description": "Pebble config layer for mlflow-prometheus-exporter",
            "services": {
                self._exporter_container_name: {
                    "override": "replace",
                    "summary": "Entrypoint of mlflow-prometheus-exporter image",
                    "command": (
                        "python3 "
                        "mlflow_exporter.py "
                        f"--port {self._exporter_port} "
                        f"--mlflowurl http://localhost:{self._tracking_server_port}/"
                    ),
                    "startup": "enabled",
                    "environment": {
                        "MLFLOW_TRACKING_USERNAME": metrics_credentials["username"],
                        "MLFLOW_TRACKING_PASSWORD": metrics_credentials["password"],
                    },
                },
            },
        }

        return Layer(layer_config)

    @property
    def proxy_mode(self) -> bool:
        """Return whether the tracking server acts as a proxy to the artifact store."""
        return self.model.config["serve_artifacts"]

    def _get_backend_store_db_data(self) -> dict:
        db_relation = self.model.get_relation(RELATION_ENDPOINT_FOR_BACKEND_STORE_DB)

        # Raise exception and stop execution if the backend-store relation is not established
        if not db_relation:
            raise ErrorWithStatus(
                f"Please add the relation {RELATION_ENDPOINT_FOR_BACKEND_STORE_DB}", BlockedStatus
            )

        data = self.backend_store_database.fetch_relation_data()
        self.logger.debug("Got following database data: %s", data)
        for val in data.values():
            if not val:
                continue
            try:
                host, port = val["endpoints"].split(":")
                db_data = {
                    "host": host,
                    "port": port,
                    "username": val["username"],
                    "password": val["password"],
                }
            except KeyError:
                raise ErrorWithStatus(
                    f"Incorrect data found in relation {RELATION_ENDPOINT_FOR_BACKEND_STORE_DB}",
                    WaitingStatus,
                )
            return db_data
        raise ErrorWithStatus(
            f"Waiting for {RELATION_ENDPOINT_FOR_BACKEND_STORE_DB} relation data", WaitingStatus
        )

    def _get_backend_store_uri(self) -> str:
        """Return the SQLAlchemy backend-store URI from the PostgreSQL provider.

        Raises:
            ErrorWithStatus if the relation or its data are not ready.
        """
        backend_store_data = self._get_backend_store_db_data()
        return (
            f"postgresql://{backend_store_data['username']}:{backend_store_data['password']}"
            f"@{backend_store_data['host']}:{backend_store_data['port']}"
            f"/{self._backend_store_database_name}"
        )

    def _is_database_schema_out_of_date(self, backend_store_uri: str) -> bool:
        """Return True only if MLflow reports the tracking DB schema as out of date.

        Runs MLflow's own schema verification in the workload container via a custom Python code
        snippet (necessary as the `mlflow` CLI does not provide any read-only command to achieve
        the same result). Any outcome other than a positively detected out-of-date schema (up to
        date or empty/uninitialised DB) returns False, so that unrelated failures are never
        misattributed to a required database migration and the caller can defer and retry.

        Raises:
            ErrorWithStatus(..., Waiting) when the schema check could not be completed, so the
            caller can defer and retry rather than proceed on incomplete information: the database
            may not be reachable yet, or the check could not complete (unexpected MLflow error or a
            failed exec).
        """
        try:
            proc = self.container.exec(["python3", "-c", SCHEMA_CHECK_SNIPPET, backend_store_uri])
            stdout, _ = proc.wait_output()

        except ExecError as error:
            self.logger.warning(
                "Could not complete the database schema check "
                f"(database unreachable, unexpected MLflow error or failed exec): "
                f"exit code {error.exit_code}",
            )
            raise ErrorWithStatus(
                "The database is not yet reachable, or the schema check could not be completed; "
                "will retry.",
                WaitingStatus,
            )

        return SCHEMA_OUT_OF_DATE_MARKER in stdout

    def _run_database_migration(self, database_uri: str) -> None:
        """Run `mlflow db upgrade` in the workload container to migrate the tracking DB schema.

        The `mlflow db upgrade` command is idempotent, so it is safe to run whenever the schema is
        detected as out of date.

        Raises:
            ErrorWithStatus(..., Blocked) if the migration command fails, so the distinctive
            failure is clearly attributable to the database migration rather than an unrelated
            workload problem.

        Command reference:
            https://mlflow.org/docs/latest/api_reference/cli.html#mlflow-db-upgrade
        """
        self.logger.info("Running 'mlflow db upgrade' database schema migration.")

        try:
            process = self.container.exec(["mlflow", "db", "upgrade", database_uri])
            process.wait_output()

        except ExecError as error:
            # keeping the Juju status message short; the failure detail and remediation go to the
            # logs - NOTE: the raw stderr is deliberately NOT logged as it can embed the backend
            # store URI (and thus database credentials); only the exit code is safe to log:
            self.logger.error(
                "Database schema migration ('mlflow db upgrade') failed with exit code "
                f"{error.exit_code}. The schema may be left partially migrated: 'mlflow db "
                "upgrade' applies a sequence of Alembic migrations that is not atomic as a whole, "
                "so a failed step cannot be rolled back automatically. Restore the tracking "
                "database from a backup taken before the refresh (see the charm's backup/restore "
                "how-to), then retry the refresh."
            )
            raise ErrorWithStatus(
                "Database schema migration failed. Check the unit logs and act accordingly.",
                # NOTE: Blocked (not Waiting) so the caller does not defer/retry: the container and
                # database are already reachable and the schema was determinable, so a failing
                # `mlflow db upgrade` is a non-transient problem (e.g., bad/partial schema,
                # incompatible version jump, insufficient privileges) that needs operator
                # intervention rather than a retry:
                BlockedStatus,
            )

        self.logger.info("Database schema migration completed successfully.")

    def _reconcile_database_schema(self) -> None:
        """Automatically migrate the tracking database schema when it is out of date.

        Triggered as part of the reconcile logic, notably on the `upgrade-charm` (Juju refresh)
        event, so that a charm refresh shipping an MLflow release with schema changes migrates the
        database without manual intervention. A distinctive Maintenance status is set while the
        migration runs.
        """
        backend_store_uri = self._get_backend_store_uri()

        if self._is_database_schema_out_of_date(backend_store_uri):
            self.unit.status = MaintenanceStatus(
                "Database schema is out of date for the deployed MLflow version; migrating it."
            )
            self._run_database_migration(backend_store_uri)

    def _get_s3_data(self) -> dict:
        """Retrieve and validate data from the s3 relation.

        Raises:
            ErrorWithStatus(..., Waiting) if the relation exists but required data
                (access-key, secret-key, endpoint) is not yet available.
        """
        relation = self.model.get_relation(S3_RELATION_NAME)
        info = self.s3.get_storage_connection_info(relation)
        required_fields = ("access-key", "secret-key", "endpoint")
        if not info:
            raise ErrorWithStatus(f"Waiting for {S3_RELATION_NAME} relation data", WaitingStatus)
        missing = [field for field in required_fields if not info.get(field)]
        if missing:
            raise ErrorWithStatus(
                f"Waiting for {S3_RELATION_NAME} relation data"
                f", missing fields: {', '.join(missing)}",
                WaitingStatus,
            )
        return info

    def _get_artifact_store_data(self) -> ArtifactStoreData:
        """Return normalized artifact store data from the s3 relation.

        Returns:
            ArtifactStoreData containing credentials, endpoint components, region,
            bucket, and an optional TLS CA chain. Region and bucket default to
            empty strings when absent.

        Raises:
            ErrorWithStatus: With BlockedStatus if the s3 relation
                is missing.
            ErrorWithStatus: With WaitingStatus if relation data is empty,
                required fields are missing or empty, or the parsed endpoint
                has no hostname.
        """
        has_s3 = self.model.relations[S3_RELATION_NAME]

        if not has_s3:
            raise ErrorWithStatus(
                f"Missing {S3_RELATION_NAME} relation. Please relate to `{S3_RELATION_NAME}`.",
                BlockedStatus,
            )
        else:
            data = self._get_s3_data()
            host, port, secure = self._parse_s3_endpoint(data["endpoint"])
            if not host:
                raise ErrorWithStatus(
                    f"Invalid s3 endpoint: {data['endpoint']!r}",
                    WaitingStatus,
                )
            access_key = data["access-key"]
            secret_key = data["secret-key"]
            region = data.get("region", "")
            bucket = data.get("bucket", "")
            tls_ca_chain = data.get("tls-ca-chain")

        return ArtifactStoreData(
            access_key=access_key,
            secret_key=secret_key,
            host=host,
            port=port,
            secure=secure,
            region=region,
            bucket=bucket,
            tls_ca_chain=tls_ca_chain,
        )

    @staticmethod
    def _extract_s3_endpoint(artifact_store_data: ArtifactStoreData) -> str:
        """Extract the s3 endpoint URL from the artifact store data."""
        scheme = "https" if artifact_store_data["secure"] else "http"
        return f"{scheme}://{artifact_store_data['host']}:{artifact_store_data['port']}"

    @staticmethod
    def _parse_s3_endpoint(endpoint: str) -> tuple:
        """Parse an s3 endpoint into a (host, port, secure) tuple.

        The endpoint may be a full URL (e.g. "https://s3.example.com:443") or a bare
        "host[:port]". The charm needs the host, port and TLS flag as separate values.

        When a URL scheme is present it determines TLS and the default port.
        When only a bare host[:port] is given, TLS is inferred from the port:
          - 443 -> HTTPs
          - Otherwise -> HTTP
        """
        parsed_endpoint = urlparse(endpoint if "://" in endpoint else f"//{endpoint}")
        if parsed_endpoint.scheme:
            secure = True if parsed_endpoint.scheme == "https" else False
            port = parsed_endpoint.port or (443 if secure else 80)
        else:
            # bare host[:port]: infer TLS from port
            port = parsed_endpoint.port or 80
            secure = True if port == 443 else False
        return parsed_endpoint.hostname, port, secure

    def _resolve_bucket_name(self, obj: dict) -> str:
        """Return the S3 bucket name, preferring relation data over config.

        Use the bucket in the normalized artifact store data when nonempty;
        otherwise, fall back to the `default_artifact_root` config option.

        Args:
            obj: Normalized artifact store data containing the `bucket` key.

        Raises:
            ErrorWithStatus: With BlockedStatus if both bucket values are empty.
        """
        if obj["bucket"]:
            return obj["bucket"]

        bucket_name = self.model.config["default_artifact_root"]
        if bucket_name:
            self.logger.info(
                f"{S3_RELATION_NAME} relation doesn't provide a bucket; using the "
                f"'default_artifact_root' config option: '{bucket_name}'."
            )
            return bucket_name

        raise ErrorWithStatus(
            "No object storage bucket name available. Set the 'default_artifact_root' "
            f"config option or provide a bucket through the {S3_RELATION_NAME} relation.",
            BlockedStatus,
        )

    def _ensure_bucket_exists(self) -> None:
        """Ensure bucket on object storage exists by using a boto3 client."""
        artifact_store_data = self._get_artifact_store_data()

        s3_wrapper = S3BucketWrapper(
            access_key=artifact_store_data.get("access_key"),
            secret_access_key=artifact_store_data.get("secret_key"),
            s3_service=artifact_store_data["host"],
            s3_port=artifact_store_data["port"],
            secure=artifact_store_data["secure"],
            region=artifact_store_data["region"],
            tls_ca_chain=artifact_store_data.get("tls_ca_chain"),
        )

        bucket_name = self._resolve_bucket_name(artifact_store_data)
        try:
            self.unit.status = MaintenanceStatus(f"Checking if bucket {bucket_name} exists.")
            # Check if bucket already exists
            if s3_wrapper.bucket_exists(bucket_name):
                return

            # Create the bucket if missing
            self.unit.status = MaintenanceStatus(f"Creating bucket {bucket_name}.")
            s3_wrapper.create_bucket(bucket_name)
            return

        except botocore.exceptions.SSLError as e:
            msg = "Object storage TLS verification failed. Check CA chain configuration."
            self.logger.error(f"{msg}: {e}")
            raise ErrorWithStatus(msg, BlockedStatus)
        except (
            botocore.exceptions.ClientError,
            botocore.exceptions.ConnectTimeoutError,
            botocore.exceptions.ReadTimeoutError,
            botocore.exceptions.EndpointConnectionError,
        ) as e:
            msg = "Waiting for object storage to become accessible."
            self.logger.warning(f"{msg}: {e}")
            raise ErrorWithStatus(msg, WaitingStatus)

    def _reconcile_s3_ca_bundle(self, artifact_store_data: ArtifactStoreData) -> None:
        """Push the artifact store's TLS CA bundle into the workload container when required.

        In proxy mode the tracking server directly accesses the S3 store, so it must trust the
        store's TLS CA. The bundle is written to the path referenced by the AWS_CA_BUNDLE
        environment variable set in `_generate_environment`, a variable that the boto3 client that
        the tracking server relies on behind the scenes.

        This is necessary also when the tracking server is in non-proxy mode for the UI to work
        when inspecting artifacts, because in that case the tracking server has to directly access
        the artifact store regardless of the artifact serving mode.

        This is not necessary when the artifact store does not have a private CA chain.
        """
        tls_ca_chain = artifact_store_data["tls_ca_chain"]
        if tls_ca_chain:
            self.container.push(
                S3_CA_BUNDLE_CONTAINER_PATH, "\n".join(tls_ca_chain), make_dirs=True
            )

    def _check_leader(self):
        """Check if this unit is a leader."""
        if not self.unit.is_leader():
            self.logger.info("Not a leader, skipping setup")
            raise ErrorWithStatus("Waiting for leadership", WaitingStatus)

    def _check_service_mesh_configured(self) -> None:
        """Block when service-mesh relation is missing or when service mesh is enabled without a
        tracking-server waypoint principal."""
        if not self.model.get_relation(SERVICE_MESH_RELATION_NAME):
            self.logger.error(SERVICE_MESH_RELATION_REQUIRED_MESSAGE)
            raise ErrorWithStatus(
                SERVICE_MESH_RELATION_REQUIRED_MESSAGE,
                BlockedStatus,
            )

        if not self._get_tracking_server_waypoint_principal():
            self.logger.error(SERVICE_MESH_WAYPOINT_PRINCIPAL_REQUIRED_LOG_MESSAGE)
            raise ErrorWithStatus(
                SERVICE_MESH_WAYPOINT_PRINCIPAL_REQUIRED_STATUS_MESSAGE,
                BlockedStatus,
            )

    def _generate_environment(self) -> dict:
        """Return environment variables for the `mlflow server` command.

        See here how such environment variables provide defaults for `mlflow server` CLI options:
        https://mlflow.org/docs/3.15.1/api_reference/cli.html#mlflow-server
        """
        try:
            artifact_store_data = self._get_artifact_store_data()
            backend_store_uri = self._get_backend_store_uri()
            auth_secrets = self._get_or_create_auth_secrets()
            # recorded by the reconcile before the tracking server is first planned:
            encryption_passphrase = self._get_encryption_passphrase_in_use()
            if encryption_passphrase is None:
                raise ErrorWithStatus(
                    ENCRYPTION_PASSPHRASE_NOT_SET_UP_STATUS_MESSAGE, WaitingStatus
                )
            kek_version = self._get_kek_version()
        except ErrorWithStatus as error:
            self.logger.error("Failed to generate container configuration.")
            raise error

        s3_bucket_uri = f"s3://{self._resolve_bucket_name(artifact_store_data)}"

        environment_variables = {
            "MLFLOW_BACKEND_STORE_URI": backend_store_uri,
            "MLFLOW_EXPOSE_PROMETHEUS": METRICS_PATH,
            "MLFLOW_HOST": "0.0.0.0",
            "MLFLOW_PORT": self._tracking_server_port,
            # NOTE: security middleware disable as already provided by the outer Istio layer:
            # https://mlflow.org/docs/latest/self-hosting/security/network/#disable-security-middleware  # noqa: E501
            "MLFLOW_SERVER_DISABLE_SECURITY_MIDDLEWARE": "true",
            # enabling workspaces (tenants):
            "MLFLOW_ENABLE_WORKSPACES": "true",
            # disabling seeding new workspaces with default roles, as the charm manages them
            # exclusively and explicitly:
            "MLFLOW_RBAC_SEED_DEFAULT_ROLES": "false",
            # the charm-rendered basic_auth.ini (RBAC settings and custom authentication logic):
            "MLFLOW_AUTH_CONFIG_PATH": AUTH_CONFIG_CONTAINER_PATH,
            # static and identical across replicas, required by the auth app for CSRF/session:
            "MLFLOW_FLASK_SERVER_SECRET_KEY": auth_secrets["flask_secret_key"],
            # passphrase MLflow encrypts the API keys it stores with, instead of the default one
            # hardcoded upstream:
            "MLFLOW_CRYPTO_KEK_PASSPHRASE": encryption_passphrase,
            # version of the key encryption key (KEK) that MLflow derives from the passphrase,
            # recorded with each stored API key and increased on every passphrase rotation:
            "MLFLOW_CRYPTO_KEK_VERSION": str(kek_version),
            # trusted user-ID header the custom authentication logic reads to map requests to users:
            "IDENTITY_HEADER_NAME": self.model.config["identity_header_name"],
            # identity aliases (JSON) read by the tracking server's custom authentication logic,
            # kept in the layer environment so that a config change replans and restarts the server
            # to apply the updated aliases:
            "IDENTITY_ALIASES": json.dumps(self._get_identity_aliases()),
            # so that MLflow's auth app can import the charm-written custom authentication module:
            "PYTHONPATH": AUTH_CONFIG_DIR,
            # disabling MLflow's GenAI job-execution subsystem (online scoring, trace archival,
            # prompt optimization): a tracking server does not need it, and it otherwise spawns
            # several extra worker processes that each open database connections:
            "MLFLOW_SERVER_ENABLE_JOB_EXECUTION": "false",
        }

        # NOTE: the following environment variables for direct artifact store access are necessary
        # also when the tracking server is in non-proxy mode for the UI to work when inspecting
        # artifacts, because in that case the tracking server has to directly access the artifact
        # store regardless of the artifact serving mode:
        artifact_store_access_variables = {
            "MLFLOW_S3_ENDPOINT_URL": self._extract_s3_endpoint(artifact_store_data),
            "AWS_ACCESS_KEY_ID": artifact_store_data["access_key"],
            "AWS_SECRET_ACCESS_KEY": artifact_store_data["secret_key"],
        }
        if artifact_store_data["tls_ca_chain"]:
            artifact_store_access_variables["AWS_CA_BUNDLE"] = S3_CA_BUNDLE_CONTAINER_PATH
        if artifact_store_data["region"]:
            artifact_store_access_variables["AWS_DEFAULT_REGION"] = artifact_store_data["region"]
        environment_variables.update(artifact_store_access_variables)

        if self.proxy_mode:
            environment_variables.update(
                {
                    "MLFLOW_ARTIFACTS_DESTINATION": s3_bucket_uri,
                    "MLFLOW_DEFAULT_ARTIFACT_ROOT": "mlflow-artifacts:/",
                    "MLFLOW_SERVE_ARTIFACTS": "True",
                }
            )
        else:
            environment_variables.update(
                {
                    "MLFLOW_DEFAULT_ARTIFACT_ROOT": s3_bucket_uri,
                    "MLFLOW_SERVE_ARTIFACTS": "False",
                }
            )

        return environment_variables

    def _get_or_create_auth_secrets(self) -> dict:
        """Return the shared RBAC credentials, generating and persisting them on first use.

        The Flask secret key and the MLflow super-admin password are generated once by the leader
        and stored in an application-scoped Juju secret, so they stay stable across restarts and
        identical across replicas (the auth app requires a consistent Flask secret key).

        Must only be called by the leader unit.
        """
        try:
            content = self.model.get_secret(label=AUTH_SECRET_LABEL).get_content()
        except SecretNotFoundError:
            content = {
                "flask-secret-key": secrets.token_urlsafe(32),
                "admin-password": secrets.token_urlsafe(32),
            }
            self.app.add_secret(content, label=AUTH_SECRET_LABEL)

        return {
            "flask_secret_key": content["flask-secret-key"],
            "admin_password": content["admin-password"],
        }

    def _get_or_create_auth_metric_secrets(self) -> dict:
        """Return the read-only metrics reader credentials, generating them on first use.

        These credentials authenticate the mlflow-prometheus-exporter (over in-pod localhost Basic
        auth) to the tracking server, so that it can collect metrics with read-only grants across
        every workspace. The username defined in MLFLOW_METRICS_READER_USERNAME,
        while the password is generated once by the leader and stored in an
        application-scoped Juju secret.

        Must only be called by the leader unit.
        """
        try:
            content = self.model.get_secret(label=AUTH_METRICS_SECRET_LABEL).get_content()
        except SecretNotFoundError:
            content = {"metrics-password": secrets.token_urlsafe(32)}
            self.app.add_secret(content, label=AUTH_METRICS_SECRET_LABEL)

        return {
            "username": MLFLOW_METRICS_READER_USERNAME,
            "password": content["metrics-password"],
        }

    def _get_encryption_passphrase(self) -> str:
        """Return the passphrase MLflow should encrypt the API keys it stores with.

        The passphrase is read from the latest revision of the Juju user secret that the
        `encryption-passphrase` config option points to, which the user creates and grants to the
        charm. It differs from the passphrase in use (see `_get_encryption_passphrase_in_use`)
        until the charm has migrated the stored API keys to it.

        Raises:
            ErrorWithStatus(..., Blocked) when the passphrase is not available, as the config
            option is unset or the secret does not exist, is not granted, cannot be read or holds
            no passphrase.
        """
        secret_id = self.model.config.get(ENCRYPTION_PASSPHRASE_CONFIG_OPTION)
        if not secret_id:
            self.logger.error(ENCRYPTION_PASSPHRASE_REQUIRED_LOG_MESSAGE)
            raise ErrorWithStatus(ENCRYPTION_PASSPHRASE_REQUIRED_STATUS_MESSAGE, BlockedStatus)

        try:
            return get_user_secret_value(
                self.model, secret_id, ENCRYPTION_PASSPHRASE_SECRET_KEY, latest=True
            )
        except SecretNotFoundError:
            raise ErrorWithStatus(
                ENCRYPTION_PASSPHRASE_SECRET_NOT_FOUND_STATUS_MESSAGE.format(secret_id=secret_id),
                BlockedStatus,
            )
        except SecretNotGrantedError:
            raise ErrorWithStatus(
                ENCRYPTION_PASSPHRASE_SECRET_NOT_GRANTED_STATUS_MESSAGE.format(
                    secret_id=secret_id, app_name=self.app.name
                ),
                BlockedStatus,
            )
        except SecretKeyMissingError:
            raise ErrorWithStatus(
                ENCRYPTION_PASSPHRASE_SECRET_KEY_MISSING_STATUS_MESSAGE.format(
                    secret_id=secret_id
                ),
                BlockedStatus,
            )
        except ModelError as error:
            self.logger.error(
                ENCRYPTION_PASSPHRASE_SECRET_UNREADABLE_LOG_MESSAGE.format(
                    secret_id=secret_id, error=error
                )
            )
            raise ErrorWithStatus(
                ENCRYPTION_PASSPHRASE_SECRET_UNREADABLE_STATUS_MESSAGE.format(secret_id=secret_id),
                BlockedStatus,
            )

    def _get_encryption_passphrase_in_use(self) -> Optional[str]:
        """Return the passphrase the tracking server uses, as recorded by the charm, if any.

        The charm records it in its own secret, rather than relying on the revision of the user
        secret that the unit tracks, as Juju moves the unit to another revision right away, while
        it only commits the charm's records (this one and the KEK version) once the hook succeeds.

        Returns None until the charm first handles the passphrase for this app.
        """
        try:
            secret = self.model.get_secret(label=ENCRYPTION_PASSPHRASE_IN_USE_SECRET_LABEL)
        except SecretNotFoundError:
            return None
        # peeking at the latest revision rather than reading the one the unit tracks, which also
        # covers a revision recorded earlier in the same hook:
        return secret.peek_content()[ENCRYPTION_PASSPHRASE_SECRET_KEY]

    def _get_peer_relation(self) -> Relation:
        """Return the peer relation, whose application data stores the charm's internal state.

        Raises:
            ErrorWithStatus(..., Waiting) when the peer relation does not exist yet, as in the
            first hooks of a deployment.
        """
        relation = self.model.get_relation(PEER_RELATION_NAME)
        if not relation:
            raise ErrorWithStatus(PEER_RELATION_MISSING_STATUS_MESSAGE, WaitingStatus)
        return relation

    def _get_stored_kek_version(self) -> Optional[int]:
        """Return the KEK version stored in the peer relation's application data, if any.

        Raises:
            ErrorWithStatus(..., Waiting) when the peer relation does not exist yet.
        """
        version = self._get_peer_relation().data[self.app].get(KEK_VERSION_PEER_DATA_KEY)
        return int(version) if version else None

    def _get_kek_version(self) -> int:
        """Return the version of the key encryption key (KEK) that MLflow uses.

        The version is read from the peer relation's application data, defaulting to MLflow's own
        default when not stored yet.

        Raises:
            ErrorWithStatus(..., Waiting) when the peer relation does not exist yet.
        """
        version = self._get_stored_kek_version()
        return DEFAULT_KEK_VERSION if version is None else version

    def _set_kek_version(self, version: int) -> None:
        """Store the version of the KEK in the peer relation's application data.

        Must only be called by the leader unit.

        Raises:
            ErrorWithStatus(..., Waiting) when the peer relation does not exist yet.
        """
        self._get_peer_relation().data[self.app][KEK_VERSION_PEER_DATA_KEY] = str(version)

    def _rotate_encryption_passphrase(
        self, current_passphrase: str, current_kek_version: int, new_passphrase: str
    ) -> None:
        """Rotate the encryption passphrase from the current one to the new one.

        Stops the tracking server, migrates the API keys stored by MLflow from the given current
        passphrase and KEK version to the given new passphrase and the next KEK version, switches
        to them, and starts the server again. If the migration fails, nothing is changed and the
        server is started again as it was.

        Args:
            current_passphrase: The passphrase the stored API keys are encrypted with.
            current_kek_version: The KEK version the stored API keys are encrypted with.
            new_passphrase: The passphrase to migrate the stored API keys to.

        Raises:
            ErrorWithStatus(..., Waiting) when the workload container or the peer relation are not
            available yet, in which case the tracking server is left untouched.
            ErrorWithStatus(..., Blocked) when the migration fails.
        """
        if not self.container.can_connect():
            raise ErrorWithStatus(f"Container {self._container_name} is not ready", WaitingStatus)

        # getting everything the rotation needs before stopping the server, including the peer
        # relation, which the new KEK version is stored in:
        backend_store_uri = self._get_backend_store_uri()
        self._get_peer_relation()

        self.unit.status = MaintenanceStatus(ENCRYPTION_PASSPHRASE_ROTATION_STATUS_MESSAGE)
        services = self.container.get_services()
        if self._container_name in services and services[self._container_name].is_running():
            self.container.stop(self._container_name)

        # NOTE: on any failure but a failed migration, which changes nothing, the server is left
        # stopped rather than started with a passphrase or KEK version that may not decrypt the
        # stored API keys, and the next hook checks them again to switch to the right ones:
        try:
            self._migrate_api_keys(
                backend_store_uri, current_passphrase, current_kek_version, new_passphrase
            )
        except ErrorWithStatus:
            # starting the server again as it was, which needs an explicit replan as its layer
            # does not change:
            self.container.replan()
            raise

        self._switch_encryption_passphrase(new_passphrase, current_kek_version + 1)
        update_layer(self._container_name, self.container, self._mlflow_server_layer, self.logger)

    def _migrate_api_keys(
        self,
        backend_store_uri: str,
        current_passphrase: str,
        current_kek_version: int,
        new_passphrase: str,
    ) -> None:
        """Migrate the API keys stored by MLflow to a new passphrase and the next KEK version.

        Runs `mlflow crypto rotate-kek` in the workload container, which migrates the API keys of
        all workspaces in a single database transaction, so nothing changes if it fails. The
        tracking server must be stopped first.

        Command reference:
            https://mlflow.org/docs/latest/genai/governance/ai-gateway/api-keys/key-rotation/

        Raises:
            ErrorWithStatus(..., Blocked) if the migration fails.
        """
        process = self.container.exec(
            ["mlflow", "crypto", "rotate-kek", "--yes"],
            environment={
                "MLFLOW_BACKEND_STORE_URI": backend_store_uri,
                "MLFLOW_CRYPTO_KEK_PASSPHRASE": current_passphrase,
                "MLFLOW_CRYPTO_KEK_VERSION": str(current_kek_version),
            },
            # passing the new passphrase to the command's prompt, which asks for it twice, rather
            # than to its `--new-passphrase` option, which would expose it in the process list:
            stdin=f"{new_passphrase}\n{new_passphrase}\n",
        )
        try:
            process.wait_output()
        except ExecError as error:
            # NOTE: the command's output is deliberately NOT logged, as it can embed the backend
            # store URI (and thus database credentials):
            self.logger.error(
                ENCRYPTION_PASSPHRASE_ROTATION_FAILED_LOG_MESSAGE.format(exit_code=error.exit_code)
            )
            raise ErrorWithStatus(
                ENCRYPTION_PASSPHRASE_ROTATION_FAILED_STATUS_MESSAGE, BlockedStatus
            )

    def _switch_encryption_passphrase(self, passphrase: str, kek_version: int) -> None:
        """Record the given passphrase and KEK version as the ones the tracking server uses.

        The server's environment is generated from them, so the server uses them once its layer is
        updated. Juju only commits both records (the KEK version in the peer relation and the
        passphrase in the charm's own secret) once the hook succeeds, so they never get out of
        sync with each other, whatever fails.

        Must only be called by the leader unit.

        Raises:
            ErrorWithStatus(..., Waiting) when the peer relation does not exist yet, before
            recording anything.
        """
        self._set_kek_version(kek_version)

        content = {ENCRYPTION_PASSPHRASE_SECRET_KEY: passphrase}
        try:
            secret = self.model.get_secret(label=ENCRYPTION_PASSPHRASE_IN_USE_SECRET_LABEL)
        except SecretNotFoundError:
            self.app.add_secret(content, label=ENCRYPTION_PASSPHRASE_IN_USE_SECRET_LABEL)
        else:
            if secret.peek_content() != content:
                secret.set_content(content)
                # tracking the new revision, so that Juju lets the charm remove the previous ones,
                # which hold previous passphrases (see `_on_secret_remove`):
                secret.get_content(refresh=True)

        # moving the unit to the latest revision of the user secret, which the charm does not rely
        # on, only so that Juju can prune the previous ones (e.g. with `--auto-prune`):
        secret_id = self.model.config[ENCRYPTION_PASSPHRASE_CONFIG_OPTION]
        self.model.get_secret(id=secret_id).get_content(refresh=True)

    def _check_stored_api_keys(self, passphrases: dict[str, str]) -> StoredApiKeys:
        """Return the KEK versions of the stored API keys and which passphrases decrypt them.

        Runs a read-only script in the workload container, passing the passphrases via its
        environment rather than its arguments, which would expose them in the process list.

        Args:
            passphrases: The passphrases to try, by name.

        Returns:
            The sorted KEK versions of the stored API keys, and the names of the given passphrases
            that decrypt all of them (only when they all have the same KEK version).

        Raises:
            ErrorWithStatus(..., Waiting) when the check could not complete, e.g. as the database
            is not reachable yet, so that it is retried.
        """
        process = self.container.exec(
            ["python3", "-c", Path(ENCRYPTION_CHECK_SOURCE_PATH).read_text()],
            environment={
                "MLFLOW_BACKEND_STORE_URI": self._get_backend_store_uri(),
                "PASSPHRASES": json.dumps(passphrases),
            },
        )
        try:
            stdout, _ = process.wait_output()
        except ExecError as error:
            self.logger.warning(
                STORED_API_KEYS_CHECK_FAILED_LOG_MESSAGE.format(exit_code=error.exit_code)
            )
            raise ErrorWithStatus(STORED_API_KEYS_CHECK_FAILED_STATUS_MESSAGE, WaitingStatus)

        # the result is printed on the last line, after any logs:
        return json.loads(stdout.strip().splitlines()[-1])

    def _reconcile_encryption_passphrase(self) -> None:
        """Make the tracking server use the passphrase the stored API keys are encrypted with.

        Does actual work in any of these 2 cases:
        - the passphrase in use differs from the one in the secret, e.g. after
          `juju update-secret` or after pointing the `encryption-passphrase` config option to
          another secret
        - no KEK version is stored yet, as the charm has never handled the passphrase for this
          app: on a fresh deployment, after upgrading from a charm revision that did not manage
          the passphrase, or when a new app is deployed on an existing database

        In those cases, the charm does not trust its own records (the passphrase in use and the
        KEK version) to describe the API keys in the database, as they may not, e.g. if the
        database was restored from a backup. Instead, it first checks which KEK version the
        stored API keys have and which passphrase decrypts them, and then:
        - if there are no stored API keys: keeps the KEK version in use (MLflow's default one if
          none is stored yet), and rotates from the passphrase in use, if any, to the new one,
          which migrates any API key created meanwhile, or switches to the new one otherwise
        - if the passphrase in use decrypts them: rotates from it and their KEK version to the new
          passphrase, if any, or stores their KEK version otherwise
        - if the new passphrase decrypts them: switches to it and their KEK version without
          rotating, as the API keys already use them, e.g. if a hook failed once they were
          migrated
        - if MLflow's default passphrase decrypts them: blocks, leaving it to the user to migrate
          them, by first setting the secret to MLflow's default passphrase and then updating it

        Raises:
            ErrorWithStatus(..., Blocked) when the stored API keys have several KEK versions, or
            only MLflow's default passphrase decrypts them, or none of the passphrases does, in
            which cases the tracking server is left untouched, besides the errors raised by the
            check, the rotation and the switch.
        """
        current_passphrase = self._get_encryption_passphrase_in_use()
        new_passphrase = self._get_encryption_passphrase()
        if new_passphrase == current_passphrase and self._get_stored_kek_version() is not None:
            return

        passphrases = {"new": new_passphrase, "default": DEFAULT_KEK_PASSPHRASE}
        if current_passphrase is not None:
            passphrases["current"] = current_passphrase
        stored_api_keys = self._check_stored_api_keys(passphrases)
        versions = stored_api_keys["versions"]
        decrypting = stored_api_keys["decrypting"]

        # This should never occur under normal operation of the charm
        if len(versions) > 1:
            self.logger.error(
                STORED_API_KEYS_SEVERAL_KEK_VERSIONS_LOG_MESSAGE.format(versions=versions)
            )
            raise ErrorWithStatus(
                STORED_API_KEYS_SEVERAL_KEK_VERSIONS_STATUS_MESSAGE, BlockedStatus
            )

        if not versions or "current" in decrypting:
            # without stored API keys, any KEK version works, so keeping the one in use:
            kek_version = versions[0] if versions else self._get_kek_version()
            # NOTE: rotating even without stored API keys, to migrate any created meanwhile:
            if current_passphrase is not None and new_passphrase != current_passphrase:
                self._rotate_encryption_passphrase(current_passphrase, kek_version, new_passphrase)
            else:
                self._switch_encryption_passphrase(new_passphrase, kek_version)
        elif "new" in decrypting:
            self._switch_encryption_passphrase(new_passphrase, versions[0])
        elif "default" in decrypting:
            self.logger.error(STORED_API_KEYS_DEFAULT_PASSPHRASE_LOG_MESSAGE)
            raise ErrorWithStatus(STORED_API_KEYS_DEFAULT_PASSPHRASE_STATUS_MESSAGE, BlockedStatus)
        else:
            self.logger.error(STORED_API_KEYS_UNDECRYPTABLE_LOG_MESSAGE)
            raise ErrorWithStatus(STORED_API_KEYS_UNDECRYPTABLE_STATUS_MESSAGE, BlockedStatus)

    def _on_secret_remove(self, event: SecretRemoveEvent) -> None:
        """Remove the revisions of the recorded passphrase in use that no unit tracks anymore.

        So that the charm does not keep previous passphrases: Juju never fires this event for the
        latest revision, which holds the passphrase in use.
        """
        if not self.unit.is_leader():
            return
        if event.secret.label == ENCRYPTION_PASSPHRASE_IN_USE_SECRET_LABEL:
            event.remove_revision()

    def _get_identity_aliases(self) -> dict[str, str]:
        """Return the validated flat ``{secondary-identity: primary-identity}`` alias map.

        Parsed from the optional ``identity_aliases`` config: each key is a secondary identity
        received via the trusted user-ID header (an IAM email, a programmatic client ID or an
        in-mesh namespace name) and each value is the primary identity already used as an MLflow
        username, so that identities as keys alias identities as respective values. Unmapped
        identities resolve to themselves, and several secondaries may map to one primary identity.

        Raises:
            ErrorWithStatus(..., Blocked) when the config is malformed, so the operator can fix it.
        """
        raw_config = self.model.config["identity_aliases"]
        if not raw_config.strip():
            return {}  # no identity aliases configured

        try:
            aliases = yaml.safe_load(raw_config)
        except yaml.YAMLError as error:
            self.logger.error(f"Config 'identity_aliases' is not valid YAML: {error}")
            raise ErrorWithStatus(
                "Config 'identity_aliases' is not valid YAML. Check the unit logs and act "
                "accordingly.",
                BlockedStatus,
            )

        if aliases is None:
            return {}  # no identity aliases configured

        if not isinstance(aliases, dict):
            self.logger.error(
                "Config 'identity_aliases' must be a YAML mapping of "
                "'<secondary-identity>: <primary-identity>' entries."
            )
            raise ErrorWithStatus(
                "Config 'identity_aliases' is not a valid mapping. Check the unit logs and act "
                "accordingly.",
                BlockedStatus,
            )

        for identity in (*aliases, *aliases.values()):
            if not isinstance(identity, str) or not identity.strip():
                self.logger.error(
                    "Config 'identity_aliases' identities must be non-empty strings; quote any "
                    "value that YAML would otherwise read as a number or boolean."
                )
                raise ErrorWithStatus(
                    "Config 'identity_aliases' has invalid identities. Check the unit logs and "
                    "act accordingly.",
                    BlockedStatus,
                )

        # NOTE: keeping the map flat (single-hop resolution): an identity used as both an alias key
        # and a primary value would chain, so it is rejected rather than resolved ambiguously:
        chained_identities = set(aliases) & set(aliases.values())
        if chained_identities:
            self.logger.error(
                f"Config 'identity_aliases' uses {sorted(chained_identities)} as both an alias "
                "and a primary identity; aliases must map directly to a primary identity."
            )
            raise ErrorWithStatus(
                "Config 'identity_aliases' has a chained alias. Check the unit logs and act "
                "accordingly.",
                BlockedStatus,
            )

        return aliases

    def _reconcile_auth_config(self) -> None:
        """Render and push the RBAC auth config and the custom authentication module.

        Writes into the workload container the custom authentication module (shipped in the charm)
        and the rendered basic_auth.ini that points MLflow at it, at the paths that the server's
        environment then references via `MLFLOW_AUTH_CONFIG_PATH` and `PYTHONPATH`.
        """
        auth_secrets = self._get_or_create_auth_secrets()

        # the Python module defining the custom authentication logic run by the tracking server:
        custom_auth_module = Path(AUTH_MODULE_SOURCE_PATH).read_text()
        self.container.push(AUTH_MODULE_CONTAINER_PATH, custom_auth_module, make_dirs=True)

        # the file configuring the authentication logic of MLflow, which internally points to the
        # above-mentioned custom authentication module's path:
        auth_config = Template(Path(AUTH_CONFIG_TEMPLATE_PATH).read_text()).render(
            database_uri=self._get_backend_store_uri(),
            admin_username=MLFLOW_SUPER_ADMIN_USERNAME,
            admin_password=auth_secrets["admin_password"],
            authorization_function=AUTHORIZATION_FUNCTION,
        )
        self.container.push(AUTH_CONFIG_CONTAINER_PATH, auth_config, make_dirs=True)

    def _reconcile_mlflow_client_grants(self, exclude_relation_id: Optional[int] = None):
        """Reconciles user grants across workspaces as requested over every mlflow-client relation.

        Args:
            exclude_relation_id: relation to skip, set when reconciling on its removal so that the
                departing requirer's grants are pruned.
        """
        if not self.unit.is_leader():
            return

        # the charm's own read-only metrics reader is always part of the desired set, granted the
        # read-only tier across every workspace, with its password (re)set from the Juju secret:
        metrics_credentials = self._get_or_create_auth_metric_secrets()
        users_grants_across_workspaces = [
            {
                "username": metrics_credentials["username"],
                "password": metrics_credentials["password"],
                "is_super_admin": False,
                "workspace_grants": {"*": MLFLOW_METRICS_READER_TIER},
            }
        ]
        relation_responses_to_requirers = []
        for relation in self.model.relations[MLFLOW_CLIENT_RELATION_ENDPOINT]:
            if relation.id == exclude_relation_id:
                continue

            for request in self.mlflow_client_provider.requests(relation):
                user_grants = self._build_mlflow_client_user_grants(request)
                if user_grants is None:
                    continue

                users_grants_across_workspaces.append(user_grants)
                relation_responses_to_requirers.append(
                    (
                        relation.id,
                        ResourceProviderModel(
                            request_id=request.request_id,
                            # NOTE: `entity_name` necessary for the library to work properly even
                            # if the requirer is already aware of its value because it imposes it:
                            entity_name=request.entity_name,
                        ),
                    )
                )

        # NOTE: the desired set always contains at least the charm's metrics reader, so the
        # reconcile always runs, which also prunes the grants of removed or emptied requests:
        self._exec_mlflow_client_reconcile(users_grants_across_workspaces)

        # communicating reconcile results to requirers:
        for relation_id, response in relation_responses_to_requirers:
            self.mlflow_client_provider.set_response(relation_id, response)

    def _build_mlflow_client_user_grants(self, request) -> Optional[dict]:
        """Turn an mlflow-client request into the workspace grants of the user it represents.

        Parses the request's `entity-permissions` into:
        - either a set of workspace-wide grants (`resource_type == "workspace"`, one tier each)
        - or a single global super-admin promotion (`resource_type == "super-admin"`)

        Requests are skipped (and logged) when they:
        - either are empty
        - or claim the charm's own, reserved super-admin username
        - or mix super-admin with workspace-wide grants
        - or carry an unknown resource type or tier
        """
        username = request.entity_name
        if not username:
            self.logger.warning("Ignoring mlflow-client request with empty username.")
            return None

        if username in (MLFLOW_SUPER_ADMIN_USERNAME, MLFLOW_METRICS_READER_USERNAME):
            self.logger.warning(
                "Ignoring mlflow-client request claiming one of the charm's reserved usernames."
            )
            return None

        is_super_admin = False
        workspace_grants = []
        for permission in request.entity_permissions or []:
            # for a super-admin permission instance:
            if permission.resource_type == MLFLOW_CLIENT_SUPER_ADMIN_RESOURCE_TYPE:
                is_super_admin = True
            # for a workspace-wide permission instance:
            elif permission.resource_type == MLFLOW_CLIENT_WORKSPACE_RESOURCE_TYPE:
                tier = (
                    permission.privileges[0]
                    if permission.privileges
                    else MLFLOW_CLIENT_DEFAULT_TIER
                )
                if tier not in MLFLOW_CLIENT_TIERS:
                    self.logger.error(
                        f"Ignoring mlflow-client request with unknown tier '{tier}'."
                    )
                    return None

                workspace_grants.append([permission.resource_name, tier])
            # for an unknown permission instance:
            else:
                self.logger.error(
                    "Ignoring mlflow-client request with unknown resource type "
                    f"'{permission.resource_type}'."
                )
                return None

        if is_super_admin and workspace_grants:
            self.logger.error(
                "Ignoring mlflow-client request combining super-admin with workspace grants."
            )
            return None

        if not is_super_admin and not workspace_grants:
            self.logger.error(
                "Ignoring mlflow-client request with neither super-admin nor workspace-wide grants."
            )
            return None

        return {
            "username": username,
            "is_super_admin": is_super_admin,
            "workspace_grants": workspace_grants,
        }

    def _exec_mlflow_client_reconcile(self, users_grants_across_workspaces: list) -> None:
        """Reconcile users' grants across workspaces in the tracking server's container.

        Run a Python script in the tracking server's container to reconcile users' grants across
        workspaces as per the given, desired set of grants. The script acts directly on MLflow's
        auth store instead of calling the tracking server's HTTP API, so that the reconcile never
        has to authenticate to MLflow and keeps working even if the charm's super-admin was changed
        or deleted (intentionally or inadvertently) by an external super-admin.
        """
        payload = json.dumps(
            {
                "users": users_grants_across_workspaces,
                "protected_admin": MLFLOW_SUPER_ADMIN_USERNAME,
            }
        )
        reconcile_script = Path(MLFLOW_CLIENT_RECONCILE_SOURCE_PATH).read_text()
        process = self.container.exec(
            ["python3", "-c", reconcile_script, payload],
            service_context=self._container_name,
        )
        try:
            process.wait_output()
        except ExecError as error:
            self.logger.error(f"Failed to reconcile mlflow-client access: {error.stderr}")
            raise ErrorWithStatus(
                "Failed to reconcile mlflow-client access; will retry.", WaitingStatus
            )

    def _on_mlflow_client_relation_broken(self, event) -> None:
        """Revoke a departing mlflow-client requirer's access on relation removal.

        Only grants themselves are revoked, while the requested MLflow user and workspaces are
        retained, as other requirers or externally authenticated users may rely on them. For the
        same reason, grants not directly owned (generated) by the charm such as those externally,
        independently generated by admins and super-admins from the client side are also retained.
        """
        if not self.unit.is_leader():
            return

        if not self.container.can_connect():
            event.defer()
            return

        try:
            # reconciling with the departing relation excluded, so as to exclude its and only its
            # grants (and not the ones of other mlflow-client relations):
            self._reconcile_mlflow_client_grants(exclude_relation_id=event.relation.id)
        except ErrorWithStatus as err:
            self.model.unit.status = err.status
            self.logger.info(f"Event {event} stopped early with message: {str(err)}")
            if isinstance(err.status, WaitingStatus):
                event.defer()

    def _reconcile_policy_resource_manager(self):
        if not self.unit.is_leader():
            return
        if self.model.get_relation(SERVICE_MESH_RELATION_NAME):
            # this only manages the waypoint (in-mesh) allowance for the tracking server; each
            # related ingress's gateway is allowed to reach the tracking server port by a separate
            # AuthorizationPolicy that the istio-ingress-k8s charm creates automatically, one per
            # related ingress.
            tracking_server_policy = self._build_tracking_server_authorization_policy()
            self._policy_resource_manager.reconcile(
                policies=[],
                mesh_type=self._mesh.mesh_type,
                raw_policies=[tracking_server_policy] if tracking_server_policy else [],
            )

    def _get_tracking_server_waypoint_principal(self) -> Optional[str]:
        """Return the SPIFFE principal of the platform waypoint proxy, from config."""
        principal = self.model.config.get("istio_waypoint_principal") or ""
        return principal.strip() or None

    def _build_tracking_server_authorization_policy(self) -> Optional[AuthorizationPolicy]:
        """Build the authorization policy allowing in-mesh access to the tracking server port.

        Only the platform waypoint proxy's principal is configured here: it is the identity the
        tracking server's ztunnel sees for in-mesh traffic. Ingress traffic is allowed separately,
        by an AuthorizationPolicy that the istio-ingress-k8s charm creates automatically for each
        related ingress (permitting that gateway's workload to reach the tracking server port).
        Returns None when no waypoint principal is configured, so no policy is created.
        """
        waypoint_principal = self._get_tracking_server_waypoint_principal()
        if not waypoint_principal:
            return None

        spec = AuthorizationPolicySpec(
            selector=WorkloadSelector(
                matchLabels={"app.kubernetes.io/name": self.app.name},
            ),
            action=Action.allow,
            rules=[
                Rule(
                    from_=[From(source=Source(principals=[waypoint_principal]))],
                    to=[To(operation=Operation(ports=[str(self._tracking_server_port)]))],
                ),
            ],
        )
        return AuthorizationPolicy(
            metadata=ObjectMeta(
                name=f"{self.app.name}-tracking-server-access",
                namespace=self.model.name,
            ),
            spec=spec.model_dump(by_alias=True, exclude_unset=True, exclude_none=True),
        )

    def _reconcile_identity_traffic_extension(self) -> None:
        """Reconcile the TrafficExtension identifying in-mesh callers by their namespace."""
        if not self.unit.is_leader():
            return
        if not self.model.get_relation(SERVICE_MESH_RELATION_NAME):
            # without a service mesh there is no waypoint to extend; any previously created
            # resource is removed by the relation-broken handler.
            return

        traffic_extension = self._build_identity_traffic_extension()
        self._traffic_extension_resource_manager.reconcile([traffic_extension])

    def _build_identity_traffic_extension(self) -> GenericNamespacedResource:
        """Build the TrafficExtension stamping in-mesh callers' namespace as their identity.

        The waypoint proxy fronting the tracking server overwrites the trusted user-ID header with
        the namespace of the calling workload, taken from its verified mTLS identity, so that
        in-mesh clients are mapped to an MLflow user they cannot spoof. Targeting the tracking
        server's Service (rather than the waypoint's Gateway) keeps the extension from running for
        the other workloads that the same waypoint fronts.
        """
        rendered = Template(Path(TRAFFIC_EXTENSION_TEMPLATE_PATH).read_text()).render(
            name=f"{self.app.name}-source-namespace-as-identity",
            namespace=self.model.name,
            service_name=self._service_name,
            identity_header_name=self.model.config["identity_header_name"],
        )
        return TrafficExtension.from_dict(yaml.safe_load(rendered))

    def _remove_authorization_policies(self, _):
        if not self.unit.is_leader():
            return
        self._policy_resource_manager.reconcile(
            policies=[], mesh_type=MeshType.istio, raw_policies=[]
        )

    def _remove_identity_traffic_extension(self, _):
        if not self.unit.is_leader():
            return
        self._traffic_extension_resource_manager.reconcile([])

    def _on_upgrade_charm(self, event) -> None:
        """Handle the upgrade-charm event by running migrations to possibly newer database schemas.

        Migrate an out-of-date tracking database schema so that a charm refresh shipping an MLflow
        release with schema changes is applied automatically instead of leaving the workload to
        crash-loop. A distinctive Maintenance status is set while the migration runs.

        The workload is (re)planned and the unit status reconciled by the `config-changed` handler
        (`_on_event`) that Juju always fires right after `upgrade-charm`, so this handler only needs
        to migrate the schema before that and not to replan the workload or restore the status.

        Transient failures (the workload container or the database not yet being reachable) surface
        as a Waiting status and defer the event, so Juju re-emits it on a later hook and the
        migration is retried. A genuine migration failure surfaces as a Blocked status and is not
        deferred, as it needs manual intervention.
        """
        if not self.unit.is_leader():
            self.logger.info("Not a leader, skipping database schema migration.")
            return

        try:
            if not self.container.can_connect():
                raise ErrorWithStatus(
                    "Workload container is not ready; will retry the schema migration.",
                    WaitingStatus,
                )

            self._reconcile_database_schema()

        except ErrorWithStatus as err:
            self.model.unit.status = err.status
            self.logger.info(f"Event {event} stopped early with message: {str(err)}")

            # NOTE: deferring only when waiting, so that a genuine migration failure (Blocked) is
            # surfaced and not retried while the migration is instead retried when waiting for the
            # workload to be ready or for something else:
            if isinstance(err.status, WaitingStatus):
                event.defer()

    def _on_pebble_ready(self, _):
        """Configure started container."""
        if not self.container.can_connect():
            # Pebble Ready event should indicate that container is available
            raise ErrorWithStatus("Pebble is ready and container is not ready", BlockedStatus)

        # proceed with other actions
        self._on_event(_)

    def _on_backend_store_relation_removed(self, _) -> None:
        """Stop the tracking server and block the unit when the backend store relation is removed.

        Without a backend store the tracking server cannot serve requests, so its workload service
        is stopped and the unit is blocked until the relation is re-added.
        """
        if self.container.can_connect():
            services = self.container.get_services()
            if self._container_name in services and services[self._container_name].is_running():
                self.logger.info("Backend store relation removed; stopping the tracking server.")
                self.container.stop(self._container_name)

        self.unit.status = BlockedStatus(
            f"Please add the relation {RELATION_ENDPOINT_FOR_BACKEND_STORE_DB}"
        )

    def _on_event(self, event) -> None:
        """Perform all required actions for the Charm."""
        try:
            self._check_leader()

            self._check_service_mesh_configured()

            self._ensure_bucket_exists()

            if not self.container.can_connect():
                raise ErrorWithStatus(
                    f"Container {self._container_name} is not ready", WaitingStatus
                )

            # (re)rendering the required authentication configurations, including the custom
            # authentication module, into the workload:
            self._reconcile_auth_config()

            self._reconcile_encryption_passphrase()

            update_layer(
                self._container_name, self._container, self._mlflow_server_layer, self.logger
            )

            self._reconcile_s3_ca_bundle(self._get_artifact_store_data())

            self._reconcile_policy_resource_manager()

            self._reconcile_identity_traffic_extension()

            if not self.exporter_container.can_connect():
                raise ErrorWithStatus(
                    f"Container {self._exporter_container_name} is not ready", WaitingStatus
                )
            update_layer(
                self._exporter_container_name,
                self.exporter_container,
                self._mlflow_exporter_layer,
                self.logger,
            )

            # NOTE: MLflow clients' workspace grants, as well as the charm's own metrics reader's,
            # are reconciled here, on every holistic charm
            # reconcile with an idempotent approach, rather than by observing the provider
            # library's per-request events, because:
            # - the library splits the request lifecycle across three mutually-exclusive events,
            # `resource_entity_requested` (initial request), `resource_entity_permissions_changed`
            # (later grant edits) and `relation_broken` (removal), and this way not only are they
            # all handled in every case at once, but grant edits even take effect even without
            # recreating the relation
            # - this ensures workspace grants are re-provisioned even after events unrelated to the
            # mlflow_client relation, such as workload restarts or backend-store re-relations,
            # which avoids drifts in MLflow's auth state (which lives in the backend store)
            self._reconcile_mlflow_client_grants()

        except ErrorWithStatus as err:
            self.model.unit.status = err.status
            self.logger.info(f"Event {event} stopped early with message: {str(err)}")
            return

        self.model.unit.status = ActiveStatus()

    def _on_ambient_mode_ingress_ready(self, _):
        """Configure the ingess for ambient mode."""
        # submit_config publishes this same config to every istio-ingress-route
        # relation, so all related ingress providers are (re)configured at once.
        if self.unit.is_leader():

            try:
                self.ambient_mode_ingress.submit_config(self._ingress_config)

            except Exception as error:
                error_message = f"Failed to submit ingress config: {error}"
                self.model.unit.status = BlockedStatus(error_message)
                self.logger.error(error_message)
                return

        self.model.unit.status = ActiveStatus()


if __name__ == "__main__":
    main(MlflowCharm)
