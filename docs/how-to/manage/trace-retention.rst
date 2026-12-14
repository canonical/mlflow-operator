Trace archival
==============

The charm can run native trace archival in the MLflow container. Archival is
disabled by default and requires the tested MLflow 3.15.1 workload and PostgreSQL.

Archival configuration
----------------------

To archive finalized traces older than 30 days, up to 100 traces per server pass:

.. code-block:: bash

   juju config mlflow-server trace_archival_retention_days=30 \
       trace_archival_max_traces_per_pass=100

The retention period accepts whole days from 0 to 36500. Zero disables archival.
The batch limit accepts 1 to 1000. It bounds traces archived, while candidate
selection may examine more traces.

Archives use ``trace-archive/`` in the existing MLflow artifact bucket. The bucket
comes from the S3 relation, falling back to ``default_artifact_root`` when the
relation omits it. The endpoint and credentials come from the existing relation.
The charm renders MLflow's native configuration. Its periodic task polls every
minute and admits archival passes at an internal interval of 300 seconds.

Native workspace and experiment archival overrides apply. Archived traces remain
readable, while span-content searches and additional span writes are unavailable.

Native scheduling
-----------------

MLflow's job executor starts with the tracking server and runs its native archival
scheduler. It also provides scoring and optimization workers. The charm restarts
the tracking server when archival settings change so MLflow reloads its configuration.

The scheduler lock and interval are local to each server process. With multiple
tracking servers, each can run a pass with its own batch limit. MLflow checks the
trace state and payload generation when finalizing archival. The configured batch
limit is not a deployment-wide limit.

Read MLflow's native scheduler messages in the tracking server's workload log.
They report archived traces and processed workspace scopes. Individual workspace
failures are logged and retried on later passes. The aggregate count does not
confirm that every workspace succeeded.

To stop archival:

.. code-block:: bash

   juju config mlflow-server trace_archival_retention_days=0

Disabling archival leaves the native job executor enabled. Archival preserves
trace data. Permanent deletion is a separate operation.
