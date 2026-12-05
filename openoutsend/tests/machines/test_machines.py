"""A wait, a recheck and the reply turn, on machines that have no deal in them.

The entity is a request somebody sent in: a plain object with an id and an address,
kept in a dict. It is asked a question by email, and is moved by the turn that answers
what they write, by a quiet week, or by a session standing in for the model. A second
machine waits for a visitor to pay, and follows up while they don't.
"""
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from agentic_fsm import (
    FinalState, InitialState, Machine, MachineError, State, States, TransitionError, check,
)
from django.utils import timezone
from pydantic_ai.models.test import TestModel

from openoutsend.emails.models import Message, Thread
from openoutsend.errors import OutsendError
from openoutsend.leads.suppression import suppress_email
from openoutsend.machines import FollowUp, MailMachine, Recheck, Reply, Turn, Wait
from openoutsend.machines.machine import running
from openoutsend.tests.emails import maillog

pytestmark = pytest.mark.django_db

ASKER = "ann@acme.com"
HOW_TO_ANSWER = "They were asked which country they sell in. Accept once they name one."


def hold(request):
    return Request.held


def ask(request):
    running().send(request, "One question", "Which country do you sell in?", mailbox=request.box)
    return Request.asked


class Request(States):
    received = InitialState("Just arrived", handler=hold)
    held = State("Held a day before anything is asked", handler=Wait(rests=timedelta(days=1)))
    asking = State("Due its question", handler=ask)
    asked = State("Asked a question, waiting for the answer",
                  handler=Recheck(rests=timedelta(days=5), to="dropped"))
    accepted = FinalState("Their answer makes the request workable")
    dropped = FinalState("They declined, or never answered")


# fmt: off
REQUEST_EDGES = [
    (Request.received, Request.held),
    (Request.held,     Request.asking),
    (Request.asking,   Request.asked),
    (Request.asked,    Request.asked),
    (Request.asked,    Request.accepted),
    (Request.asked,    Request.dropped),
]
# fmt: on


@pytest.fixture
def box(operator):
    return maillog.mailbox("desk@corp.com")


@pytest.fixture
def table(box):
    return {"1": SimpleNamespace(pk=1, email=ASKER, box=box, paid=False)}


def mail_machine(states, edges, table, **options):
    return MailMachine(states, edges, load=table.__getitem__, address=lambda entity: entity.email, **options)


@pytest.fixture
def requests(table):
    return mail_machine(Request, REQUEST_EDGES, table, name="request", reply=answering())


def answering(**reply) -> Reply:
    """How the request machine answers: it may accept or drop them, from a state with the edge."""
    return Reply(**{"prompt": HOW_TO_ANSWER, "ends": ("accepted", "dropped"), **reply})


def turn(theirs, **fields) -> dict:
    """A reply turn as its move logs it: every field, and the message of theirs it is about."""
    return {"message": None, "stop": False, "answering": theirs.pk, **fields}


@pytest.fixture(autouse=True)
def nothing_leaves_the_machine():
    with patch("openoutsend.emails.sender._deliver") as deliver:
        yield deliver


def later(**gap):
    """The clock a wait is measured against, set ahead by *gap*."""
    return patch("openoutsend.machines.machine.now", return_value=timezone.now() + timedelta(**gap))


def backdate(machine, **gap):
    """Move the entity's newest log row back by *gap*: it has rested that long already."""
    from agentic_fsm.backends.django.models import LogEntry

    newest = LogEntry.objects.filter(machine=machine.name, entity="1").order_by("pk").last()
    newest.at -= timedelta(**gap)
    newest.save()


def asked(requests) -> Thread:
    """Request 1 resting in `asked`, its question sent; returns the thread."""
    requests.start(1)
    requests.fire(1)
    with later(days=1):
        requests.fire(1)
    requests.fire(1)
    return Thread.objects.get(machine="request", entity="1")


def they_wrote(thread, body="Italy, mostly.", **options) -> Message:
    return maillog.inbound(thread.mailbox, thread=thread, sender=ASKER, body=body, **options)


def model_saying(**fields):
    return patch("openoutsend.core.llm.get_llm_model", return_value=TestModel(custom_output_args=fields))


# ── A wait ──


def test_a_wait_says_not_now_until_it_runs_out(requests):
    requests.start(1)
    requests.fire(1)

    with later(hours=23):
        assert requests.fire(1) is None
        assert requests.due() == []
        assert requests.progress_all() == []
    with later(hours=25):
        assert requests.due() == ["1"]
        (move,) = requests.progress_all()

    assert (move.from_state, move.to_state, move.decided_by) == ("held", "asking", "code")


def test_a_wait_counts_from_the_move_that_brought_the_entity_there(requests):
    requests.start(1)
    backdate(requests, days=3)
    requests.fire(1)

    assert requests.entered_at(1) == requests.history(1)[-1].at
    assert requests.fire(1) is None


def test_a_wait_may_say_when_it_runs_out_from_the_entity(table):
    class Parcel(States):
        packed = InitialState("Packed", handler=lambda parcel: Parcel.stored)
        stored = State("Stored until its pickup date",
                       handler=Wait(rests=lambda parcel, entered_at: parcel.pickup_at))
        gone = FinalState("Picked up")

    parcels = mail_machine(Parcel, [(Parcel.packed, Parcel.stored), (Parcel.stored, Parcel.gone)], table)
    table["1"].pickup_at = timezone.now() + timedelta(days=2)
    parcels.start(1)
    parcels.fire(1)

    with later(days=1):
        assert parcels.fire(1) is None
    with later(days=2, minutes=1):
        assert parcels.fire(1).to_state == "gone"


def test_a_wait_runs_only_in_a_mail_machine(table):
    class Parcel(States):
        stored = InitialState("Stored a day", handler=Wait(rests=timedelta(days=1)))
        gone = FinalState("Picked up")

    parcels = Machine(Parcel, [(Parcel.stored, Parcel.gone)], load=table.__getitem__,
                      backend="agentic_fsm.backends.locmem")
    parcels.start(1)

    with pytest.raises(OutsendError, match="only as a handler of a MailMachine"):
        parcels.fire(1)


# ── Asking by email ──


def test_a_handler_opens_a_thread_kept_against_the_entity(requests, nothing_leaves_the_machine):
    thread = asked(requests)

    assert requests.state_of(1) is Request.asked
    (sent,) = thread.messages.all()
    assert (sent.to_address, sent.subject, sent.body_text) == (ASKER, "One question", "Which country do you sell in?")
    assert nothing_leaves_the_machine.called


