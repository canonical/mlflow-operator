# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Unit tests for the encryption passphrase of the API keys stored by MLflow and its rotation."""

import json
import logging
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import MagicMock, call, patch

import pytest
from charmed_kubeflow_chisme.exceptions import ErrorWithStatus
from charmed_kubeflow_chisme.pebble import update_layer
from ops import pebble
from ops.model import BlockedStatus, ModelError, SecretNotFoundError, WaitingStatus
from ops.testing import ExecArgs, ExecResult, Harness

from charm import MlflowCharm
from utils import SecretKeyMissingError, SecretNotGrantedError

CHARM_NAME = "mlflow-server"
WORKLOAD_CONTAINER_NAME = CHARM_NAME
PEBBLE_SERVICE_NAME = CHARM_NAME
BACKEND_STORE_URI = "postgresql://u:p@h:3306/mlflow"
# normalized artifact store data, as returned by MlflowCharm._get_artifact_store_data:
OBJECT_STORAGE_DATA_NORMALIZED = {
    "access_key": "s3-access-key",
    "secret_key": "s3-super-secret-key",
    "host": "s3.namespace",
    "port": 9000,
    "secure": False,
    "region": "",
    "bucket": "relation-bucket",
    "tls_ca_chain": None,
}
AUTH_SECRETS = {
    "flask_secret_key": "test-flask-secret-key",
    "admin_password": "test-admin-password",
}
CONFIG_OPTION_NAME_FOR_ENCRYPTION_PASSPHRASE = "encryption-passphrase"
ENCRYPTION_PASSPHRASE_SECRET_KEY = "passphrase"
ENCRYPTION_PASSPHRASE_SECRET_ID = "secret:nevergonnagiveuup000"
EXPECTED_ENCRYPTION_PASSPHRASE = "test-encryption-passphrase"
# redefined here rather than imported from the charm, so that changing them is caught:
EXPECTED_MISSING_CONFIG_STATUS_MESSAGE = "Missing encryption-passphrase config"
EXPECTED_MISSING_CONFIG_LOG_MESSAGE = (
    "Config 'encryption-passphrase' is not set. Set it to the URI of a Juju secret granted to "
    "this application and holding the passphrase under the 'passphrase' key."
)
PEER_RELATION_NAME = "mlflow-peers"
KEK_VERSION_PEER_DATA_KEY = "kek-version"
ENCRYPTION_PASSPHRASE_IN_USE_SECRET_LABEL = "mlflow-encryption-passphrase-in-use"
ROTATE_KEK_COMMAND = ["mlflow", "crypto", "rotate-kek"]
ENCRYPTION_CHECK_SCRIPT = Path("src/encryption_check.py").read_text()
# MLflow's default passphrase, as per:
# https://github.com/mlflow/mlflow/blob/v3.15.1/mlflow/utils/crypto.py#L30
DEFAULT_KEK_PASSPHRASE = "mlflow-default-kek-passphrase-for-development-only"
EXPECTED_PEER_RELATION_MISSING_STATUS_MESSAGE = "Waiting for mlflow-peers relation"
EXPECTED_ROTATION_FAILED_STATUS_MESSAGE = (
    "Failed to rotate the encryption passphrase. Check the unit logs and act accordingly."
)
EXPECTED_ROTATION_FAILED_LOG_MESSAGE = (
    "Migrating the stored API keys to the new encryption passphrase ('mlflow crypto rotate-kek') "
    "failed with exit code 1, so nothing was changed. Make sure that the database is reachable "
    "and that the current passphrase is the one the stored API keys are encrypted with."
)
EXPECTED_CHECK_FAILED_STATUS_MESSAGE = "Could not check the stored API keys; will retry."
EXPECTED_CHECK_FAILED_LOG_MESSAGE = (
    "Could not check the API keys stored by MLflow (e.g. as the database is not reachable yet): "
    "exit code 1"
)


def add_encryption_passphrase_secret(harness: Harness, content: dict) -> str:
    """Add a user secret with the given content, grant it and point the config option to it."""
    secret_id = harness.add_user_secret(content)
    harness.grant_secret(secret_id, CHARM_NAME)
    harness.update_config({CONFIG_OPTION_NAME_FOR_ENCRYPTION_PASSPHRASE: secret_id})
    return secret_id


