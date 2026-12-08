"""The config a run is handed: from `OUTSEND_*`, or passed in as an object or a dict,
for the process (``setup``) or for a block (``configured``)."""
from __future__ import annotations

import pytest

import openoutsend
from openoutsend.core.config import ENV, SiteConfig, configured, current, set_default
from openoutsend.errors import OutsendError


@pytest.fixture
def clean_env(monkeypatch):
    """No `OUTSEND_*` in scope, so a test reads only what it sets."""
    for variable in ENV.values():
        monkeypatch.delenv(variable, raising=False)
    return monkeypatch


# ── From the environment ──────────────────────────────────────────


class TestFromEnv:
    def test_unset_it_is_the_defaults(self, clean_env):
        config = SiteConfig.from_env()

        assert config == SiteConfig()
        assert config.enforce_work_hours is True
        assert config.enforce_weekend_pause is True
        assert config.enforce_warm_capacity is False
        assert config.conversations is False

    def test_each_variable_lands_in_its_field(self, clean_env):
        clean_env.setenv("OUTSEND_AI_MODEL", "anthropic:claude-haiku-5-5")
        clean_env.setenv("OUTSEND_TRANSPORT", "resend")
        clean_env.setenv("OUTSEND_DAILY_CAP", "12")
        clean_env.setenv("OUTSEND_REPLY_TO", "Reply@In.Example.com")

        config = SiteConfig.from_env()

        assert config.ai_model == "anthropic:claude-haiku-5-5"
        assert config.transport == "resend"
        assert config.daily_cap == 12
        assert config.reply_to == "reply@in.example.com"

    @pytest.mark.parametrize("value", ["0", "false", "False", "no", "NO", "  no  ", "off", "OFF"])
    def test_falsy_spellings_turn_a_flag_off(self, clean_env, value):
        clean_env.setenv("OUTSEND_ENFORCE_WEEKEND_PAUSE", value)
        assert SiteConfig.from_env().enforce_weekend_pause is False

    @pytest.mark.parametrize("value", ["1", "true", "yes", "on", "anything"])
    def test_anything_else_turns_a_flag_on(self, clean_env, value):
        clean_env.setenv("OUTSEND_ENFORCE_WARM_CAPACITY", value)
        assert SiteConfig.from_env().enforce_warm_capacity is True

    def test_the_two_guards_switch_off_independently(self, clean_env):
        clean_env.setenv("OUTSEND_ENFORCE_WEEKEND_PAUSE", "false")

        config = SiteConfig.from_env()

        assert config.enforce_work_hours is True
        assert config.enforce_weekend_pause is False

    def test_a_blank_variable_is_unset(self, clean_env):
        clean_env.setenv("OUTSEND_DAILY_CAP", "   ")
        assert SiteConfig.from_env().daily_cap == SiteConfig().daily_cap

    def test_a_signature_keeps_its_lines_and_a_blank_one_is_unset(self, clean_env):
        clean_env.setenv("OUTSEND_SIGNATURE", "Ada\nlinkedin.com/in/ada\n")
        assert SiteConfig.from_env().signature == "Ada\nlinkedin.com/in/ada"
        clean_env.setenv("OUTSEND_SIGNATURE", "")
        assert SiteConfig.from_env().signature is None

    def test_a_cap_that_is_not_a_number_is_refused(self, clean_env):
        clean_env.setenv("OUTSEND_DAILY_CAP", "lots")
        with pytest.raises(OutsendError, match="OUTSEND_DAILY_CAP"):
            SiteConfig.from_env()

    def test_an_unknown_transport_is_refused(self, clean_env):
        clean_env.setenv("OUTSEND_TRANSPORT", "carrier-pigeon")
        with pytest.raises(OutsendError, match="OUTSEND_TRANSPORT"):
            SiteConfig.from_env()


# ── Built in code ─────────────────────────────────────────────────


class TestBuiltInCode:
    def test_a_malformed_reply_to_is_refused(self):
        with pytest.raises(OutsendError, match="reply_to"):
            SiteConfig(reply_to="reply.example.com")

    def test_a_negative_cap_is_refused(self):
        with pytest.raises(OutsendError, match="daily_cap"):
            SiteConfig(daily_cap=-1)

    def test_an_empty_product_key_is_refused(self):
        """It would otherwise file one seller's contacts under a product with no name."""
        with pytest.raises(OutsendError, match="product_key"):
            SiteConfig(product_key=" ")

    def test_a_dict_of_fields_is_a_config(self):
        assert SiteConfig.of({"transport": "Resend", "daily_cap": 3}) == SiteConfig(
            transport="resend", daily_cap=3)

    def test_a_config_is_itself(self):
        config = SiteConfig(daily_cap=3)
        assert SiteConfig.of(config) is config

    def test_an_unknown_key_is_refused(self):
        """A misspelled field would otherwise run on its default without a word."""
        with pytest.raises(TypeError):
            SiteConfig.of({"daily_capp": 3})


# ── The config in force ───────────────────────────────────────────


@pytest.fixture
def no_process_default():
    """Each test starts, and leaves, with no config set for the process."""
    set_default(None)
    yield
    set_default(None)


@pytest.mark.usefixtures("no_process_default")
class TestInForce:
    def test_with_nothing_handed_in_it_is_the_environment(self, clean_env):
        clean_env.setenv("OUTSEND_DAILY_CAP", "9")
        assert current().daily_cap == 9

    def test_the_process_default_wins_over_the_environment(self, clean_env):
        clean_env.setenv("OUTSEND_DAILY_CAP", "9")
        set_default({"daily_cap": 4})
        assert current().daily_cap == 4

    def test_setup_makes_its_config_the_process_default(self, clean_env, db):
        openoutsend.setup(migrate=False, config=SiteConfig(daily_cap=6))
        assert current().daily_cap == 6

    def test_setup_without_a_config_keeps_the_one_in_force(self, clean_env, db):
        set_default(SiteConfig(daily_cap=6))
        openoutsend.setup(migrate=False)
        assert current().daily_cap == 6

    def test_a_block_wins_over_the_process_default(self, clean_env):
        set_default(SiteConfig(daily_cap=4))

        with configured({"daily_cap": 2}):
            assert current().daily_cap == 2

        assert current().daily_cap == 4

    def test_the_block_is_dropped_when_it_raises(self, clean_env):
        with pytest.raises(RuntimeError), configured(SiteConfig(daily_cap=4)):
            raise RuntimeError
        assert current().daily_cap == SiteConfig().daily_cap
