import pytest

from slackbot.question_form import (
    Keys,
    Question,
    Text,
    format_questions,
    next_question_hint,
    parse_questions,
    plan_answer,
)

COLOR = Question(
    text="Which color?",
    header="Color",
    options=(("Red", "warm"), ("Green", ""), ("Blue", "")),
    multi=False,
)
PETS = Question(
    text="Which pets?",
    header="Pets",
    options=(("Cat", ""), ("Dog", ""), ("Fish", "")),
    multi=True,
)


def test_parse_questions_reads_claude_tool_input() -> None:
    raw = [
        {
            "question": "Which color?",
            "header": "Color",
            "multiSelect": False,
            "options": [{"label": "Red", "description": "warm"}, {"label": "Green"}],
        }
    ]
    assert parse_questions(raw) == (
        Question("Which color?", "Color", (("Red", "warm"), ("Green", "")), False),
    )


@pytest.mark.parametrize(
    "raw",
    [None, [], "x", [{"question": "q", "options": []}], [{"question": "q"}], [42]],
)
def test_parse_questions_rejects_malformed_input(raw: object) -> None:
    assert parse_questions(raw) == ()


def test_format_lists_every_question_with_numbered_options() -> None:
    text = format_questions((COLOR, PETS))
    assert "**1. Color — Which color?**" in text
    assert "1. Red — warm" in text
    assert "3. Fish" in text
    assert "pick any" in text
    assert "`cancel`" in text


def test_single_choice_answer_moves_down_then_enter() -> None:
    assert plan_answer("2", (COLOR,)) == ([Keys(("Down", "Enter"))], 1)


def test_first_option_is_just_enter() -> None:
    assert plan_answer("1", (COLOR,)) == ([Keys(("Enter",))], 1)


def test_own_words_go_into_type_something_field() -> None:
    assert plan_answer("mango please", (COLOR,)) == (
        [Keys(("Down", "Down", "Down")), Text("mango please")],
        1,
    )


def test_out_of_range_number_on_single_question_is_own_words() -> None:
    assert plan_answer("7", (COLOR,)) == ([Keys(("Down", "Down", "Down")), Text("7")], 1)


def test_lone_pick_any_question_ticks_then_submits() -> None:
    assert plan_answer("3+1+3", (PETS,)) == (
        [Keys(("Space", "Down", "Down", "Space")), Keys(("Right",)), Keys(("Enter",))],
        1,
    )


def test_own_words_on_lone_pick_any_question_submit_with_their_enter() -> None:
    reply = "Yes to 1, 2 and 3; block rm -rf /"
    assert plan_answer(reply, (PETS,)) == (
        [Keys(("Down", "Down", "Down")), Text(reply), Keys(("Enter",))],
        1,
    )


def test_single_line_reply_answers_only_the_current_question() -> None:
    assert plan_answer("green, but darker", (COLOR, PETS)) == (
        [Keys(("Down", "Down", "Down")), Text("green, but darker")],
        1,
    )


def test_last_question_reply_submits_the_form() -> None:
    assert plan_answer("1,3", (COLOR, PETS), answered=1) == (
        [Keys(("Space", "Down", "Down", "Space")), Keys(("Right",)), Keys(("Enter",))],
        2,
    )


def test_own_words_on_pick_any_tab_leave_it_with_enter() -> None:
    steps, answered = plan_answer("only the cat", (COLOR, PETS), answered=1)
    assert steps == [
        Keys(("Down", "Down", "Down")),
        Text("only the cat"),
        Keys(("Enter",)),
        Keys(("Enter",)),
    ]
    assert answered == 2


def test_all_numbers_on_one_line_answer_every_remaining_question() -> None:
    assert plan_answer("2 1,3", (COLOR, PETS)) == (
        [
            Keys(("Down", "Enter")),
            Keys(("Space", "Down", "Down", "Space")),
            Keys(("Right",)),
            Keys(("Enter",)),
        ],
        2,
    )


def test_one_answer_per_line_mixes_numbers_and_own_words() -> None:
    steps, answered = plan_answer("use purple\n3", (COLOR, PETS))
    assert steps == [
        Keys(("Down", "Down", "Down")),
        Text("use purple"),
        Keys(("Down", "Down", "Space")),
        Keys(("Right",)),
        Keys(("Enter",)),
    ]
    assert answered == 2


def test_multi_line_reply_that_does_not_match_the_count_is_one_answer() -> None:
    steps, answered = plan_answer("first line\nsecond line\nthird", (COLOR, PETS))
    assert steps[-1] == Text("first line second line third")
    assert answered == 1


def test_number_count_mismatch_is_own_words_for_current_question() -> None:
    assert plan_answer("1 2 3", (COLOR, PETS))[1] == 1


def test_next_question_hint_names_the_question() -> None:
    assert "Next: **2. Pets**" in next_question_hint((COLOR, PETS), 1)
