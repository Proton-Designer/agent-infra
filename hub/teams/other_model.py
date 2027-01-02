"""Item 41: "another model", the one that gets a card Claude refused after a person pressed the button.

One interface and one implementation: a stand-in that runs in this process, answers with a file and sends nothing anywhere. There is
no account, no key and no provider here. What Ayman would have to choose first, and what would then leave this machine, is in
docs/runbooks/refusal-route.md. This file may not import anything that can reach a network or start a program
(tests/teams/test_refusals.py holds it to that)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class Card:
    """All that another model is ever given: what was written on the card. Never the conversation."""

    title: str
    details: str


@dataclass(frozen=True)
class Answer:
    text: str  # Markdown; it becomes the file on the card


class OtherModel(Protocol):
    name: str
    sends_to: (
        str | None
    )  # None: it stays on this machine. Else who gets the title and the details, in words Ayman reads

    async def answer(self, card: Card) -> Answer: ...


class StandIn:
    name = "stand-in on this machine"
    sends_to: str | None = None

    async def answer(self, card: Card) -> Answer:
        return Answer(
            "# A test answer, not real work\n\n"
            "No other model is connected yet. This file shows where its answer would be.\n\n"
            f"It was given the card's title and {len(card.details)} characters of details, and nothing else. "
            "Nothing left this machine.\n\n"
            f"Title: {card.title}\n"
        )


def where(model: OtherModel) -> str:
    """Beside the button, before he presses."""
    if model.sends_to is None:
        return "It stays on this Mac."
    return f"It sends the title and details to {model.sends_to}."


def chosen() -> OtherModel:
    return StandIn()