def test_nobody_suppressed_is_written_to(requests, box):
    suppress_email(ASKER, reason="asked to stop")

    with pytest.raises(OutsendError, match="suppression list"):
        requests.send(requests.load("1"), "One question", "Which country?", mailbox=box)

    assert not Thread.objects.exists()


# ── The reply turn ──


def test_with_nothing_incoming_no_turn_is_taken(requests):
    asked(requests)

    assert requests.incoming(requests.load("1")) is None
    assert requests.fire(1) is None
    assert requests.due() == []


def test_a_bounce_or_an_out_of_office_is_not_incoming(requests):
    thread = asked(requests)
    they_wrote(thread, kind="auto_reply")
    they_wrote(thread, kind="bounce")

    assert requests.fire(1) is None


def test_the_model_answers_and_the_turn_is_a_move_from_the_state_to_itself(requests):
    thread = asked(requests)
    reply = they_wrote(thread)

    assert requests.due() == ["1"]
    with model_saying(to="asked", message="Thanks. Which regions of Italy?"):
        moves = requests.progress(1)

    (move,) = moves
    assert (move.from_state, move.to_state) == ("asked", "asked")
    assert move.decided_by == "llm:test:test"
    assert move.decision == turn(reply, to="asked", message="Thanks. Which regions of Italy?")
    answer = thread.messages.order_by("pk").last()
    assert answer.is_outbound and answer.body_text == "Thanks. Which regions of Italy?"
    assert (answer.to_address, answer.subject) == (ASKER, "Re: One question")
    assert answer.in_reply_to == reply.message_id
    assert answer.prompt == HOW_TO_ANSWER
    assert requests.incoming(requests.load("1")) is None


def test_an_answer_in_a_thread_they_opened_takes_their_subject_decoded(box):
    from openoutsend.machines import channel

    thread = Thread.objects.create(mailbox=box)
    reply = maillog.inbound(box, thread=thread, sender=ASKER, kind="unrelated")
    Message.objects.filter(pk=reply.pk).update(
        subject="=?UTF-8?Q?Re=3A_Nuestra_llamada=3A_=C2=BFbuscamos_otro_momento=3F?=")
    reply.refresh_from_db()

    answer = channel.answer(reply, "Nos vemos mañana.", unsubscribe_url="https://hub/u/1/")

    assert answer.subject == "Re: Nuestra llamada: ¿buscamos otro momento?"
    assert (answer.thread_id, answer.to_address, answer.in_reply_to) == (thread.pk, ASKER, reply.message_id)


def test_an_answer_in_a_thread_with_no_message_has_a_bare_re(box):
    from openoutsend.machines.channel import _reply_subject

    assert _reply_subject(Thread.objects.create(mailbox=box)) == "Re: "


def test_the_model_is_handed_the_thread_as_its_message_history_and_never_an_old_prompt(requests):
    from pydantic_ai.messages import ModelRequest, ModelResponse, ToolCallPart
    from pydantic_ai.models.function import AgentInfo, FunctionModel

    thread = asked(requests)
    thread.messages.filter(direction="out").update(prompt="Ask in Italian, and name the price.")
    they_wrote(thread)
    seen = []

    def model(messages, info: AgentInfo):
        seen.extend(messages)
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"to": "asked", "message": "Thanks."})])

    with patch("openoutsend.core.llm.get_llm_model", return_value=FunctionModel(model)):
        requests.progress(1)

    ours = [message for message in seen if isinstance(message, ModelResponse)]
    theirs = [part.content for message in seen if isinstance(message, ModelRequest)
              for part in message.parts if part.part_kind == "user-prompt"]
    assert "Which country do you sell in?" in ours[0].parts[0].content
    assert theirs[-2].endswith("\nItaly, mostly.")
    assert theirs[-1].endswith(HOW_TO_ANSWER)
    assert "price" not in repr(seen)


def instructions_given_to_the_model(machine) -> str:
    """The instructions the model is called with when *machine* takes entity 1's turn."""
    from pydantic_ai.messages import ModelResponse, ToolCallPart
    from pydantic_ai.models.function import AgentInfo, FunctionModel

    given = []

    def model(messages, info: AgentInfo):
        given.append(info.instructions)
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"to": "asked", "message": "Thanks."})])

    with patch("openoutsend.core.llm.get_llm_model", return_value=FunctionModel(model)), \
            patch("openoutsend.emails.facts.bring_up_to_date"):
        machine.progress(1)
    (instructions,) = given
    return instructions


def test_the_model_writes_inside_the_frame_then_reads_its_move(requests):
    """Any machine's turn gets the library's frame, the facts about them in it, ahead of
    what the turn may decide."""
    from openoutsend.emails.models import Fact

    thread = asked(requests)
    told = they_wrote(thread)
    Fact.objects.create(contact=told.contact, text="They sell in Italy.", learned_at=timezone.now())

    instructions = instructions_given_to_the_model(requests)

    assert instructions.startswith("You are ")
    assert "- They sell in Italy." in instructions
    assert "You follow the Mom Test method." in instructions
    assert "You have sent 0 email(s) in a row without a reply." in instructions
    assert instructions.index("## How to Write") < instructions.index("set `to` to `asked`")


def test_a_machine_adds_its_own_variables_and_block_to_the_frame(table):
    """Read from the entity at each render, never stored: they are not facts about the person."""
    from openoutsend.emails.models import Fact

    own = ('{% extends "frame.j2" %}\n'
           "{% block machine %}\n"
           "\n"
           "## Their Request\n"
           "They asked about {{ country }}.\n"
           "{% endblock %}\n")
    requests = mail_machine(Request, REQUEST_EDGES, table, name="request", reply=answering(),
                            variables=lambda request: {"country": request.country}, frame=own)
    table["1"].country = "Italy"
    they_wrote(asked(requests))

    assert "## Their Request\nThey asked about Italy.\n\n## Where the Conversation Stands" in requests.brief(1).prompt
    table["1"].country = "Spain"
    assert "They asked about Spain." in instructions_given_to_the_model(requests)
    assert not Fact.objects.exists()


