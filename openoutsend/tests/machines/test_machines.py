"""A folder whose files are states, a wait and the reply turn, on machines that have no
deal in them.

The entity is a request somebody sent in: a plain object with an id and an address, kept
in a dict. It is held a day, asked a question by email as written, reminded by one the
model writes, and moved by a fact, by the turn that answers what they write, by a quiet
week, or by a session standing in for the model.
"""
from contextlib import contextmanager
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from agentic_fsm import FinalState, InitialState, Machine, MachineError, State, States, TransitionError
from django.utils import timezone
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import FunctionModel

from openoutsend.core.sequences import SequenceError
from openoutsend.emails import contacts
from openoutsend.emails.models import Message, Thread
from openoutsend.errors import OutsendError
from openoutsend.leads.suppression import is_suppressed, suppress_email
from openoutsend.machines import ON_REPLY, Folder, MailMachine, Person, Reply, Turn, Wait, channel
from openoutsend.machines.machine import running
from openoutsend.tests.emails import maillog
from openoutsend.tests.factories import model_saying, write_folder

pytestmark = pytest.mark.django_db

ASKER = "ann@acme.com"
HOW_TO_ANSWER = "They were asked which country they sell in. Accept once they name one."
QUESTION = "Which country do you sell in?"
HOW_TO_REMIND = "Ask once more which country they sell in."

FILES = {
    "reply.j2": HOW_TO_ANSWER,
    "2-asking.txt.j2": f"{{# Due its question #}}\nSubject: One question\n\n{QUESTION}",
    "3-reminding-4d.prompt.j2": f"{{# Asked, not reminded yet #}}\n{HOW_TO_REMIND}",
}


class Asker(Person):
    """Who a request is from. What the files may name is whatever the request `says`."""

    @property
    def variables(self) -> dict:
        return self.entity.says

    @property
    def profile(self) -> str:
        return self.entity.profile

    @property
    def mailbox(self):
        return self.entity.box

    @property
    def may_email(self) -> bool:
        return self.entity.may_email

    @property
    def may_answer(self) -> bool:
        return self.entity.may_answer


def hold(request):
    return running().states.held


def withdrew(request) -> bool:
    return request.withdrew


def never(request) -> bool:
    return False


@pytest.fixture
def box(operator):
    return maillog.mailbox("desk@corp.com")


@pytest.fixture
def table(box):
    return {"1": SimpleNamespace(pk=1, email=ASKER, box=box, withdrew=False, says={}, profile="",
                                 may_email=True, may_answer=True)}


@pytest.fixture
def make(tmp_path, table):
    """Builds the request machine, with files added to its folder and options of its own."""

    def build(files=None, *, edges=(), name="request", reply=Reply(), **options) -> MailMachine:
        folder = Folder(write_folder(tmp_path / name, {**FILES, **(files or {})}))
        states = folder.states(
            "Request", tags={"email"},
            received=InitialState("Just arrived", handler=hold),
            held=State("Held a day before anything is asked", handler=Wait(rests=timedelta(days=1))),
            closing=State("Reminded; a quiet week drops them", handler=Wait(rests=timedelta(days=5))),
            accepted=FinalState("Their answer makes the request workable"),
            dropped=FinalState("They declined, or never answered"),
        )
        asked = (states.reminding, states.closing)
        chosen = ON_REPLY if reply else never
        return MailMachine(
            states,
            [
                (asked, states.dropped, withdrew),
                (states.received, states.held),
                (states.held, states.asking),
                (states.asking, states.reminding),
                (states.reminding, states.closing),
                (states.closing, states.dropped),
                (asked, states.accepted, chosen),
                (asked, states.dropped, chosen),
                *[(states[source], states[target], *when) for source, target, *when in edges],
            ],
            load=table.__getitem__, person=Asker, folder=folder, reply=reply, name=name, **options,
        )

    return build


@pytest.fixture
def requests(make):
    return make()


@pytest.fixture(autouse=True)
def calendar_days_at_any_hour(monkeypatch):
    monkeypatch.setenv("OUTSEND_OPERATOR_TIMEZONE", "UTC")
    monkeypatch.setenv("OUTSEND_ENFORCE_WEEKEND_PAUSE", "off")
    monkeypatch.setenv("OUTSEND_ENFORCE_WORK_HOURS", "off")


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


def due_its_question(requests) -> None:
    """Request 1 resting in `asking`, its question not sent yet."""
    requests.start(1)
    requests.fire(1)
    with later(days=1):
        requests.fire(1)


def asked(requests) -> Thread:
    """Request 1 resting in `reminding`, its question sent; returns the thread."""
    due_its_question(requests)
    requests.fire(1)
    return Thread.objects.get(machine=requests.name, entity="1")


def they_wrote(thread, body="Italy, mostly.", **options) -> Message:
    return maillog.inbound(thread.mailbox, thread=thread, sender=ASKER, body=body, **options)


def turn(theirs, **fields) -> dict:
    """A reply turn as its move logs it: every field, and the message of theirs it is about."""
    return {"message": None, "answering": theirs.pk, **fields}


def sent() -> list[Message]:
    """Everything we sent, oldest first."""
    return list(Message.objects.filter(direction="out").order_by("pk"))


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


def shelving(table, **wait):
    """A machine whose one wait is its initial state: a parcel shelved a day, then gone."""

    class Parcel(States):
        shelved = InitialState("Shelved", handler=Wait(**{"rests": timedelta(days=1), **wait}))
        gone = FinalState("Gone")

    return MailMachine(Parcel, [(Parcel.shelved, Parcel.gone)], load=table.__getitem__, name="parcel")


def test_a_wait_may_say_when_it_runs_out_from_the_entity(table):
    parcels = shelving(table, rests=lambda parcel, entered_at: parcel.pickup_at)
    table["1"].pickup_at = timezone.now() + timedelta(days=2)
    parcels.start(1)

    with later(days=1):
        assert parcels.fire(1) is None
    with later(days=2, minutes=1):
        assert parcels.fire(1).to_state == "gone"


def test_then_runs_with_the_move_when_the_wait_runs_out_and_not_before(table):
    forgotten = []
    parcels = shelving(table, then=forgotten.append)
    parcels.start(1)

    with later(hours=23):
        assert parcels.fire(1) is None
        assert parcels.progress_all() == []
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


def test_a_wait_runs_only_in_a_mail_machine(table):
    class Parcel(States):
        stored = InitialState("Stored a day", handler=Wait(rests=timedelta(days=1)))
        gone = FinalState("Picked up")

    parcels = Machine(Parcel, [(Parcel.stored, Parcel.gone)], load=table.__getitem__,
                      backend="agentic_fsm.backends.locmem")
    parcels.start(1)

    with pytest.raises(OutsendError, match="only as a handler of a MailMachine"):
        parcels.fire(1)


# ── A folder's states ──


def test_each_file_is_a_state_named_by_it_and_described_by_its_comment(requests):
    states = {state.value: state for state in requests.graph().states}

    assert list(states) == ["received", "held", "closing", "accepted", "dropped", "asking", "reminding"]
    assert (states["asking"].description, states["asking"].tags) == ("Due its question", ("email",))
    assert states["asking"].handler == "reply, then 2-asking.txt.j2"
    assert states["held"].tags == ()


def test_with_no_initial_state_the_first_file_is_it(tmp_path):
    states = Folder(write_folder(tmp_path, FILES)).states("Request", done=FinalState("Done"))

    assert [state.kind for state in states] == ["final", "initial", "state"]


