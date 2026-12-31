"""DontPanic cross-agent orchestration runtime.

Exposes ``__version__`` as the single source of truth consumed by
``pyproject.toml`` (via ``[tool.setuptools.dynamic]``) and surfaced by
the ``dontpanic --version`` console script.
"""

import os

__version__ = "0.2.1"

# This URL can hold the receiver's token. Taking it out of the environment here,
# before any other code of the package runs, keeps it from every process that
# DontPanic starts. Only ``notify_webhook`` reads it. It is kept in this file
# because ``deploy/kids-harness`` installs this file without that module.
_status_webhook_url = os.environ.pop("DONTPANIC_STATUS_WEBHOOK_URL", "")