def test_the_model_reads_the_whole_thread_and_the_conversations_prompt(requests):
    thread = asked(requests)
    they_wrote(thread, body="Italy, mostly.")

    brief = requests.brief(1)

    assert brief.prompt.startswith("You are ")
    assert "## What They Have Told Us" in brief.prompt
    assert "Which country do you sell in?" in brief.prompt
    assert "THEY WROTE:\n[" in brief.prompt and "]\nItaly, mostly." in brief.prompt
    assert brief.prompt.endswith(HOW_TO_ANSWER)
    assert "set `to` to `asked`" in brief.instructions[0]
    assert [value for value, _ in brief.choices] == ["asked", "accepted", "dropped"]


def test_the_facts_about_them_are_brought_up_to_date_before_the_model_answers(requests):
    thread = asked(requests)
    they_wrote(thread)
    happened = []

    def model(messages, info):
        from pydantic_ai.messages import ModelResponse, ToolCallPart

        happened.append("answered")
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"to": "asked", "message": "Thanks."})])

    from pydantic_ai.models.function import FunctionModel

    with patch("openoutsend.core.llm.get_llm_model", return_value=FunctionModel(model)), patch(
            "openoutsend.emails.facts.bring_up_to_date",
            side_effect=lambda address: happened.append(f"facts about {address}")):
        requests.progress(1)

    assert happened == [f"facts about {ASKER}", "answered"]


def test_a_session_reading_a_brief_calls_no_model_for_the_facts(requests):
    thread = asked(requests)
    they_wrote(thread)

    with patch("openoutsend.emails.facts.bring_up_to_date") as facts:
        requests.brief(1)

    facts.assert_not_called()


def test_a_turn_reads_what_passed_with_them_in_another_machines_thread(requests, box):
    """What they said to a one-off or another sequence is read by the machine answering now."""
    elsewhere = Thread.objects.create(mailbox=box, machine="deal-announcement", entity="9")
    maillog.outbound(box, thread=elsewhere, to=ASKER, body="We now ship to Spain.",
                     sent_at=timezone.now() - timedelta(days=30))
    they_wrote(elsewhere, body="Not now, try in March.", sent_at=timezone.now() - timedelta(days=29))
    maillog.outbound(box, thread=elsewhere, to=ASKER, body="March it is.",
                     sent_at=timezone.now() - timedelta(days=28))
    thread = asked(requests)
    they_wrote(thread, body="Italy, mostly.")

    brief = requests.brief(1)

    assert brief.prompt.index("Not now, try in March.") < brief.prompt.index("Italy, mostly.")
    assert "We now ship to Spain." in brief.prompt


def test_a_reply_naming_no_id_we_hold_reaches_the_machine_waiting_on_them(requests, box):
    """The provider put its own Message-ID on our send, and their client kept only that."""
    from openoutsend.emails import parsing
    from openoutsend.emails.classify import classify
    from openoutsend.emails.sync import record
    from openoutsend.tests.emails.fake_imap import message

    asked(requests)
    _, raw = message(7, to=box.from_address, sender=ASKER, body="Italy, mostly.",
                     in_reply_to="<0100019a-ses@email.amazonses.com>")
    parsed = parsing.parse(raw)
    reply = record(box, parsed, parsing.message_id_of(parsed, raw), raw, folder="resend")
    classify(reply)
    # The fixture's `Date` header is older than the question it answers.
    Message.objects.filter(pk=reply.pk).update(sent_at=timezone.now())

    assert requests.incoming(requests.load("1")) == reply


def test_a_message_in_another_machines_thread_is_not_this_ones_to_answer(requests, box):
    thread = asked(requests)
    elsewhere = Thread.objects.create(mailbox=box, machine="deal-announcement", entity="9")
    maillog.outbound(box, thread=elsewhere, to=ASKER, body="We now ship to Spain.")
    they_wrote(elsewhere, body="Good to know.")

    assert requests.incoming(requests.load("1")) is None
    assert thread.messages.count() == 1


def test_the_model_leaves_by_one_of_the_states_edges_and_sends_nothing(requests):
    thread = asked(requests)
    they_wrote(thread)

    with model_saying(to="accepted"):
        (move,) = requests.progress(1)

    assert move.to_state == "accepted"
    assert thread.messages.filter(direction="out").count() == 1


def test_a_session_takes_the_turn_and_its_message_is_sent(requests):
    thread = asked(requests)
    they_wrote(thread)

    move = requests.fire(1, answer={"to": "asked", "message": "Which regions?"})

    assert (move.to_state, move.decided_by) == ("asked", "agent")
    assert thread.messages.order_by("pk").last().body_text == "Which regions?"


def test_a_session_has_no_turn_to_take_while_nothing_is_incoming(requests):
    asked(requests)

    with pytest.raises(TransitionError, match="not now"):
        requests.fire(1, answer={"to": "accepted"})

    assert requests.state_of(1) is Request.asked


def test_staying_with_nothing_to_send_is_refused(requests):
    thread = asked(requests)
    they_wrote(thread)

    with pytest.raises(TransitionError, match="message is required"):
        requests.fire(1, answer={"to": "asked"})

    assert len(requests.history(1)) == 4


def test_a_send_that_raises_writes_no_move(requests, nothing_leaves_the_machine):
    thread = asked(requests)
    they_wrote(thread)
    nothing_leaves_the_machine.side_effect = OSError("connection reset")

    with pytest.raises(Exception, match="connection reset"):
        requests.fire(1, answer={"to": "asked", "message": "Which regions?"})

    assert requests.state_of(1) is Request.asked
    assert len(requests.history(1)) == 4


# ── Silence ──


def test_a_quiet_entity_leaves_by_time_counted_from_its_last_turn(requests):
    thread = asked(requests)
    backdate(requests, days=4)
    they_wrote(thread)
    requests.fire(1, answer={"to": "asked", "message": "Which regions?"})

    with later(days=4):
        assert requests.fire(1) is None
    with later(days=5, minutes=1):
        move = requests.fire(1)

    assert (move.to_state, move.decided_by) == ("dropped", "code")


def test_nobody_owed_an_answer_is_closed_for_silence(requests):
    thread = asked(requests)
    they_wrote(thread)

    with later(days=30), model_saying(to="asked", message="Sorry for the wait. Which regions?"):
        assert requests.fire(1).to_state == "asked"


def test_somebody_suppressed_is_owed_none_and_leaves_by_time(requests):
    thread = asked(requests)
    they_wrote(thread, body="stop")
    suppress_email(ASKER, reason="asked to stop")

    assert requests.fire(1) is None
    with later(days=6):
        assert requests.fire(1).to_state == "dropped"