def test_a_state_declared_under_a_files_name_is_refused(tmp_path):
    with pytest.raises(TypeError, match="asking: a state of Request and a file of .* both"):
        Folder(write_folder(tmp_path, FILES)).states("Request", asking=InitialState("Mine"))


# ── An email sent as written ──


def test_an_email_is_sent_and_moves_the_entity_to_the_next_state(requests, box, nothing_leaves_the_machine):
    due_its_question(requests)

    assert requests.due() == ["1"]
    nothing_leaves_the_machine.assert_not_called()
    (move,) = requests.progress(1)

    assert (move.from_state, move.to_state, move.decided_by) == ("asking", "reminding", "code")
    assert move.decision == {"to": "reminding", "message": QUESTION, "file": "2-asking.txt.j2"}
    (email,) = sent()
    assert (email.to_address, email.subject, email.body_text) == (ASKER, "One question", QUESTION)
    assert (email.thread.machine, email.thread.entity, email.mailbox) == ("request", "1", box)
    assert (email.step, email.sequence, email.prompt) == (2, "request", "")
    assert email.prompt_path.endswith("/2-asking.txt.j2")


def test_a_send_that_raises_writes_no_move_and_leaves_no_thread(requests, nothing_leaves_the_machine):
    due_its_question(requests)
    nothing_leaves_the_machine.side_effect = OSError("connection reset")

    with pytest.raises(Exception, match="connection reset"):
        requests.fire(1)

    assert requests.state_of(1) is requests.states.asking
    assert not Thread.objects.exists()


def test_an_email_names_the_persons_variables_and_a_missing_one_stops_it(make, table):
    requests = make({"2-asking.txt.j2": "{# a #}\nSubject: {{ product }}\n\nWhere do you sell {{ product }}?"})
    due_its_question(requests)

    with pytest.raises(SequenceError, match="product"):
        requests.fire(1)
    table["1"].says = {"product": "wine"}
    requests.fire(1)

    assert [(email.subject, email.body_text) for email in sent()] == [("wine", "Where do you sell wine?")]


def test_an_email_that_opens_a_thread_needs_a_subject(make):
    requests = make({"2-asking.txt.j2": "{# a #}\nWhich country?"})
    due_its_question(requests)

    with pytest.raises(OutsendError, match=r"2-asking\.txt\.j2: opens a thread with request:1"):
        requests.fire(1)

    assert requests.state_of(1) is requests.states.asking


def test_an_email_with_no_thread_and_no_box_to_open_one_from_raises(requests, table):
    table["1"].box = None
    due_its_question(requests)

    with pytest.raises(OutsendError, match="no thread"):
        requests.fire(1)


def test_in_a_thread_only_they_wrote_in_an_email_goes_under_its_own_subject(requests, box):
    """What they wrote under may be anything, a sign-in code included."""
    due_its_question(requests)
    thread = Thread.objects.create(mailbox=box, machine="request", entity="1")
    theirs = maillog.inbound(box, thread=thread, sender=ASKER, kind="unrelated")
    Message.objects.filter(pk=theirs.pk).update(subject="Re: ZMKD-SHDH is your sign-in code")

    requests.fire(1)

    (email,) = sent()
    assert (email.thread, email.subject, email.in_reply_to) == (thread, "One question", theirs.message_id)


def test_an_email_as_written_is_skipped_for_someone_who_has_written(requests, box):
    """The script was written for someone silent. They move on with nothing sent."""
    due_its_question(requests)
    theirs = written_to(requests, box)
    channel.answer(theirs, "Noted.")
    before = len(sent())

    move = requests.fire(1)

    assert (move.from_state, move.to_state, move.decision) == (
        "asking", "reminding", {"to": "reminding", "skipped": True})
    assert len(sent()) == before


# ── An email the model writes ──


def test_a_prompts_email_is_due_its_days_after_the_last_move_and_the_model_writes_it(requests):
    thread = asked(requests)

    with later(days=3):
        assert requests.fire(1) is None
        assert requests.due() == []
    with later(days=4), model_saying(to="closing", message="Still curious: which country?"):
        assert requests.due() == ["1"]
        (move,) = requests.progress(1)

    assert (move.from_state, move.to_state, move.decided_by) == ("reminding", "closing", "llm:test:test")
    assert move.decision == {
        "to": "closing", "message": "Still curious: which country?", "file": "3-reminding-4d.prompt.j2"}
    question, reminder = thread.messages.order_by("pk")
    assert (reminder.subject, reminder.in_reply_to) == ("Re: One question", question.message_id)
    assert (reminder.step, reminder.sequence, reminder.prompt) == (3, "request", HOW_TO_REMIND)


def test_the_days_are_working_days_on_the_persons_clock(requests, monkeypatch):
    from openoutsend.core.business_time import add_business_days

    # Asked first: with the pause on, a run of this test at a weekend would send no question.
    asked(requests)
    monkeypatch.setenv("OUTSEND_ENFORCE_WEEKEND_PAUSE", "on")
    due = add_business_days(requests.entered_at(1), 4)

    with patch("openoutsend.machines.machine.now", return_value=due - timedelta(minutes=1)):
        assert requests.due() == []
    with patch("openoutsend.machines.machine.now", return_value=due):
        assert requests.due() == ["1"]


def test_no_email_goes_outside_the_sending_window(requests):
    due_its_question(requests)

    with patch("openoutsend.core.sending_window.within_sending_window", return_value=False):
        assert requests.fire(1) is None

    assert requests.fire(1).to_state == "reminding"


def test_no_email_goes_while_the_person_may_not_be_emailed(requests, table):
    due_its_question(requests)
    table["1"].may_email = False

    assert requests.fire(1) is None
    assert requests.due() == []

    table["1"].may_email = True
    assert requests.fire(1).to_state == "reminding"


def test_a_prompts_email_still_goes_to_someone_who_has_written(requests):
    """The model reads everything that passed."""
    channel.answer(they_wrote(asked(requests)), "Noted.")

    with later(days=4), model_saying(to="closing", message="And Spain?"):
        assert requests.fire(1).to_state == "closing"

    assert sent()[-1].body_text == "And Spain?"


def test_a_session_writes_the_email_and_is_offered_only_the_next_state(requests):
    asked(requests)

    with later(days=4):
        brief = requests.brief(1)
        move = requests.fire(1, answer={"to": "closing", "message": "Which country?"})

    assert [value for value, _ in brief.choices] == ["closing"]
    assert QUESTION in brief.prompt
    assert brief.prompt.endswith(f"## Write this email now\n\n{HOW_TO_REMIND}")
    assert "Set `to` to `closing`" in brief.instructions[0]
    assert (move.decided_by, move.decision["file"]) == ("agent", "3-reminding-4d.prompt.j2")


def test_an_email_with_no_text_is_refused(requests):
    asked(requests)

    with later(days=4), pytest.raises(TransitionError, match="message"):
        requests.fire(1, answer={"to": "closing", "message": ""})


def opening(table, tmp_path, prompt: str) -> MailMachine:
    """A machine whose first state is an email written from *prompt*."""
    folder = Folder(write_folder(tmp_path / "hello", {"0-hello.prompt.j2": prompt}))
    states = folder.states("Hello", greeted=FinalState("Greeted"))
    machine = MailMachine(states, [(states.hello, states.greeted)], load=table.__getitem__,
                          person=Asker, folder=folder, name="hello")
    machine.start(1)
    return machine


