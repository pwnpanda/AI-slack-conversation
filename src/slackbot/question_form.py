"""Claude's AskUserQuestion form, answered from Matrix replies.

The form is a TUI: one tab per question, plus a Submit tab when there is
more than one question. Typing a digit would land in the free-text field,
so a reply is translated into key presses instead:

- single choice: Down to the option, Enter (which also moves to the next tab)
- pick-any: Down to each option and Space to tick it, then Right
- own words: Down past the listed options to "Type something else", type,
  Enter; on a pick-any question one more Enter leaves its Next/Submit entry
- Submit tab (several questions) or Submit entry (ticked pick-any): Enter

Each reply answers the next unanswered question, so the form can be
filled in one message per question; several answers can also go in one
reply, one per line or as numbers on one line.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

CANCEL_REPLIES = frozenset({"cancel", "esc"})
_NUMBER_LIST = re.compile(r"^\d+(\s*[,+ ]\s*\d+)*$")


@dataclass(frozen=True)
class Question:
    text: str
    header: str
    options: tuple[tuple[str, str], ...]
    multi: bool


@dataclass(frozen=True)
class Keys:
    """Named keys to send to the pane."""

    keys: tuple[str, ...]


@dataclass(frozen=True)
class Text:
    """Text to type into the pane, followed by Enter."""

    text: str


Step = Keys | Text


def parse_questions(raw: Any) -> tuple[Question, ...]:
    """Read AskUserQuestion's `questions` input; () if any part is malformed."""
    if not isinstance(raw, list) or not raw:
        return ()
    questions: list[Question] = []
    for item in raw:
        if not isinstance(item, dict):
            return ()
        options = tuple(
            (str(o.get("label") or "").strip(), str(o.get("description") or "").strip())
            for o in item.get("options") or []
            if isinstance(o, dict) and str(o.get("label") or "").strip()
        )
        if not options:
            return ()
        questions.append(
            Question(
                text=str(item.get("question") or "").strip(),
                header=str(item.get("header") or "").strip(),
                options=options,
                multi=bool(item.get("multiSelect")),
            )
        )
    return tuple(questions)


def questions_to_json(questions: tuple[Question, ...]) -> list[dict[str, Any]]:
    """Inverse of parse_questions, for storing the form in the registry."""
    return [
        {
            "question": q.text,
            "header": q.header,
            "multiSelect": q.multi,
            "options": [{"label": label, "description": desc} for label, desc in q.options],
        }
        for q in questions
    ]


def format_questions(questions: tuple[Question, ...]) -> str:
    """Render the form as a Matrix message that explains how to answer."""
    lines: list[str] = []
    for number, q in enumerate(questions, start=1):
        title = f"{q.header} — {q.text}" if q.header else q.text
        hint = " _(pick any, e.g. `1,3`)_" if q.multi else ""
        lines.append(f"**{number}. {title}**{hint}" if len(questions) > 1 else f"**{title}**{hint}")
        for index, (label, desc) in enumerate(q.options, start=1):
            lines.append(f"  {index}. {label} — {desc}" if desc else f"  {index}. {label}")
        lines.append("")
    if len(questions) == 1:
        lines.append("_Reply with the option number, or answer in your own words._")
    else:
        lines.append(
            "_Answer one question per reply, in order: an option number, numbers like "
            "`1,3` for pick-any, or your own words. Several at once also works: one answer "
            "per line, or all numbers on one line like `2 1 1,3`._"
        )
    lines.append("_Reply `cancel` to dismiss the form._")
    return "\n".join(lines)


def next_question_hint(questions: tuple[Question, ...], answered: int) -> str:
    """Tell the user which question their next reply answers."""
    q = questions[answered]
    return (
        f"Answered {answered} of {len(questions)}. Next: **{answered + 1}. "
        f"{q.header or q.text}** — reply with a number or your own words."
    )


def plan_answer(
    reply: str, questions: tuple[Question, ...], answered: int = 0
) -> tuple[list[Step], int]:
    """Translate *reply* into pane input.

    Returns the steps and how many questions are answered afterwards. The
    form is submitted with the step that answers the last question.
    """
    remaining = questions[answered:]
    steps: list[Step] = []
    for q, answer in zip(remaining, _split_answers(reply, len(remaining)), strict=False):
        steps.extend(_plan_multi(q, answer) if q.multi else _plan_single(q, answer))
        answered += 1
    finished = answered == len(questions)
    # The Submit tab of a multi-question form, and the Submit entry a ticked
    # lone pick-any question ends on, both need a final Enter. Every other
    # answer path has already submitted with its own Enter.
    ends_on_submit = len(questions) > 1 or steps[-1] == Keys(_TICKS_DONE)
    if finished and ends_on_submit:
        steps.append(Keys(("Enter",)))
    return steps, answered


def _split_answers(reply: str, remaining: int) -> list[str]:
    lines = [line.strip() for line in reply.splitlines() if line.strip()]
    if remaining > 1 and len(lines) == remaining:
        return lines
    tokens = " ".join(lines).split()
    if remaining > 1 and len(tokens) == remaining and all(_NUMBER_LIST.match(t) for t in tokens):
        return tokens
    return [" ".join(lines)]


def _plan_single(q: Question, answer: str) -> list[Step]:
    if answer.isdigit() and 1 <= int(answer) <= len(q.options):
        return [Keys(("Down",) * (int(answer) - 1) + ("Enter",))]
    return [Keys(("Down",) * len(q.options)), Text(answer)]


_TICKS_DONE = ("Right",)


def _plan_multi(q: Question, answer: str) -> list[Step]:
    picks = _picks(answer, len(q.options))
    if picks is None:
        return [Keys(("Down",) * len(q.options)), Text(answer), Keys(("Enter",))]
    keys: list[str] = []
    cursor = 1
    for pick in picks:
        keys.extend(["Down"] * (pick - cursor))
        keys.append("Space")
        cursor = pick
    return [Keys(tuple(keys)), Keys(_TICKS_DONE)]


def _picks(answer: str, option_count: int) -> list[int] | None:
    """Option numbers in *answer*, or None if it is not a list of valid numbers."""
    if not _NUMBER_LIST.match(answer):
        return None
    picks = sorted({int(n) for n in re.split(r"[,+ ]+", answer)})
    if picks[0] < 1 or picks[-1] > option_count:
        return None
    return picks
