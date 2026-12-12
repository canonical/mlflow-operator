.. _tutorial_get_started:

Get started with Charmed MLflow
===============================

This guide describes how you can get started with Charmed MLflow, from deploying to accessing it. It is intended for system administrators and end users.

Charmed MLflow is a set of `charms <https://documentation.ubuntu.com/juju/3.6/reference/charm/>`_, deployed with Terraform, that facilitates a quick deployment of
`MLflow <https://mlflow.org/>`_, an open-source platform used for managing machine learning workflows,
including experiment tracking, model registry, model management, and code reproducibility.

Requirements
-------------

* Ubuntu 22.04 or later.
* A host machine with at least 50GB of disk space available.
* `Terraform <https://developer.hashicorp.com/terraform/install>`__ version 1.6 or later.
* `Git <https://git-scm.com/>`_ to download the Terraform source.

Install and configure dependencies
----------------------------------

Charmed MLflow relies on:

- Kubernetes (K8s). This tutorial uses `Canonical Kubernetes <https://ubuntu.com/kubernetes>`_ in order to deploy Charmed MLflow.
- A software orchestration engine. This tutorial uses `Juju <https://juju.is/>`_ to deploy and manage the Charmed MLflow components.
- Terraform.

Concierge
~~~~~~~~~

This guide uses `Concierge <https://github.com/canonical/concierge>`_ as a provisioning utility for installing all the dependencies you need. First, install the concierge snap:

.. code-block:: bash

   sudo snap install concierge --channel latest/stable

Install Kubernetes and Juju
~~~~~~~~~~~~~~~~~~~~~~~~~~~

First, download the source code containing the Terraform solution:

.. code-block:: bash

    git clone -b track/26.03 https://github.com/canonical/charmed-kubeflow-solutions.git
    cd charmed-kubeflow-solutions


Then, use ``concierge prepare`` with our provided configuration file to install all needed dependencies:

.. code-block:: bash

   sudo concierge prepare -c .github/concierge.yaml


.. note:: Concierge may take up to 10 minutes to deploy everything.

Concierge will do the following:

- Install Canonical K8s and bootstrap a cluster
- Install Juju, add a Kubernetes endpoint based on the Kubernetes configuration, and bootstrap a Juju controller

The controller is the Juju agent that runs on K8s and can be used to deploy and control the MLflow components.


Configure Kubernetes to work with Istio
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Your Kubernetes deployment may need additional configuration in order to properly work with Istio. Canonical Kubernetes, like other distributions that use Cilium as their `Container Network Interface <https://kubernetes.io/docs/concepts/extend-kubernetes/compute-storage-net/network-plugins/>`_, requires you to `update the Cilium configuration <https://docs.cilium.io/en/latest/network/servicemesh/istio/#cilium-configuration>`_. Since this tutorial uses Canonical Kubernetes, run:

.. code-block:: bash

   kubectl -n kube-system patch configmap cilium-config \
     --type merge \
     --patch '{"data":{"bpf-lb-sock-hostns-only":"true"}}'

   kubectl -n kube-system patch configmap cilium-config \
     --type merge \
     --patch '{"data":{"cni-exclusive":"false"}}'

   kubectl -n kube-system rollout restart daemonset/cilium


Prepare object storage and hostnames
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Charmed MLflow needs S3-compatible storage in order to store model artifacts. This guide uses `MicroCeph <https://canonical.com/ceph/docs/stable/>`_, which provides a lightweight way of deploying Ceph and object storage.

First, install the MicroCeph snap:

.. code-block:: bash

   sudo snap install microceph

Then, bootstrap a cluster and add object storage to it:

.. code-block:: bash

   sudo microceph cluster bootstrap
   sudo microceph disk add loop,4G,3


Next, enable the `RADOS Gateway <https://docs.ceph.com/en/reef/radosgw/>`_, which provides an S3-compatible object storage interface:

.. code-block:: bash

   sudo microceph enable rgw

Then, create a user. Replace ``<user-id>``, ``<display-name>``, ``<access-key>``, ``<secret-key>`` with strings of your choice:

.. code-block:: bash

   sudo radosgw-admin user create --uid=<user-id> --display-name=<display-name> --access-key=<access-key> --secret-key=<secret-key>

Populate the environment variables that will later be used by the Charmed MLflow Terraform solution. Use the access key and secret key of the user you created, and a valid bucket name of your choice:

.. code-block:: bash

   export S3_ENDPOINT="http://$(hostname -I | awk '{print $1}')"
   export S3_ACCESS_KEY=<access-key>
   export S3_SECRET_KEY=<secret-key>
   export S3_BUCKET_NAME=<bucket-name>