def test_a_prompt_with_a_subject_line_opens_the_thread_under_it(table, tmp_path):
    machine = opening(table, tmp_path, "Subject: your request\n\nSay hello.")

    assert "subject" not in machine.brief(1).schema["properties"]
    machine.fire(1, answer={"to": "greeted", "message": "Hello."})

    (email,) = sent()
    assert (email.subject, email.body_text, email.prompt) == ("your request", "Hello.", "Say hello.")


def test_a_prompt_with_none_has_the_model_write_the_subject(table, tmp_path):
    machine = opening(table, tmp_path, "Say hello.")

    with pytest.raises(TransitionError, match="subject"):
        machine.fire(1, answer={"to": "greeted", "message": "Hello."})
    with model_saying(to="greeted", message="Hello.", subject="quick hello"):
        move = machine.fire(1)

    (email,) = sent()
    assert (email.subject, email.body_text) == ("quick hello", "Hello.")
    assert move.decision == {"to": "greeted", "message": "Hello.", "file": "0-hello.prompt.j2"}


# ── A condition ──


def test_a_condition_moves_the_entity_before_its_email_and_before_a_reply(requests, table):
    they_wrote(asked(requests))
    table["1"].withdrew = True

    with later(days=4):
        move = requests.fire(1)

    assert (move.to_state, move.decided_by, move.decision) == ("dropped", "code", None)
    assert len(sent()) == 1


def test_a_state_only_a_condition_leads_to_is_never_offered_to_the_model(make):
    requests = make(edges=[("reminding", "held", never)])
    they_wrote(asked(requests))

    assert [value for value, _ in requests.brief(1).choices] == ["reminding", "accepted", "dropped"]


def test_a_state_left_only_on_a_reply_or_a_condition_rests_with_no_handler(table, tmp_path, box):
    folder = Folder(write_folder(tmp_path / "rest", {"0-hello.txt.j2": "Subject: Hi\n\nHello.", "reply.j2": "Answer."}))
    states = folder.states("Rest", quiet=State("Nothing more is sent"), gone=FinalState("Gone"))
    machine = MailMachine(
        states, [(states.hello, states.quiet), (states.quiet, states.gone, withdrew)],
        load=table.__getitem__, person=Asker, folder=folder, reply=Reply(), name="rest")
    machine.start(1)
    machine.fire(1)

    assert {state.value: state.handler for state in machine.graph().states}["quiet"] == "reply"
    with later(days=90):
        assert machine.fire(1) is None
        assert machine.due() == []

    they_wrote(Thread.objects.get())
    assert machine.fire(1, answer={"to": "quiet", "message": "Thanks."}).to_state == "quiet"
    table["1"].withdrew = True
    assert machine.fire(1).to_state == "gone"


# ── The reply turn ──


def test_nobody_suppressed_is_written_to(requests, box):
    suppress_email(ASKER, reason="asked to stop")

    with pytest.raises(OutsendError, match="suppression list"):
        requests.send(requests.load("1"), "One question", "Which country?", mailbox=box)

    assert not Thread.objects.exists()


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
    with model_saying(to="reminding", message="Thanks. Which regions of Italy?"):
        moves = requests.progress(1)

    (move,) = moves
    assert (move.from_state, move.to_state) == ("reminding", "reminding")
    assert move.decided_by == "llm:test:test"
    assert move.decision == turn(reply, to="reminding", message="Thanks. Which regions of Italy?")
    answer = thread.messages.order_by("pk").last()
    assert answer.is_outbound and answer.body_text == "Thanks. Which regions of Italy?"
    assert (answer.to_address, answer.subject) == (ASKER, "Re: One question")
    assert answer.in_reply_to == reply.message_id
    assert (answer.prompt, answer.step) == (HOW_TO_ANSWER, None)
    assert requests.incoming(requests.load("1")) is None


def test_an_answer_delays_the_next_email(requests):
    thread = asked(requests)
    backdate(requests, days=3)
    they_wrote(thread)
    requests.fire(1, answer={"to": "reminding", "message": "Which regions?"})

    with later(days=3):
        assert requests.fire(1) is None
    with later(days=4):
        assert requests.due() == ["1"]


def test_an_answer_in_a_thread_they_opened_takes_their_subject_decoded(box):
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


def answered_by_a_model_that_keeps(seen: list):
    """The install's model, adding what each call was given to *seen* and answering it."""
    from pydantic_ai.messages import ModelResponse, ToolCallPart
    from pydantic_ai.models.function import AgentInfo, FunctionModel

    def model(messages, info: AgentInfo):
        seen.append((messages, info.instructions))
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"to": "reminding", "message": "Thanks."})])

    return patch("openoutsend.core.llm.get_llm_model", return_value=FunctionModel(model))


def test_the_model_is_handed_the_thread_as_its_message_history_and_never_an_old_prompt(requests):
    from pydantic_ai.messages import ModelRequest, ModelResponse

    thread = asked(requests)
    thread.messages.filter(direction="out").update(prompt="Ask in Italian, and name the price.")
    they_wrote(thread)
    seen = []

    with answered_by_a_model_that_keeps(seen), patch("openoutsend.emails.facts.bring_up_to_date"):
        requests.progress(1)

    ((messages, _),) = seen
    ours = [message for message in messages if isinstance(message, ModelResponse)]
    theirs = [part.content for message in messages if isinstance(message, ModelRequest)
              for part in message.parts if part.part_kind == "user-prompt"]
    assert QUESTION in ours[0].parts[0].content
    assert theirs[-2].endswith("\nItaly, mostly.")
    assert theirs[-1].endswith(HOW_TO_ANSWER)
    assert "price" not in repr(messages)


def instructions_given_to_the_model(machine) -> str:
    """The instructions the model is called with when *machine* takes entity 1's turn."""
    seen = []
    with answered_by_a_model_that_keeps(seen), patch("openoutsend.emails.facts.bring_up_to_date"):
        machine.progress(1)
    ((_, instructions),) = seen
    return instructions


def test_the_model_writes_inside_the_frame_then_reads_its_move(requests):
    """Any machine's turn gets the library's frame, the facts about them in it, ahead of
    what the turn may decide."""
    contact = they_wrote(asked(requests)).contact
    contact.facts = [{"text": "They sell in Italy.", "learned_at": timezone.now().isoformat()}]
    contact.save()

    instructions = instructions_given_to_the_model(requests)

    assert instructions.startswith("You are ")
    assert "- They sell in Italy." in instructions
    assert "You follow the Mom Test method." in instructions
    assert "You have sent 0 email(s) in a row without a reply." in instructions
    assert instructions.index("## How to Write") < instructions.index("set `to` to `reminding`")


def test_a_folder_adds_its_own_block_to_the_frame_from_the_persons_variables(make, table):
    """Read from the entity at each render, never stored: they are not facts about the person."""
    from openoutsend.emails.facts import facts_about

    requests = make({"frame.j2": '{% extends "outsend/frame.j2" %}\n'
                                 "{% block machine %}\n"
                                 "\n"
                                 "## Their Request\n"
                                 "They asked about {{ country }}.\n"
                                 "{% endblock %}\n"})
    table["1"].says = {"country": "Italy"}
    they_wrote(asked(requests))

    assert "## Their Request\nThey asked about Italy.\n\n## Where the Conversation Stands" in requests.brief(1).prompt
    table["1"].says = {"country": "Spain"}
    assert "They asked about Spain." in instructions_given_to_the_model(requests)
    assert facts_about(ASKER) == []


