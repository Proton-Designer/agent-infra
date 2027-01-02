# When the model refuses a task

Off by default. On: `HUB_REFUSAL_ROUTE=1` and a restart of the hub. Off again: remove the line and restart. While it is off no conversation
file is looked at for refusals, nothing is kept and no button is shown.

## What happens

1. **Noticing.** A turn of a team member ends and the model itself refused it. The member's machine tells the hub five facts: which
   agent, which model, what kind, when, and (the hub adds this) which card was in work. Never a word of the conversation.
2. **The card waits for its team's lead**, with "the model refused this task". The lead gets one message. A second refusal of the same card
   changes the count on that wait and sends nothing. If the agent had no card in work, only the line is kept.
3. **One press: "Give it to another model".** On the card in the console for Ayman; `hub-card another-model <card id>` for the lead.
   Without the press nothing happens. An agent cannot press it for its own card or its own refusal, also when it is the lead: then only
   Ayman can.
4. **The answer is a file on the card**, marked "by another model, not checked". The card keeps waiting until the lead has read it and
   says how it goes on.

The lead does not have to press. Saying the task in other words, splitting it or dropping it is often the better answer.

## What counts as a refusal

Only the sign the Claude API itself gives: an answer with `stop_reason: "refusal"`
([documentation](https://platform.claude.com/docs/en/build-with-claude/refusals-and-fallback), read on 2 January 2027). The kind comes from the same
answer. Not noticed:

- Claude saying no in its own words. There is no certain sign for that, and the hub does not guess from words.
- A refusal that Claude Code solved itself by asking another Claude model in the same turn
  ([documentation](https://code.claude.com/docs/en/model-config)). The task went on, so there is nothing to decide.
- A refusal inside a helper that an agent started. The agent hears of it and decides.
- A refusal that the hub hears of more than an hour later.

It was tried with made-up conversation lines only: no real refusal had been seen on the machine when this was built.

If an agent has several cards in progress, the newest one is taken, as on the team page. The lead sees which card waits and can correct it.

## This is not a way around a refusal

- The press is a person's decision, or the lead's for somebody else's card. The hub never presses.
- The other model's own rules stay as they are. It may refuse too. Nobody rewords the task to get past them.
- A refusal as harmful content (`general_harms`) is never given on. There is no button, and the hub refuses the request.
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

Then somebody writes a second implementation next to the stand-in, and it gets a review of its own: it would be the first part of this
that sends something out.

**What would then leave the machine with each press:** the title and the details of that one card, as they stand on it. Details can hold
names, file paths, links and pasted text, so read them first. **What would not:** the conversation, notes and comments on the card, other
cards, files, code, and who the agent is.

## Where it is

`hub_teams/refusals.py` (the machine's side), `hub/teams/refusals.py` (the hub's side), `hub/teams/other_model.py` (the stand-in), tables `refusals` and
`other_model_answers`. Every step is in the audit log: `task.refused`, `task.block`, `task.other_model`.
