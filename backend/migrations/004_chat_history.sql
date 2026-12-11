BEGIN;

-- An earlier deployment used chat_conversations for current/previous slots.
-- Rename only the table created by the first version of this migration.
DO $$
BEGIN
    IF to_regclass('chat_history_conversations') IS NULL
       AND EXISTS (
           SELECT 1 FROM pg_attribute
           WHERE attrelid = to_regclass('chat_conversations')
             AND attname = 'snapshot_date' AND NOT attisdropped
       )
       AND to_regclass('chat_exchanges') IS NOT NULL THEN
        ALTER TABLE chat_conversations RENAME TO chat_history_conversations;
        ALTER INDEX IF EXISTS chat_conversations_recent_idx RENAME TO chat_history_conversations_recent_idx;
    END IF;
END
$$;

CREATE TABLE IF NOT EXISTS chat_history_conversations (
    id UUID PRIMARY KEY,
    user_id BIGINT NOT NULL REFERENCES app_users(id) ON DELETE CASCADE,
    hotel_id TEXT NOT NULL,
    snapshot_date DATE NOT NULL,
    title TEXT NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    version INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS chat_history_conversations_recent_idx
    ON chat_history_conversations (user_id, updated_at DESC, id DESC);

CREATE TABLE IF NOT EXISTS chat_exchanges (
    conversation_id UUID NOT NULL REFERENCES chat_history_conversations(id) ON DELETE CASCADE,
    version INTEGER NOT NULL,
    question TEXT NOT NULL,
    asked_at TIMESTAMPTZ NOT NULL,
    answer TEXT NOT NULL,
    answered_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (conversation_id, version)
);

COMMIT;
