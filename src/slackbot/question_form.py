"""Claude's AskUserQuestion form, answered from a Matrix reply.

The form is a TUI: one tab per question, plus a Submit tab when there is
more than one question. Typing a digit would land in the free-text field,
so a reply is translated into key presses instead:

- single choice: Down to the option, Enter (which also moves to the next tab)
- free text: Down past the listed options to "Type something else", type, Enter
- multiple choice: Down to each option and Space to tick it, then Right
- Submit tab (several questions) or Submit entry (one pick-any question): Enter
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
        lines.append("_Reply with the option number, or write your own answer._")
    else:
        lines.append(
            "_Reply with one answer per line (a number, numbers for pick-any, or your own "
            "words), or all numbers on one line like `2 1 1,3`._"
        )
    lines.append("_Reply `cancel` to dismiss the form._")
    return "\n".join(lines)


def plan_answer(reply: str, questions: tuple[Question, ...]) -> list[Step] | str:
    """Translate *reply* into pane input, or return a hint explaining the format."""
    answers = _split_answers(reply, len(questions))
    if answers is None:
        return (
            f"This form has {len(questions)} questions. Reply with one answer per line, "
            f"or {len(questions)} numbers on one line."
        )
    steps: list[Step] = []
    for q, answer in zip(questions, answers, strict=True):
        planned = _plan_multi(q, answer) if q.multi else _plan_single(q, answer)
        if isinstance(planned, str):
            return planned
        steps.extend(planned)
    # A form with several questions ends on a Submit tab, and a lone pick-any
    # question ends on a Submit entry; both need a final Enter.
    if len(questions) > 1 or questions[0].multi:
        steps.append(Keys(("Enter",)))
    return steps


def _split_answers(reply: str, count: int) -> list[str] | None:
    lines = [line.strip() for line in reply.splitlines() if line.strip()]
    if len(lines) == count:
        return lines
    if len(lines) != 1:
        return None
    tokens = lines[0].split()
    if len(tokens) == count and all(_NUMBER_LIST.match(t) for t in tokens):
        return tokens
    return None


def _plan_single(q: Question, answer: str) -> list[Step]:
    if answer.isdigit() and 1 <= int(answer) <= len(q.options):
        return [Keys(("Down",) * (int(answer) - 1) + ("Enter",))]
    return [Keys(("Down",) * len(q.options)), Text(answer)]


def _plan_multi(q: Question, answer: str) -> list[Step] | str:
    hint = f"{q.header or q.text}: pick option numbers 1 to {len(q.options)}, e.g. `1,3`."
    if not _NUMBER_LIST.match(answer):
        return hint
    picks = sorted({int(n) for n in re.split(r"[,+ ]+", answer)})
    if picks[0] < 1 or picks[-1] > len(q.options):
        return hint
    keys: list[str] = []
    cursor = 1
    for pick in picks:
        keys.extend(["Down"] * (pick - cursor))
        keys.append("Space")
        cursor = pick
    keys.append("Right")
    return [Keys(tuple(keys))]
