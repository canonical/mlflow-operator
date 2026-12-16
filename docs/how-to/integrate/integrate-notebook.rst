.. _integrate-jupyter-notebooks:

Integrate with Jupyter Notebooks
================================

This guide explains how to connect a standalone JupyterLab environment to
Charmed MLflow 2.22 and its MinIO artifact store. JupyterLab can run on the
same machine as the deployment or on a separate machine.

If you use Charmed Kubeflow Notebooks, follow the
:ref:`Kubeflow notebook instructions <integrate-mlflow-kubeflow-notebooks>`
instead. They use PodDefaults to configure the notebook environment.

Requirements
------------

* A running Charmed MLflow 2.22 deployment, such as the one in
  :ref:`tutorial_get_started`.
* Python 3 and network access from JupyterLab to the MLflow tracking server and
  MinIO. On Ubuntu, install the virtual environment and pip packages with:

  .. code-block:: bash

     sudo apt update
     sudo apt install -y python3-venv python3-pip
* Access to the Juju model to retrieve the MinIO credentials.

Make the endpoints available
----------------------------

JupyterLab needs network access to both endpoints. The MLflow tracking server
is exposed on NodePort ``31380``. MinIO listens on port ``9000`` inside the
cluster.

On the machine running MicroK8s, forward the MinIO service to port ``9000`` on
the machine's local interface. Keep the command running while using the
notebook:

.. code-block:: bash

   microk8s kubectl -n kubeflow port-forward --address 127.0.0.1 svc/mlflow-minio 9000:9000

If JupyterLab runs on the same machine as MicroK8s, use
``http://localhost:31380`` for MLflow and ``http://localhost:9000`` for MinIO.

If JupyterLab runs on the host machine outside a Multipass VM, first configure
SSH access to the VM. On the host, find the IP address of the VM and forward both
ports:

.. code-block:: bash

   multipass list
   ssh -N -L 31380:127.0.0.1:31380 -L 9000:127.0.0.1:9000 ubuntu@<VM-IP>

Keep the SSH tunnel and the MinIO port-forward running while using JupyterLab.
The notebook can then use ``http://localhost:31380`` for MLflow and
``http://localhost:9000`` for MinIO. If your deployment is not in a Multipass
VM, create equivalent tunnels to endpoints reachable from the JupyterLab
machine.

Retrieve the MinIO credentials
------------------------------

In the Juju model containing MLflow, run:

.. code-block:: bash

   juju run mlflow-server/0 get-minio-credentials

The action returns ``access-key`` and ``secret-access-key``. Keep these
credentials private.

Configure JupyterLab
--------------------

Create a Python virtual environment, then install and launch JupyterLab on the
machine that will run your notebook:

.. code-block:: bash

   python3 -m venv mlflow-venv
   source mlflow-venv/bin/activate
   python -m pip install --upgrade pip
   python -m pip install jupyterlab "mlflow==2.22.4" boto3
   jupyter lab

Create a Python notebook. In a notebook cell, configure the endpoints and enter
the credentials returned by the Juju action:

.. code-block:: python

   import os
   from getpass import getpass

   os.environ["MLFLOW_TRACKING_URI"] = "http://localhost:31380"
   os.environ["MLFLOW_S3_ENDPOINT_URL"] = "http://localhost:9000"
   os.environ["AWS_ACCESS_KEY_ID"] = getpass("MinIO access key: ")
   os.environ["AWS_SECRET_ACCESS_KEY"] = getpass("MinIO secret access key: ")

Do not save credentials in notebook cells or share them with others. They
remain available to processes running in the notebook environment.

Verify the connection
---------------------

Run this cell to create an experiment, log a parameter and metric, and upload
an artifact to MinIO:

.. code-block:: python

   from pathlib import Path

   import mlflow

   mlflow.set_tracking_uri(os.environ["MLFLOW_TRACKING_URI"])
   mlflow.set_experiment("jupyter-integration-test")

   artifact = Path("test_artifact.txt")
   artifact.write_text("Hello from JupyterLab and Charmed MLflow.")

   with mlflow.start_run():
       mlflow.log_param("source", "jupyterlab")
       mlflow.log_metric("accuracy", 0.95)
       mlflow.log_artifact(str(artifact))

Open the MLflow UI at ``http://localhost:31380/``. The
``jupyter-integration-test`` experiment should contain the run, parameter,
metric and ``test_artifact.txt``.
