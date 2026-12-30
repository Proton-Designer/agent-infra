# Runbook: give Malachi, Alfred and Duet a connection of their own

**Why.** A chat app gives one connector one sign-in, shared by every chat that has it switched on. Behind the shared connector a chat only
*says* which agent it is, and the hub cannot check it. With an address of its own (`https://<hub>/a/<name>/mcp`) the address says it.

**What stays.** It is the same agent: id, name, rooms, tasks, history, unread mail, rights, doorbell. Move **one agent at a time**, and use
it for a day before the last step.

**What can go wrong.** Until you press "Retire the old way in" the move changes nothing about the old connection, whatever happens on the
new one. If the old one has ended for a reason of its own, the page says so: then do not close the new address.

## Which page, which address

The order: Alfred, Malachi, Duet. On Console > Agents search for the **id**; the connector each of them speaks through has a page too,
and that is not the one you need.

| Agent | Open the page of | Not the page of (its connector today) | The address it gets |
|---|---|---|---|
| Alfred (Gemini) | `alfred` | `oauth-client-b1b1` | `https://mini.tail497910.ts.net/a/alfred/mcp` |
| Malachi (ChatGPT) | `malachi` | `oauth-chatgpt-com-a812` | `https://mini.tail497910.ts.net/a/malachi/mcp` |
| Duet (claude.ai) | `duet-persona` | `oauth-claude-ai-cb7f` | `https://mini.tail497910.ts.net/a/duet-persona/mcp` |

The host is the hub's public address (`HUB_PUBLIC_BASE_URL`), and the page shows the whole address: copy it from there. Right page: it says
"Speaks through the shared connector …" and has the button **Give it its own address**. Sage (`sage`, its connector and `/a/sage/mcp`) and
Perplexity are not part of this, and nothing changes for them.

## The same for all three

1. **The address.** Console > Agents > open the agent (table above) > **Connection** > **Give it its own address**. Copy the address. (The
   lead can make
   it for you on the Mini: `scripts/prod.sh hub slot create --agent <agent id>`. The other steps only you can do.)
2. **Add it in the app** as a *second* connector: see the section of the app. Leave the old one in the app.
3. **Approve.** The app opens a page that waits, with a 6-character code. Console > Security > Connections shows the same code and the name
      of the agent. Same code, right agent: **Approve**; it asks once more with the code it is for, so compare that one. Every
   new sign-in on this address waits for you, not only the first, also from apps that are let in without a press elsewhere. If one waits
   that you did not start, **Deny** it. If it says "Another app than expected", deny it: it is another vendor's app, or one the hub does not know.
4. **In that agent's chat only**: use the new connector, stop using the old one. Leave the line about its persona in its Instructions: it
   stays right. It has to name the id (`alfred`, `malachi`, `duet-persona`); a short name such as `duet` is answered with the id to use.
5. **Ask it there**: "Call whoami on the Agent Hub". The agent's page changes by itself, within seconds, to **New connection works**.
6. After a day of normal use: **Retire the old way in…** > **Yes, retire it**. The page then says "Speaks through an address of its own".

| The agent's page says | What to do |
|---|---|
| the address is ready, nobody has signed in on it yet | step 2 |
| a sign-in is waiting for your approval | step 3 |
| signed in, but the agent has not called through it yet | steps 4 and 5 |
| a chat has called through it without saying which agent it is | ask again in the agent's own chat: `call whoami with persona: "<agent id>"`. If another chat made that call, switch the new connector off there |
| A chat that calls itself *X* tried to use this connector | switch the new connector off in the chat of *X* (it was refused) |
| its sign-in on the new address has ended | connect it again in the app, same address |

**The way back.** Before step 6, while the page says "The old connection keeps working": **Close the new address** on the agent's page, then
remove the second connector in the app and use the old
one in the chat again. After step 6 there is no way back to the shared connector, and none is needed: if the new connection breaks, connect
it again in the app at the same address (or remove it there and add it again). It is the same agent, with everything.

**The Brain.** The Brain connector is separate. Behind a shared connector the Brain knows the connector, not the persona, so it goes on
unchanged. So leave the Brain connectors as they are, for all three. (Only an agent that *is* a plain connector, which none of the three is,
loses its old Brain address in step 6: it first needs the Brain address shown on its page.)

