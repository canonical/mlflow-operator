Integrate with COS
===================

This guide shows how to integrate Charmed MLflow with the `Canonical Observability Stack (COS) <https://charmhub.io/topics/canonical-observability-stack>`_ Lite.

Metrics, logs and dashboards are collected from the MLflow charms by the
`OpenTelemetry Collector <https://charmhub.io/opentelemetry-collector-k8s>`_ charm deployed in the ``mlflow`` model,
which forwards them to COS Lite through cross-model offers.

Requirements
-------------

#. You have a Charmed MLflow cluster deployed **without COS**, that is, MLflow with the Istio ambient mesh and the Canonical Identity Platform. If you deployed it with the ``mlflow-ambient-iam-cos`` Terraform solution, this means you applied it with ``-var enable_cos=false``. In this case, neither COS nor the OpenTelemetry Collector is deployed. The cluster consists of the following Juju models:

   .. list-table::
      :header-rows: 1

      * - Model
        - Contents
      * - ``mlflow``
        - ``mlflow-server``, PostgreSQL, S3 integrator, Istio ambient gateways and ``istio-beacon-k8s``, IAM auth charms
      * - ``istio-system``
        - ``istio-k8s`` (Istio ambient control plane)
      * - ``iam``
        - Hydra, Kratos, Identity Platform Login UI
      * - ``iam-core``
        - Traefik, PostgreSQL, ``self-signed-certificates`` for the Identity Platform

#. You have deployed COS Lite in a ``cos`` model on the same Kubernetes cluster. For steps on how to do this, see the `COS Lite on Canonical Kubernetes tutorial <https://documentation.ubuntu.com/observability/latest/tutorial/cos-lite-canonical-k8s-sandbox/>`_.
#. You have the ``juju`` CLI client authenticated against the controller hosting these models.

.. note::
    This guide assumes that all models live in the same controller. If COS is in a different controller, prefix the
    offer URLs with the controller name, for example ``cos-controller:admin/cos.loki-logging``.

.. note::
    If you deploy the ``mlflow-ambient-iam-cos`` Terraform solution with its default ``enable_cos=true``, it deploys COS Lite
    and performs all the integrations described below for you.

Check the COS offers
--------------------

Your COS Lite deployment must expose the offers consumed by MLflow. Verify that they exist:

.. code-block:: bash

    juju offers -m cos

You should see the following offers:

* ``grafana-dashboards`` (``grafana:grafana-dashboard``)
* ``loki-logging`` (``loki:logging``)
* ``prometheus-receive-remote-write`` (``prometheus:receive-remote-write``)

If any of them is missing, create it as follows:

.. code-block:: bash

    juju offer cos.grafana:grafana-dashboard grafana-dashboards
    juju offer cos.loki:logging loki-logging
    juju offer cos.prometheus:receive-remote-write prometheus-receive-remote-write

Deploy the OpenTelemetry Collector
----------------------------------

Deploy the ``opentelemetry-collector-k8s`` charm in the ``mlflow`` model:

.. code-block:: bash

    juju deploy -m mlflow opentelemetry-collector-k8s --channel 2/stable --trust

Join the Istio service mesh
---------------------------

In the ambient cluster, charms in the ``mlflow`` model are part of the service mesh managed by ``istio-beacon-k8s``.
Add the collector to the mesh so that it can scrape the MLflow charms and communicate with them:

.. code-block:: bash

    juju integrate -m mlflow opentelemetry-collector-k8s:service-mesh istio-beacon-k8s:service-mesh

Consume the COS offers
----------------------

Integrating with an offer consumes it automatically. Connect the collector to the three COS offers:

.. code-block:: bash

    juju integrate -m mlflow opentelemetry-collector-k8s:send-remote-write admin/cos.prometheus-receive-remote-write
    juju integrate -m mlflow opentelemetry-collector-k8s:grafana-dashboards-provider admin/cos.grafana-dashboards
    juju integrate -m mlflow opentelemetry-collector-k8s:send-loki-logs admin/cos.loki-logging

The collector uses these endpoints to send metrics, dashboards and logs to COS:

* `send-remote-write <https://charmhub.io/opentelemetry-collector-k8s/integrations#send-remote-write>`_
* `grafana-dashboards-provider <https://charmhub.io/opentelemetry-collector-k8s/integrations#grafana-dashboards-provider>`_
* `send-loki-logs <https://charmhub.io/opentelemetry-collector-k8s/integrations#send-loki-logs>`_

Integrate MLflow with the collector
-----------------------------------

Connect ``mlflow-server`` to the collector to provide metrics, dashboards and logs:

.. code-block:: bash

    juju integrate -m mlflow mlflow-server:metrics-endpoint opentelemetry-collector-k8s:metrics-endpoint
    juju integrate -m mlflow mlflow-server:grafana-dashboard opentelemetry-collector-k8s:grafana-dashboards-consumer
    juju integrate -m mlflow mlflow-server:logging opentelemetry-collector-k8s:receive-loki-logs

Verify the integrations
-----------------------

Check that all relations are in place and that the applications are ``active``:

.. code-block:: bash

    juju status -m mlflow opentelemetry-collector-k8s mlflow-server --relations

Obtain the Grafana dashboard admin password
-------------------------------------------

Retrieve the Grafana admin password from the ``cos`` model:

.. code-block:: bash

    juju run -m cos grafana/leader get-admin-password

Obtain the Grafana dashboard URL
--------------------------------

To access Grafana, you need its URL. Run the following command to get the URLs of the COS endpoints:

.. code-block:: bash

    juju show-unit -m cos catalogue/0 | grep url

You will see a list of endpoints similar to the following:

.. code-block:: bash

    url: http://10.43.8.34:80/cos-catalogue
    url: http://10.43.8.34/cos-grafana
    url: http://10.43.8.34:80/cos-prometheus-0
    url: http://10.43.8.34:80/cos-alertmanager

Choose the ``cos-grafana`` URL and access it in your browser.

Login to Grafana
----------------

Login to Grafana with the password obtained from the previous section. The username is ``admin``.

Access the dashboard in the UI
------------------------------

See the available dashboards by clicking on Dashboards in the sidebar menu.
