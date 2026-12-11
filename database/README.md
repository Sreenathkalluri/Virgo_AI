# Virgo AI PostgreSQL database

PostgreSQL stores authentication records, chat history, expiring PMS data, and pgvector knowledge.

## Setup

1. Create an empty PostgreSQL database.
2. Enable pgvector on the PostgreSQL server, then run `schema.sql` in pgAdmin
   Query Tool with a role that can install the extension and create tables and indexes.
3. Configure the connection privately in `backend/.env`.
4. Add approved emails administratively, then have users sign up through the app.

The schema creates the authentication and chat history tables, PMS cache tables, and pgvector
knowledge tables. See the [backend setup](../backend/README.md) for expiry
settings and worker configuration.

For an existing installation, apply
[003_user_profile.sql](../backend/migrations/003_user_profile.sql) to the
authentication database before opening Profile or Settings. Display names and
default properties are managed in Settings. Account role and plan are optional
administrator-managed labels and do not grant permissions.

Apply [004_chat_history.sql](../backend/migrations/004_chat_history.sql) to the
authentication database before deploying the chat history update. After a reply
is saved, users can reopen the conversation from Recent chats on any device.
Recent chats shows the 50 most recently updated conversations for properties
the signed-in user can access. Saved messages use the app's existing PMS
redaction rules, and deleting an account cascades to its conversations.

Apply [005_multi_property_chat.sql](../backend/migrations/005_multi_property_chat.sql)
after migration 004 to enable chats across multiple properties. The app checks
access to every property before answering or reopening a saved conversation.

Apply [006_chat_history_retention.sql](../backend/migrations/006_chat_history_retention.sql)
to index history cleanup. Both history types follow `CHAT_HISTORY_RETENTION_DAYS`,
which defaults to 30 days after the last saved reply.

After applying the schema, run [runtime_role.sql](runtime_role.sql) as the
schema owner and set the runtime login password through your secret manager
or PostgreSQL client. Point the API and worker to this restricted login.
Keep the schema owner connection for migrations and use a separate scratch
database for tests that create schemas.

Before deploying durable PMS webhook processing, apply
[007_pms_events.sql](../backend/migrations/007_pms_events.sql),
[008_pms_sync_checkpoints.sql](../backend/migrations/008_pms_sync_checkpoints.sql), and
[009_pms_integration_pauses.sql](../backend/migrations/009_pms_integration_pauses.sql)
to the PMS database, then rerun the runtime grants. The
[PMS architecture and rollout guide](../backend/PMS_ARCHITECTURE.md) covers worker
configuration, legacy queue draining, and rollback.

The existing PMS cache and scheduled reconciliation continue to work during a schema
rollout. The status response reports `events.schema_ready: false` until the runtime
login can access all three new tables. Until then, supported webhook deliveries
receive HTTP 503 so providers can retry rather than losing an acknowledged event.

Apply [010_pms_event_observations.sql](../backend/migrations/010_pms_event_observations.sql)
to record normalized event metadata and retain a fingerprint of authenticated events
without a supported mapping. Rerun the runtime grants after applying it. Earlier
event schemas continue accepting supported refreshes. A delivery containing an
unsupported event receives 503 until the observations table is writable, so a
mixed delivery can be retried atomically.
