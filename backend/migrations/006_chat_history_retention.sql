CREATE INDEX IF NOT EXISTS chat_history_conversations_expiry_idx
    ON chat_history_conversations (updated_at, id);
