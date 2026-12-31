"""Sequences — a folder of email files, checked when it loads, rendered strictly."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from openoutsend.core import sequences
from openoutsend.core.sequences import SequenceError, load, read
from openoutsend.tests.factories import write_folder

OPENER = "{# R1 #}\nSubject: Ten leads, free\n\nHi,\n\nStop here: {{ unsubscribe_url }}\n"


class TestLoading:
    def test_steps_come_in_numeric_order_with_their_delays(self, tmp_path):
        files = {f"{n}-step_{n}-1d.prompt.j2": "x" for n in range(1, 11)}

        sequence = load(write_folder(tmp_path, {**files, "0-first.prompt.j2": "x"}), "s")

        assert [step.number for step in sequence.steps] == list(range(11))
        assert sequence.first.days == 0
        assert sequence.step(10).days == 1

    def test_the_name_the_delay_and_the_kind_are_read_from_the_filename(self, tmp_path):
        first = load(write_folder(tmp_path, {"0-say_hello-2d.prompt.j2": "x"}), "s").first

        assert (first.name, first.days, first.kind) == ("say_hello", 2, sequences.PROMPT)

    def test_the_description_is_the_opening_comment_on_one_line(self, tmp_path):
        first = load(write_folder(tmp_path, {
            "0-a.prompt.j2": "{# They asked for a quote:\n   next, the quote -#}\n{# a note #}\nWrite."}), "s").first

        assert first.description == "They asked for a quote: next, the quote"
        assert first.render() == "Write."

    def test_after_the_last_step_there_is_none(self, tmp_path):
        sequence = load(write_folder(tmp_path, {"0-a.prompt.j2": "x", "1-b-3d.prompt.j2": "y"}), "s")

        assert sequence.after(0).number == 1
        assert sequence.after(1) is None

    def test_a_readme_and_other_files_are_not_steps(self, tmp_path):
        sequence = load(write_folder(tmp_path, {
            "0-a.prompt.j2": "x", "README.md": "notes", "leads.jsonl": "{}"}), "s")

        assert len(sequence.steps) == 1

    def test_prompt_and_email_steps_mix_in_one_sequence(self, tmp_path):
        sequence = load(write_folder(tmp_path, {
            "0-a.txt.j2": OPENER, "1-b-2d.prompt.j2": "Write again."}), "s")

        assert [step.is_email for step in sequence.steps] == [True, False]

    @pytest.mark.parametrize("files, complaint", [
        ({"0-a.prompt.j2": "x", "intro.j2": "y"}, r"intro\.j2: not a file name of a sequence folder"),
        ({"0-Say-Hello.prompt.j2": "x"}, "not a file name of a sequence folder"),
        ({"0-a.prompt.j2": "x", "0-b.prompt.j2": "y"}, "a second step 0"),
        ({"0-a.prompt.j2": "x", "1-a-2d.prompt.j2": "y"}, r"0-a\.prompt\.j2 is named 'a' too"),
        ({"0-a.prompt.j2": "x", "2-c-3d.prompt.j2": "y"}, "step 1 is missing"),
        ({"1-a-3d.prompt.j2": "x"}, "step 0 is missing"),
        ({"0-a.prompt.j2": "x", "1-b.prompt.j2": "y"}, "needs a delay"),
        ({"0-a.prompt.j2": "x", "1-b-0d.prompt.j2": "y"}, "needs a delay"),
        ({"0-a.prompt.j2": "{# a #}{% if %}"}, r"0-a\.prompt\.j2:1"),
        ({"0-a.prompt.j2": '{% include "_gone.j2" %}'}, r"includes '_gone\.j2', which is not there"),
        ({"0-a.txt.j2": "Hi,\n\nNo subject."}, "starts with a Subject: line"),
    ])
    def test_a_malformed_folder_fails_naming_the_file(self, tmp_path, files, complaint):
        with pytest.raises(SequenceError, match=complaint):
            load(write_folder(tmp_path, files), "s")

    @pytest.mark.parametrize("body", ["Write.", "{# #}\nWrite.", "Write. {# too late #}"])
    def test_a_step_with_no_opening_comment_fails(self, tmp_path, body):
        (tmp_path / "0-a.prompt.j2").write_text(body)

        with pytest.raises(SequenceError, match=r"0-a\.prompt\.j2: opens with a comment"):
            load(tmp_path, "s")

    @pytest.mark.parametrize("old, new", [
        ("E0-hello.prompt.j2", "0-hello.prompt.j2"),
        ("E1-4d-what-it-looks-like.email.j2", "1-what_it_looks_like-4d.txt.j2"),
        ("conversation.prompt.j2", "reply.j2"),
        ("conversation-7d.prompt.j2", "reply-7d.j2"),
    ])
    def test_a_file_named_the_old_way_is_told_its_new_name(self, tmp_path, old, new):
        (tmp_path / old).write_text("x")

        with pytest.raises(SequenceError) as refused:
            load(tmp_path, "s")

        assert str(refused.value) == f"{tmp_path / old}: rename it {new}"

    def test_an_empty_folder_fails(self, tmp_path):
        with pytest.raises(SequenceError, match="no step files"):
            load(tmp_path, "s")

    def test_a_missing_folder_fails(self, tmp_path):
        with pytest.raises(SequenceError, match="no such sequence folder"):
            load(tmp_path / "nope", "s")

    def test_where_the_transitions_are_code_numbers_may_repeat_and_skip(self, tmp_path):
        folder = write_folder(tmp_path, {
            "3-b-2d.prompt.j2": "x", "4-d.txt.j2": "No subject.", "4-c.prompt.j2": "y"})

        assert [step.name for step in read(folder, "s").steps] == ["b", "c", "d"]
        with pytest.raises(SequenceError, match="step 0 is missing"):
            load(folder, "s")


class TestRendering:
    def test_fields_are_filled_in(self, tmp_path):
        step = load(write_folder(tmp_path, {"0-a.prompt.j2": "Write to {{ first_name }}."}), "s").first

        assert step.render(first_name="Asha") == "Write to Asha."

    def test_a_missing_field_is_an_error_not_a_blank(self, tmp_path):
        step = load(write_folder(tmp_path, {"0-a.prompt.j2": "Write to {{ first_name }}."}), "s").first

        with pytest.raises(SequenceError, match=r"0-a\.prompt\.j2: .*first_name"):
            step.render()

    def test_a_partial_is_included_with_the_same_fields_and_the_same_strictness(self, tmp_path):
        step = load(write_folder(tmp_path, {
            "0-a.prompt.j2": 'Write.\n{% include "_voice.j2" %}', "_voice.j2": "Plainly, {{ first_name }}."}), "s").first

        assert step.render(first_name="Asha") == "Write.\nPlainly, Asha."
        with pytest.raises(SequenceError, match="first_name"):
            step.render()

    def test_only_a_prompt_naming_the_prompt_line_draws_one(self, tmp_path):
        sequence = load(write_folder(tmp_path, {
            "0-a.prompt.j2": "{{ prompt_line }}", "1-b-2d.prompt.j2": "Plain.",
            "2-c-2d.prompt.j2": '{% include "_move.j2" %}', "_move.j2": "{{ prompt_line }}"}), "s")

        assert [step.uses_prompt_line for step in sequence.steps] == [True, False, True]

    def test_a_prompts_subject_line_is_not_part_of_the_prompt(self, tmp_path):
        step = load(write_folder(tmp_path, {"0-a.prompt.j2": "Subject: your {{ thing }}\n\nWrite."}), "s").first

        assert step.written(thing="quote") == ("your quote", "Write.")
        assert step.render(thing="quote") == "Write."


class TestEmailSteps:
    def test_an_opener_splits_into_its_subject_and_body(self, tmp_path):
        step = load(write_folder(tmp_path, {"0-a.txt.j2": OPENER}), "s").first

        subject, body = step.opening(unsubscribe_url="https://x/u/1")

        assert subject == "Ten leads, free"
        assert body == "Hi,\n\nStop here: https://x/u/1"

    def test_a_later_step_may_have_no_subject(self, tmp_path):
        step = load(write_folder(tmp_path, {
            "0-a.txt.j2": OPENER, "1-b-2d.txt.j2": "Hi again,\n\n{{ unsubscribe_url }}"}), "s").step(1)

        assert step.written(unsubscribe_url="u") == ("", "Hi again,\n\nu")

    def test_a_later_step_opening_a_thread_needs_a_subject(self, tmp_path):
        step = load(write_folder(tmp_path, {
            "0-a.prompt.j2": "x", "1-b-2d.txt.j2": "Hi again."}), "s").step(1)

        with pytest.raises(SequenceError, match="needs a Subject: line"):
            step.opening()

    def test_an_email_never_draws_a_prompt_line(self, tmp_path):
        folder = write_folder(tmp_path, {"0-a.txt.j2": "Subject: s\n\n{{ prompt_line }}"})

        assert not load(folder, "s").first.uses_prompt_line


class TestReplies:
    """The files that say how whoever writes is answered."""

    def test_a_folder_without_the_file_has_none(self, tmp_path):
        sequence = load(write_folder(tmp_path, {"0-a.prompt.j2": "x"}), "s")

        assert (sequence.reply, sequence.state_replies) == (None, ())

    def test_the_file_loads_beside_the_steps_with_no_gap_of_its_own(self, tmp_path):
        sequence = load(write_folder(tmp_path, {
            "0-a.prompt.j2": "x", "reply.j2": "Answer {{ first_name }}.\n"}), "s")

        assert [step.name for step in sequence.steps] == ["a"]
        assert (sequence.reply.path, sequence.reply.days) == (tmp_path / "reply.j2", None)
        assert sequence.reply.render(first_name="Asha") == "Answer Asha."

    def test_the_gap_is_read_from_the_filename(self, tmp_path):
        sequence = load(write_folder(tmp_path, {"0-a.prompt.j2": "x", "reply-7d.j2": "Answer them."}), "s")

        assert sequence.reply.days == 7

    def test_a_state_may_have_a_file_of_its_own(self, tmp_path):
        sequence = read(write_folder(tmp_path, {
            "0-a.prompt.j2": "x", "reply.j2": "Answer.", "declined.reply.j2": "Read it."}), "s")

        ((state, own),) = sequence.state_replies
        assert (state, own.render()) == ("declined", "Read it.")

    @pytest.mark.parametrize("files, complaint", [
        ({"reply.j2": "y", "reply-7d.j2": "z"}, "a second reply file"),
        ({"reply-0d.j2": "y"}, r"reply-0d\.j2: .*at least 1d"),
        ({"reply-7d.j2": "{% if %}"}, r"reply-7d\.j2:1"),
        ({"reply-7.j2": "y"}, r"reply-7\.j2: not a file name"),
        ({"reply.prompt.j2": "y"}, r"reply\.prompt\.j2: not a file name"),
    ])
    def test_a_malformed_one_fails_naming_the_file(self, tmp_path, files, complaint):
        with pytest.raises(SequenceError, match=complaint):
            load(write_folder(tmp_path, {"0-a.prompt.j2": "x", **files}), "s")

    def test_it_is_not_a_step_so_a_folder_holding_only_it_has_none(self, tmp_path):
        with pytest.raises(SequenceError, match="no step files"):
            load(write_folder(tmp_path, {"reply.j2": "Answer them."}), "s")

    def test_a_field_the_deal_lacks_is_an_error_not_a_blank(self, tmp_path):
        sequence = load(write_folder(tmp_path, {
            "0-a.prompt.j2": "x", "reply-7d.j2": "Answer about {{ product }}."}), "s")

        with pytest.raises(SequenceError, match=r"reply-7d\.j2: .*product"):
            sequence.reply.render(first_name="Asha")

    def test_the_built_in_one_says_when_a_deal_ends(self):
        assert "only when they have clearly ended it" in sequences.BUILT_IN_REPLY.render()


class TestTheFrame:
    def test_a_folder_without_one_gets_the_librarys(self, tmp_path):
        frame = load(write_folder(tmp_path, {"0-a.prompt.j2": "x"}), "s").templates.frame()

        assert "You follow the Mom Test method." in frame.render()

    def test_a_folders_own_extends_the_librarys_and_is_not_strict(self, tmp_path):
        """The library's frame tests variables a machine may not give."""
        frame = load(write_folder(tmp_path, {
            "0-a.prompt.j2": "x", "_request.j2": "They asked about {{ country }}.",
            "frame.j2": '{% extends "outsend/frame.j2" %}\n{% block machine %}\n\n'
                        '## Their Request\n{% include "_request.j2" %}\n\n{% endblock %}'}), "s").templates.frame()

        rendered = frame.render(country="Italy")

        assert "## Their Request\nThey asked about Italy.\n" in rendered
        assert "You follow the Mom Test method." in rendered


