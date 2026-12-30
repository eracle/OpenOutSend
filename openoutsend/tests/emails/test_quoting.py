# tests/emails/test_quoting.py
"""**quoting.own_words** — a reply without the email it quotes, as each client quotes it."""
from email.mime.text import MIMEText

import pytest

from openoutsend.emails.parsing import body_text, parse
from openoutsend.emails.quoting import own_words

US = "eracle@example.com"

# What a client puts between their words and the email they answer.
ANNOUNCES = {
    "gmail": f"On Mon, Nov 30, 2026 at 5:24 PM Eracle <{US}> wrote:",
    "gmail, wrapped": f"On Mon, Nov 30, 2026 at 11:30\u202fAM Eracle from Example <\n{US}> wrote:",
    "gmail, the verb alone": f"On Wed, Dec 9, 2026, 9:22\u202fAM Eracle <{US}>\nwrote:",
    "wrapped after the date": f"On Wed, Dec 9, 2026 at 9:22 AM\nEracle <{US}> on 9 Dec 2026\nwrote:",
    "no address": "On Mon, Eracle wrote:",
    "german": f"<{US}> schrieb am Mo. 14. Dez. 2026 um 00:55:",
    "german, no colon": f"Am 11.12.26 um 08:22 schrieb {US}",
    "spanish": f"El vie, 27 nov 2026 a las 11:36, Eracle (<\n{US}>) escribió:",
    "portuguese": f"Em ter., 29 de dez. de 2026 às 10:07, <{US}> escreveu:",
    "polish": f"wt., 29 gru 2026 o 08:07 <{US}> napisał(a):",
    "russian": f"Вт, 15 дек. 2026\u202fг. в 14:27, <{US}>:",
    "turkish": f"<{US}> adresine sahip kullanıcı 25 Kas 2026 Çar, 14:46\ntarihinde şunu yazdı:",
    "hebrew": f"\u202bבתאריך יום ו׳, 25 בדצמ׳ 2026 ב-12:03 מאת <\u202a{US}\u202c\u200f>:\u202c",
    "chinese": f"Eracle<{US}> 在 2026年11月24日 周二 12:34 写道：",
    "outlook": f"From: {US} <{US}>\nSent: Thursday, December 3, 2026 6:23 pm\nTo: ann@corp.com\nSubject: Hi",
    "headers with no address": "From: Eracle\nDate: 2026-12-03 11:21\nTo: ann\nSubject: Hi",
    "spanish headers": f"De:  <{US}>\nPara:  <ann@corp.com>\nFecha: Martes, 22 Diciembre\nAsunto: Hi",
    "outlook's divider": "-----Original Message-----",
    "samsung": f"-------- Original message --------From: {US} Date: 12/13/26 3:59 PM To: ann@corp.com",
    "chinese divider": "------------------ 原始邮件 ------------------",
    "outlook's rule": "________________________________",
}


@pytest.mark.parametrize("announced", ANNOUNCES.values(), ids=ANNOUNCES)
@pytest.mark.parametrize("theirs", ["Yes, please.", "Hi,\n\nYes: at 10:30.\n\nAnn\nCorp Ltd"])
def test_their_words_end_where_the_quote_is_announced(theirs, announced):
    assert own_words(f"{theirs}\n\n{announced}\n\nHey, ten leads for you.\nReply here:") == theirs


def test_words_right_above_the_announcement_stay_theirs():
    assert own_words(f"Yes\n{ANNOUNCES['gmail, wrapped']}\n> Hi") == "Yes"


def test_marked_lines_to_the_end_are_a_quote_with_nothing_announcing_it():
    assert own_words("Yes\n\n> Hey\n>\n> ten leads") == "Yes"


def test_an_answer_below_the_quote_is_theirs():
    assert own_words(f"{ANNOUNCES['gmail']}\n> Which country?\n\nItaly.") == "Italy."


def test_a_quote_with_nothing_added_says_nothing():
    assert own_words(f"{ANNOUNCES['outlook']}\n\nWhich country?") == ""


@pytest.mark.parametrize("text", [
    "Write to bob@corp.com, he decides:\n- the budget\n- the date",
    "We met on 3 Dec 2026 at 10:30:\nthey said no.",
    "Phone: 123\nEmail: ann@corp.com\nWeb: corp.com\nCity: Rome",
    "From: Rome\nWe sell shoes to shops.",
    "> which country?\nItaly\n> what size?\nSmall",
    "Ann\n--\nCorp Ltd",
])
def test_words_that_only_look_like_a_quote_are_kept(text):
    assert own_words(text) == text


def test_html_sent_as_the_plain_part_is_read_as_html():
    raw = MIMEText(
        f"<p>Not now.</p><div>On Mon, Nov 30, 2026 at 5:24 PM &lt;{US}&gt; wrote:</div>"
        "<blockquote>Hi</blockquote>", "plain", "utf-8").as_bytes()

    assert body_text(parse(raw)) == "Not now."


def test_entities_in_the_plain_part_are_read():
    raw = MIMEText(f"Yes\n\nEracle<{US}&gt;&nbsp;在 2026年11月24日 12:34 写道：\n\nHi", "plain", "utf-8").as_bytes()

    assert body_text(parse(raw)) == "Yes"
