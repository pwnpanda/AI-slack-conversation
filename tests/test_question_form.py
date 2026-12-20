import pytest

from slackbot.question_form import (
    Keys,
    Question,
    Text,
    format_questions,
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
    assert plan_answer("2", (COLOR,)) == [Keys(("Down", "Enter"))]


def test_first_option_is_just_enter() -> None:
    assert plan_answer("1", (COLOR,)) == [Keys(("Enter",))]


def test_free_text_answer_goes_into_type_something_field() -> None:
    assert plan_answer("mango please", (COLOR,)) == [
        Keys(("Down", "Down", "Down")),
        Text("mango please"),
    ]


def test_out_of_range_number_on_single_question_is_free_text() -> None:
    assert plan_answer("7", (COLOR,)) == [Keys(("Down", "Down", "Down")), Text("7")]


def test_multi_question_form_answers_each_tab_then_submits() -> None:
    assert plan_answer("2 1,3", (COLOR, PETS)) == [
        Keys(("Down", "Enter")),
        Keys(("Space", "Down", "Down", "Space", "Right")),
        Keys(("Enter",)),
    ]


def test_one_answer_per_line_allows_free_text_in_a_form() -> None:
    assert plan_answer("use purple\n3", (COLOR, PETS)) == [
        Keys(("Down", "Down", "Down")),
        Text("use purple"),
        Keys(("Down", "Down", "Space", "Right")),
        Keys(("Enter",)),
    ]


def test_multi_select_accepts_plus_and_ignores_duplicates() -> None:
    assert plan_answer("3+1+3", (PETS,)) == [
        Keys(("Space", "Down", "Down", "Space", "Right")),
        Keys(("Enter",)),
    ]


@pytest.mark.parametrize(
    ("reply", "fragment"),
    [
        ("2", "2 questions"),
        ("1 2 3", "2 questions"),
        ("2 cats", "2 questions"),
        ("1\n9", "1 to 3"),
        ("1\nsome cats", "1 to 3"),
    ],
)
def test_unusable_reply_returns_hint(reply: str, fragment: str) -> None:
    result = plan_answer(reply, (COLOR, PETS))
    assert isinstance(result, str)
    assert fragment in result


def test_blank_lines_are_ignored() -> None:
    assert plan_answer("\n2\n\n1\n", (COLOR, PETS))[0] == Keys(("Down", "Enter"))