class TestCold:
    def test_the_shipped_one_is_a_single_opener(self, tmp_path):
        with patch.object(sequences, "operator_dir", return_value=tmp_path):
            cold = sequences.cold()

        assert [step.path.name for step in cold.steps] == ["0-opener.prompt.j2"]

    def test_the_shipped_one_is_answered_the_built_in_way(self, tmp_path):
        with patch.object(sequences, "operator_dir", return_value=tmp_path):
            assert sequences.cold().reply is None

    def test_an_operator_copy_wins_whole(self, tmp_path):
        write_folder(tmp_path / "cold", {"0-mine.prompt.j2": "Mine.", "1-also-2d.prompt.j2": "Also mine."})

        with patch.object(sequences, "operator_dir", return_value=tmp_path):
            cold = sequences.cold()

        assert [step.name for step in cold.steps] == ["mine", "also"]


@pytest.mark.parametrize("name,days", [("after-a-demo", [1, 3, 5]),
                                       ("buying-a-business", [0, 7, 15])])
def test_the_example_folders_load(name, days):
    folder = sequences.SHIPPED_DIR.parent.parent / "examples" / "sequences" / name

    assert [step.days for step in load(folder, name).steps] == days


class TestKey:
    """What `--sequence` turns into: the name a deal records and a later run loads."""

    def test_no_folder_is_cold(self):
        assert sequences.key(None) == sequences.COLD

    def test_a_folder_is_its_name_wherever_it_sits(self, tmp_path, monkeypatch):
        write_folder(tmp_path, {"0-a.prompt.j2": "x"})
        monkeypatch.chdir(tmp_path.parent)

        assert sequences.key(tmp_path.name) == tmp_path.name

    def test_the_same_sequence_moved_keeps_its_name(self, tmp_path):
        """A rebuilt image puts the folder elsewhere; its deals must still be its deals."""
        old, new = tmp_path / "old" / "relaunch", tmp_path / "new" / "relaunch"
        for folder in (old, new):
            write_folder(folder, {"0-a.prompt.j2": "x"})

        before = sequences.key(str(old))
        sequences._FOLDERS.clear()  # the next run, in a fresh process

        assert sequences.key(str(new)) == before == "relaunch"

    def test_two_folders_under_one_name_in_one_run_are_refused(self, tmp_path):
        for parent in ("a", "b"):
            write_folder(tmp_path / parent / "relaunch", {"0-a.prompt.j2": "x"})
        sequences.key(str(tmp_path / "a" / "relaunch"))

        with pytest.raises(SequenceError, match="already named"):
            sequences.key(str(tmp_path / "b" / "relaunch"))

    def test_a_folder_named_cold_is_refused(self, tmp_path):
        write_folder(tmp_path / "cold", {"0-a.prompt.j2": "x"})

        with pytest.raises(SequenceError, match="built-in"):
            sequences.key(str(tmp_path / "cold"))

    def test_a_bad_folder_fails_when_it_is_named(self, tmp_path):
        write_folder(tmp_path, {"0-a.prompt.j2": "x", "2-b-1d.prompt.j2": "y"})

        with pytest.raises(SequenceError, match="step 1 is missing"):
            sequences.key(str(tmp_path))

    def test_a_missing_folder_fails_when_it_is_named(self, tmp_path):
        with pytest.raises(SequenceError, match="no such sequence folder"):
            sequences.key(str(tmp_path / "nope"))