# ── A recheck that waits for an action and follows up ──


ABOUT_THE_QUOTE = "They were sent a quote. Answer what they ask."

nudging = Recheck(
    prompt="They were sent a quote and have not paid.",
    follow_ups=[FollowUp(timedelta(days=1), "Did the quote reach you?"), timedelta(days=4)],
    rests=timedelta(days=5),
    to="quiet",
)


def quote(visitor):
    running().send(visitor, "Your quote", "It is attached.", mailbox=visitor.box)
    return Visitor.quoted


@check
def quoted(visitor):
    if visitor.paid:
        return Visitor.ordered
    return nudging


class Visitor(States):
    new = InitialState("Asked for a quote", handler=quote)
    quoted = State("Sent a quote; we wait for the payment", handler=quoted)
    ordered = FinalState("Paid; set only when a payment arrived")
    handed = FinalState("Passed to a person")
    quiet = FinalState("Never paid, never answered")


# fmt: off
VISITOR_EDGES = [
    (Visitor.new,    Visitor.quoted),
    (Visitor.quoted, Visitor.quoted),
    (Visitor.quoted, Visitor.ordered),
    (Visitor.quoted, Visitor.handed),
    (Visitor.quoted, Visitor.quiet),
]
# fmt: on


@pytest.fixture
def visitors(table):
    machine = mail_machine(Visitor, VISITOR_EDGES, table, name="visitor",
                           reply=Reply(prompt=ABOUT_THE_QUOTE, ends=("handed",)))
    machine.start(1)
    machine.fire(1)
    return machine


def followed_up_once(visitors):
    backdate(visitors, days=1, minutes=1)
    return visitors.fire(1)


def test_a_fact_moves_the_entity_before_the_conversation_is_asked(visitors, table):
    table["1"].paid = True

    move = visitors.fire(1)

    assert (move.to_state, move.decided_by, move.decision) == ("ordered", "code", None)


def test_a_written_follow_up_is_sent_when_due_and_logged_as_one_move(visitors):
    with later(hours=23):
        assert visitors.fire(1) is None
        assert visitors.due() == []
    with later(days=1, minutes=1):
        assert visitors.due() == ["1"]
        (move,) = visitors.progress(1)

    assert (move.from_state, move.to_state, move.decided_by) == ("quoted", "quoted", "code")
    assert move.decision == {"to": "quoted", "message": "Did the quote reach you?", "follow_up": 1}
    opener, sent = Thread.objects.get(machine="visitor", entity="1").messages.order_by("pk")
    assert (sent.to_address, sent.subject, sent.body_text) == (ASKER, "Re: Your quote", "Did the quote reach you?")
    assert sent.in_reply_to == opener.message_id


def test_the_next_follow_up_counts_from_the_last_and_the_model_writes_it(visitors):
    followed_up_once(visitors)

    with later(days=3):
        assert visitors.fire(1) is None
    with later(days=4, minutes=1), model_saying(to="quoted", message="Shall I hold the price?"):
        move = visitors.fire(1)

    assert (move.to_state, move.decided_by) == ("quoted", "llm:test:test")
    assert move.decision == {"to": "quoted", "message": "Shall I hold the price?", "follow_up": 2}
    assert Message.objects.filter(direction="out").order_by("pk").last().body_text == "Shall I hold the price?"


def test_a_session_writes_the_models_follow_up_and_is_offered_only_the_state(visitors):
    followed_up_once(visitors)

    with later(days=4, minutes=1):
        brief = visitors.brief(1)
        move = visitors.fire(1, answer={"to": "quoted", "message": "Shall I hold the price?"})

    assert [value for value, _ in brief.choices] == ["quoted"]
    assert "Write follow-up 2 of 2." in brief.prompt
    assert (move.decided_by, move.decision["follow_up"]) == ("agent", 2)


def test_a_reply_is_answered_and_delays_the_next_follow_up_without_using_one_up(visitors):
    thread = Thread.objects.get(machine="visitor", entity="1")
    backdate(visitors, days=2)
    question = they_wrote(thread, body="Is delivery included?")

    answer = visitors.fire(1, answer={"to": "quoted", "message": "It is."})
    with later(hours=23):
        assert visitors.fire(1) is None
    with later(days=1, minutes=1):
        follow_up = visitors.fire(1)

    assert answer.decision == turn(question, to="quoted", message="It is.")
    assert follow_up.decision["follow_up"] == 1


def test_the_model_may_hand_the_entity_on_when_it_answers(visitors):
    they_wrote(Thread.objects.get(machine="visitor", entity="1"), body="Can we talk?")

    with model_saying(to="handed"):
        move = visitors.fire(1)

    assert move.to_state == "handed"


def test_a_reply_is_answered_before_the_states_own_facts_are_read(visitors, table):
    they_wrote(Thread.objects.get(machine="visitor", entity="1"), body="Paid just now. Is delivery included?")
    table["1"].paid = True

    moves = [visitors.fire(1, answer={"to": "quoted", "message": "It is."}), visitors.fire(1)]

    assert [(move.to_state, move.decided_by) for move in moves] == [("quoted", "agent"), ("ordered", "code")]


def test_silence_after_the_last_follow_up_lets_the_entity_go(visitors):
    followed_up_once(visitors)
    backdate(visitors, days=4, minutes=1)
    visitors.fire(1, answer={"to": "quoted", "message": "Shall I hold the price?"})

    with later(days=4):
        assert visitors.fire(1) is None
    with later(days=5, minutes=1):
        move = visitors.fire(1)

    assert (move.to_state, move.decided_by) == ("quiet", "code")
    assert [m.to_state for m in visitors.history(1)] == ["new", "quoted", "quoted", "quoted", "quiet"]


def test_a_fact_still_moves_the_entity_between_follow_ups(visitors, table):
    followed_up_once(visitors)
    table["1"].paid = True

    assert visitors.fire(1).to_state == "ordered"


def test_nobody_suppressed_is_followed_up(visitors):
    suppress_email(ASKER, reason="asked to stop")

    with later(days=2):
        assert visitors.fire(1) is None
    with later(days=5, minutes=1):
        assert visitors.fire(1).to_state == "quiet"

    assert Message.objects.filter(direction="out").count() == 1


