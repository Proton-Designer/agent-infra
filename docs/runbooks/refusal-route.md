# When the model refuses a task

Off by default. On: `HUB_REFUSAL_ROUTE=1` and a restart of the hub. Off again: remove the line and restart. While it is off no conversation
file is looked at for refusals, nothing is kept and no button is shown.

## What happens

1. **Noticing.** A turn of a team member ends and the model itself refused it. The member's machine tells the hub five facts: which
   agent, which model, what kind, when, and (the hub adds this) which card was in work. Never a word of the conversation.
2. **The card waits for its team's lead**, with "the model refused this task". The lead gets one message. A second refusal of the same card
   changes the count on that wait and sends nothing. If the agent had no card in work, only the line is kept.
3. **One press: "Give it to another model".** Only Ayman has it, on the card in the console, for every model. No lead, no other agent and not
   the hub can press, and there is no command and no `/v1` route for it. Without the press nothing happens. Beside the button stands whether the card stays on this Mac or to whom it is sent.
4. **The answer is a file on the card**, marked "by another model, not checked". The lead gets one message. The card keeps waiting until the
   lead has read the answer and says how it goes on. No answer within a minute counts as failed (also when the hub restarted in the
   middle, after two minutes), and the button comes back.

**The button is there only for refusals of the kind "computer security" (`cyber`).** Work on one's own systems is what gets refused by
mistake. With any other kind, a kind that was not said, or a kind that is new, the card says "The model refused this. It is not given on:
change the task or drop it." One such refusal among several is enough. The list is `MAY_BE_GIVEN` in `hub/teams/refusals.py`: it names
what may be given on, so whatever nobody thought of may not.

The lead can always change the task, split it or drop it. That is often the better answer.

## What counts as a refusal

Only the sign the Claude API itself gives: an answer with `stop_reason: "refusal"`
([documentation](https://platform.claude.com/docs/en/build-with-claude/refusals-and-fallback), read on 2 January 2027). The kind comes from the same
answer. Not noticed:

- Claude saying no in its own words. There is no certain sign for that, and the hub does not guess from words.
- A refusal that Claude Code solved itself by asking another Claude model in the same turn
  ([documentation](https://code.claude.com/docs/en/model-config)). The task went on, so there is nothing to decide.
- A refusal inside a helper that an agent started. The agent hears of it and decides.

A line on the card, but no stop: a refusal after which the agent's next turn went well, and one that the hub hears of more than an hour
later. Older than a day: nothing.

If a request is refused twice in one turn, the worst kind counts, not the last one.

It was tried with the real program (Claude Code 2.1.358) and a made-up refusal: a stand-in for the API on the same machine that refuses. No real
refusal had been seen here when this was built.

If an agent has several cards in progress, the newest one is taken, as on the team page. The lead sees which card waits and can correct it.

## This is not a way around a refusal

- The press is a person's decision: Ayman's. The hub never presses.
- The other model's own rules stay as they are. It may refuse too. Nobody rewords the task to get past them.
- Only the kind "computer security" can be given on. For all others there is no button, and the hub refuses the request.
- A refusal can be the only sign that a task was badly cut or should not be done. Read the card before you press.

## Today: a stand-in

`hub/teams/other_model.py` has one place for "another model" and one thing in it: a stand-in. It runs inside the hub, answers with a test
file that says so, and sends nothing anywhere. There is no account, no key and no provider in the code.

## Needs Ayman, before a real model can be connected

Nothing of this is prepared or chosen. It needs, in this order:

1. **Whether it is worth it.** Look at how many refusals were kept after some weeks. With almost none, leave the stand-in.
2. **Which model, from which provider.** And what was meant by the name given for it at first.
3. **The provider's terms.** Is use by a program allowed on that plan? In which country is the text handled? How long is it kept? Is it
   used for training?
4. **An account and a way to pay**, with a limit per day and per month.
5. **A key**, put into the Keychain of the hub's machine by Ayman. Never in a file of this repository or in a message.
6. **Which teams may use it.** Cards of some teams may hold things that should not leave the machine.

Then somebody writes a second implementation next to the stand-in. It has to say to whom it sends (`sends_to`), which the page shows beside the
button. It gets a review of its own: it would be the first part of this
that sends something out.

Two things to build or settle on that day, not before:

- **The press carries a fingerprint** of the title, the details and `sends_to`, as Ayman saw them. `give` refuses when it is not the same any
  more: a card can be edited, or another model chosen, between the page being opened and the press. Today nothing is sent, so it does
  not matter yet.
- **"The next turn went well" can be about something else.** A ring or a short question that the agent answers before its machine's next
  report also counts as such a turn (`over`). Then the refused card is not stopped and only has its line. Decide whether that is enough.

**What would then leave the machine with each press:** the title and the details of that one card, as they stand on it. Details can hold
names, file paths, links and pasted text, so read them first. **What would not:** the conversation, notes and comments on the card, other
cards, files, code, and who the agent is.

## Where it is

`hub_teams/refusals.py` (the machine's side), `hub/teams/refusals.py` (the hub's side), `hub/teams/other_model.py` (the stand-in), tables `refusals` and
`other_model_answers`. Every step is in the audit log: `task.refused`, `task.block`, `task.other_model`.