Charmed MLflow also needs three hostnames: one for authentication, one for reaching the MLflow API, and one for reaching the MLflow user interface. Export the hostnames of your choice as environment variables:

.. code-block:: bash

   export AUTH_HOSTNAME=auth.mlflow.com
   export API_HOSTNAME=api.mlflow.com
   export UI_HOSTNAME=ui.mlflow.com


.. _tutorial_deploy_mlflow:

Deploy MLflow
--------------

Charmed MLflow is deployed using a Terraform-based solution, following the Infrastructure as Code (IaC) approach to ensure consistent, repeatable, and automated deployments. The solution is based on the Canonical ``charmed-kubeflow-solutions`` repository that you already cloned.

From the root directory of the cloned ``charmed-kubeflow-solutions`` repository, change into the ``terraform/tests/mlflow-ambient-iam`` directory, which contains the Terraform solution for Charmed MLflow 3 with ambient-mode Istio and Identity and Access Management (IAM):

.. code-block:: bash

   cd terraform/tests/mlflow-ambient-iam

Initialize Terraform to download provider and modules
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: bash

    terraform init

Deploy the whole solution
~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: bash

    terraform apply -auto-approve -parallelism=1 \
        -var create_model=true \
        -var external_auth_hostname=$AUTH_HOSTNAME \
        -var external_m2m_hostname=$API_HOSTNAME \
        -var external_ui_hostname=$UI_HOSTNAME \
        -var s3_endpoint_global=$S3_ENDPOINT \
        -var s3_access_key_global=$S3_ACCESS_KEY \
        -var s3_secret_key_global=$S3_SECRET_KEY \
        -var s3_bucket_global=$S3_BUCKET_NAME

.. note::

    In the branch you checked out, the newest stable channels are selected by default.

Terraform will create four different Juju models across which all the charm applications will be deployed and integrated: ``istio-system``, ``iam-core``, ``iam`` and ``mlflow``.

Wait for all of the charm applications in the ``iam-core`` model to become ``active``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: bash

    juju status --model iam-core --watch 5s

Add your hostnames to the internal DNS of Kubernetes and to the DNS of your host
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. note::

    The hostnames set above do not have to be registered with a public DNS provider unless the following steps are applied.

Find the IP addresses that correspond to your hostnames from the deployed load balancers:

.. code-block:: bash

    AUTH_IP=$(kubectl -n iam-core get svc traefik-lb -o jsonpath='{.status.loadBalancer.ingress[0].ip}')
    API_IP=$(kubectl -n mlflow get svc istio-ingress-k8s-m2m-istio -o jsonpath='{.status.loadBalancer.ingress[0].ip}')
    UI_IP=$(kubectl -n mlflow get svc istio-ingress-k8s-ui-istio -o jsonpath='{.status.loadBalancer.ingress[0].ip}')

Verify that all three variables contain an IP address by running ``echo "$AUTH_IP $API_IP $UI_IP"``.

.. _tutorial_configure_k8s_dns:

Configure Kubernetes DNS:

a. Copy the code block rendered by running this command:

   .. code-block:: bash

       cat <<EOF
               hosts {
                   $AUTH_IP $AUTH_HOSTNAME
                   $API_IP $API_HOSTNAME
                   $UI_IP $UI_HOSTNAME
                   fallthrough
               }
       EOF

b. Add it (with proper indentation) to the CoreDNS ConfigMap of your cluster, inside the ``.:53`` block:

   .. code-block:: bash

       kubectl -n kube-system edit configmap $(kubectl -n kube-system get configmap -o name | grep coredns | head -n1 | cut -d/ -f2)

c. Restart CoreDNS for the ConfigMap change to take effect:

   .. code-block:: bash

       kubectl -n kube-system rollout restart deployments/coredns

Configure host DNS:

.. code-block:: bash

    echo "$AUTH_IP $AUTH_HOSTNAME" | sudo tee -a /etc/hosts
    echo "$API_IP $API_HOSTNAME" | sudo tee -a /etc/hosts
    echo "$UI_IP $UI_HOSTNAME" | sudo tee -a /etc/hosts

.. _tutorial_wait_mlflow_active:

Wait for all of the charm applications in the ``istio-system``, ``iam`` and ``mlflow`` models to become ``active``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: bash

    juju status --model istio-system --watch 5s
    juju status --model iam --watch 5s
    juju status --model mlflow --watch 5s


Access Charmed MLflow
---------------------

Refer to :ref:`Configure RBAC Across MLflow Workspaces in Charmed MLflow 3 <configure_rbac_across_workspaces>` to configure user grants across MLflow workspaces and control programmatic and UI access to Charmed MLflow 3.
