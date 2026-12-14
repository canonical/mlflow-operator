# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Configuration shared by the charm and its maintenance process."""

import hashlib
import re

ARCHIVAL_INTERVAL_SECONDS = 300
ARCHIVAL_PREFIX = "trace-archive"


def archival_settings(retention_days: int, max_traces_per_pass: int) -> dict | None:
    """Build native scheduler settings from the charm's scalar options."""
    _integer(retention_days, "trace_archival_retention_days", minimum=0)
    _integer(max_traces_per_pass, "trace_archival_max_traces_per_pass", maximum=1000)
    if retention_days == 0:
        return None
    return {
        "enabled": True,
        "retention": f"{retention_days}d",
        "interval_seconds": ARCHIVAL_INTERVAL_SECONDS,
        "max_traces_per_pass": max_traces_per_pass,
    }


def _mapping(value, allowed, name):
    if not isinstance(value, dict) or set(value) - set(allowed):
        raise ValueError(f"Invalid {name} fields")
    return value


def _integer(value, name, maximum=36500, minimum=1):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{name} must be an integer from {minimum} to {maximum}")
    return value


def parse_archival(raw: str) -> dict | None:
    """Validate the rendered archival file before the worker opens its stores."""
    if not raw or not raw.strip():
        return None
    import yaml

    try:
        data = yaml.safe_load(raw)
    except yaml.YAMLError as error:
        raise ValueError("Archival configuration must be YAML") from error
    _mapping(data, ("trace_archival",), "archival configuration")
    settings = _mapping(
        data.get("trace_archival"),
        (
            "enabled",
            "location",
            "retention",
            "interval_seconds",
            "max_traces_per_pass",
            "long_retention_allowlist",
        ),
        "trace_archival",
    )
    if type(settings.get("enabled")) is not bool:
        raise ValueError("trace_archival.enabled must be a boolean")
    # S3 credentials come from the charm's storage relation.
    location = settings.get("location")
    if not isinstance(location, str) or not re.fullmatch(r"s3://[^\s?#@]+", location):
        raise ValueError("trace_archival.location must be an S3 URI")
    retention = settings.get("retention")
    if not isinstance(retention, str) or not re.fullmatch(r"[1-9][0-9]*[dhms]", retention):
        raise ValueError("trace_archival.retention must be a positive duration such as 30d")
    _integer(settings.get("interval_seconds", 300), "archival interval_seconds", 86400)
    _integer(settings.get("max_traces_per_pass"), "max_traces_per_pass", 1000)
    allowlist = settings.get("long_retention_allowlist", [])
    if not isinstance(allowlist, list) or any(
        not isinstance(x, (str, int)) or isinstance(x, bool) or not re.fullmatch(r"[0-9]+", str(x))
        for x in allowlist
    ):
        raise ValueError("long_retention_allowlist must contain experiment IDs")
    return data


def policy_hash(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()
