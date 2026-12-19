# Virgo AI PostgreSQL database

PostgreSQL stores authentication records, chat history, expiring PMS data, and pgvector knowledge.

## Fresh installation

1. Create a PostgreSQL database. Install pgvector on the PostgreSQL server
   before using the full schema. Use pgvector 0.8 or newer for iterative vector searches.
2. Run [schema.sql](schema.sql) in that database as its owner. This applies
   authentication, chat history, PMS storage and knowledge tables in one transaction.
3. Run [runtime_role.sql](runtime_role.sql) as the database owner. Set the
   password for `virgo_runtime` separately, for example with psql's
   `\password virgo_runtime`. Use this restricted login for the API and worker.
4. Configure the private database and provider settings in
   [the backend setup guide](../backend/README.md). Users can create accounts
   without email verification; add each user's address to the appropriate
   property's `PMS_PROPERTIES.emails` list to grant hotel access.

## Existing or separate databases

For a fresh separate authentication database, run the authentication and chat
history section of `schema.sql` and then apply the runtime grants. For an existing
authentication database, use the migrations listed below. For a PMS database, run [postgres_cache.sql](../backend/postgres_cache.sql) and [011_pms_records.sql](../backend/migrations/011_pms_records.sql) as
its owner, then rerun the runtime grants. These PMS scripts work without
pgvector. Use these scripts to upgrade an existing PMS database if the server
cannot load pgvector. Apply [postgres_knowledge.sql](../backend/postgres_knowledge.sql)
to the PMS database too if you use knowledge indexing.

You can let the backend install the PMS schema by giving it a
`PMS_MIGRATION_DATABASE_URL` for the same host, database and schema as the
PMS runtime connection. The application uses its restricted login for regular
reads and writes. For an existing database, verify the first import with
`python -m pms_worker --once` from the backend virtual environment.

## Cloudbeds reservation audit

[cloudbeds_reservation_audit.sql](cloudbeds_reservation_audit.sql) is a read-only,
parameterized query for PostgreSQL via psycopg. Bind `report_date`,
`property_timezone`, `reservation_scope`, and `guest_scope` using the selected
authorized property's configuration. Use `PMSCache.key` to derive the two
scopes. The query reports creation and arrival matches separately, counts saved
guest records without returning guest identifiers or contact details, and shows
the worker checkpoint, any active cooldown, and whether a full import is pending.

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

For an older PMS installation, use the current PMS scripts above. They include
the durable inbox, sync checkpoints, integration pauses and event indexes. The
worker uses the terminal event index as part of its schema readiness check.
The [backend sync guide](../backend/README.md#how-data-reaches-postgresql)
describes the inbox and worker sequence.

The updated inbox records normalized event metadata. Authenticated events
without an actionable mapping are stored as fingerprints in the observations
table. Deploy the schema and grants before enabling event processing.

Apply [011_pms_records.sql](../backend/migrations/011_pms_records.sql) to the PMS
database and rerun the runtime grants. A full property sync populates
`pms_records` from the latest provider snapshot. Incremental polling and point
refreshes update those rows in the same transaction as the corresponding cache
write. Cache expiry does not remove these records. A complete snapshot replaces
the records for its property and resource scope, and point deletions remove the
corresponding row. The table contains normalized PMS data.

Check webhook processing under `events` on
`GET /pms/{property_id}/sync-status`. Actionable deliveries appear in
`pms_events` and authenticated deliveries without actionable changes appear
in `pms_ignored_events`, subject to the configured event retention periods.
