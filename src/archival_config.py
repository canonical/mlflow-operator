# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Scalar options for MLflow's native archival scheduler."""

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


def _integer(value, name, maximum=36500, minimum=1):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{name} must be an integer from {minimum} to {maximum}")
    return value