def test_a_follow_up_needs_a_thread_to_go_in(table):
    class Guest(States):
        waiting = InitialState("Waiting", handler=Recheck(
            prompt="Answer them.", follow_ups=[FollowUp(timedelta(days=1), "Hello?")], rests=timedelta(days=5)))
        gone = FinalState("Gone")

    guests = mail_machine(Guest, [(Guest.waiting, Guest.waiting), (Guest.waiting, Guest.gone)], table)
    guests.start(1)

    with later(days=2), pytest.raises(OutsendError, match="no thread to follow up in"):
        guests.fire(1)

    assert len(guests.history(1)) == 1


def test_the_first_follow_up_opens_the_thread_when_given_a_subject_and_a_box(table, box):
    class Guest(States):
        waiting = InitialState("Waiting", handler=Recheck(
            prompt="Answer them.", follow_ups=[FollowUp(timedelta(days=1), "Hello?"), timedelta(days=2)],
            rests=timedelta(days=5), subject="Your visit", mailbox=lambda guest: guest.box))
        gone = FinalState("Gone")

    guests = mail_machine(Guest, [(Guest.waiting, Guest.waiting), (Guest.waiting, Guest.gone)], table, name="guest")
    guests.start(1)

    with later(days=1, minutes=1):
        guests.fire(1)
    with later(days=3, minutes=2), model_saying(to="waiting", message="Still there?"):
        guests.fire(1)

    opener, second = Thread.objects.get(machine="guest", entity="1").messages.order_by("pk")
    assert (opener.to_address, opener.subject, opener.thread.mailbox) == (ASKER, "Your visit", box)
    assert (second.subject, second.in_reply_to) == ("Re: Your visit", opener.message_id)


def test_a_follow_up_in_a_thread_only_they_wrote_in_goes_under_its_own_subject(table, box):
    class Guest(States):
        waiting = InitialState("Waiting", handler=Recheck(
            prompt="Answer them.", follow_ups=[FollowUp(timedelta(days=1), "Hello?")],
            rests=timedelta(days=5), subject="Your visit", mailbox=lambda guest: guest.box))
        gone = FinalState("Gone")

    guests = mail_machine(Guest, [(Guest.waiting, Guest.waiting), (Guest.waiting, Guest.gone)], table, name="guest")
    guests.start(1)
    thread = Thread.objects.create(mailbox=box, machine="guest", entity="1")
    theirs = maillog.inbound(box, thread=thread, sender=ASKER, kind="unrelated")
    Message.objects.filter(pk=theirs.pk).update(subject="Re: ZMKD-SHDH is your sign-in code")

    with later(days=1, minutes=1):
        guests.fire(1)

    sent = thread.messages.exclude(pk=theirs.pk).get()
    assert (sent.subject, sent.in_reply_to) == ("Your visit", theirs.message_id)


def test_a_subject_and_a_box_to_open_a_thread_go_together():
    with pytest.raises(TypeError, match="subject= and mailbox= go together"):
        Recheck(prompt="Answer them.", rests=timedelta(days=5), subject="Your visit")


# ── The thread finds its entity ──


def test_a_merge_keeps_the_entity_the_thread_belongs_to(box):
    from openoutsend.emails import threads

    stray = maillog.inbound(box, thread=Thread.objects.create(mailbox=box), message_id="first@acme.com")
    ours = Thread.objects.create(mailbox=box, machine="request", entity="1")
    question = maillog.outbound(box, thread=ours, message_id="question@corp.com")
    question.in_reply_to = "first@acme.com"
    question.save()

    kept = threads.assign(question)

    assert kept.pk == stray.thread_id
    assert (kept.machine, kept.entity) == ("request", "1")


# ── Declaring ──


def talk(table, edges=(("talking", "talking"), ("talking", "done"), ("talking", "dropped")), **conversation):
    """A machine whose one state holds a conversation, with *edges* given by name."""

    class Talk(States):
        talking = InitialState("Talking", handler=Recheck(
            prompt="Answer them.", rests=timedelta(days=5), **conversation))
        done = FinalState("Done")
        dropped = FinalState("Dropped")

    return mail_machine(Talk, [(Talk[source], Talk[target]) for source, target in edges], table)


def test_a_conversation_needs_an_edge_back_to_itself(table):
    with pytest.raises(MachineError, match="talking holds a Recheck but has no edge back to itself"):
        talk(table, edges=[("talking", "done"), ("talking", "dropped")], to="dropped")


def test_a_wait_with_several_ways_out_says_which(table):
    with pytest.raises(MachineError, match="say where its wait runs out with to="):
        talk(table)
    with pytest.raises(MachineError, match="no edge to 'gone'"):
        talk(table, to="gone")

    assert talk(table, to="dropped").states.talking.handler.to == "dropped"


@pytest.mark.parametrize("rests", [5, "a week", None])
def test_a_wait_needs_a_length(rests):
    with pytest.raises(TypeError, match="rests= must be"):
        Wait(rests=rests)


def test_a_reply_needs_a_prompt_and_a_recheck_one_only_for_a_follow_up_the_model_writes():
    with pytest.raises(TypeError, match="prompt= must be"):
        Reply(prompt="  ")
    with pytest.raises(TypeError, match="prompt= must be"):
        Recheck(prompt="  ", rests=timedelta(days=1))
    with pytest.raises(TypeError, match="prompt= is needed"):
        Recheck(rests=timedelta(days=1), follow_ups=[timedelta(days=1)])

    assert Recheck(rests=timedelta(days=1), follow_ups=[FollowUp(timedelta(days=1), "Hello?")]).prompt is None


def test_what_a_wait_or_a_reply_runs_must_be_a_function():
    with pytest.raises(TypeError, match="then= must be a function"):
        Wait(rests=timedelta(days=1), then="close it")
    with pytest.raises(TypeError, match="effect= must be a function"):
        Reply(prompt="Answer them.", effect="record it")
    with pytest.raises(TypeError, match="when= must be a function"):
        Reply(prompt="Answer them.", when="always")
    with pytest.raises(TypeError, match="schema= must be a subclass of Turn"):
        Reply(prompt="Answer them.", schema=dict)


def test_a_reply_names_only_the_machines_states(table):
    with pytest.raises(MachineError, match="reply= names 'gone', which is not a state of Request"):
        mail_machine(Request, REQUEST_EDGES, table, reply=answering(ends=("gone",)))
    with pytest.raises(MachineError, match="reply= names 'nowhere'"):
        mail_machine(Request, REQUEST_EDGES, table, reply=answering(leaves=("nowhere",)))


