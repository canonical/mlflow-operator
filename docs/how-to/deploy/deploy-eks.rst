Deploy to EKS
==============

This guide shows how to deploy Charmed MLflow on `AWS Elastic Kubernetes Service <https://aws.amazon.com/eks/>`_ (EKS).
In this guide, you will create an AWS EKS cluster, connect `Juju <https://juju.is/>`_ to it, and deploy Charmed MLflow.

Requirements
-------------

- An AWS account (`How to create an AWS account <https://docs.aws.amazon.com/accounts/latest/reference/manage-acct-creating.html>`_).
- Ubuntu 22.04 or later.
- `Terraform <https://developer.hashicorp.com/terraform/install>`__ version 1.6 or later, used to deploy Charmed MLflow.
- `Git <https://git-scm.com/>`_ to download the Terraform source.

Install utilities
-----------------

Install AWS CLI
~~~~~~~~~~~~~~~

Follow the `AWS CLI installation guide <https://docs.aws.amazon.com/cli/latest/userguide/getting-started-install.html>`_.

Install eksctl
~~~~~~~~~~~~~~

Follow the `eksctl installation guide <https://eksctl.io/installation/>`_.

Install kubectl
~~~~~~~~~~~~~~~

Follow the `kubectl installation guide <https://kubernetes.io/docs/tasks/tools/#kubectl>`_.

Generate ssh keys
~~~~~~~~~~~~~~~~~

.. code-block:: bash

   ssh-keygen -t rsa

Get AWS access keys
~~~~~~~~~~~~~~~~~~~

You need an AWS access key ID and secret access key to configure the AWS CLI and to give Charmed MLflow access to S3.

- If you use an IAM user, see `Manage access keys for IAM users <https://docs.aws.amazon.com/IAM/latest/UserGuide/access-key-self-managent.html>`_ to create them.
- If you sign in through AWS IAM Identity Center (SSO), see `Get IAM Identity Center user credentials for the AWS CLI <https://docs.aws.amazon.com/cli/latest/userguide/sso-configure-profile-token.html>`_ to obtain temporary credentials.

.. note:: Temporary credentials expire, and also require a session token. For a long-running deployment, use an IAM user with S3 permissions and long-lived access keys.

Then configure the AWS CLI with your credentials:

.. code-block:: bash

   aws configure


Deploy EKS cluster
------------------

First, clone the ``charmed-kubeflow-solutions`` GitHub repository:

.. code-block:: bash

    git clone -b track/26.03 https://github.com/canonical/charmed-kubeflow-solutions.git


Then, deploy an EKS cluster using the provided ``cluster.yaml`` file from the cloned repository's ``.github`` directory:

.. code-block:: bash

   eksctl create cluster -f charmed-kubeflow-solutions/.github/cluster.yaml

.. note:: Creation of the EKS cluster may take up to 30 minutes.


Set up Juju
------------

First, install Juju:

.. code-block:: bash

   sudo snap install juju --channel=3.6/stable

Connect Juju to Kubernetes. Make sure the ``aws`` binary has updated the Kubernetes configuration file in ``${HOME}/.kube/config``:

.. code-block:: bash

   aws eks update-kubeconfig --name kubeflow-test
   /snap/juju/current/bin/juju add-k8s eks --client

.. note:: It is required to use the not strictly confined snap for Juju to interact with the ``aws`` binary, as per the `Juju documentation <https://canonical.com/juju/docs/juju-cli/3.6/howto/manage-clouds/#add-a-kubernetes-cloud>`_.

Create a controller:

.. code-block:: bash

   juju bootstrap eks eks-controller

Set up object storage and hostnames
-----------------------------------

Charmed MLflow will be deployed in AWS, so the object storage needs to be publicly reachable. You can use AWS S3 storage deployed in the cluster's region. For the secret and access key, use the AWS access key ID and secret access key.

.. code-block:: bash

   export AWS_REGION=eu-central-1 # Or the region of your cluster

   # Create a bucket in the region of your choice
   export S3_BUCKET_NAME=<bucket-name>
   aws s3api create-bucket --bucket "$S3_BUCKET_NAME" --region "$AWS_REGION" \
                --create-bucket-configuration LocationConstraint="$AWS_REGION"

   export S3_ENDPOINT=https://s3.${AWS_REGION}.amazonaws.com
   export S3_ACCESS_KEY=<access-key>
   export S3_SECRET_KEY=<secret-key>

.. note:: The bucket name must be unique across all AWS users.

Charmed MLflow also needs three hostnames: one for authentication, one for reaching the MLflow API, and one for reaching the MLflow user interface. Export the hostnames of your choice as environment variables:

.. code-block:: bash

   export AUTH_HOSTNAME=auth.mlflow.com
   export API_HOSTNAME=api.mlflow.com
   export UI_HOSTNAME=ui.mlflow.com

Deploy MLflow
--------------

Follow the steps in the :ref:`Deploy MLflow <tutorial_deploy_mlflow>` section of the MLflow tutorial, up to and including "Wait for all of the charm applications in the ``iam-core`` model to become ``active``". Skip the object storage and hostname setup in the tutorial, as you already did it above.

Then, configure the region of the S3 bucket on the ``s3-integrator-global`` application in the ``mlflow`` model, using the region you exported as ``AWS_REGION``:

.. code-block:: bash

   juju config -m mlflow s3-integrator-global region=$AWS_REGION

Verify that ``s3-integrator-global`` reaches ``active`` status:

.. code-block:: bash

   juju status -m mlflow s3-integrator-global

Then, instead of the tutorial's "Add your hostnames to the internal DNS" step, configure DNS as described below. On EKS, load balancers are exposed through an AWS ELB DNS name rather than an IP address, so the tutorial's ``.status.loadBalancer.ingress[0].ip`` lookup returns an empty value.

