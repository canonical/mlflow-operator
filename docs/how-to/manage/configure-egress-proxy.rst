Configure an egress proxy
=========================

If Charmed MLflow needs an HTTP proxy to reach its S3 artifact store,
configure the proxy on its Juju model.

Check the existing settings
---------------------------

.. warning::

   Proxy settings apply to the entire Juju model. Replacing existing settings
   can disrupt connectivity for other applications. Check the current values
   and preserve any required bypass entries before making changes.

Check which Juju model is current:

.. code-block:: bash

   juju models

If necessary, select the model containing Charmed MLflow with
``juju switch MODEL``, replacing ``MODEL`` with the model name.

Inspect the current settings:

.. code-block:: bash

   juju model-config juju-http-proxy
   juju model-config juju-https-proxy
   juju model-config juju-no-proxy

Configure the proxy
-------------------

Use the proxy address supplied by your network administrator. Include the
existing bypass entries and any internal addresses that must remain directly
reachable, such as cluster services and the database.

For example, adapt the following command to your network. Replace the proxy
addresses and include your existing ``juju-no-proxy`` entries:

.. code-block:: bash

   juju model-config juju-http-proxy=http://proxy.example.com:3128 \
       juju-https-proxy=http://proxy.example.com:3128 \
       juju-no-proxy=localhost,127.0.0.1,.svc,.cluster.local

Charmed MLflow passes the model's proxy settings to the tracking server. The
charm also uses them when checking the S3 bucket. The charm's bucket check
supports hostnames, domain suffixes, IP addresses, CIDR ranges and ``*`` in
the bypass list. Support in tracking-server clients may differ.

Verify the configuration
------------------------

Check that the model reports the intended settings and that the MLflow unit
returns to active status:

.. code-block:: bash

   juju model-config juju-http-proxy
   juju model-config juju-https-proxy
   juju model-config juju-no-proxy
   juju status

Use an MLflow client to log and retrieve an artifact. If you need to confirm
which network route was used, check the proxy logs with your network
administrator.
