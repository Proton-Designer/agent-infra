"""Lesson from review (NEEDS-ANSWER, twice): a change to the word rule must never hide a request to the owner. Every sentence
here asks for something and has no question mark to save it. Whoever changes the rule adds to this list and never removes from
it. The sentences are made up."""

from __future__ import annotations

import pytest

from hub.console.answerable import asks

pytestmark = pytest.mark.guard

ALWAYS_ASKS = (
    # "please" as the last word (hidden once)
    "Restart it, please.",
    "Close the window and open it again, please.",
    "The key is the one thing left, please.",
    "Send the photo when you can, please!",
    "Look at the plan, please.",
    "Start it again once it has cooled, please.",
    # a request that begins like an open offer (hidden once)
    "If you want me to go ahead, say so.",
    "If it is right, say so and I send it.",
    "If you want it today, tell me.",
    "If there is a day that suits you, tell me.",
    "If you'd like me to start, just say so.",
    "If anything in the list is yours, let me know.",
    "If you want the order placed, just say so.",
    # plain ones
    "Can you look at the plan",
    "I cannot sign in on that machine",
    "Approve the order before noon.",
)


def test_none_of_these_is_hidden():
    assert [s for s in ALWAYS_ASKS if not asks(s)] == []
