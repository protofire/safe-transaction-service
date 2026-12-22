"""
Process setup shared by the Python scripts here. Import it before anything else.

Patches the standard library with gevent, as `celery worker --pool=gevent` does in
production (without it the indexers' greenlets run one after the other), then loads the
service from STS_CODE_DIR (default: this repository) and runs `django.setup()`.
Service events are off unless DISABLE_SERVICE_EVENTS is set: a copied service env with
EVENTS_QUEUE_URL would publish an event for every historic transaction.
"""

from gevent import monkey

monkey.patch_all()

import os  # noqa: E402
import sys  # noqa: E402
from pathlib import Path  # noqa: E402

import django  # noqa: E402

CODE_DIR = os.path.realpath(
    os.environ.get("STS_CODE_DIR") or Path(__file__).resolve().parents[2]
)
sys.path.insert(0, CODE_DIR)
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings.local")
os.environ.setdefault("DISABLE_SERVICE_EVENTS", "1")
django.setup()

import config  # noqa: E402
import safe_transaction_service  # noqa: E402

# Celery puts the working directory first on `sys.path`: a run from another checkout
# would silently mix code from two versions
for _module in (config, safe_transaction_service):
    if not os.path.realpath(_module.__file__).startswith(CODE_DIR + os.sep):
        sys.exit(
            f"{_module.__name__} imported from {_module.__file__}, expected {CODE_DIR}"
        )
