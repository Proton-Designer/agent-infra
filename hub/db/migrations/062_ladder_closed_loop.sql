-- DELIVERY-LOOP C: the host reports what became of each doorbell request. A skip is retried with backoff (attempts, retry_at) and
-- never advances the item; after the last retry the open items of that agent say why they could not be delivered.
ALTER TABLE ladder_doorbells ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0;
ALTER TABLE ladder_doorbells ADD COLUMN retry_at TEXT;
ALTER TABLE ladder_doorbells ADD COLUMN last_result TEXT;
ALTER TABLE ladder_items ADD COLUMN undeliverable TEXT;
