# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

from unittest.mock import MagicMock, call, patch

import pytest
from ops.model import ModelError, SecretNotFoundError
from tenacity import wait_none

from utils import SecretKeyMissingError, SecretNotGrantedError, get_user_secret_value

SECRET_ID = "secret:nevergonnagiveuup000"
KEY = "passphrase"


@pytest.fixture(autouse=True)
def no_retry_wait():
    """Skip the waits between retries, to keep the tests fast."""
    with patch.object(get_user_secret_value.retry, "wait", wait_none()):
        yield


def mock_model(tracked_content: dict, latest_content: dict | None = None) -> MagicMock:
    """Return a mocked model with a secret with the given tracked and latest revisions' content."""
    if latest_content is None:
        latest_content = tracked_content

    secret = MagicMock()
    secret.get_content.side_effect = lambda refresh=False: dict(
        latest_content if refresh else tracked_content
    )
    secret.peek_content.side_effect = lambda: dict(latest_content)
    model = MagicMock()
    model.get_secret.return_value = secret
    return model


@pytest.mark.parametrize(
    "latest, expected_value, called_method, uncalled_method",
    [
        (False, "in-use", "get_content", "peek_content"),
        (True, "new", "peek_content", "get_content"),
    ],
    ids=["tracked", "latest"],
)
def test_returns_value_of_requested_revision(
    latest: bool, expected_value: str, called_method: str, uncalled_method: str
):
    """The value is read from the tracked revision or, with `latest`, from the latest one, in
    both cases without switching to the latest one."""
    model = mock_model(tracked_content={KEY: "in-use"}, latest_content={KEY: "new"})

    assert get_user_secret_value(model, SECRET_ID, KEY, latest=latest) == expected_value

    secret = model.get_secret.return_value
    model.get_secret.assert_called_once_with(id=SECRET_ID)
    getattr(secret, called_method).assert_called_once_with()
    getattr(secret, uncalled_method).assert_not_called()


@pytest.mark.parametrize(
    "tracked_content",
    [{}, {KEY: ""}, {"other-key": "value"}],
    ids=["empty", "empty-value", "other-key"],
)
def test_moves_to_latest_revision_when_tracked_one_holds_no_value(tracked_content: dict):
    """A tracked revision without a value cannot be in use, so the latest one is read instead."""
    model = mock_model(tracked_content=tracked_content, latest_content={KEY: "new"})

    assert get_user_secret_value(model, SECRET_ID, KEY) == "new"

    model.get_secret.return_value.get_content.assert_has_calls([call(), call(refresh=True)])


@pytest.mark.parametrize(
    "tracked_content, latest_content, latest",
    [
        ({}, {"other-key": "value"}, False),
        ({KEY: "in-use"}, {"other-key": "value"}, True),
    ],
    ids=["no-revision-holding-it", "latest-revision-not-holding-it"],
)
def test_raises_when_requested_revision_holds_no_value(
    tracked_content: dict, latest_content: dict, latest: bool
):
    """Neither revision holding the value raises and so does, with `latest`, the latest one not
    holding it, even if the tracked one does."""
    model = mock_model(tracked_content=tracked_content, latest_content=latest_content)

    with pytest.raises(SecretKeyMissingError):
        get_user_secret_value(model, SECRET_ID, KEY, latest=latest)


@pytest.mark.parametrize(
    "error",
    [SecretNotFoundError(), ModelError("ERROR unexpected\n")],
    ids=["not-found", "other-error"],
)
def test_propagates_errors_without_retrying(error: ModelError):
    """A non-existent secret, or any failure to read it other than a missing grant, raises
    right away."""
    model = MagicMock()
    model.get_secret.side_effect = error

    with pytest.raises(ModelError) as exc_info:
        get_user_secret_value(model, SECRET_ID, KEY)

    assert exc_info.value is error
    model.get_secret.assert_called_once()


def test_raises_not_granted_after_retrying():
    """A secret not granted is retried a few times, in case the grant lands meanwhile."""
    model = MagicMock()
    model.get_secret.side_effect = ModelError("ERROR permission denied\n")

    with pytest.raises(SecretNotGrantedError):
        get_user_secret_value(model, SECRET_ID, KEY)

    assert model.get_secret.call_count == 3


def test_returns_value_once_granted_while_retrying():
    """A grant landing while retrying lets the value be read."""
    model = mock_model(tracked_content={KEY: "in-use"})
    secret = model.get_secret.return_value
    model.get_secret.side_effect = [ModelError("ERROR permission denied\n"), secret]

    assert get_user_secret_value(model, SECRET_ID, KEY) == "in-use"

    assert model.get_secret.call_count == 2
