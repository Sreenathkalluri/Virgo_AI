BEGIN;

ALTER TABLE chat_history_conversations
    ADD COLUMN IF NOT EXISTS additional_hotels TEXT[] NOT NULL DEFAULT '{}';

ALTER TABLE chat_exchanges
    ADD COLUMN IF NOT EXISTS property_answers JSONB NOT NULL DEFAULT '{}';

COMMIT;