def test_a_follow_up_needs_a_gap_and_real_text():
    with pytest.raises(TypeError, match="after= must be"):
        FollowUp("tomorrow")
    with pytest.raises(TypeError, match="text= must be"):
        FollowUp(timedelta(days=1), "  ")


# ── A wait that records having waited in vain ──


def shelving(table, **wait):
    """A machine whose one wait is its initial state: a parcel shelved a day, then gone."""

    class Parcel(States):
        shelved = InitialState("Shelved a day", handler=Wait(rests=timedelta(days=1), **wait))
        gone = FinalState("Gone")

    return mail_machine(Parcel, [(Parcel.shelved, Parcel.gone)], table, name="parcel")


def test_a_wait_may_be_the_initial_states_handler(table):
    parcels = shelving(table)

    move = parcels.start(1)

    assert (move.to_state, parcels.state_of(1)) == ("shelved", parcels.states.shelved)
    with later(hours=23):
        assert parcels.fire(1) is None
    with later(hours=25):
        assert parcels.fire(1).to_state == "gone"


def test_then_runs_with_the_move_when_the_wait_runs_out_and_not_before(table):
    forgotten = []
    parcels = shelving(table, then=forgotten.append)
    parcels.start(1)

    with later(hours=23):
        assert parcels.fire(1) is None
        assert parcels.due() == []
        assert parcels.progress_all() == []
    assert forgotten == []

    with later(hours=25):
        assert parcels.due() == ["1"]
        assert forgotten == []
        move = parcels.fire(1)

    assert forgotten == [table["1"]]
    assert (move.to_state, move.decided_by) == ("gone", "code")


def test_a_then_that_raises_writes_no_move(table):
    def fail(parcel):
        raise OSError("disk full")

    parcels = shelving(table, then=fail)
    parcels.start(1)

    with later(hours=25), pytest.raises(OSError, match="disk full"):
        parcels.fire(1)

    assert parcels.state_of(1) is parcels.states.shelved
    assert len(parcels.history(1)) == 1


# ── A turn that says more, and does more ──


class Verdict(Turn):
    country: str


def talking(table, **reply):
    """A machine that asks one question and answers what comes back; returns it."""

    def ask(request):
        running().send(request, "One question", "Which country do you sell in?", mailbox=request.box)
        return Talk.talking

    class Talk(States):
        new = InitialState("New", handler=ask)
        talking = State("Asked, waiting for the answer", handler=Recheck(rests=timedelta(days=5), to="dropped"))
        accepted = FinalState("Their answer makes the request workable")
        dropped = FinalState("They declined, or never answered")

    # fmt: off
    edges = [
        (Talk.new,     Talk.talking),
        (Talk.talking, Talk.accepted),
        (Talk.talking, Talk.dropped),
    ]
    # fmt: on
    machine = mail_machine(Talk, edges, table, name="talk", reply=answering(**reply))
    machine.start(1)
    machine.fire(1)
    return machine


def test_a_turns_own_field_is_logged_with_its_move(table):
    talks = talking(table, schema=Verdict)
    reply = they_wrote(Thread.objects.get(machine="talk", entity="1"))

    with model_saying(to="accepted", country="Italy"):
        (move,) = talks.progress(1)

    assert move.to_state == "accepted"
    assert move.decision == turn(reply, to="accepted", country="Italy")


def test_a_turns_own_field_is_validated(table):
    talks = talking(table, schema=Verdict)
    they_wrote(Thread.objects.get(machine="talk", entity="1"))

    with pytest.raises(TransitionError, match="country"):
        talks.fire(1, answer={"to": "accepted"})
    with pytest.raises(TransitionError, match="message is required"):
        talks.fire(1, answer={"to": "talking", "country": "Italy"})

    assert talks.state_of(1) is talks.states.talking
    assert "country" in talks.brief(1).schema["required"]


def test_a_sessions_turn_carries_the_field_too(table):
    talks = talking(table, schema=Verdict)
    reply = they_wrote(Thread.objects.get(machine="talk", entity="1"))

    move = talks.fire(1, answer={"to": "talking", "message": "Only Italy?", "country": "Italy"})

    assert move.decision == turn(reply, to="talking", message="Only Italy?", country="Italy")
    assert move.decided_by == "agent"


def test_the_effect_runs_for_a_turn_that_stays_after_its_message_is_sent(table):
    seen = []

    def record(request, decision):
        sent = Message.objects.filter(direction="out").order_by("pk").last()
        seen.append((request, decision.to.value, decision.message, sent.body_text))

    talks = talking(table, effect=record)
    they_wrote(Thread.objects.get(machine="talk", entity="1"))

    with model_saying(to="talking", message="Which regions?"):
        (move,) = talks.progress(1)

    assert seen == [(table["1"], "talking", "Which regions?", "Which regions?")]
    assert (move.from_state, move.to_state) == ("talking", "talking")


def test_the_effect_runs_for_a_turn_that_leaves_and_nothing_is_sent(table):
    seen = []
    talks = talking(table, schema=Verdict,
                    effect=lambda request, decision: seen.append((request, decision.to.value, decision.country)))
    thread = Thread.objects.get(machine="talk", entity="1")
    they_wrote(thread)

    move = talks.fire(1, answer={"to": "accepted", "country": "Italy"})

    assert seen == [(table["1"], "accepted", "Italy")]
    assert move.to_state == "accepted"
    assert thread.messages.filter(direction="out").count() == 1


def test_an_effect_that_raises_writes_no_move(table):
    def fail(request, decision):
        raise OSError("disk full")

    talks = talking(table, effect=fail)
    they_wrote(Thread.objects.get(machine="talk", entity="1"))

    with pytest.raises(OSError, match="disk full"):
        talks.fire(1, answer={"to": "accepted"})

    assert talks.state_of(1) is talks.states.talking
    assert len(talks.history(1)) == 2


def test_no_effect_runs_while_nothing_is_incoming(table):
    seen = []
    talks = talking(table, effect=lambda request, decision: seen.append(decision))

    assert talks.fire(1) is None
    assert seen == []


# ── A reply in every state ──


def written_to(machine, box, *, body="Italy, mostly.") -> Message:
    """Entity 1 of *machine*, written to in a thread kept against it, and their answer."""
    thread = Thread.objects.create(mailbox=box, machine=machine.name, entity="1")
    maillog.outbound(box, thread=thread, to=ASKER, body="Which country do you sell in?",
                     sent_at=timezone.now() - timedelta(hours=2))
    return they_wrote(thread, body=body)