def record_encryption_passphrase_in_use(harness: Harness, passphrase: str) -> None:
    """Record the given passphrase as the one the tracking server uses, as the charm does."""
    harness.charm.app.add_secret(
        {ENCRYPTION_PASSPHRASE_SECRET_KEY: passphrase},
        label=ENCRYPTION_PASSPHRASE_IN_USE_SECRET_LABEL,
    )


@pytest.fixture
def server_environment_inputs() -> Iterator[None]:
    """Mock the inputs of the tracking server's environment, other than the encryption ones."""
    with patch.multiple(
        "charm.MlflowCharm",
        _get_artifact_store_data=MagicMock(return_value=OBJECT_STORAGE_DATA_NORMALIZED),
        _get_backend_store_uri=MagicMock(return_value=BACKEND_STORE_URI),
        _get_or_create_auth_secrets=MagicMock(return_value=AUTH_SECRETS),
    ):
        yield


def start_tracking_server(harness: Harness) -> None:
    """Plan the tracking server's layer and start it, as the reconcile does."""
    update_layer(
        WORKLOAD_CONTAINER_NAME,
        harness.charm.container,
        harness.charm._mlflow_server_layer,
        harness.charm.logger,
    )


@pytest.fixture
def pending_rotation(harness: Harness, server_environment_inputs) -> None:
    """Run the tracking server with "old-passphrase" in use and then update the secret with
    "new-passphrase", so that the passphrase is due to be rotated."""
    secret_id = add_encryption_passphrase_secret(
        harness, {ENCRYPTION_PASSPHRASE_SECRET_KEY: "old-passphrase"}
    )
    harness.add_relation(PEER_RELATION_NAME, CHARM_NAME)
    harness.begin()
    record_encryption_passphrase_in_use(harness, "old-passphrase")
    start_tracking_server(harness)
    harness.set_secret_content(secret_id, {ENCRYPTION_PASSPHRASE_SECRET_KEY: "new-passphrase"})