def test_a_reply_is_answered_from_the_folders_file_with_the_persons_variables(make, table):
    requests = make({"reply.j2": "They sell {{ product }}. Answer them."})
    table["1"].says = {"product": "wine"}
    they_wrote(asked(requests))

    assert requests.brief(1).prompt.endswith("## Decide now\n\nThey sell wine. Answer them.")
    requests.fire(1, answer={"to": "reminding", "message": "Which regions?"})
    assert sent()[-1].prompt == "They sell wine. Answer them."


def test_a_state_with_a_reply_file_of_its_own_is_answered_from_it(make, box):
    requests = make({"held.reply.j2": "They are held. Say so."})
    requests.start(1)
    requests.fire(1)
    theirs = written_to(requests, box)

    assert requests.brief(1).prompt.endswith("They are held. Say so.")

    channel.answer(theirs, "You are held.")
    with later(days=1):
        requests.fire(1)
    they_wrote(theirs.thread, sent_at=timezone.now())
    assert requests.brief(1).prompt.endswith(HOW_TO_ANSWER)


def test_the_model_reads_the_whole_thread_and_how_to_answer(requests):
    they_wrote(asked(requests), body="Italy, mostly.")

    brief = requests.brief(1)

    assert brief.prompt.startswith("You are ")
    assert "## What We Know About Them\n(nothing yet)" in brief.prompt
    assert QUESTION in brief.prompt
    assert "THEY WROTE:\n[" in brief.prompt and "]\nItaly, mostly." in brief.prompt
    assert brief.prompt.endswith(HOW_TO_ANSWER)
    assert "set `to` to `reminding`" in brief.instructions[0]
    assert [value for value, _ in brief.choices] == ["reminding", "accepted", "dropped"]


def test_the_facts_about_them_are_brought_up_to_date_before_the_model_answers(requests, table):
    """From the person's profile, guided by the product and target their variables name."""
    table["1"].profile = "sells wine"
    table["1"].says = {"product_docs": "leads", "campaign_target": "cellars"}
    they_wrote(asked(requests))
    happened = []

    with answered_by_a_model_that_keeps(happened), patch(
            "openoutsend.emails.facts.bring_up_to_date",
            side_effect=lambda address, **inputs: happened.append((address, inputs))):
        requests.progress(1)

    assert happened[0] == (ASKER, {"profile": "sells wine", "product": "leads", "target": "cellars"})
    assert len(happened) == 2


def test_a_session_reading_a_brief_calls_no_model_and_reads_the_profile_itself(requests, table):
    table["1"].profile = "sells wine"
    they_wrote(asked(requests))

    with patch("openoutsend.emails.facts.bring_up_to_date") as facts:
        brief = requests.brief(1)

    facts.assert_not_called()
    assert "## What We Know About Them\nsells wine" in brief.prompt


def test_a_turn_reads_what_passed_with_them_in_another_machines_thread(requests, box):
    """What they said to a one-off or another sequence is read by the machine answering now."""
    elsewhere = Thread.objects.create(mailbox=box, machine="deal-announcement", entity="9")
    maillog.outbound(box, thread=elsewhere, to=ASKER, body="We now ship to Spain.",
                     sent_at=timezone.now() - timedelta(days=30))
    maillog.answer(they_wrote(elsewhere, body="Not now, try in March.", sent_at=timezone.now() - timedelta(days=29)),
                   body="March it is.", sent_at=timezone.now() - timedelta(days=28))
    they_wrote(asked(requests), body="Italy, mostly.")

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


# ── Who answers them ──


def a_one_off(box) -> Thread:
    """An email to them that no machine of this one's sent, in a thread of its own."""
    elsewhere = Thread.objects.create(mailbox=box, machine="deal-announcement", entity="9")
    maillog.outbound(box, thread=elsewhere, to=ASKER, subject="We ship to Spain", body="We now ship to Spain.")
    return elsewhere


def test_a_reply_to_a_one_off_is_answered_by_whoever_answers_them_in_its_thread(requests, box):
    question = asked(requests)
    elsewhere = a_one_off(box)
    theirs = they_wrote(elsewhere, body="Can you ship to me?")

    assert requests.incoming(requests.load("1")) == theirs
    with model_saying(to="reminding", message="I can. Where are you?"):
        (move,) = requests.progress(1)

    assert move.decision["answering"] == theirs.pk
    answer = sent()[-1]
    assert (answer.thread, answer.subject, answer.in_reply_to) == (elsewhere, "Re: We ship to Spain", theirs.message_id)
    assert question.messages.count() == 1


def test_the_next_email_stays_out_of_the_one_offs_thread(requests, box):
    question = asked(requests)
    theirs = they_wrote(a_one_off(box))
    requests.fire(1, answer={"to": "reminding", "message": "I can."})

    with later(days=4), model_saying(to="closing", message="Which country?"):
        requests.fire(1)

    assert sent()[-1].thread == question != theirs.thread


def test_one_answer_covers_what_waits_in_two_threads_and_goes_in_the_newest_ones(requests, box):
    they_wrote(asked(requests), body="Italy, mostly.")
    second = they_wrote(a_one_off(box), body="And do you ship to Rome?")

    with model_saying(to="reminding", message="I do."):
        requests.progress(1)

    assert sent()[-1].thread == second.thread
    assert contacts.owed_an_answer(ASKER) is None
    assert requests.due() == []


@contextmanager
def meanwhile(happens, **fields):
    """The install's model answering with *fields*, and *happens* called while it writes."""
    from openoutsend.core.llm import run_agent_sync

    def run(coroutine):
        result = run_agent_sync(coroutine)
        happens()
        return result

    with model_saying(**fields), patch("openoutsend.emails.facts.bring_up_to_date"), \
            patch("openoutsend.core.llm.run_agent_sync", side_effect=run):
        yield


@pytest.mark.parametrize("decided", [{"to": "reminding", "message": "Which regions of Italy?"}, {"to": "accepted"}])
def test_what_the_model_decided_is_dropped_when_they_write_again_meanwhile(requests, decided):
    thread = asked(requests)
    they_wrote(thread, body="Italy, mostly.")
    arrived = []

    with meanwhile(lambda: arrived.append(they_wrote(thread, body="Sorry, Spain.")), **decided):
        assert requests.fire(1) is None

    assert len(sent()) == 1
    assert requests.incoming(requests.load("1")) == arrived[0]

    with model_saying(to="reminding", message="Which regions of Spain?"):
        move = requests.fire(1)

    assert move.decision["answering"] == arrived[0].pk
    assert contacts.owed_an_answer(ASKER) is None


def test_a_message_that_reached_us_after_a_later_one_was_read_too(requests, box):
    """Two boxes are read one after the other, so the last to be stored may not be the last written."""
    they_wrote(asked(requests), body="Sorry, Spain.")
    last_stored = they_wrote(a_one_off(box), body="Italy, mostly.", sent_at=timezone.now() - timedelta(hours=1))

    with model_saying(to="reminding", message="Which regions of Spain?"):
        move = requests.fire(1)

    assert move.decision["answering"] == last_stored.pk
    assert contacts.owed_an_answer(ASKER) is None


def test_a_message_written_before_our_reply_and_read_after_it_still_waits(requests):
    thread = asked(requests)
    they_wrote(thread, body="Italy, mostly.")
    requests.fire(1, answer={"to": "reminding", "message": "Which regions?"})

    late = they_wrote(thread, body="And Spain.", sent_at=timezone.now() - timedelta(minutes=5))

    assert requests.incoming(requests.load("1")) == late


