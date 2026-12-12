Trace archival
==============

The charm can run native trace archival in the MLflow container. Archival is
disabled by default. Maintenance requires the tested
MLflow 3.15.1 workload and PostgreSQL. One database session lock selects a
maintenance process across replicas and remains held between polls.

Archival
--------

Write an archival configuration in ``archival.yaml``:

.. code-block:: yaml

   trace_archival:
     enabled: true
     location: s3://mlflow/trace-archive
     retention: 30d
     interval_seconds: 300
     max_traces_per_pass: 100

Choose a location accessible with the related S3 credentials, then configure it:

.. code-block:: bash

   juju config mlflow-server trace_archival_config=@archival.yaml

The native workspace and experiment overrides apply. Archived traces remain
readable, while span-content searches and additional span writes are unavailable.
The general GenAI job executor remains disabled. The maintenance service invokes
native archival separately.

The ``mlflow-maintenance`` service writes ``archival-poll`` events to its
workload log. They include the archived count returned by MLflow and a
configuration hash. MLflow logs individual workspace failures and retries them
on later polls. The aggregate count does not confirm that every workspace succeeded.

To stop archival:

.. code-block:: bash

   juju config mlflow-server trace_archival_config=''

Archival preserves trace data. Permanent deletion is a separate operation.