def test_every_state_that_takes_a_turn_has_an_edge_to_itself(requests):
    edges = requests.graph().edges

    assert [source for source, target in edges if source == target] == ["asked", "received", "held", "asking"]
    assert {state.value: state.handler for state in requests.graph().states}["held"] == "reply, then Wait"


def test_a_reply_is_answered_in_a_wait_and_the_wait_counts_again_from_the_answer(requests, box):
    requests.start(1)
    requests.fire(1)
    backdate(requests, hours=23)
    written_to(requests, box)

    answer = requests.fire(1, answer={"to": "held", "message": "Which regions?"})

    assert (answer.from_state, answer.to_state) == ("held", "held")
    assert Message.objects.filter(direction="out").order_by("pk").last().body_text == "Which regions?"
    with later(hours=23):
        assert requests.fire(1) is None
    with later(hours=25):
        assert requests.fire(1).to_state == "asking"


def test_a_reply_is_answered_in_a_state_whose_handler_sends_before_it_does(requests, box):
    requests.start(1)
    requests.fire(1)
    with later(days=1):
        requests.fire(1)
    written_to(requests, box)

    answer = requests.fire(1, answer={"to": "asking", "message": "Which regions?"})
    question = requests.fire(1)

    assert (answer.from_state, answer.to_state) == ("asking", "asking")
    assert (question.from_state, question.to_state) == ("asking", "asked")


def test_a_turn_is_offered_only_the_ends_its_state_has_an_edge_to(requests, box):
    requests.start(1)
    requests.fire(1)
    written_to(requests, box)

    brief = requests.brief(1)

    assert [value for value, _ in brief.choices] == ["held"]
    assert "To end it" not in brief.instructions[0]
    with pytest.raises(TransitionError, match="doesn't validate"):
        requests.fire(1, answer={"to": "dropped"})


def test_a_state_the_reply_leaves_takes_no_turn(table, box):
    requests = mail_machine(Request, REQUEST_EDGES, table, name="request", reply=answering(leaves=("held",)))
    requests.start(1)
    requests.fire(1)
    written_to(requests, box)

    assert ("held", "held") not in requests.graph().edges
    assert requests.fire(1) is None
    with pytest.raises(TransitionError, match="not now"):
        requests.brief(1)


def test_a_message_a_states_own_handler_read_is_never_the_models(table, box):
    from agentic_fsm import Decision

    class ReadIt(Decision):
        to: States
        read: list[int]

    def read_it(entity):
        theirs = running().incoming(entity)
        return ReadIt(to=Intake.open, read=[theirs.pk]) if theirs else None

    class Intake(States):
        reading = InitialState("Its own handler reads what they write", handler=read_it)
        open = State("Read, and resting", handler=Wait(rests=timedelta(days=5)))
        closed = FinalState("Done")

    intake = mail_machine(Intake, [(Intake.reading, Intake.open), (Intake.open, Intake.closed)], table,
                          name="intake", reply=Reply(prompt=HOW_TO_ANSWER, leaves=("reading",)))
    intake.start(1)
    theirs = written_to(intake, box)
    intake.fire(1)

    assert intake.state_of(1) is Intake.open
    assert intake.incoming(intake.load("1")) is None
    assert intake.fire(1) is None

    newer = they_wrote(theirs.thread, body="And Spain.", sent_at=timezone.now())
    assert intake.incoming(intake.load("1")) == newer


def test_a_turn_is_taken_only_when_the_reply_says_it_may(table, box):
    may = []
    requests = mail_machine(Request, REQUEST_EDGES, table, name="request",
                            reply=answering(when=lambda request: bool(may)))
    thread = asked(requests)
    they_wrote(thread)

    assert requests.fire(1) is None
    may.append(True)
    assert requests.fire(1, answer={"to": "asked", "message": "Which regions?"}).to_state == "asked"


def test_a_machine_with_no_reply_answers_nobody_and_holds_what_it_would_send(table):
    visitors = mail_machine(Visitor, VISITOR_EDGES, table, name="visitor")
    visitors.start(1)
    visitors.fire(1)
    they_wrote(Thread.objects.get(machine="visitor", entity="1"))

    with later(days=30):
        assert visitors.fire(1) is None
        assert visitors.due() == []

    assert Message.objects.filter(direction="out").count() == 1


# ── Stop ──


def test_a_turn_that_says_stop_suppresses_the_address_and_sends_nothing(requests):
    from openoutsend.leads.suppression import is_suppressed

    thread = asked(requests)
    reply = they_wrote(thread, body="Leave me alone.")

    with model_saying(to="asked", stop=True):
        (move,) = requests.progress(1)

    assert (move.from_state, move.to_state) == ("asked", "asked")
    assert move.decision == turn(reply, to="asked", stop=True)
    assert is_suppressed(ASKER)
    assert thread.messages.filter(direction="out").count() == 1
    assert requests.incoming(requests.load("1")) is None
    with later(days=6):
        assert requests.fire(1).to_state == "dropped"


def test_a_stop_may_end_the_entity_where_its_state_has_the_edge(requests):
    from openoutsend.leads.suppression import is_suppressed

    they_wrote(asked(requests), body="Leave me alone.")

    move = requests.fire(1, answer={"to": "dropped", "stop": True})

    assert move.to_state == "dropped"
    assert is_suppressed(ASKER)


def test_a_stop_read_in_one_machine_refuses_another_machines_send(requests, table):
    visitors = mail_machine(Visitor, VISITOR_EDGES, table, name="visitor", reply=Reply(prompt=ABOUT_THE_QUOTE))
    visitors.start(1)
    visitors.fire(1)
    they_wrote(asked(requests), body="Leave me alone.")
    requests.fire(1, answer={"to": "asked", "stop": True})

    with later(days=2):
        assert visitors.fire(1) is None
    with pytest.raises(OutsendError, match="suppression list"):
        visitors.follow_up(visitors.load("1"), "Did the quote reach you?")

    assert Message.objects.filter(direction="out").count() == 2


# ── A reply left for a person ──


def test_a_reply_is_left_for_a_person_only_where_the_machine_allows_it(requests):
    they_wrote(asked(requests))

    assert "for_a_person" not in requests.brief(1).schema["properties"]
    assert "for_a_person" not in requests.brief(1).instructions[0]
    with pytest.raises(TransitionError, match="message is required"):
        requests.fire(1, answer={"to": "asked", "for_a_person": True})


