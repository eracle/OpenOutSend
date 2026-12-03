# tests/emails/test_parsing.py
"""**parsing.body_text** — the words a reader of a reply gets, whatever the client sent."""
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

from openoutsend.emails.parsing import body_text, html_to_text, parse

HTML_REPLY = (
    '<html><head><style>div { color: #111; }</style></head><body>'
    '<div style="box-sizing: border-box">Hey Eracle,</div>'
    "<div>Here&#39;s a much <b>wider</b> target description.</div>"
    "<ul><li>CTOs</li><li>Heads of Engineering</li></ul>"
    "<div>Best,<br>Tanishq</div></body></html>"
)


def _html_only(markup: str, subtype: str = "related") -> bytes:
    """A multipart message whose one text part is HTML, as some webmail clients send."""
    msg = MIMEMultipart(subtype)
    msg.attach(MIMEText(markup, "html", "utf-8"))
    return msg.as_bytes()


def _alternative(plain: str, markup: str) -> bytes:
    msg = MIMEMultipart("alternative")
    msg.attach(MIMEText(plain, "plain", "utf-8"))
    msg.attach(MIMEText(markup, "html", "utf-8"))
    return msg.as_bytes()


class TestBodyText:
    def test_an_html_only_reply_gives_its_words(self):
        assert body_text(parse(_html_only(HTML_REPLY))) == (
            "Hey Eracle,\n"
            "Here's a much wider target description.\n"
            "CTOs\n"
            "Heads of Engineering\n"
            "Best,\n"
            "Tanishq"
        )

    def test_a_single_part_html_message_gives_its_words_not_its_markup(self):
        raw = MIMEText("<p>Yes, <i>please</i>.</p>", "html", "utf-8").as_bytes()

        assert body_text(parse(raw)) == "Yes, please."

    def test_the_plain_part_is_preferred_when_both_are_sent(self):
        raw = _alternative("The plain words.", "<p>The <b>html</b> words.</p>")

        assert body_text(parse(raw)) == "The plain words."

    def test_quoted_history_is_stripped_from_an_html_reply(self):
        markup = (
            "<div>My answer.</div>"
            '<div class="gmail_quote">On Mon, Eracle wrote:<br>'
            "<blockquote>the opener</blockquote></div>"
        )

        assert body_text(parse(_html_only(markup, "alternative"))) == "My answer."

    def test_an_html_attachment_is_not_the_body(self):
        msg = MIMEMultipart("mixed")
        attached = MIMEText("<p>an invoice</p>", "html", "utf-8")
        attached.add_header("Content-Disposition", "attachment", filename="invoice.html")
        msg.attach(attached)

        assert body_text(parse(msg.as_bytes())) == ""


class TestHtmlToText:
    def test_script_and_style_are_not_text(self):
        markup = "<style>p{}</style><script>alert(1)</script><p>Shown</p>"

        assert html_to_text(markup) == "Shown"

    def test_broken_markup_still_gives_its_text(self):
        assert html_to_text("<div>unclosed <b>bold") == "unclosed bold"