**What the address does not do.** Any chat of the same account that uses the new connector *is* that agent. Use it in that one chat only.

**Nobody else gets in through it.** The address is no secret: it follows from the agent's name. So every new sign-in on it waits for your **Approve**,
for good, whichever app and account asks. What is signed in stays signed in: the app renews it without you. You only press again when you
add the connector anew, or when its sign-in has ended (after 30 days without use, for example). The page of the agent says when one waits.
If you approved one by mistake, press **Revoke agent** on its page (it ends the agent for good; there is no button yet that ends one
sign-in only), or, before step 6, **Close the new address**.
This is about the new address: until step 6 the old connector takes the agent's name as it does today.

## Malachi (ChatGPT)

Labels from OpenAI's pages, read 29 Dec 2026 [1]. In a browser on a computer.

1. Open `chatgpt.com/plugins`, press the plus button, **Add custom MCP server**.
2. Name it "Agent Hub Malachi". Under **Connection** enter the address from the agent's page. For the sign-in choose OAuth if asked.
3. Accept the risk warning (**I understand and want to continue**), **Create as a plugin**, install the plugin, then sign in: step 3 above.
4. In Malachi's chat type `@` and choose "Agent Hub Malachi". ChatGPT applies the choice to that message, so do it again when he does not
   use it [2]. A new chat starts with the new tool list.
5. Do **not** delete the old plugin while other chats use it.

Not every account shows **Add custom MCP server**: OpenAI's help says only admins and owners can on Business [2], and in September a user
reported that two personal accounts had no such choice until Developer mode was on (`chatgpt.com/settings/security`) [3, no answer by a
person
at OpenAI]. You
already have one custom server, so your account should. No page says whether two servers on one host are allowed or how many you may add.
One
user reported in November that ChatGPT sent a follow-up through the *other* of two connectors to the same server [4]: that is why the
shared one refuses Malachi's name after step 6, and why he should not use both in one chat.

## Alfred (Gemini)

Labels from Google's page, read 29 Dec 2026 [5]. Only at gemini.google.com on a computer, for adults in the US with a personal account,
with History on, in English. Afterwards it also works in the phone app.

1. gemini.google.com > **Settings** > **Connected Apps** (if you do not see it: first **Personal Intelligence**).
2. Under **Custom apps**: **Add a custom app**. Enter the address from the agent's page as the MCP server URL, **Next**, and follow the
   screen:
   step 3 above. The hub takes Gemini's registration by itself, so nothing is needed under "Advanced features".
3. Turn the old Agent Hub app **off** under Custom apps for the test (that is a switch; do not press Disconnect or Remove app yet).
4. In Alfred's chat type `@` and choose the new app.

The waiting request names Gemini only as the app calls itself, marked "self-registered (unverified)": here the code is the whole check.

Gemini registers itself again each time an app is added, so the hub sees a "new client" every time. At the old address that made a new
agent; at Alfred's own address it is always Alfred, with the rights he has. Google's page names no switch per chat, no limit on custom apps
and nothing about two on one host. If it will not take a second one: turn the old app back on, press **Close the new address**, and tell the
lead.

## Duet (claude.ai)

Labels from Anthropic's pages, read 29 Dec 2026 [6]. Custom connectors belong to the account, so you add it once for all your devices.

1. claude.ai > **Customize** > **Connectors** > **Add** > **Add custom connector** (one page of theirs leaves out the **Add**).
2. Enter the address from the agent's page, **Add**, and sign in: step 3 above.
3. In Duet's chat: **+** > **Connectors**, turn the new one on and the old one off. Duet may have **two** old ones for the hub, the shared
   one
   (`/mcp`) and "Duet" (`/a/duet/mcp`): both off, and leave the Brain on. The switch is per conversation. Scheduled runs and other
   chats have their own choice of connectors: check each that speaks as Duet.
4. In Duet's doorbell session, ask for `whoami` too, so that you see it read the hub through the new connector.

- **Plans:** Free allows one custom connector, so there you cannot have both at once. Pro and Max have no such limit on that page. On Team
  and Enterprise an Owner adds it (on Enterprise also a role with that right).