def test_a_reply_left_for_a_person_is_logged_and_not_asked_again(table, nothing_leaves_the_machine):
    requests = mail_machine(Request, REQUEST_EDGES, table, name="request", reply=answering(for_a_person=True))
    thread = asked(requests)
    reply = they_wrote(thread, body="What does it cost?")
    sent = nothing_leaves_the_machine.call_count

    move = requests.fire(1, answer={"to": "asked", "for_a_person": True})

    assert (move.from_state, move.to_state) == ("asked", "asked")
    assert move.decision == turn(reply, to="asked", for_a_person=True)
    assert nothing_leaves_the_machine.call_count == sent
    assert requests.incoming(requests.load("1")) is None
    assert requests.due() == []
    with pytest.raises(TransitionError, match="not now"):
        requests.brief(1)


def test_nobody_whose_reply_waits_for_a_person_is_followed_up_or_let_go(table):
    visitors = mail_machine(Visitor, VISITOR_EDGES, table, name="visitor",
                            reply=Reply(prompt=ABOUT_THE_QUOTE, for_a_person=True))
    visitors.start(1)
    visitors.fire(1)
    theirs = they_wrote(Thread.objects.get(machine="visitor", entity="1"), body="What does it cost?")
    visitors.fire(1, answer={"to": "quoted", "for_a_person": True})

    with later(days=30):
        assert visitors.fire(1) is None
    assert Message.objects.filter(direction="out").count() == 1

    from openoutsend.machines import channel

    channel.answer(theirs, "Forty a month.")
    backdate(visitors, days=1, minutes=1)
    assert visitors.fire(1).decision["follow_up"] == 1


def test_a_new_message_after_one_left_for_a_person_is_the_models_again(table):
    requests = mail_machine(Request, REQUEST_EDGES, table, name="request", reply=answering(for_a_person=True))
    thread = asked(requests)
    they_wrote(thread, body="What does it cost?")
    requests.fire(1, answer={"to": "asked", "for_a_person": True})

    again = they_wrote(thread, body="And do you sell in Spain?")

    assert requests.incoming(requests.load("1")) == again
    assert requests.due() == ["1"]


def test_a_message_left_for_a_person_keeps_to_its_state(table):
    requests = mail_machine(Request, REQUEST_EDGES, table, name="request", reply=answering(for_a_person=True))
    they_wrote(asked(requests))

    with pytest.raises(TransitionError, match="`to` stays asked"):
        requests.fire(1, answer={"to": "dropped", "for_a_person": True})


# ── The guard ──


def test_nobody_owed_an_answer_in_another_machine_is_followed_up_or_let_go(visitors, box):
    elsewhere = Thread.objects.create(mailbox=box, machine="deal-announcement", entity="9")
    maillog.outbound(box, thread=elsewhere, to=ASKER, body="We now ship to Spain.",
                     sent_at=timezone.now() - timedelta(hours=2))
    theirs = they_wrote(elsewhere, body="Do you ship to Portugal?")

    with later(days=30):
        assert visitors.fire(1) is None
        assert visitors.due() == []

    maillog.outbound(box, thread=elsewhere, to=ASKER, body="We do.", sent_at=theirs.sent_at + timedelta(minutes=5))
    with later(days=1, minutes=1):
        assert visitors.fire(1).decision["follow_up"] == 1


def test_only_an_answer_goes_to_someone_owed_one(visitors, box):
    thread = Thread.objects.get(machine="visitor", entity="1")
    they_wrote(thread, body="Is delivery included?")
    visitor = visitors.load("1")

    with pytest.raises(OutsendError, match="owed an answer"):
        visitors.follow_up(visitor, "Did the quote reach you?")
    with pytest.raises(OutsendError, match="owed an answer"):
        visitors.send(visitor, "Another thing", "We also sell boxes.", mailbox=box)
    answer = visitors.answer(visitor, "It is.")

    assert answer.body_text == "It is."
    assert visitors.follow_up(visitor, "Did the quote reach you?").body_text == "Did the quote reach you?"


def test_a_delivery_goes_to_someone_owed_an_answer_and_leaves_them_owed(visitors, box):
    from openoutsend.emails.contacts import owed_an_answer

    thread = Thread.objects.get(machine="visitor", entity="1")
    theirs = they_wrote(thread, body="Is delivery included?")
    visitor = visitors.load("1")

    delivered = visitors.deliver(visitor, "Your boxes", "Here they are.", mailbox=box)

    assert delivered.thread != thread
    assert (delivered.thread.machine, delivered.thread.entity) == ("visitor", "1")
    assert owed_an_answer(ASKER) == theirs
    assert visitors.incoming(visitor) == theirs
    with pytest.raises(OutsendError, match="owed an answer"):
        visitors.follow_up(visitor, "Did the boxes reach you?")


def test_a_delivery_that_is_the_answer_leaves_nobody_owed(visitors, box):
    from openoutsend.emails.contacts import owed_an_answer

    they_wrote(Thread.objects.get(machine="visitor", entity="1"), body="Send me the boxes.")
    visitor = visitors.load("1")

    visitors.deliver(visitor, "Your boxes", "Here they are.", mailbox=box, answers=True)

    assert owed_an_answer(ASKER) is None


def test_a_delivery_goes_to_someone_suppressed(visitors, box):
    suppress_email(ASKER, reason="asked to stop")

    delivered = visitors.deliver(visitors.load("1"), "Your boxes", "Here they are.", mailbox=box)

    assert delivered.to_address == ASKER


def test_a_step_of_a_sequence_is_not_an_answer(box):
    from openoutsend.emails.contacts import owed_addresses, owed_an_answer

    thread = Thread.objects.create(mailbox=box)
    start = timezone.now() - timedelta(days=3)
    maillog.outbound(box, thread=thread, to=ASKER, step=0, sent_at=start)
    theirs = maillog.inbound(box, thread=thread, sender=ASKER, sent_at=start + timedelta(days=1))
    maillog.outbound(box, thread=thread, to=ASKER, step=1, sent_at=start + timedelta(days=2))

    assert owed_an_answer(ASKER) == theirs
    assert owed_addresses() == {ASKER}

    maillog.outbound(box, thread=thread, to=ASKER, body="Sorry, here is the answer.")

    assert owed_an_answer(ASKER) is None
    assert owed_addresses() == set()