class TestForDeal:
    """A deal's name back to its folder, on a later run."""

    def test_the_folder_this_run_named_wins(self, tmp_path):
        name = sequences.key(str(write_folder(tmp_path, {"0-a.prompt.j2": "x"})))

        assert sequences.for_deal(SimpleNamespace(sequence=name)).first.name == "a"

    def test_a_deal_is_looked_up_by_the_name_it_records(self, tmp_path):
        name = sequences.key(str(write_folder(tmp_path, {"0-a.prompt.j2": "x"})))

        assert sequences.for_deal(SimpleNamespace(sequence=name)) == sequences.named(name)
        assert sequences.named(sequences.COLD).name == sequences.COLD

    def test_an_unnamed_run_finds_it_in_the_operator_folder(self, tmp_path):
        write_folder(tmp_path / "relaunch", {"0-kept.prompt.j2": "x"})

        with patch.object(sequences, "operator_dir", return_value=tmp_path):
            sequence = sequences.for_deal(SimpleNamespace(sequence="relaunch"))

        assert sequence.first.name == "kept"

    def test_a_name_with_no_folder_says_to_name_it(self, tmp_path):
        with patch.object(sequences, "operator_dir", return_value=tmp_path), \
                pytest.raises(SequenceError, match="--sequence"):
            sequences.for_deal(SimpleNamespace(sequence="relaunch"))
