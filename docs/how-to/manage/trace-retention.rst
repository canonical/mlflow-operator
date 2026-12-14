Trace archival
==============

The charm can run native trace archival in the MLflow container. Archival is
disabled by default and requires the tested MLflow 3.15.1 workload and PostgreSQL.

Archival configuration
----------------------

To archive finalized traces older than 30 days, up to 100 traces per pass:

.. code-block:: bash

   juju config mlflow-server trace_archival_retention_days=30 \
       trace_archival_max_traces_per_pass=100

The retention period accepts whole days from 0 to 36500. Zero disables archival.
The batch limit accepts 1 to 1000. It bounds traces archived, while candidate
selection may examine more traces.

Archives use ``trace-archive/`` in the existing MLflow artifact bucket. The bucket
comes from the S3 relation, falling back to ``default_artifact_root`` when the
relation omits it. The endpoint and credentials come from the existing relation.
The charm renders MLflow's native configuration and polls every 300 seconds.
The polling interval is internal.

Native workspace and experiment archival overrides apply. Archived traces remain
readable, while span-content searches and additional span writes are unavailable.

Maintenance process
-------------------

In MLflow 3.15.1, automatic archival runs through the general job executor, which
also starts scoring and optimization workers. The charm keeps that executor
disabled and runs the native archival scheduler in the ``mlflow-maintenance``
Pebble service. One PostgreSQL session lock selects a maintenance process across
replicas and remains held between polls.

The service writes ``archival-poll`` events to its workload log. They include the
count returned by MLflow and a configuration hash. MLflow logs individual workspace
failures and retries them on later polls. The aggregate count does not confirm that
every workspace succeeded.

To stop archival:

.. code-block:: bash

   juju config mlflow-server trace_archival_retention_days=0

Archival preserves trace data. Permanent deletion is a separate operation.
