"""The footer's exit, in a language that is not English's.

Two properties have to hold, and getting one without the other is what makes this
worth its own file:

  * a reply that only **quotes the footer back** asks for nothing — reading it as an
    opt-out suppresses somebody who was answering yes, for good, and nothing in the
    store ever brings them back;
  * a reply that **names the word** asks to stop — missing it sends again to somebody
    who said no, which is the complaint the whole footer exists to avoid.

The built-in wording is English and stays the default. These tests pin what an
operator gets when they reword it: the sentence is theirs, the quoted word is not.
"""
import pytest

from openoutsend.emails.project import asks_to_stop
from openoutsend.emails.sender import OPT_OUT_LINE, OPT_OUT_WORD, opt_out_line, opt_out_word

WORD_ZH = "退订"
LINE_ZH = "不想了解的话，回复「退订」我就不再写信了。"


@pytest.fixture
def chinese(monkeypatch):
    """An install whose footer is Chinese, word and sentence both."""
    monkeypatch.setenv("OUTSEND_OPT_OUT_WORD", WORD_ZH)
    monkeypatch.setenv("OUTSEND_OPT_OUT_LINE", LINE_ZH)


class TestTheDefaultIsUntouched:
    """No configuration, no change: what every install sent before still goes out."""

    def test_the_word_is_still_stop(self, monkeypatch):
        monkeypatch.delenv("OUTSEND_OPT_OUT_WORD", raising=False)
        assert opt_out_word() == OPT_OUT_WORD == "stop"

    def test_the_line_is_still_the_built_in_one(self, monkeypatch):
        monkeypatch.delenv("OUTSEND_OPT_OUT_LINE", raising=False)
        assert opt_out_line() == OPT_OUT_LINE

    def test_the_configured_word_is_read_each_time_rather_than_at_import(self, monkeypatch):
        monkeypatch.setenv("OUTSEND_OPT_OUT_WORD", WORD_ZH)
        assert opt_out_word() == WORD_ZH
        monkeypatch.delenv("OUTSEND_OPT_OUT_WORD")
        assert opt_out_word() == OPT_OUT_WORD


class TestARewordedFooterIsStillHonoured:
    """The sentence is the operator's; the word it quotes is what the code reads."""

    def test_the_word_on_its_own_asks_to_stop(self, chinese):
        assert asks_to_stop(WORD_ZH)

    def test_the_word_inside_a_sentence_asks_to_stop(self, chinese):
        assert asks_to_stop("谢谢，不用了，退订吧")

    def test_the_word_needs_no_space_around_it(self, chinese):
        # ``\b`` cannot express this: in Chinese it matches nothing at all.
        assert asks_to_stop("请退订谢谢")

    def test_the_word_typed_back_with_our_quotes_asks_to_stop(self, chinese):
        assert asks_to_stop("「退订」")

    def test_the_english_word_still_asks_to_stop(self, chinese):
        # A lead who has read English footers elsewhere answers out of habit.
        assert asks_to_stop("stop")


class TestQuotingTheFooterBackAsksForNothing:
    """The failure this wording is guarded against: a yes read as a no."""

    def test_the_footer_quoted_back_under_a_header_block(self, chinese):
        assert not asks_to_stop(
            "好啊，方便的话加个微信。\n\n"
            "-----原始邮件-----\n"
            "你们现在做四轮定位用的是什么设备？\n\n"
            f"{LINE_ZH}"
        )

    def test_the_footer_wrapped_at_the_column_and_prefixed(self, chinese):
        wrapped = "不想了解的话，回复「退订」我就不再\n写信了。"
        quoted = "\n".join("> " + line for line in wrapped.split("\n"))
        assert not asks_to_stop(f"可以聊聊。\n\n{quoted}")

    def test_the_footer_with_ascii_quotes_substituted(self, chinese):
        # The client re-styles the marks; it does not get to change the word.
        assert not asks_to_stop('可以聊聊。\n\n不想了解的话，回复"退订"我就不再写信了。')

    def test_only_the_quoted_word_brought_back(self, chinese):
        assert not asks_to_stop("你说的这个「退订」是什么意思？")

    def test_a_reply_that_is_nothing_but_our_own_footer(self, chinese):
        # An echo, not an answer. Nobody typed it.
        assert not asks_to_stop(f"-----原始邮件-----\n{LINE_ZH}")


class TestAMiswordedFooterIsRefusedBeforeItSends:
    """A line that drops the quotes breaks the opt-out silently; ``check`` says so."""

    def test_a_line_that_does_not_quote_its_word_stops_the_run(self, monkeypatch):
        from openoutsend.errors import OutsendError
        from openoutsend.first_run import _check_opt_out

        monkeypatch.setenv("OUTSEND_OPT_OUT_WORD", WORD_ZH)
        monkeypatch.setenv("OUTSEND_OPT_OUT_LINE", "不想了解的话，回复退订我就不再写信了。")
        with pytest.raises(OutsendError, match="OUTSEND_OPT_OUT_LINE"):
            _check_opt_out()

    def test_a_line_that_quotes_it_passes(self, chinese):
        from openoutsend.first_run import _check_opt_out

        _check_opt_out()

    def test_the_built_in_line_passes(self, monkeypatch):
        from openoutsend.first_run import _check_opt_out

        monkeypatch.delenv("OUTSEND_OPT_OUT_WORD", raising=False)
        monkeypatch.delenv("OUTSEND_OPT_OUT_LINE", raising=False)
        _check_opt_out()
