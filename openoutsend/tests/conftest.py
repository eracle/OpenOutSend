"""Fixtures every test on this side leans on.

Self-hosted means one operator, so `seller_full_name()` is a
lookup rather than a parameter — anything that renders a prompt needs a user to exist.
The `site_config` fixture pulls one in for that reason: a message with no operator is
a state this product does not have.

**Config is the environment, so configuring a test means setting variables.** There is
no row to build and no factory for one — `site_config` puts the two required
`OUTSEND_*` values in scope and hands back what the code will read.
"""
from unittest.mock import patch

import pytest

from openoutsend.core.config import MESSAGE_ENV, SiteConfig
from openoutsend.tests.factories import UserFactory, sequence_folder

PRODUCT_DOCS = "A self-hosted lead finder that writes down why each lead fits."
CAMPAIGN_TARGET = "Founders and heads of growth at small B2B software companies."


@pytest.fixture(autouse=True)
def never_ping_a_real_provider():
    """The model check runs on every pass now, so an unpatched test would hit the network.

    Autouse and global: reaching a provider from a test suite is a bug wherever it
    happens, and the tests that are *about* the ping patch it themselves.
    """
    with patch("openoutsend.core.llm.verify_llm_credentials", return_value=None):
        yield


@pytest.fixture(autouse=True)
def conversations_on(monkeypatch):
    """Most of the suite is about a sequence that ends in its conversation, which an
    install turns on (``OUTSEND_CONVERSATIONS``). A test about a broadcast turns it off."""
    monkeypatch.setenv("OUTSEND_CONVERSATIONS", "on")


@pytest.fixture(autouse=True)
def warm_capacity_on(monkeypatch):
    """The suite's capacity tests are about the measured ramp, which an install turns on
    (``OUTSEND_ENFORCE_WARM_CAPACITY``). A test about the rail turns it off."""
    monkeypatch.setenv("OUTSEND_ENFORCE_WARM_CAPACITY", "on")


@pytest.fixture(autouse=True)
def forget_sequence_folders():
    """Each test is its own run, so it starts knowing no `--sequence` folder.

    The folders a process was handed are kept by name (`core/sequences.key`), and two
    tests each building a `tmp_path / "relaunch"` would otherwise be one run naming two
    folders under one name.
    """
    from openoutsend.core import sequences

    sequences._FOLDERS.clear()
    yield
    sequences._FOLDERS.clear()


@pytest.fixture(autouse=True)
def never_open_a_real_mailbox():
    """Every pass measures the pool's warm capacity, and measuring means an IMAP login.

    Same rule as the provider ping above: reaching a real mailbox from a test suite is
    a bug wherever it happens, and the tests that are *about* the measurement drive it
    themselves (`emails/test_warmth.py` patches the Sent-folder read).
    """
    with patch("openoutsend.emails.warmth.measure_pool", return_value=None):
        yield


@pytest.fixture
def operator(db):
    """The one active staff user the sender runs as."""
    return UserFactory()


@pytest.fixture
def site_config(db, operator, monkeypatch):
    """The environment a message can be written from, and the config that reads it."""
    monkeypatch.setenv(MESSAGE_ENV["product_docs"], PRODUCT_DOCS)
    monkeypatch.setenv(MESSAGE_ENV["campaign_target"], CAMPAIGN_TARGET)
    return SiteConfig.from_env()


@pytest.fixture
def two_steps(tmp_path):
    """A two-step folder of prompts, for a deal whose later step is due."""
    return sequence_folder(tmp_path, "two-steps", {
        "E0-open.prompt.j2": "Open.", "E1-3d-steer.prompt.j2": "Steer."})