def test_a_sessions_turn_is_refused_once_they_have_written_again(requests):
    thread = asked(requests)
    read = they_wrote(thread, body="Italy, mostly.")
    newer = they_wrote(thread, body="No, forget it.")

    with pytest.raises(OutsendError, match="written again"):
        requests.fire(1, answer={"to": "accepted", "answering": read.pk})

    assert requests.state_of(1) == "reminding"
    assert contacts.owed_an_answer(ASKER) == newer


def test_what_was_read_and_then_answered_by_hand_is_not_answered_twice(requests):
    theirs = they_wrote(asked(requests))

    with meanwhile(lambda: channel.answer(theirs, "I'll look into it."), to="reminding", message="Thanks."), \
            pytest.raises(OutsendError, match="no message waiting"):
        requests.fire(1)

    assert "Thanks." not in [email.body_text for email in sent()]


def test_the_first_machine_to_write_to_them_answers_and_the_second_does_not(make):
    first, second = make(), make(name="second")
    asked(first)
    theirs = they_wrote(asked(second))

    assert first.incoming(first.load("1")) == theirs
    assert second.incoming(second.load("1")) is None


def test_a_machine_that_answers_nobody_never_claims_them(make):
    asked(make(reply=None, name="broadcast"))

    assert contacts.contact_of(ASKER).answerer_machine == ""

    asked(make())
    assert contacts.contact_of(ASKER).answerer_machine == "request"


def test_a_host_takes_them_over_with_what_waits(make):
    first, second = make(), make(name="second")
    theirs = they_wrote(asked(first))

    second.take_over(second.load("1"))

    assert first.incoming(first.load("1")) is None
    assert second.incoming(second.load("1")) == theirs


def test_an_entity_that_ends_leaves_them_to_whoever_writes_next(make):
    first, second = make(), make(name="second")
    they_wrote(asked(first))
    first.fire(1, answer="accepted")

    assert contacts.contact_of(ASKER).answerer_machine == ""
    theirs = they_wrote(asked(second))
    assert second.incoming(second.load("1")) == theirs


def test_the_end_of_one_that_never_answered_them_releases_nobody(make, table):
    first, second = make(), make(name="second")
    asked(first)
    asked(second)
    table["1"].withdrew = True

    assert second.fire(1).to_state == "dropped"

    assert contacts.contact_of(ASKER).answerer_machine == "request"


def test_the_model_leaves_by_an_on_reply_edge_and_sends_nothing(requests):
    they_wrote(asked(requests))

    with model_saying(to="accepted"):
        (move,) = requests.progress(1)

    assert (move.to_state, move.decided_by) == ("accepted", "llm:test:test")
    assert len(sent()) == 1


def test_an_on_reply_edge_is_never_taken_without_a_reply(requests):
    asked(requests)

    with pytest.raises(TransitionError, match="not now"):
        requests.fire(1, answer={"to": "accepted"})

    assert requests.state_of(1) is requests.states.reminding


def test_a_session_takes_the_turn_and_its_message_is_sent(requests):
    thread = asked(requests)
    they_wrote(thread)

    move = requests.fire(1, answer={"to": "reminding", "message": "Which regions?"})

    assert (move.to_state, move.decided_by) == ("reminding", "agent")
    assert thread.messages.order_by("pk").last().body_text == "Which regions?"


def test_staying_with_nothing_to_send_is_refused(requests):
    they_wrote(asked(requests))
    moves = len(requests.history(1))

    with pytest.raises(TransitionError, match="message is required"):
        requests.fire(1, answer={"to": "reminding"})

    assert len(requests.history(1)) == moves


def test_an_answer_that_fails_to_send_writes_no_move(requests, nothing_leaves_the_machine):
    they_wrote(asked(requests))
    moves = len(requests.history(1))
    nothing_leaves_the_machine.side_effect = OSError("connection reset")

    with pytest.raises(Exception, match="connection reset"):
        requests.fire(1, answer={"to": "reminding", "message": "Which regions?"})

    assert len(requests.history(1)) == moves


# ── A turn that says more, and does more ──


class Verdict(Turn):
    country: str


def test_a_turns_own_field_is_validated_and_logged_with_its_move(make):
    requests = make(reply=Reply(schema=Verdict))
    reply = they_wrote(asked(requests))

    with pytest.raises(TransitionError, match="country"):
        requests.fire(1, answer={"to": "accepted"})
    assert "country" in requests.brief(1).schema["required"]
    with model_saying(to="accepted", country="Italy"):
        (move,) = requests.progress(1)

    assert move.decision == turn(reply, to="accepted", country="Italy")


def no_second_question(request, decision):
    return "they were asked already" if decision.message and request.says.get("asked") else None


def test_a_turn_refused_for_this_entity_is_sent_back_to_the_model_with_the_reason(make, table):
    requests = make(reply=Reply(refuses=no_second_question))
    table["1"].says = {"asked": True}
    reply = they_wrote(asked(requests))
    heard = []

    def model(messages, info):
        (tool,) = info.output_tools
        if "to" not in tool.parameters_json_schema["properties"]:
            return ModelResponse(parts=[ToolCallPart(tool.name, {})])
        heard.append(str(messages[-1]))
        first = {"to": "reminding", "message": "Which regions?"}
        return ModelResponse(parts=[ToolCallPart(tool.name, first if len(heard) == 1 else {"to": "accepted"})])

    with patch("openoutsend.core.llm.get_llm_model", return_value=FunctionModel(model)):
        move = requests.fire(1)

    assert move.decision == turn(reply, to="accepted")
    assert "they were asked already" in heard[1]
    assert len(sent()) == 1


def test_a_sessions_turn_refused_for_this_entity_sends_and_writes_nothing(make, table):
    requests = make(reply=Reply(refuses=no_second_question))
    thread = asked(requests)
    they_wrote(thread)
    answer = {"to": "reminding", "message": "Which regions?"}

    table["1"].says = {"asked": True}
    with pytest.raises(OutsendError, match="they were asked already"):
        requests.fire(1, answer=answer)
    assert len(sent()) == 1

    table["1"].says = {}
    assert requests.fire(1, answer=answer).to_state == "reminding"


def test_the_effect_runs_for_a_turn_that_stays_after_its_message_is_sent(make, table):
    seen = []
    requests = make(reply=Reply(
        effect=lambda request, decision: seen.append((request, decision.to.value, sent()[-1].body_text))))
    they_wrote(asked(requests))

    with model_saying(to="reminding", message="Which regions?"):
        requests.progress(1)

    assert seen == [(table["1"], "reminding", "Which regions?")]


def test_the_effect_runs_for_a_turn_that_leaves_and_nothing_is_sent(make, table):
    seen = []
    requests = make(reply=Reply(
        schema=Verdict, effect=lambda request, decision: seen.append((decision.to.value, decision.country))))
    they_wrote(asked(requests))

    requests.fire(1, answer={"to": "accepted", "country": "Italy"})

    assert seen == [("accepted", "Italy")]
    assert len(sent()) == 1


def test_an_effect_that_raises_writes_no_move(make):
    def fail(request, decision):
        raise OSError("disk full")

    requests = make(reply=Reply(effect=fail))
    they_wrote(asked(requests))

    with pytest.raises(OSError, match="disk full"):
        requests.fire(1, answer={"to": "accepted"})

    assert requests.state_of(1) is requests.states.reminding


def test_their_message_still_waits_while_the_effect_runs(make):
    """A machine whose state is kept outside this store has nothing to undo a close with."""
    waiting = []
    requests = make(reply=Reply(
        effect=lambda request, decision: waiting.append(contacts.owed_an_answer(ASKER))))
    theirs = they_wrote(asked(requests))

    requests.fire(1, answer={"to": "accepted"})

    assert waiting == [theirs]
    assert contacts.owed_an_answer(ASKER) is None


