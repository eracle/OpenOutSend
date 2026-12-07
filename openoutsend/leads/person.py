"""`DealPerson`: the lead a deal is with, as the deal's machine writes to them."""
from __future__ import annotations

from openoutsend.machines import Person


class DealPerson(Person):
    """Who a deal's emails go to: its lead, with what the lead's line was piped with."""

    @property
    def address(self) -> str:
        return self.entity.lead.email

    @property
    def timezone(self):
        """The lead's own clock, the operator's when nothing says where they are."""
        from openoutsend.core.sending_window import lead_timezone

        return lead_timezone(self.entity.lead)

    @property
    def unsubscribe_url(self) -> str:
        from openoutsend.emails.steps.send import unsubscribe_url

        return unsubscribe_url(self.entity)

    @property
    def profile(self) -> str:
        """The raw text the pipe carried."""
        return self.entity.lead.profile_text

    @property
    def variables(self) -> dict:
        """What a step may name, with no prompt line drawn."""
        from openoutsend.emails.steps.send import step_fields

        return step_fields(self.entity, None)

    @property
    def mailbox(self):
        return self.entity.mailbox

    @property
    def may_answer(self) -> bool:
        """Not in the parts of a pass that take no reply turn (``conversing.replies_held``)."""
        from openoutsend.leads.conversing import takes_replies

        return takes_replies()
