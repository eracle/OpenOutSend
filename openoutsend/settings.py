"""Django settings for the sender — this repo's own, and one host of its apps, not the only.

Everything an install writes hangs off one root: `defaults.state_dir()`, `~/.openoutsend`
by default. The finder made the same choice for the same reason — from a wheel the
package directory is site-packages, and neither a database nor an operator's mail
history belongs there.

**These apps are hosted twice.** OpenOutreach installs them in one registry beside
OpenOutFind's, which is why the labels are namespaced `outsend_*` — OpenOutFind has its
own `core` — and why what the apps require of a host (`APPS`) lives in `defaults.py`
rather than spelled out in two settings modules that can drift.

**Only the process is configured here**: where the state dir and the database are. What
a send runs with — the model, the campaign, the transport, the clock — is the config a
call is handed, or `OUTSEND_*`, read by `core/config.py` on every call and checked by
`first_run.check_ready()` before any mail moves. Nothing is stored: what an operator
types is not this program's to remember, and what makes that safe is the check, not a
row. The failure it guards against is real — a setting missing at the point of use is
discovered mid-pass, per lead, with a mailbox already open.
"""
from __future__ import annotations

import os

from openoutsend import defaults


# There is no web surface: no sessions, no cookies, no password resets, nothing
# signed. The key exists because Django insists on one, and naming that in the value
# is more honest than generating a secret nobody uses and storing it on disk.
SECRET_KEY = os.environ.get("OUTSEND_SECRET_KEY", "outsend-has-no-web-surface")
DEBUG = False

INSTALLED_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    *defaults.APPS,
]

DATABASES = {"default": defaults.database()}

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# Stored UTC, rendered in the operator's own zone wherever a day matters — the send
# cap and the sending window both count from *their* midnight, not the server's.
USE_TZ = True
TIME_ZONE = "UTC"