# ── A reply in every state ──


def written_to(machine, box, *, body="Italy, mostly.") -> Message:
    """Entity 1 of *machine*, written to in a thread kept against it, and their answer."""
    thread = Thread.objects.create(mailbox=box, machine=machine.name, entity="1")
    maillog.outbound(box, thread=thread, to=ASKER, body=QUESTION,
                     sent_at=timezone.now() - timedelta(hours=2))
    machine.claim(machine.load("1"))
    return they_wrote(thread, body=body)


def test_every_state_that_takes_a_turn_has_an_on_reply_edge_to_itself(requests):
    graph = requests.graph()

    stays = {source: condition for (source, target), condition in zip(graph.edges, graph.conditions, strict=True)
             if source == target}
    assert stays == dict.fromkeys(["received", "held", "closing", "asking", "reminding"], "on a reply")


def test_a_reply_is_answered_in_a_wait_and_the_wait_counts_again_from_the_answer(requests, box):
    requests.start(1)
    requests.fire(1)
    backdate(requests, hours=23)
    written_to(requests, box)

    answer = requests.fire(1, answer={"to": "held", "message": "Which regions?"})

    assert (answer.from_state, answer.to_state) == ("held", "held")
    assert sent()[-1].body_text == "Which regions?"
    with later(hours=23):
        assert requests.fire(1) is None
    with later(hours=25):
        assert requests.fire(1).to_state == "asking"


def test_a_turn_is_offered_only_the_ends_of_its_states_on_reply_edges(requests, box):
    """`held` has an edge to `asking`, which is its wait's to take and not the model's."""
    requests.start(1)
    requests.fire(1)
    written_to(requests, box)

    brief = requests.brief(1)

    assert [value for value, _ in brief.choices] == ["held"]
    assert "another state" not in brief.instructions[0]
    with pytest.raises(TransitionError, match="doesn't validate"):
        requests.fire(1, answer={"to": "asking"})


def test_a_state_the_reply_leaves_takes_no_turn(make, box):
    requests = make(reply=Reply(leaves=("held",)))
    requests.start(1)
    requests.fire(1)
    written_to(requests, box)

    assert ("held", "held") not in requests.graph().edges
    assert requests.fire(1) is None
    with pytest.raises(TransitionError, match="not now"):
        requests.brief(1)


def test_a_message_a_states_own_handler_read_and_closed_is_never_the_models(table, tmp_path, box):
    def read_it(entity):
        theirs = running().incoming(entity)
        if theirs is None:
            return None
        contacts.close(theirs)
        return Intake.open

    class Intake(States):
        reading = InitialState("Its own handler reads what they write", handler=read_it)
        open = State("Read, and resting", handler=Wait(rests=timedelta(days=5)))
        closed = FinalState("Done")

    intake = MailMachine(Intake, [(Intake.reading, Intake.open), (Intake.open, Intake.closed)],
                         load=table.__getitem__, folder=Folder(write_folder(tmp_path / "intake", FILES)),
                         name="intake", reply=Reply(leaves=("reading",)))
    intake.start(1)
    theirs = written_to(intake, box)
    intake.fire(1)

    assert intake.state_of(1) is Intake.open
    assert intake.incoming(intake.load("1")) is None
    assert intake.fire(1) is None

    newer = they_wrote(theirs.thread, body="And Spain.", sent_at=timezone.now())
    assert intake.incoming(intake.load("1")) == newer


def test_a_turn_is_taken_only_when_the_person_may_be_answered(requests, table):
    they_wrote(asked(requests))
    table["1"].may_answer = False

    assert requests.fire(1) is None
    table["1"].may_answer = True
    assert requests.fire(1, answer={"to": "reminding", "message": "Which regions?"}).to_state == "reminding"


def test_a_machine_with_no_reply_answers_nobody_and_holds_what_it_would_send(make):
    requests = make(reply=None)
    they_wrote(asked(requests))

    with later(days=30):
        assert requests.fire(1) is None
        assert requests.due() == []

    assert len(sent()) == 1


# ── Stop ──


def test_choosing_the_state_that_suppresses_lists_the_address_and_sends_nothing(make):
    requests = make(reply=Reply(suppresses="dropped"))
    reply = they_wrote(asked(requests), body="Leave me alone.")

    with model_saying(to="dropped"):
        (move,) = requests.progress(1)

    assert (move.from_state, move.to_state) == ("reminding", "dropped")
    assert move.decision == turn(reply, to="dropped")
    assert is_suppressed(ASKER)
    assert len(sent()) == 1


def test_no_other_state_suppresses(make):
    requests = make(reply=Reply(suppresses="dropped"))
    they_wrote(asked(requests))

    requests.fire(1, answer="accepted")

    assert not is_suppressed(ASKER)


def test_a_stop_read_in_one_machine_refuses_another_machines_send(make):
    requests, other = make(reply=Reply(suppresses="dropped")), make(name="other")
    thread = asked(requests)
    asked(other)
    they_wrote(thread, body="Leave me alone.")
    requests.fire(1, answer="dropped")

    with later(days=5):
        assert other.fire(1) is None
    with pytest.raises(OutsendError, match="suppression list"):
        other.follow_up(other.load("1"), "Did it reach you?")

    assert len(sent()) == 2


# ── Handed to a person ──

WHEN_A_PERSON = "A person has to answer them: choose it when they ask what it costs"


@pytest.fixture
def desk(tmp_path, table):
    """The request machine with a state a person answers in, left once nothing of theirs waits."""
    folder = Folder(write_folder(tmp_path / "desk", FILES))
    states = folder.states(
        "Desk",
        received=InitialState("Just arrived", handler=lambda request: running().states.asking),
        with_a_person=State(WHEN_A_PERSON),
        closing=State("A quiet week drops them", handler=Wait(rests=timedelta(days=5))),
        dropped=FinalState("They never answered"),
    )

    def answered(request) -> bool:
        return not running().owed_an_answer(request)

    return MailMachine(
        states,
        [
            (states.with_a_person, states.closing, answered),
            (states.received, states.asking),
            (states.asking, states.reminding),
            (states.reminding, states.closing),
            (states.closing, states.dropped),
            ((states.reminding, states.closing), states.with_a_person, ON_REPLY),
        ],
        load=table.__getitem__, person=Asker, folder=folder, reply=Reply(hands_over="with_a_person"), name="desk",
    )


def handed_over(desk) -> Message:
    """Request 1 in `with_a_person`, by the model's choice; returns the message it is about."""
    desk.start(1)
    desk.fire(1)
    desk.fire(1)
    theirs = they_wrote(Thread.objects.get(machine="desk", entity="1"), body="What does it cost?")
    with model_saying(to="with_a_person"):
        desk.fire(1)
    return theirs


def test_the_model_hands_them_over_by_choosing_the_state_its_description_names(desk):
    theirs = handed_over(desk)

    move = desk.history(1)[-1]
    assert (move.from_state, move.to_state) == ("reminding", "with_a_person")
    assert move.decision == turn(theirs, to="with_a_person")
    assert len(sent()) == 1


def test_the_model_is_shown_when_to_hand_them_over(desk):
    desk.start(1)
    desk.fire(1)
    desk.fire(1)
    they_wrote(Thread.objects.get(machine="desk", entity="1"))

    brief = desk.brief(1)

    assert ("with_a_person", WHEN_A_PERSON) in brief.choices
    assert "When the description of another state fits" in brief.instructions[0]
    assert f"- with_a_person: {WHEN_A_PERSON}" in brief.schema["properties"]["to"]["description"]


