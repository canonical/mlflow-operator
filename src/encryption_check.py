# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Read-only check of the API keys stored by MLflow, run by the charm inside the tracking server.

The script reads the KEK version of every API key stored in the backend store and, if they all have
the same one, tries to decrypt all of them with each of the given passphrases. It changes nothing,
so it can run while the tracking server is running.

This script is executed with the following environment variables:
- "MLFLOW_BACKEND_STORE_URI": the URI of the backend store
- "PASSPHRASES": a JSON object mapping names to the passphrases to try

It prints a JSON object with the following keys:
- "versions": the sorted KEK versions of the stored API keys (empty if there are none)
- "decrypting": the names of the passphrases that decrypt all the stored API keys (only filled
  when they all have the same KEK version)
"""

import json
import os

from mlflow.store.db.utils import create_sqlalchemy_engine_with_retry
from mlflow.utils.crypto import KEKManager, unwrap_dek
from sqlalchemy import inspect, text

engine = create_sqlalchemy_engine_with_retry(os.environ["MLFLOW_BACKEND_STORE_URI"])

# the table of the stored API keys does not exist before the tracking server first starts:
keys = []
if inspect(engine).has_table("secrets"):
    with engine.connect() as connection:
        keys = connection.execute(text("SELECT kek_version, wrapped_dek FROM secrets")).fetchall()

versions = sorted({version for version, _ in keys})

decrypting = []
if len(versions) == 1:
    for name, passphrase in json.loads(os.environ["PASSPHRASES"]).items():
        kek = KEKManager(passphrase=passphrase, kek_version=versions[0]).get_kek()
        try:
            for _, wrapped_dek in keys:
                unwrap_dek(bytes(wrapped_dek), kek)
        except Exception:
            continue
        decrypting.append(name)

print(json.dumps({"versions": versions, "decrypting": decrypting}))
