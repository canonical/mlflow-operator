Configure an egress proxy
=========================

Set the Juju model proxy settings when MLflow must reach its artifact store
through an HTTP proxy:

.. code-block:: bash

   juju model-config juju-http-proxy=http://proxy.example.com:3128 \
       juju-https-proxy=http://proxy.example.com:3128 \
       juju-no-proxy=localhost,127.0.0.1,10.0.0.0/8,.svc,.cluster.local

Replace the proxy address and bypass entries with values for your network.
The charm passes these settings to the tracking server in both uppercase and
lowercase environment variables. Its S3 bucket check also uses the model's
proxy settings. Bypass entries support hostnames, domain suffixes, IP addresses,
CIDR ranges and ``*`` to bypass all hosts.

Keep cluster services and the database reachable directly by including their
addresses or domains in ``juju-no-proxy``. Models without proxy settings keep
their existing behavior.