def test_they_wait_for_the_person_and_what_they_write_meanwhile_joins_the_first(desk):
    theirs = handed_over(desk)

    with later(days=30), patch("openoutsend.machines.handlers.ModelTurn.ask") as ask:
        assert desk.fire(1) is None
        they_wrote(theirs.thread, body="Hello?", sent_at=timezone.now())
        assert desk.due() == []
        assert desk.fire(1) is None

    ask.assert_not_called()
    assert desk.owed_an_answer(desk.load("1"))


def test_the_persons_answer_lets_them_go_on_and_the_model_answers_them_again(desk):
    theirs = handed_over(desk)
    channel.answer(theirs, "Forty a month.")

    assert desk.fire(1).to_state == "closing"

    again = they_wrote(theirs.thread, body="And in Spain?")
    assert desk.incoming(desk.load("1")) == again


def test_a_message_the_person_closes_lets_them_go_on_and_is_never_the_models(desk):
    theirs = handed_over(desk)

    contacts.close(theirs)

    assert desk.fire(1).to_state == "closing"
    assert desk.incoming(desk.load("1")) is None


# ── A message closed without a reply ──


def test_a_turn_that_moves_them_on_closes_their_message_and_what_came_before_it(requests):
    thread = asked(requests)
    they_wrote(thread)
    last = they_wrote(thread, body="Hello?")

    requests.fire(1, answer="accepted")

    last.refresh_from_db()
    assert last.closed_at is not None
    assert contacts.owed_an_answer(ASKER) is None


def test_a_message_that_was_answered_is_not_closed(requests):
    theirs = they_wrote(asked(requests))

    requests.fire(1, answer={"to": "reminding", "message": "Which regions?"})

    theirs.refresh_from_db()
    assert theirs.closed_at is None
    assert contacts.is_an_answer(sent()[-1])
    assert contacts.owed_an_answer(ASKER) is None


@pytest.mark.parametrize("message", [None, "", "  "])
def test_a_turn_may_stay_silent_where_the_machine_allows_it(make, message):
    requests = make(reply=Reply(silent=("reminding",)))
    theirs = they_wrote(asked(requests), body="👍")

    with model_saying(to="reminding", message=message):
        (move,) = requests.progress(1)

    theirs.refresh_from_db()
    assert (move.from_state, move.to_state) == ("reminding", "reminding")
    assert move.decision == turn(theirs, to="reminding", message=message)
    assert theirs.closed_at is not None
    assert len(sent()) == 1
    assert contacts.owed_an_answer(ASKER) is None
    with later(days=5):
        assert requests.due() == ["1"]


def test_a_turn_that_may_stay_silent_still_answers(make):
    requests = make(reply=Reply(silent=("reminding",)))
    theirs = they_wrote(asked(requests))

    requests.fire(1, answer={"to": "reminding", "message": "Which regions?"})

    theirs.refresh_from_db()
    assert theirs.closed_at is None
    assert sent()[-1].body_text == "Which regions?"


def test_their_message_still_waits_when_the_effect_of_a_silent_turn_raises(make):
    def fail(request, decision):
        raise OSError("disk full")

    requests = make(reply=Reply(silent=("reminding",), effect=fail))
    theirs = they_wrote(asked(requests))

    with pytest.raises(OSError, match="disk full"):
        requests.fire(1, answer="reminding")

    assert contacts.owed_an_answer(ASKER) == theirs


@pytest.mark.parametrize(("silent", "told"), [("reminding", True), ("held", False)])
def test_only_a_state_that_may_stay_silent_is_told_so(make, silent, told):
    requests = make(reply=Reply(silent=(silent,)))
    they_wrote(asked(requests))

    assert ("needs no answer" in requests.brief(1).instructions[0]) is told


def test_a_closed_message_holds_nothing_and_a_newer_one_is_owed_its_own_answer(requests):
    thread = asked(requests)
    theirs = they_wrote(thread, body="Thanks!")
    contacts.close(theirs)
    closed_at = theirs.closed_at
    contacts.close(theirs)

    assert theirs.closed_at == closed_at
    assert requests.incoming(requests.load("1")) is None
    assert contacts.owed_addresses() == set()
    with later(days=4, hours=1):
        assert requests.due() == ["1"]

    newer = they_wrote(thread, body="One more thing.")
    assert requests.incoming(requests.load("1")) == newer
    assert contacts.owed_an_answer(ASKER) == newer


def test_an_email_that_opens_its_own_thread_answers_nothing(requests, box):
    """A delivery sent while their question waits is not the answer to it."""
    theirs = they_wrote(asked(requests), body="Is delivery included?")

    channel.open_thread("request", "1", box, ASKER, "Your parcel", "It is on its way.")

    assert contacts.owed_an_answer(ASKER) == theirs
    assert requests.incoming(requests.load("1")) == theirs

    channel.answer(theirs, "It is.")
    assert contacts.owed_an_answer(ASKER) is None


def test_mail_filed_unrelated_is_a_turn_once_it_is_answered(box):
    theirs = maillog.inbound(box, thread=Thread.objects.create(mailbox=box), sender=ASKER, kind="unrelated")
    assert contacts.owed_an_answer(ASKER) is None

    answer = channel.answer(theirs, "Hello.")

    assert contacts.owed_an_answer(ASKER) is None
    assert contacts.timeline(ASKER) == [theirs, answer]


def test_an_answer_by_hand_covers_everything_they_wrote_before_it_in_any_thread(requests, box):
    they_wrote(asked(requests), body="What does it cost?")
    theirs = they_wrote(a_one_off(box), body="Can you ship to me?")

    channel.answer(theirs, "Forty a month, and I can.")

    assert contacts.owed_an_answer(ASKER) is None


def test_an_answer_by_hand_is_refused_once_they_have_written_again(requests, box):
    theirs = they_wrote(asked(requests), body="What does it cost?")
    newer = they_wrote(a_one_off(box), body="Forget it, can you ship to me?")

    with pytest.raises(OutsendError, match=f"read message {newer.pk}"):
        channel.answer(theirs, "Forty a month.")

    assert len(sent()) == 2
    assert contacts.owed_an_answer(ASKER) == newer


def test_a_refused_answer_leaves_their_message_waiting(requests, nothing_leaves_the_machine):
    from openoutsend.emails.sender import Refused

    theirs = they_wrote(asked(requests))
    nothing_leaves_the_machine.side_effect = OSError("down")

    with pytest.raises(Refused) as refused:
        requests.fire(1, answer={"to": "reminding", "message": "Which regions?"})
    refused.value.record_again()

    assert requests.incoming(requests.load("1")) == theirs


# ── The guard ──


def test_nobody_owed_an_answer_by_somebody_else_is_emailed(requests, box):
    asked(requests)
    contacts.take_over(ASKER, "customers", "7")
    theirs = they_wrote(a_one_off(box), body="Do you ship to Portugal?")

    with later(days=30):
        assert requests.fire(1) is None
        assert requests.due() == []

        channel.answer(theirs, "We do.")
        assert requests.due() == ["1"]


