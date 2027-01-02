"""Which messages ask the owner: real shapes that reviews found wrong, made neutral, each with its right answer.

A change to the rule in hub/console/answerable.py that hides a request, or puts an announcement on the board, is seen at the
hand-in. One hidden request is worse than one announcement too many: when a new case is unsure, it asks. The rule reads
English (and any question mark of the Latin script)."""

from __future__ import annotations

import pytest

from hub.console.answerable import asks_now

ASKS = (
    # a polite ending
    "Restart the server, please.",
    "Send me the photo of the receipt, please.",
    "Log in on that computer once, please.",
    "One word from you before Friday, please.",
    "Your turn, please!",
    "Please look at the picture and say which one.",
    "please https://example.invalid/form",
    # an offer that waits for a go-ahead
    "If you want me to go ahead, say so.",
    "If you would like me to deploy tonight, tell me.",
    "If it is OK to delete the old copy, let me know.",
    "If you see no problem, say so and I deploy.",
    "Anything above 50 dollars needs your OK, let me know.",
    "Anything else I need from you: the account name, let me know.",
    "If you want the blue one instead of the red one, tell me before I order.",
    # a plain question or request
    "Should I send it tonight?",
    "Can you open the page once",
    "Let me know which day suits you.",
    "Two options are ready, pick one.",
    "I cannot sign in, the code went to your phone.",
    "The payment page is waiting for its one-time code.",
    "Waiting on your approval to publish.",
    "Everything is built. I need your decision on the name.",
    "Blocked until you add the key.",
    # "nothing from you" does not settle what else the line asks
    "From you: nothing yet, but can you check the size?",
    "Nothing is needed from you yet, but please keep the laptop open.",
    # one signal each: taking any one word out of the rule turns one of these silent
    "Is the blue one right?",
    "Could you open the page once",
    "Would you take the early one",
    "Will you be there at noon",
    "Do you want the blue one",
    "Should we send it tonight",
    "Shall we send it tonight",
    "Your call on the name.",
    "The form needs your signature.",
    "One number from you and it is done.",
    "On hold until you are back.",
    "The order is blocked.",
    "I am stuck on the second step.",
    "I can't open the page.",
    "A new password is needed.",
    "Approve the order.",
    "Confirm the date.",
    "Decide on the name before noon.",
    "Choose a colour.",
    "Reply with the number.",
    "The answer to my last message is still open.",
    "Sign in on that computer once.",
    "Should I send it tonight",
    "Shall I send it tonight",
    "Your OK on the price is the last step.",
    "Your okay on the price is the last step.",
    "Your yes is the last step.",
    "Your approval is the last step.",
    "Your decision is the last step.",
    "Your answer is the last step.",
    "This one needs you.",
    "I cannot open the page.",
    "We cannot open the page.",
)
ASKS_NOT = (
    "Released. All checks are green.",
    "The report is ready in the shared folder.",
    "Merged and live since this morning.",
    "I moved the old files to the archive.",
    "The build is waiting for its tests.",
    "Three cards waiting to run.",
    "Nothing needed from you.",
    "Nothing else is needed from you right now.",
    "No action needed.",
    "No reply required.",
    "No need to reply.",
    "From you: nothing.",
    "From you: nothing for now.",
    "What is done: the backup ran. From you: nothing tonight.",
    "The boxes are on the shelf. Still paper labels only, please.",
    "The disk has 20 GB free.",
    "Tests passed, 210 of 210.",
    "Good night.",
)


@pytest.mark.guard
def test_the_list_is_long_enough_to_mean_something():
    assert len(ASKS) + len(ASKS_NOT) >= 40 and not set(ASKS) & set(ASKS_NOT)


@pytest.mark.guard
@pytest.mark.parametrize("said", ASKS)
def test_a_request_is_never_hidden(said: str):
    assert asks_now(said), said


@pytest.mark.guard
@pytest.mark.parametrize("said", ASKS_NOT)
def test_an_announcement_is_not_a_request(said: str):
    assert not asks_now(said), said