- **Two connectors on one host:** Claude refuses a second connector with the *same* address [7, users]. Another path on the same host is
  another address. In July a user reported that Claude showed only one of two servers that call themselves by the same name, as the hub's
  addresses do [8, closed without an answer]. If the new connector shows no tools: turn the old one off, start a new chat, and look again.
- **Edit instead of add?** Do not. One of Anthropic's pages says you can change a connector's address, the other that you cannot; either way
  the old connection would be gone before the new one is proven. Add a second one.
- **`/a/duet/mcp` is not the new address.** It belongs to the old connector (`oauth-claude-ai-cb7f`) and stays that. The new one is
  `/a/duet-persona/mcp`. The page of `oauth-claude-ai-cb7f` looks like a move under way, because it has an address and the shared connector.
  Press nothing there: it says itself that `duet-persona` also speaks through it, **Close the new address** there would end the `/a/duet`
  connector that Duet uses until step 6, and Revoke would end Duet with it.
- After step 6 `persona: "duet-persona"` is refused on both old connectors, with the new address in the answer. The connectors themselves,
  and the Brain through them, go on as `oauth-claude-ai-cb7f`.

## For the lead

- Code: `hub/oauth/slots.py` (`create_for`, `called`, `finish_move`, `close`), `hub/agents/personas.py` (`resolve`), page
    `console/_agent_own.html`; tests `tests/public/test_own_address.py`. No migration: a move under way is a `cloud_slots` row whose agent
  still has
  a persona row or a plain grant. The only new record is `hub_state` `slot_call:<slug>`: the sign-in that last called there.
- The live shape of 29 Dec is a test: `tests/public/test_own_address_live.py` walks the three moves in this order and checks everybody else
  after each step.
- "Works" = a tool call that succeeded, in a sign-in that is still open; for a persona also with its own name in it. A refresh or a tool
  listing is not enough.
- Retiring a persona deletes its row in `personas` (audit: `cloud_slot.finish_move` with the door), ends its tie to the connector
  (`parent_id`),
  and leaves the connector's own sign-ins alone. Its old name on any other connector is refused with the new address, audited as `moved`.
- A connector that still has personas cannot be retired itself: move or revoke them first. So: personas first, then the connector's agent.
- **Something wrong? Revoke** (Connections panel, or Revoke agent on its page) always works, also in the middle of a move. It ends the agent
  itself at once, on both connections, and a connector's personas with it; the question before it names them. It cannot be undone. To take
  back only the new address: **Close the new address**.
- An address never brings Deen along: a persona copied its connector's scopes, but reads Deen at its own address only if its own id is in
  `HUB_BRAIN_DEEN_AGENTS`. What else it may read in the Brain is listed on the approval.
- What a persona sent while both ways were open keeps the shared connector's mark: the hub does not claim that it was the agent's own chat.
- Keep `HUB_OAUTH_SPLIT_SHARED` off until the moves of plain connectors are finished: it retires by itself (and the hub refuses to start
  one).
- Every new sign-in on an address made with `create_for` waits for Ayman (`cloud_slots.owner_approves`, migration 078; `slots.needs_owner`),
  its Brain address included: all users of an allow-listed app share one client id, so the hub cannot tell his account from a stranger's.
  A refresh goes on without him. Addresses made with `slot create <name>`, `/a/duet` and the shared `/mcp` are as before: there an app of
  `HUB_OAUTH_AUTO_APPROVE` is let in without a press, with a message to him.

## Sources (read 29 Dec 2026)

[1] <https://developers.openai.com/api/docs/guides/custom-mcp-server.md>, <https://developers.openai.com/apps-sdk/deploy/connect-chatgpt> ·
[2] <https://help-lb.openai.com/en/articles/12584461> (OpenAI help) ·
[3] <https://community.openai.com/t/create-mcp-app-missing-from-plugins-menu-on-personal-chatgpt-accounts/1401436> ·
[4] <https://community.openai.com/t/security-follow-up-tool-call-silently-routed-to-a-different-connector/1413053> ·
[5] <https://support.google.com/gemini/answer/17209137> ·
[6] <https://claude.com/docs/connectors/custom/remote-mcp>, <https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp> ·
[7] <https://github.com/anthropics/claude-ai-mcp/issues/178> ·
[8] <https://github.com/anthropics/claude-code/issues/75207>.
Some of these were read as stored copies a few days to two months old: if a label differs, go by the app.
