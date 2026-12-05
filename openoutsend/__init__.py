"""OpenOutSend: the sending half of OpenOutreach, as a command (`outsend`) and as a library.

A program that calls it in its own process (`leads.ingest.ingest`,
`send_pass.run_send_pass`, the handlers in `machines/`) calls `setup(config=...)` once
first, with what it sends with: a ``SiteConfig`` or a dict of its fields, which every
call in the process then runs on. Work that must run on another config runs inside
``configured(other)``. With no config handed in, it runs on `OUTSEND_*`, as the CLI does
(``core/config.py``).
"""
import os
import sys


def setup(*, migrate: bool = True, config=None) -> None:
    """Start Django on this package's settings and bring the store up to date.

    ``config`` becomes what every call in this process runs on (``core/config.py``);
    left out, whatever was in force stays, `OUTSEND_*` by default.

    The settings are ``openoutsend.settings`` unless ``DJANGO_SETTINGS_MODULE`` already
    names others: a host with a Django project of its own lists these apps in it.

    Migrations run on every call and are a no-op once applied, so a fresh install is
    an ingest that works rather than a traceback about a missing table. Their narration
    goes to stderr, as everything narrated does; a migration that *fails* still raises,
    because that is a broken install and not an answer. ``migrate=False`` leaves the
    tables to a host that migrates its own database. They run on the config, since one
    encrypts the stored passwords with its ``encryption_key``.
    """
    import django

    from openoutsend.core.config import set_default

    if config is not None:
        set_default(config)
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "openoutsend.settings")
    django.setup()
    if not migrate:
        return

    from django.core.management import call_command

    call_command("migrate", verbosity=0, stdout=sys.stderr)


def configured(config):
    """Run a block on *config* (a ``SiteConfig`` or a dict of its fields) instead of the
    process's: ``with openoutsend.configured(config): ...``. See ``core/config.py``."""
    from openoutsend.core.config import configured as run_on

    return run_on(config)
