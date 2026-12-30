-- OWN-ADDRESS: an address made for an agent that was here before (hub/oauth/slots.py `create_for`). It can be guessed from the agent's id,
-- and an allow-listed app names itself, never the person who uses it: every new sign-in there is the owner's to approve, not only
-- the first. The addresses that exist when this runs stay as they are.
ALTER TABLE cloud_slots ADD COLUMN owner_approves INTEGER NOT NULL DEFAULT 0;
