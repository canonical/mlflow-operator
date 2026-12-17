# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Auxiliary functions and exceptions for the charm."""

from ops import Model, ModelError, SecretNotFoundError
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_fixed


class UserSecretError(Exception):
    """Base class for errors reading a user secret."""

    message = "Error reading secret"

    def __init__(self, secret_id: str):
        self.secret_id = secret_id
        super().__init__(f"{self.message}: {secret_id}")


class SecretNotGrantedError(UserSecretError):
    """The charm has not been granted access to a user secret."""

    message = "Secret is not granted"


class SecretKeyMissingError(UserSecretError):
    """A user secret holds no value under the expected key."""

    message = "Secret holds no value under the expected key"


# NOTE: retrying briefly when the secret is not granted, as `juju config` and `juju grant-secret`
# are separate commands, so the config option can be set right before the grant lands:
@retry(
    retry=retry_if_exception_type(SecretNotGrantedError),
    stop=stop_after_attempt(3),
    wait=wait_fixed(5),
    reraise=True,
)
def get_user_secret_value(model: Model, secret_id: str, key: str, latest: bool = False) -> str:
    """Return the value that the given user secret holds under the given key.

    We need to keep the current value of the passphrase until we have ensured that the API keys
    have been migrated to the new passphrase correctly. This is done in a charm method separate
    from this function.

    The only exception is a tracked revision with no value under the key, e.g. a secret created
    with a wrong key and then fixed with `juju update-secret`. Such a revision was never usable, so
    the function switches to the latest revision instead.

    Args:
        model: The charm's model.
        secret_id: The URI of the user secret.
        key: The key under which the secret holds the value.
        latest: Whether to read the value from the latest revision instead, without switching to
            it.

    Raises:
        SecretNotFoundError: if the secret does not exist.
        SecretNotGrantedError: if the charm has not been granted access to the secret.
        SecretKeyMissingError: if the secret holds no value under the key.
        ModelError: if the secret cannot be read for any other reason.
    """
    try:
        secret = model.get_secret(id=secret_id)
        if latest:
            value = secret.peek_content().get(key)
        else:
            value = secret.get_content().get(key)
            # If the old secret didn't have the correct key, check the new contents
            if not value:
                value = secret.get_content(refresh=True).get(key)
    except SecretNotFoundError:
        raise
    except ModelError as error:
        if "permission denied" in str(error).lower():
            raise SecretNotGrantedError(secret_id) from error
        raise

    if not value:
        raise SecretKeyMissingError(secret_id)

    return value
