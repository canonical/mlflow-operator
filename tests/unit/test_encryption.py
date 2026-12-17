# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Unit tests for the encryption passphrase of the API keys stored by MLflow."""

import logging
from unittest.mock import patch

import pytest
from charmed_kubeflow_chisme.exceptions import ErrorWithStatus
from ops.model import BlockedStatus, ModelError, SecretNotFoundError
from ops.testing import Harness

from charm import MlflowCharm
from utils import SecretKeyMissingError, SecretNotGrantedError

CHARM_NAME = "mlflow-server"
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


def add_encryption_passphrase_secret(harness: Harness, content: dict) -> str:
    """Add a user secret with the given content, grant it and point the config option to it."""
    secret_id = harness.add_user_secret(content)
    harness.grant_secret(secret_id, CHARM_NAME)
    harness.update_config({CONFIG_OPTION_NAME_FOR_ENCRYPTION_PASSPHRASE: secret_id})
    return secret_id


class TestEncryption:
    """Unit tests for the encryption passphrase."""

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

    def test_get_encryption_passphrase_keeps_tracked_revision(self, harness: Harness):
        """A new revision of the secret does not change the passphrase in use by itself, nor does
        reading the new passphrase with `latest`."""
        secret_id = add_encryption_passphrase_secret(
            harness, {ENCRYPTION_PASSPHRASE_SECRET_KEY: "in-use-passphrase"}
        )
        harness.begin()
        assert harness.charm._get_encryption_passphrase() == "in-use-passphrase"

        harness.set_secret_content(secret_id, {ENCRYPTION_PASSPHRASE_SECRET_KEY: "new-passphrase"})

        assert harness.charm._get_encryption_passphrase(latest=True) == "new-passphrase"
        assert harness.charm._get_encryption_passphrase() == "in-use-passphrase"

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