def test_only_an_answer_goes_to_someone_owed_one(requests, box):
    they_wrote(asked(requests), body="Is delivery included?")
    request = requests.load("1")

    with pytest.raises(OutsendError, match="owed an answer"):
        requests.follow_up(request, "Did the question reach you?")
    with pytest.raises(OutsendError, match="owed an answer"):
        requests.send(request, "Another thing", "We also sell boxes.", mailbox=box)
    with pytest.raises(OutsendError, match="owed an answer"):
        requests.send_step(request, requests.folder.steps["reminding"], "Which country?")
    answer = requests.answer(request, "It is.")

    assert answer.body_text == "It is."
    assert requests.follow_up(request, "Did the question reach you?").body_text == "Did the question reach you?"


def test_a_follow_up_opens_a_thread_only_with_a_subject_and_a_box(requests, box):
    request = requests.load("1")

    with pytest.raises(OutsendError, match="no thread to follow up in"):
        requests.follow_up(request, "Hello?")
    opener = requests.follow_up(request, "Hello?", subject="Your visit", mailbox=box)
    second = requests.follow_up(request, "Still there?", subject="Your visit", mailbox=box)

    assert (opener.subject, opener.step, opener.sequence) == ("Your visit", None, "")
    assert (second.thread, second.subject, second.in_reply_to) == (opener.thread, "Re: Your visit", opener.message_id)


def test_nothing_sent_later_is_taken_for_an_answer(box):
    """A message waits until it is replied to or closed: a step, or an email about something else, answers nothing."""
    thread = Thread.objects.create(mailbox=box)
    theirs = maillog.inbound(box, thread=thread, sender=ASKER, sent_at=timezone.now() - timedelta(days=3))
    maillog.outbound(box, thread=thread, to=ASKER, step=1)
    maillog.outbound(box, to=ASKER, body="Which of these fits?")

    assert contacts.owed_an_answer(ASKER) == theirs
    assert contacts.owed_addresses() == {ASKER}

    channel.answer(theirs, "Sorry, here is the answer.")

    assert contacts.owed_an_answer(ASKER) is None
    assert contacts.owed_addresses() == set()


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


# ── The person ──


def test_a_plain_row_is_a_person_with_its_pk_and_email():
    person = Person(SimpleNamespace(pk=7, email=ASKER))

    assert (person.key, person.address, str(person.timezone)) == (7, ASKER, "UTC")
    assert (person.unsubscribe_url, person.profile, person.variables, person.mailbox) == ("", "", {}, None)
    assert person.may_email and person.may_answer


def test_what_costs_a_query_is_not_read_to_look_at_who_is_due(requests, table):
    """`due()` runs over every entity there is."""
    asked(requests)

    with patch.object(Asker, "variables", property(lambda self: pytest.fail("variables were read"))), \
            patch.object(Asker, "profile", property(lambda self: pytest.fail("the profile was read"))):
        assert requests.due() == []


# ── Declaring ──


def waiting(table, edges, **wait):
    """A machine whose one state rests, with *edges* given by name."""

    class Talk(States):
        talking = InitialState("Talking", handler=Wait(rests=timedelta(days=5), **wait))
        done = FinalState("Done")
        dropped = FinalState("Dropped")

    return MailMachine(Talk, [(Talk[source], Talk[target]) for source, target in edges], load=table.__getitem__)


def test_a_wait_with_several_ways_out_says_which(table):
    edges = [("talking", "done"), ("talking", "dropped")]

    with pytest.raises(MachineError, match="say where its wait runs out with to="):
        waiting(table, edges)
    with pytest.raises(MachineError, match="no edge to 'gone'"):
        waiting(table, edges, to="gone")

    assert waiting(table, edges, to="dropped").states.talking.handler.to == "dropped"


@pytest.mark.parametrize("rests", [5, "a week", None])
def test_a_wait_needs_a_length(rests):
    with pytest.raises(TypeError, match="rests= must be"):
        Wait(rests=rests)


def test_what_a_wait_or_a_reply_runs_must_be_a_function():
    with pytest.raises(TypeError, match="then= must be a function"):
        Wait(rests=timedelta(days=1), then="close it")
    with pytest.raises(TypeError, match="effect= must be a function"):
        Reply(effect="record it")
    with pytest.raises(TypeError, match="refuses= must be a function"):
        Reply(refuses="twice")
    with pytest.raises(TypeError, match="schema= must be a subclass of Turn"):
        Reply(schema=dict)


def test_no_prompt_is_passed_through_code(make):
    with pytest.raises(TypeError, match="prompt"):
        Reply(prompt="Answer them.")
    with pytest.raises(TypeError, match="frame"):
        make(frame='{% extends "frame.j2" %}')


def test_an_emails_state_has_exactly_one_edge_for_its_email_to_take(make):
    with pytest.raises(MachineError, match=r"asking sends 2-asking\.txt\.j2 and has 2 edges with no condition"):
        make(edges=[("asking", "dropped")])

    make(edges=[("asking", "dropped", withdrew)])


def test_a_files_state_belongs_to_the_machines_own_folder(table, tmp_path):
    states = Folder(write_folder(tmp_path / "a", {"0-hello.prompt.j2": "Hi."})).states("A", done=FinalState("Done"))
    another = Folder(write_folder(tmp_path / "b", {"0-hello.prompt.j2": "Hello."}))

    for folder in (None, another):
        with pytest.raises(MachineError, match="which is not its file in the machine's folder="):
            MailMachine(states, [(states.hello, states.done)], load=table.__getitem__, folder=folder)


def test_a_reply_leaves_only_the_machines_states(make):
    with pytest.raises(MachineError, match="reply= names 'nowhere', which is not a state of Request"):
        make(reply=Reply(leaves=("nowhere",)))
    with pytest.raises(MachineError, match="reply= names 'nowhere'"):
        make(reply=Reply(suppresses="nowhere"))
    with pytest.raises(MachineError, match="reply= names 'nowhere'"):
        make(reply=Reply(hands_over="nowhere"))
    with pytest.raises(MachineError, match="reply= names 'nowhere'"):
        make(reply=Reply(silent=("nowhere",)))
    with pytest.raises(MachineError, match="silent= names held, which takes no reply turn"):
        make(reply=Reply(leaves=("held",), silent=("held",)))


def test_every_state_that_takes_a_turn_has_a_file_to_answer_from(table, tmp_path):
    files = {name: body for name, body in FILES.items() if name != "reply.j2"}
    folder = Folder(write_folder(tmp_path / "mute", files))
    states = folder.states("Mute", done=FinalState("Done"))
    edges = [(states.asking, states.reminding), (states.reminding, states.done)]

    with pytest.raises(MachineError, match="nothing says how to answer in asking"):
        MailMachine(states, edges, load=table.__getitem__, folder=folder, reply=Reply())

    MailMachine(states, edges, load=table.__getitem__, folder=folder)


def test_a_reply_file_for_a_state_that_takes_no_turn_is_refused(make):
    with pytest.raises(MachineError, match=r"nowhere\.reply\.j2 answers in 'nowhere'"):
        make({"nowhere.reply.j2": "Answer."}, name="a")
    with pytest.raises(MachineError, match=r"held\.reply\.j2 answers in 'held'"):
        make({"held.reply.j2": "Answer."}, name="b", reply=Reply(leaves=("held",)))


def test_an_on_reply_edge_needs_a_state_where_replies_are_answered(make):
    with pytest.raises(MachineError, match="held -> dropped is taken on a reply, but held takes no reply turn"):
        make(reply=Reply(leaves=("held",)), edges=[("held", "dropped", ON_REPLY)])
    with pytest.raises(MachineError, match="held takes no reply turn"):
        make(reply=None, edges=[("held", "dropped", ON_REPLY)])