class TestEncryption:
    """Unit tests for the encryption passphrase and its rotation."""

    def test_get_encryption_passphrase_blocks_when_config_unset(self, harness: Harness, caplog):
        """An unset config option blocks the charm, with guidance in the logs."""
        harness.begin()

        with caplog.at_level(logging.ERROR), pytest.raises(ErrorWithStatus) as exc_info:
            harness.charm._get_encryption_passphrase()

        assert exc_info.value.status == BlockedStatus(EXPECTED_MISSING_CONFIG_STATUS_MESSAGE)
        assert EXPECTED_MISSING_CONFIG_LOG_MESSAGE in caplog.text

    @pytest.mark.parametrize(
        "error, expected_message",
        [
            (
                SecretNotFoundError(),
                f"Secret {ENCRYPTION_PASSPHRASE_SECRET_ID} not found",
            ),
            (
                SecretNotGrantedError("secret:abc"),
                f"juju grant-secret {ENCRYPTION_PASSPHRASE_SECRET_ID} {CHARM_NAME}",
            ),
            (
                SecretKeyMissingError("secret:abc"),
                f"has no '{ENCRYPTION_PASSPHRASE_SECRET_KEY}' key",
            ),
            (
                ModelError("ERROR unexpected"),
                "Check the unit logs",
            ),
        ],
        ids=["not-found", "not-granted", "key-missing", "unreadable"],
    )
    def test_get_encryption_passphrase_blocks_when_secret_unavailable(
        self, harness: Harness, error: Exception, expected_message: str
    ):
        """A secret that cannot provide the passphrase blocks the charm with a clear message."""
        harness.update_config(
            {CONFIG_OPTION_NAME_FOR_ENCRYPTION_PASSPHRASE: ENCRYPTION_PASSPHRASE_SECRET_ID}
        )
        harness.begin()

        with (
            patch("charm.get_user_secret_value", side_effect=error),
            pytest.raises(ErrorWithStatus) as exc_info,
        ):
            harness.charm._get_encryption_passphrase()

        assert exc_info.value.status_type is BlockedStatus
        assert expected_message in exc_info.value.status.message

    def test_get_encryption_passphrase_reads_latest_revision(self, harness: Harness):
        """The passphrase to use is read from the latest revision of the secret."""
        secret_id = add_encryption_passphrase_secret(
            harness, {ENCRYPTION_PASSPHRASE_SECRET_KEY: "old-passphrase"}
        )
        harness.begin()
        assert harness.charm._get_encryption_passphrase() == "old-passphrase"

        harness.set_secret_content(secret_id, {ENCRYPTION_PASSPHRASE_SECRET_KEY: "new-passphrase"})

        assert harness.charm._get_encryption_passphrase() == "new-passphrase"

    def test_switch_encryption_passphrase_records_passphrase_and_kek_version(
        self, harness: Harness
    ):
        """The passphrase in use is recorded in the charm's own secret, whose latest revision the
        unit tracks so that Juju lets the charm remove the previous ones, and the KEK version in
        the peer relation."""
        add_encryption_passphrase_secret(
            harness, {ENCRYPTION_PASSPHRASE_SECRET_KEY: "new-passphrase"}
        )
        relation_id = harness.add_relation(PEER_RELATION_NAME, CHARM_NAME)
        harness.begin()
        assert harness.charm._get_encryption_passphrase_in_use() is None

        harness.charm._switch_encryption_passphrase("old-passphrase", 1)
        assert harness.charm._get_encryption_passphrase_in_use() == "old-passphrase"
        harness.charm._switch_encryption_passphrase("new-passphrase", 2)

        assert harness.charm._get_encryption_passphrase_in_use() == "new-passphrase"
        secret = harness.model.get_secret(label=ENCRYPTION_PASSPHRASE_IN_USE_SECRET_LABEL)
        assert secret.get_content() == {ENCRYPTION_PASSPHRASE_SECRET_KEY: "new-passphrase"}
        assert harness.get_relation_data(relation_id, CHARM_NAME) == {
            KEK_VERSION_PEER_DATA_KEY: "2"
        }

    @pytest.mark.parametrize(
        "label, expected_revisions",
        [(ENCRYPTION_PASSPHRASE_IN_USE_SECRET_LABEL, [2]), ("other-secret", [1, 2])],
        ids=["passphrase-in-use", "other-secret"],
    )
    def test_secret_remove_removes_previous_passphrases(
        self, harness: Harness, label: str, expected_revisions: list[int]
    ):
        """The revisions of the recorded passphrase in use that no unit tracks anymore are
        removed, so that previous passphrases are not kept, unlike those of other secrets."""
        harness.begin()
        secret = harness.charm.app.add_secret(
            {ENCRYPTION_PASSPHRASE_SECRET_KEY: "old-passphrase"}, label=label
        )
        secret.set_content({ENCRYPTION_PASSPHRASE_SECRET_KEY: "new-passphrase"})

        harness.trigger_secret_removal(secret.id, 1)

        assert harness.get_secret_revisions(secret.id) == expected_revisions

    def test_secret_changed_reconciles(self, harness: Harness):
        """A new revision of the secret triggers the reconcile."""
        secret_id = add_encryption_passphrase_secret(
            harness, {ENCRYPTION_PASSPHRASE_SECRET_KEY: EXPECTED_ENCRYPTION_PASSPHRASE}
        )
        harness.begin()

        with patch.object(MlflowCharm, "_on_event") as on_event:
            harness.set_secret_content(
                secret_id, {ENCRYPTION_PASSPHRASE_SECRET_KEY: "new-passphrase"}
            )

        on_event.assert_called_once()

    def test_peer_relation_created_reconciles(self, harness: Harness):
        """The creation of the peer relation triggers the reconcile."""
        harness.begin()

        with patch.object(MlflowCharm, "_on_event") as on_event:
            harness.add_relation(PEER_RELATION_NAME, CHARM_NAME)

        on_event.assert_called_once()

    @pytest.mark.usefixtures("pending_rotation")
    def test_rotate_encryption_passphrase_migrates_api_keys_and_restarts_server(
        self, harness: Harness
    ):
        """The server is stopped, the API keys are migrated from the given passphrase and KEK
        version, and the server is restarted with the new passphrase and the next KEK version,
        which are both recorded as in use."""
        container = harness.charm.container
        calls = MagicMock()
        with (
            patch.object(container, "stop", wraps=container.stop) as stop,
            patch.object(MlflowCharm, "_migrate_api_keys") as migrate_api_keys,
        ):
            calls.attach_mock(stop, "stop")
            calls.attach_mock(migrate_api_keys, "migrate_api_keys")
            harness.charm._rotate_encryption_passphrase("old-passphrase", 3, "new-passphrase")

        assert calls.mock_calls == [
            call.stop(WORKLOAD_CONTAINER_NAME),
            call.migrate_api_keys(BACKEND_STORE_URI, "old-passphrase", 3, "new-passphrase"),
        ]
        environment = container.get_plan().services[PEBBLE_SERVICE_NAME].environment
        assert environment["MLFLOW_CRYPTO_KEK_PASSPHRASE"] == "new-passphrase"
        assert environment["MLFLOW_CRYPTO_KEK_VERSION"] == "4"
        assert harness.charm._get_encryption_passphrase_in_use() == "new-passphrase"
        peer_relation = harness.model.get_relation(PEER_RELATION_NAME)
        assert harness.get_relation_data(peer_relation.id, CHARM_NAME) == {
            KEK_VERSION_PEER_DATA_KEY: "4"
        }
        assert container.get_service(PEBBLE_SERVICE_NAME).is_running()

    @pytest.mark.usefixtures("pending_rotation")
    def test_rotate_encryption_passphrase_records_migrated_passphrase(self, harness: Harness):
        """The passphrase recorded as in use is the one the API keys were migrated to, even if the
        secret gets a newer revision meanwhile, which the next reconcile then rotates to."""
        secret_id = harness.model.config[CONFIG_OPTION_NAME_FOR_ENCRYPTION_PASSPHRASE]

        def update_secret_meanwhile(*_):
            harness.set_secret_content(
                secret_id, {ENCRYPTION_PASSPHRASE_SECRET_KEY: "newer-passphrase"}
            )

        with (
            patch.object(MlflowCharm, "_migrate_api_keys", side_effect=update_secret_meanwhile),
            patch.object(MlflowCharm, "_on_event"),
        ):
            harness.charm._rotate_encryption_passphrase("old-passphrase", 1, "new-passphrase")

        assert harness.charm._get_encryption_passphrase_in_use() == "new-passphrase"
        container = harness.charm.container
        environment = container.get_plan().services[PEBBLE_SERVICE_NAME].environment
        assert environment["MLFLOW_CRYPTO_KEK_PASSPHRASE"] == "new-passphrase"

    @pytest.mark.parametrize(
        "migration_error, switch_error",
        [
            (pebble.ConnectionError("lost connection to Pebble"), None),
            (None, ModelError("ERROR unexpected")),
        ],
        ids=["migration-outcome-unknown", "switch-failed"],
    )
    @pytest.mark.usefixtures("pending_rotation")
    def test_rotate_encryption_passphrase_leaves_server_stopped_on_unexpected_failure(
        self,
        harness: Harness,
        migration_error: Exception | None,
        switch_error: Exception | None,
    ):
        """A failure that may leave the API keys migrated leaves the server stopped, rather than
        started with a passphrase or KEK version that may not decrypt them."""
        error = migration_error or switch_error
        with (
            patch.object(MlflowCharm, "_migrate_api_keys", side_effect=migration_error),
            patch.object(MlflowCharm, "_switch_encryption_passphrase", side_effect=switch_error),
            pytest.raises(type(error)),
        ):
            harness.charm._rotate_encryption_passphrase("old-passphrase", 1, "new-passphrase")

        assert not harness.charm.container.get_service(PEBBLE_SERVICE_NAME).is_running()

    def test_migrate_api_keys_runs_rotate_kek(self, harness: Harness):
        """The API keys are migrated with `mlflow crypto rotate-kek`, which gets the new
        passphrase via its prompt rather than its arguments."""
        harness.begin()
        migrations = []
        harness.handle_exec(WORKLOAD_CONTAINER_NAME, ROTATE_KEK_COMMAND, handler=migrations.append)

        harness.charm._migrate_api_keys(BACKEND_STORE_URI, "old-passphrase", 3, "new-passphrase")

        [args] = migrations
        assert args.command == [*ROTATE_KEK_COMMAND, "--yes"]
        assert args.environment == {
            "MLFLOW_BACKEND_STORE_URI": BACKEND_STORE_URI,
            "MLFLOW_CRYPTO_KEK_PASSPHRASE": "old-passphrase",
            "MLFLOW_CRYPTO_KEK_VERSION": "3",
        }
        assert args.stdin == "new-passphrase\nnew-passphrase\n"

    @pytest.mark.usefixtures("pending_rotation")
    def test_rotate_encryption_passphrase_restarts_server_unchanged_when_migration_fails(
        self, harness: Harness, caplog
    ):
        """A failed migration changes nothing: the server is started again as it was, blocked,
        without logging the command's output, which can embed database credentials."""
        harness.handle_exec(
            WORKLOAD_CONTAINER_NAME,
            ROTATE_KEK_COMMAND,
            result=ExecResult(exit_code=1, stderr=f"Failed to connect to {BACKEND_STORE_URI}"),
        )

        with caplog.at_level(logging.ERROR), pytest.raises(ErrorWithStatus) as exc_info:
            harness.charm._rotate_encryption_passphrase("old-passphrase", 1, "new-passphrase")

        assert exc_info.value.status == BlockedStatus(EXPECTED_ROTATION_FAILED_STATUS_MESSAGE)
        container = harness.charm.container
        assert container.get_service(PEBBLE_SERVICE_NAME).is_running()
        environment = container.get_plan().services[PEBBLE_SERVICE_NAME].environment
        assert environment["MLFLOW_CRYPTO_KEK_PASSPHRASE"] == "old-passphrase"
        assert environment["MLFLOW_CRYPTO_KEK_VERSION"] == "1"
        assert harness.charm._get_encryption_passphrase_in_use() == "old-passphrase"
        assert EXPECTED_ROTATION_FAILED_LOG_MESSAGE in caplog.text
        assert BACKEND_STORE_URI not in caplog.text

    @pytest.mark.usefixtures("pending_rotation")
    def test_rotate_encryption_passphrase_waits_for_peer_relation_before_stopping_server(
        self, harness: Harness
    ):
        """Without the peer relation to store the new KEK version in, nothing is rotated."""
        harness.remove_relation(harness.model.get_relation(PEER_RELATION_NAME).id)

        with pytest.raises(ErrorWithStatus) as exc_info:
            harness.charm._rotate_encryption_passphrase("old-passphrase", 1, "new-passphrase")

        assert exc_info.value.status == WaitingStatus(
            EXPECTED_PEER_RELATION_MISSING_STATUS_MESSAGE
        )
        assert harness.charm.container.get_service(PEBBLE_SERVICE_NAME).is_running()

    def test_check_stored_api_keys_passes_passphrases_via_environment(
        self, harness: Harness, server_environment_inputs
    ):
        """The check gets the passphrases via its environment rather than its arguments, and its
        result is read from the last line of its output."""
        harness.begin()
        checks = []

        def check(args: ExecArgs) -> ExecResult:
            checks.append(args)
            return ExecResult(stdout='MLflow log\n{"versions": [2], "decrypting": ["current"]}\n')

        harness.handle_exec(
            WORKLOAD_CONTAINER_NAME,
            ["python3", "-c", ENCRYPTION_CHECK_SCRIPT],
            handler=check,
        )
        passphrases = {"current": "old-passphrase", "new": "new-passphrase"}

        result = harness.charm._check_stored_api_keys(passphrases)

        assert result == {"versions": [2], "decrypting": ["current"]}
        [args] = checks
        assert args.command == ["python3", "-c", ENCRYPTION_CHECK_SCRIPT]
        assert args.environment == {
            "MLFLOW_BACKEND_STORE_URI": BACKEND_STORE_URI,
            "PASSPHRASES": json.dumps(passphrases),
        }

    def test_check_stored_api_keys_waits_when_check_fails(
        self, harness: Harness, server_environment_inputs, caplog
    ):
        """A failed check is retried later, without logging its output, which can embed database
        credentials."""
        harness.begin()
        harness.handle_exec(
            WORKLOAD_CONTAINER_NAME,
            ["python3", "-c", ENCRYPTION_CHECK_SCRIPT],
            result=ExecResult(exit_code=1, stderr=f"Failed to connect to {BACKEND_STORE_URI}"),
        )

        with caplog.at_level(logging.WARNING), pytest.raises(ErrorWithStatus) as exc_info:
            harness.charm._check_stored_api_keys({"current": "old-passphrase"})

        assert exc_info.value.status == WaitingStatus(EXPECTED_CHECK_FAILED_STATUS_MESSAGE)
        assert EXPECTED_CHECK_FAILED_LOG_MESSAGE in caplog.text
        assert BACKEND_STORE_URI not in caplog.text

    @pytest.mark.parametrize(
        "recorded_passphrase, stored_kek_version, stored_api_keys, expected_action",
        [
            (
                None,
                None,
                {"versions": [], "decrypting": []},
                ("switch", ("new-passphrase", 1)),
            ),
            (
                "old-passphrase",
                "4",
                {"versions": [], "decrypting": []},
                ("rotate", ("old-passphrase", 4, "new-passphrase")),
            ),
            (
                None,
                None,
                {"versions": [3], "decrypting": ["new"]},
                ("switch", ("new-passphrase", 3)),
            ),
            (
                "old-passphrase",
                "2",
                {"versions": [3], "decrypting": ["current"]},
                ("rotate", ("old-passphrase", 3, "new-passphrase")),
            ),
            (
                "old-passphrase",
                "1",
                {"versions": [4], "decrypting": ["new"]},
                ("switch", ("new-passphrase", 4)),
            ),
        ],
        ids=[
            "fresh-deployment",
            "no-api-keys-and-new-passphrase",
            "new-app-on-existing-database",
            "stale-kek-version-and-new-passphrase",
            "api-keys-already-using-new-passphrase",
        ],
    )
    def test_reconcile_encryption_passphrase_acts_on_stored_api_keys(
        self,
        harness: Harness,
        recorded_passphrase: str | None,
        stored_kek_version: str | None,
        stored_api_keys: dict,
        expected_action: tuple,
    ):
        """Depending on what decrypts the stored API keys, the charm switches to the new
        passphrase with the right KEK version, or rotates the passphrase from the right one."""
        add_encryption_passphrase_secret(
            harness, {ENCRYPTION_PASSPHRASE_SECRET_KEY: "new-passphrase"}
        )
        relation_id = harness.add_relation(PEER_RELATION_NAME, CHARM_NAME)
        if stored_kek_version:
            harness.update_relation_data(
                relation_id, CHARM_NAME, {KEK_VERSION_PEER_DATA_KEY: stored_kek_version}
            )
        harness.begin()
        if recorded_passphrase:
            record_encryption_passphrase_in_use(harness, recorded_passphrase)

        with (
            patch.object(
                MlflowCharm, "_check_stored_api_keys", return_value=stored_api_keys
            ) as check,
            patch.object(MlflowCharm, "_rotate_encryption_passphrase") as rotate,
            patch.object(MlflowCharm, "_switch_encryption_passphrase") as switch,
        ):
            harness.charm._reconcile_encryption_passphrase()

        expected_passphrases = {"new": "new-passphrase", "default": DEFAULT_KEK_PASSPHRASE}
        if recorded_passphrase:
            expected_passphrases["current"] = recorded_passphrase
        check.assert_called_once_with(expected_passphrases)
        action, args = expected_action
        if action == "rotate":
            rotate.assert_called_once_with(*args)
        else:
            rotate.assert_not_called()
        if action == "switch":
            switch.assert_called_once_with(*args)
        else:
            switch.assert_not_called()

    def test_reconcile_encryption_passphrase_rotates_to_another_secret(self, harness: Harness):
        """Pointing the config option to another secret rotates from the passphrase in use to the
        one in that secret, as a new revision of the same secret does."""
        add_encryption_passphrase_secret(
            harness, {ENCRYPTION_PASSPHRASE_SECRET_KEY: "old-passphrase"}
        )
        relation_id = harness.add_relation(PEER_RELATION_NAME, CHARM_NAME)
        harness.update_relation_data(relation_id, CHARM_NAME, {KEK_VERSION_PEER_DATA_KEY: "1"})
        harness.begin()
        record_encryption_passphrase_in_use(harness, "old-passphrase")
        with patch.object(MlflowCharm, "_on_event"):
            add_encryption_passphrase_secret(
                harness, {ENCRYPTION_PASSPHRASE_SECRET_KEY: "other-passphrase"}
            )

        with (
            patch.object(
                MlflowCharm,
                "_check_stored_api_keys",
                return_value={"versions": [1], "decrypting": ["current"]},
            ) as check,
            patch.object(MlflowCharm, "_rotate_encryption_passphrase") as rotate,
        ):
            harness.charm._reconcile_encryption_passphrase()

        check.assert_called_once_with(
            {
                "current": "old-passphrase",
                "new": "other-passphrase",
                "default": DEFAULT_KEK_PASSPHRASE,
            }
        )
        rotate.assert_called_once_with("old-passphrase", 1, "other-passphrase")

    @pytest.mark.parametrize(
        "stored_api_keys, expected_message, expected_log",
        [
            (
                {"versions": [1], "decrypting": []},
                "Stored API keys cannot be decrypted with the configured passphrase. Check the "
                "unit logs and act accordingly.",
                "None of the passphrases decrypts the API keys stored by MLflow: neither the one "
                "in use, nor the latest one in the secret, nor MLflow's default one. This can "
                "happen after restoring the database from a backup: update the secret with the "
                "passphrase that was in use when the backup was taken.",
            ),
            (
                {"versions": [1, 2], "decrypting": []},
                "Stored API keys have several KEK versions. Check the unit logs and act "
                "accordingly.",
                "The API keys stored by MLflow have several KEK versions ([1, 2]), which does "
                "not happen in regular operation and which the charm cannot handle.",
            ),
            (
                {"versions": [1], "decrypting": ["default"]},
                "Stored API keys use MLflow's default passphrase. Check the unit logs and act "
                "accordingly.",
                "The API keys stored by MLflow are encrypted with MLflow's default passphrase, "
                "e.g. as they were stored before the charm managed the passphrase. To migrate "
                "them to your passphrase, first update the secret with MLflow's default "
                f"passphrase ('{DEFAULT_KEK_PASSPHRASE}'), wait for the unit to be active, and "
                "then update the secret with your passphrase.",
            ),
        ],
        ids=["no-passphrase-decrypting", "several-kek-versions", "default-passphrase-decrypting"],
    )
    def test_reconcile_encryption_passphrase_blocks_on_unusable_stored_api_keys(
        self,
        harness: Harness,
        caplog,
        stored_api_keys: dict,
        expected_message: str,
        expected_log: str,
    ):
        """Stored API keys that the charm should not handle block it, without any rotation, and
        with guidance in the logs."""
        add_encryption_passphrase_secret(
            harness, {ENCRYPTION_PASSPHRASE_SECRET_KEY: "new-passphrase"}
        )
        harness.add_relation(PEER_RELATION_NAME, CHARM_NAME)
        harness.begin()
        record_encryption_passphrase_in_use(harness, "old-passphrase")

        with (
            patch.object(MlflowCharm, "_check_stored_api_keys", return_value=stored_api_keys),
            patch.object(MlflowCharm, "_rotate_encryption_passphrase") as rotate,
            patch.object(MlflowCharm, "_switch_encryption_passphrase") as switch,
            caplog.at_level(logging.ERROR),
            pytest.raises(ErrorWithStatus) as exc_info,
        ):
            harness.charm._reconcile_encryption_passphrase()

        assert exc_info.value.status == BlockedStatus(expected_message)
        assert expected_log in caplog.text
        rotate.assert_not_called()
        switch.assert_not_called()
        assert harness.charm._get_stored_kek_version() is None
        assert harness.charm._get_encryption_passphrase_in_use() == "old-passphrase"