Find the IP addresses of your load balancers by resolving their ELB hostnames. This requires ``dig``, which is provided by the ``dnsutils`` package:

.. code-block:: bash

    AUTH_IP=$(dig +short $(kubectl -n iam-core get svc traefik-lb -o jsonpath='{.status.loadBalancer.ingress[0].hostname}') | head -n1)
    API_IP=$(dig +short $(kubectl -n mlflow get svc istio-ingress-k8s-m2m-istio -o jsonpath='{.status.loadBalancer.ingress[0].hostname}') | head -n1)
    UI_IP=$(dig +short $(kubectl -n mlflow get svc istio-ingress-k8s-ui-istio -o jsonpath='{.status.loadBalancer.ingress[0].hostname}') | head -n1)

Verify that all three variables contain an IP address:

.. code-block:: bash

    echo "$AUTH_IP $API_IP $UI_IP"

.. note:: If any value is empty, the load balancer is still being provisioned, or the service does not exist yet. Wait a few minutes and run the commands again.

.. note:: An ELB can be served by several IP addresses, and these can change over time. This approach is suitable for testing. For a long-lived deployment, create DNS records (for example, CNAME records in `Amazon Route 53 <https://aws.amazon.com/route53/>`_) that point your hostnames to the ELB hostnames, and use a CoreDNS ``rewrite name`` rule instead of the ``hosts`` block.

Then, continue in the tutorial from :ref:`Configure Kubernetes DNS <tutorial_configure_k8s_dns>`, and finish with :ref:`Wait for all of the charm applications in the istio-system, iam and mlflow models to become active <tutorial_wait_mlflow_active>`.

Access your deployment
-----------------------

Then, follow the next guide in the tutorial, :ref:`Configure RBAC Across MLflow Workspaces in Charmed MLflow 3 <configure_rbac_across_workspaces>`, to access the MLflow dashboard and control programmatic and UI access to your deployment.

Clean up resources
------------------

The EKS cluster, its load balancers and volumes, and the S3 bucket keep incurring costs until you delete them. Follow the steps below once you no longer need the deployment.

Remove the Juju deployment
~~~~~~~~~~~~~~~~~~~~~~~~~~

Destroy the Juju controller along with all its models and storage:

.. code-block:: bash

   juju destroy-controller eks-controller --destroy-all-models --destroy-storage

.. note:: Do this before deleting the cluster. Destroying the models removes the Kubernetes ``LoadBalancer`` services, which in turn deletes the AWS load balancers created for them. Load balancers left behind are not deleted together with the cluster, and can block the deletion of its VPC.

Then, remove the cloud definition from your Juju client:

.. code-block:: bash

   juju remove-k8s eks --client

The Terraform state in the ``charmed-kubeflow-solutions/terraform/tests/mlflow-ambient-iam`` directory now refers to resources that no longer exist. Remove it if you plan to deploy again from the same directory:

.. code-block:: bash

   rm -f charmed-kubeflow-solutions/terraform/tests/mlflow-ambient-iam/terraform.tfstate*

Verify that no load balancers are left in the cluster's VPC:

.. code-block:: bash

   aws elb describe-load-balancers --region "$AWS_REGION" --query 'LoadBalancerDescriptions[].DNSName'
   aws elbv2 describe-load-balancers --region "$AWS_REGION" --query 'LoadBalancers[].DNSName'

Delete the EKS cluster
~~~~~~~~~~~~~~~~~~~~~~

Delete the cluster using the same ``cluster.yaml`` file you used to create it:

.. code-block:: bash

   eksctl delete cluster -f charmed-kubeflow-solutions/.github/cluster.yaml --wait

.. note:: Deletion of the EKS cluster may take up to 20 minutes.

Verify that no EBS volumes created for the cluster are left behind, and delete any that remain:

.. code-block:: bash

   aws ec2 describe-volumes --region "$AWS_REGION" \
       --filters Name=status,Values=available \
       --query 'Volumes[].{ID:VolumeId,Size:Size,Created:CreateTime}'

Delete the S3 bucket
~~~~~~~~~~~~~~~~~~~~

.. warning:: This permanently deletes all MLflow artifacts stored in the bucket.

Delete the bucket together with its contents:

.. code-block:: bash

   aws s3 rb "s3://$S3_BUCKET_NAME" --force --region "$AWS_REGION"

Delete the IAM user
~~~~~~~~~~~~~~~~~~~

If you created a dedicated IAM user for Charmed MLflow, delete its access keys, its policies, and the user itself. Replace ``<user-name>`` with the name of the user:

.. code-block:: bash

   for key in $(aws iam list-access-keys --user-name <user-name> --query 'AccessKeyMetadata[].AccessKeyId' --output text); do
       aws iam delete-access-key --user-name <user-name> --access-key-id "$key"
   done
   for policy in $(aws iam list-user-policies --user-name <user-name> --query 'PolicyNames[]' --output text); do
       aws iam delete-user-policy --user-name <user-name> --policy-name "$policy"
   done
   aws iam delete-user --user-name <user-name>

Clean up your local machine
~~~~~~~~~~~~~~~~~~~~~~~~~~~

Remove the hostname entries you added to ``/etc/hosts``:

.. code-block:: bash

   sudo sed -i "/ $AUTH_HOSTNAME$/d; / $API_HOSTNAME$/d; / $UI_HOSTNAME$/d" /etc/hosts

Remove the cluster from your Kubernetes configuration:

.. code-block:: bash

   kubectl config delete-context "$(kubectl config get-contexts -o name | grep cluster/kubeflow-test)"
