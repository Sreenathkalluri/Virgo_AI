# Live PMS processing

See [the enterprise readiness report](ENTERPRISE_READINESS.md) for the
architecture assessment, regression and recovery evidence, performance
measurements, configuration changes, and remaining production acceptance gates.

FastAPI serves the hotel catalog, dashboard and chat from the configured Mews and
Cloudbeds connections. The PMS APIs are authoritative. PostgreSQL holds normalized provider records, expiring snapshots, sync metadata
and event identifiers. LangGraph gets bounded tool
results from Python and Polars. If the native LangGraph runtime cannot load,
the backend runs the same bounded model and tool steps directly. PostgreSQL supplies the existing user authentication
and session checks.

## Backend layout

| Location | Responsibility |
| --- | --- |
| `main.py` and `routes/` | FastAPI startup and HTTP, webhook, and WebSocket handlers |
| `accounts/` | Authentication, authorization, and request security |
| `config/` | Environment loading and runtime settings |
| `chat/` | Chat orchestration, prompts, and conversation history |
| `knowledge_base/` | Document indexing, embeddings, and retrieval |
| `pms/` | Property configuration, resource definitions, and background worker |
| `pms/providers/` | Mews and Cloudbeds clients, pagination, and normalization |
| `pms/snapshots/` | Record synchronization, cached reads, and dashboard snapshots |
| `pms/events/` | Webhook parsing, durable inbox, and event delivery |
| `pms/reporting/` | PMS queries, reports, and historical snapshots |
| `storage/` and `migrations/` | PostgreSQL transactions, leases, and schema upgrades |

Launch FastAPI with `uvicorn main:app` and the worker with `python -m pms_worker`
from this directory. Operator scripts remain executable from the backend root.

## Install the backend

Use Python 3.12 locally to match the backend container and CI. `requirements.txt`
lists supported direct dependencies; `requirements.lock` pins the complete tested
dependency set used by local installs, CI, and the container image.
From the repository root on Windows, create and install the backend environment:

```powershell
Set-Location backend
py -3.12 -m venv venv
.\venv\Scripts\python.exe -m pip install -r requirements.lock
```

When intentionally changing Python dependencies, update `requirements.txt`,
resolve it in a clean environment on Python 3.12, then regenerate
`requirements.lock` with `python -m pip freeze`. Commit both files so local
development, CI, and Docker continue to install the same versions.

On Linux or macOS, run `python3 -m venv venv` from `backend` and use
`./venv/bin/python` in the commands below. On Windows, if a standalone
Python command reports `no pq wrapper available` because the bundled DLL is
blocked, put the installed PostgreSQL `bin` directory on the current
shell's `PATH`. For example, with a standard PostgreSQL 17 installation:

```powershell
$env:Path = 'C:\Program Files\PostgreSQL\17\bin;' + $env:Path
```

The Windows frontend dev launcher already adds compatible PostgreSQL
installations from Program Files when starting FastAPI.

## How chat answers

Hotel reports read the selected property's PostgreSQL snapshots through scoped
PMS tools. When a report can be identified directly, the API runs that query
first and sends its result to the model. For open-ended requests, the model
selects the tools and writes its answer from their results. Portfolio Chat uses
each property's authorized results and verified comparisons as inputs to the
model. General questions can use the model's general knowledge. Property claims
require PMS results or indexed documents.

Document and similar-booking questions use embeddings to search the selected
property's indexed corpus. The embedding API key defaults to `LLM_API_KEY`
when `EMBEDDING_API_KEY` is unset. The default `text-embedding-3-small` model
uses 1,536 dimensions. An accessible embedding model alone does not supply
hotel policies. Publish approved documents with `index_knowledge.py` after
pgvector is working. If vector retrieval fails for an existing corpus, the
backend can try indexed text retrieval. The model describes missing evidence
when it cannot support a property-specific answer.

Set `LLM_MODEL` to a model available to the configured key and chat endpoint.
Restart the API after changing `.env`. For tool-based questions, the shared
model-call budget is controlled by `CHAT_PROVIDER_TIMEOUT_SECONDS`, which
defaults to 30. Provider errors are returned as request failures and are not
saved as chat answers.

The [chat response style guide](CHAT_RESPONSE_STYLE.md) is part of both model
answer paths. It chooses a Markdown structure for metrics, financial reports,
comparisons, policies, procedures, general replies, and unavailable data. The
chat page renders that same structure when printing an answer to PDF.

## Configure a property

On a fresh checkout, copy `.env.example` to `.env` in `backend`. Keep any
existing settings if `.env` is already present. Store credentials in this private
file, in the process environment, or in the deployment secret manager.
The API, worker, indexer, and webhook registration script load `backend/.env`
by default. Set `VIRGO_ENV_FILE` to use a different private file.
Process environment variables take precedence over the file.

Set `LLM_API_KEY` for chat and optionally `EMBEDDING_API_KEY` for embeddings.
Embeddings fall back to `LLM_API_KEY`. Keep credential values in the backend
environment and use environment variable names in the property registry.
Use the existing Cloudbeds token and Mews client
and access tokens where applicable. An operator can configure a distinct
`token_env` per property. The `emails` list controls which accounts can access
each property. Account registration is open and does not send or require an
email verification message; an account only sees a hotel after its email is
listed in that property's `PMS_PROPERTIES` entry.

```dotenv
# Optional: separate database for PMS and knowledge; defaults to the auth connection.
# PMS_DATABASE_URL=postgresql://user:password@localhost:5432/virgo
PMS_KNOWLEDGE_TTL_SECONDS=604800
CHAT_HISTORY_RETENTION_DAYS=30
PMS_BACKGROUND_WORKER=1
PMS_CACHE_TTL_SECONDS=21600
PMS_CACHE_FRESH_SECONDS=900
PMS_RECONCILE_SECONDS=300
PMS_PROPERTIES='{"cloudbeds-property-123":{"provider":"cloudbeds","source_id":"123","name":"Example Hotel","timezone":"Asia/Kolkata","emails":["operator@example.com"],"token_env":"CLOUDBEDS_API_TOKEN","webhook_env":"CLOUDBEDS_WEBHOOK_SECRET","history_from":"2025-01-01","room_ids":["100-1","100-2"]},"mews-property-demo":{"provider":"mews","source_id":"REPLACE_ENTERPRISE_ID","name":"Example Mews Hotel","timezone":"Europe/London","emails":["operator@example.com"],"token_env":"MEWS_ACCESS_TOKEN","service_ids":["REPLACE_BOOKABLE_SERVICE_ID"],"history_from":"2025-01-01"}}'
```

Cloudbeds credentials need read access for hotel, reservations, guests, rooms, items,
housekeeping and the Accounting Service. Mews uses an enterprise-scoped access token
and can discover bookable services after verifying its enterprise. Set `service_ids` to restrict the reservation scope. Each property needs its own membership and
a valid IANA time zone. For occupancy, configure `room_ids` with the physical
inventory counted in the denominator. Properties with unassigned, virtual or
out-of-scope room stays may return unavailable occupancy metrics.

## Set up PostgreSQL

For a fresh single database, run [database/schema.sql](../database/schema.sql)
as the database owner, then run [database/runtime_role.sql](../database/runtime_role.sql)
and set a password on the restricted `virgo_runtime` login. The full schema
requires pgvector on the server. See the [database setup guide](../database/README.md)
for upgrading an existing database or using separate databases.

Set the following connections in the private backend configuration. URL-encode
reserved password characters if you use a connection URI.

| Setting | Connection |
| --- | --- |
| `DATABASE_URL` | Restricted application login for authentication and chat history. The PMS worker also uses it by default. |
| `PMS_DATABASE_URL` | Optional restricted login for a separate PMS database. The API and worker must target the same PMS database and schema. |
| `PMS_MIGRATION_DATABASE_URL` | Schema-owner login for the PMS database and schema. Set it if the app should install or upgrade PMS tables at startup. A database owner can also apply the SQL and grants directly. |

Initialize the schema before importing. If startup reports that the PMS schema
is unavailable, check that the schema-owner and runtime connections target
the same database and schema and that the runtime role has access to the
PMS tables.

PMS snapshots and booking profiles default to six hours, controlled by
`PMS_CACHE_TTL_SECONDS`. Knowledge corpora default to seven days, controlled by
`PMS_KNOWLEDGE_TTL_SECONDS`. Shorter lifetimes apply to retry markers, event
queues and leases. Queries exclude expired data immediately. The worker deletes
expired rows in batches and PostgreSQL autovacuum reclaims their space.

Mews reservation snapshots default to 48 hours
(`PMS_MEWS_RESERVATION_TTL_SECONDS`). Bookings and scheduled movements are
calculated from the same saved reservations. The worker checks for Mews
changes every ten minutes by default (`PMS_MEWS_RECONCILE_SECONDS`), staggers
the first reservation, financial, and room syncs, and honors provider backoff.
Webhook events can still trigger updates between polls. The initial reservation
scan includes three extra days at the far end so crossing midnight does not
force a full reload. Dashboards can show the last saved counts during throttling.

PMS snapshot and vector cache tables are unlogged and can be cleared by a
PostgreSQL crash or failover. Normalized rows in `pms_records` and daily totals
in `pms_daily_metrics` are logged PostgreSQL data. After cache loss, the worker
rebuilds snapshots from the PMS and the UI shows saved daily totals where
available. Republish knowledge documents after expiry or cache loss.

For debugging, start with `pms_cache.py` for configuration and property scoping.
The `pms_cache_reads.py`, `pms_cache_sync.py`, `pms_cache_events.py`, and
`pms_cache_availability.py` modules handle their respective workflows.
`postgres_store.py` manages connections and expired-row cleanup,
`postgres_statements.py` contains cache SQL, and `postgres_lease.py` handles
writer ownership. The Mews and Cloudbeds adapters live in separate modules.
`pms_queries.py` validates and dispatches queries, `pms_query_tools.py` defines
their input schemas, and `pms_reports.py` calculates operational and financial reports.

Set `PMS_BACKGROUND_WORKER=1` on one API process to run the worker during FastAPI
startup. To run it separately, set `PMS_BACKGROUND_WORKER=0` in the API processes
and run `python -m pms_worker` from `backend` with `PMS_BACKGROUND_WORKER=1` in
the worker process. The standalone command defaults the setting to `1` when it is
unset. All processes share the same PostgreSQL database.

From `backend`, verify the first import before opening the dashboard:

```powershell
.\venv\Scripts\python.exe -m pms_worker --once
```

Each enabled property needs a `history_from` date. Set `PMS_DEFAULT_HISTORY_FROM`
on the API and worker if properties without their own date should share a start
date. When upgrading an existing deployment that relied on the former implicit
start date, set `PMS_DEFAULT_HISTORY_FROM=2024-01-01` to keep its existing snapshot scopes.

`PMS_PROPERTIES` must contain at least one enabled property. The empty example
registry is a placeholder. Each hotel's `source_id` is its Cloudbeds property ID
or Mews enterprise ID, `token_env` names a private credential variable, and
`emails` identifies the app accounts that can see the hotel. Mews also needs
`MEWS_CLIENT_TOKEN`. If the command returns `no_pms_properties_configured`,
check the saved backend environment file and any process-level overrides.

The command uses the provider registry to import and read back reservations,
guests, rooms, services, payments and financial transactions for each configured
property. It can reuse an already fresh snapshot. It prints per-dataset counts,
including valid empty datasets, and exits
with an error if a dataset cannot be verified. Use `--property <property_id>`
to check one hotel and add `--force` to rebuild its published snapshots.
The provider's permissions and each property's configured date and service
coverage determine which records are returned. Large histories may take several
minutes while the worker honors provider rate limits. An all-dataset success
exits with code 0. `--once` does not leave a worker running. The continuous
worker refreshes provider-specific dashboard reports and availability.

Set `PMS_BACKGROUND_READS=1` on API processes that have a separate worker. This
setting defaults to the local `PMS_BACKGROUND_WORKER` value and is enabled in the
Azure templates. Aggregate dashboard and chat reads use PostgreSQL snapshots, with
freshness metadata for older data. For Mews properties without configured room
IDs, the worker preloads today's provider-calculated availability and fetches
other requested ranges in the background. The dashboard retries while results
are warming. Exact record lookups can still call the provider on a cache miss.
The Mews worker also backfills nightly occupancy and room availability from the
configured reservation history start through the configured future window.
It writes one snapshot per date from bounded provider batches. Older nightly
aggregates are refreshed periodically and retained for at least seven days.
The Mews dashboard's **Sync availability** action requests a refresh for the
selected night. Repeated clicks share the same request, previously saved figures
remain readable, and the dashboard follows the request until it completes.
Missing or stale Mews snapshots also queue a property-scoped refresh. Repeated
reads share one request per dataset. The worker uses the existing incremental or
full API sync, keeps published data readable, and defers retries during rate
limits. Backfills respect the property's configured reporting coverage.

## How data reaches PostgreSQL

The workspace loads the selected property's PostgreSQL snapshots when its
dashboard opens. The background worker owns PMS reconciliation independently
of browser visits. While the dashboard is visible, HTTP fallback checks run
every 30 seconds when the live connection is unavailable.

For persistent chat history, apply [004_chat_history.sql](migrations/004_chat_history.sql)
to the authentication database before deploying the updated chat API.
Apply [005_multi_property_chat.sql](migrations/005_multi_property_chat.sql) next
for cross-property chat. **Portfolio Insights** analyzes two to five authorized
properties selected in its own filters. Each hotel uses its existing chat and
PMS data path. A portfolio total requires complete counts for the same metric
and reporting period. Saved analyses keep the property selection for follow-ups.

Saved chats and portfolio analyses expire 30 days after the last successfully
saved reply by default. Set `CHAT_HISTORY_RETENTION_DAYS` to change the cutoff
for all conversations, including existing history. The API hides expired
conversations immediately and deletes them and their exchanges during its
five-minute cleanup. Apply [006_chat_history_retention.sql](migrations/006_chat_history_retention.sql)
to index the cleanup on existing databases.

1. **Start reconciliation.** The worker loads the property registry and starts
   provider-declared reconciliation groups for each property. Each group starts
   after its configured delay and waits the property or provider interval after
   each pass. Datasets within a group share the process-wide
   `PMS_RECONCILE_CONCURRENCY` limit across all properties.
   Empty or expired PostgreSQL snapshots are rebuilt automatically at startup.
   Failed datasets are retried after 15, 30 and 60 seconds. Mews can extend
   that wait with its rate-limit response. After four attempts, the worker
   resumes its normal schedule, including retries for any unfinished datasets.
2. **Build a full snapshot.** The worker acquires a PostgreSQL writer lease scoped to
   the property and entity, validates the provider connection, and fetches pages
   of normalized records. It writes into a temporary staging snapshot and publishes
   that snapshot atomically once all pages have succeeded. A failed rebuild leaves the
   previously published snapshot in place and records an error. Missing snapshots,
   including after a database crash, rebuild from the provider.
3. **Poll for updates.** Eligible Cloudbeds reservation snapshots use
   `modifiedFrom` and `modifiedTo`. Eligible Mews reservation, guest, payment,
   bill and financial transaction snapshots use provider update checkpoints. The poll starts two
   minutes before the last successful checkpoint, or before the full refresh
   start time if the snapshot has no checkpoint yet. The worker deduplicates
   pages by record ID and commits the resulting changes and checkpoint together.
   Snapshots that age past the freshness window are rebuilt. Other entities
   refresh by rebuilding their snapshots once due.
4. **Recover from a failed Mews poll.** The first failed poll sets
   `incremental_poll_failed` and leaves the checkpoint in place. The next
   reconciliation retries the poll while the snapshot is still eligible. If that
   retry also fails, the worker attempts a full rebuild in the same pass. A
   successful rebuild clears the error and starts a new snapshot without a poll
   checkpoint.
5. **Apply provider events.** Webhooks and the Mews WebSocket listener queue
   record identifiers. The worker fetches the affected records from the provider
   and updates PostgreSQL. Notifications for the same record that are ready
   together use one provider fetch. The worker compares normalized records
   before changing the published revision. Failed fetches are rescheduled.
   Pending events mark coverage incomplete. Scheduled reconciliation also runs
   when there are no events.

Both providers use reconciliation and event delivery together. Polling recovers
missed, delayed, or unsupported webhook events; webhooks are not a substitute
for a running worker. Cloudbeds reservation updates are polled incrementally
every five minutes by default. Other Cloudbeds datasets have no incremental
endpoint here: the worker checks every five minutes and rebuilds their full
snapshot after the 15-minute freshness window. Mews reservations, guests,
payments, bills, and financial transactions use incremental polling every ten
minutes by default. Its rooms and services use full snapshots when due. Mews
also uses its WebSocket by default and can receive General Webhooks through the
configured public ingress. Set `PMS_MEWS_WEBSOCKET=0` to disable the socket
while keeping polling and webhooks.

Cloudbeds webhook deliveries and Mews events enter the same durable PostgreSQL
inbox. The worker fetches each changed record from its provider, updates its
logged normalized record and the current snapshot, then publishes a revision.
The dashboard receives that revision over its own WebSocket and reloads through
the HTTP API; periodic HTTP refresh is the fallback. `pms_records` is the
normalized durable record store; `pms_cache_entries` is the expiring read cache
used by dashboard and chat queries. A pull request transfers code, not a
developer's `.env`, database, provider credentials, or PMS data.

### Bring a fresh checkout to the same data state

1. Install PostgreSQL with pgvector and apply [the database schema](../database/README.md).
   Configure the private backend `.env` with database access, real provider
   credentials, and `PMS_PROPERTIES`. The example's empty `PMS_PROPERTIES='{}'`
   intentionally starts no property sync.
2. Point the API and worker at the same database and schema. For a restricted
   runtime role, set `PMS_MIGRATION_DATABASE_URL` to the schema-owner connection
   or apply the PMS migrations and grants before startup.
3. From `backend`, run `python -m pms_worker --once --force`. Wait for a verified
   record count for every configured property and dataset. Historical datasets
   start at each property's `history_from` date; Mews reservations also use the
   configured future window.
4. Keep one worker running with `PMS_BACKGROUND_WORKER=1`, or run a separate
   `python -m pms_worker` process. With a separate worker, set
   `PMS_BACKGROUND_WORKER=0` on API processes and keep `PMS_BACKGROUND_READS=1`.
5. Confirm `/pms/{property_id}/sync-status` reports complete snapshots without
   errors or pending events, then open the UI. A new developer needs private
   credentials and network access to the shared database, or must run the
   initial provider import into a database they control. Git cannot deliver
   runtime secrets or database rows.

For local frontend setup, use Node 24, run `npm ci` from `virgo-ui`, then
`npm run dev`. The committed `package-lock.json` keeps the UI dependency tree
consistent across contributors.

The dashboard opens an authenticated WebSocket on
`/hotels/{hotel_id}/dashboard/live?snapshot_date=YYYY-MM-DD`. It sends an
opaque cache revision after a change is published to PostgreSQL. The browser
then reloads the report through the dashboard HTTP API. A connected dashboard
also checks periodically for freshness and retries while data is warming.
If the socket drops, HTTP refresh continues during reconnects. The frontend
reverse proxy must forward WebSocket upgrades on the same `/api` path it
uses for HTTP.

## Configure provider events

Ask Mews Support to register a [General Webhook](https://docs.mews.com/connector-api/events/wh-faq)
for the integration with `ServiceOrderUpdated`, and optionally `ResourceUpdated`,
`CustomerAdded`, `CustomerUpdated`, and `PaymentUpdated`. Configure `webhook_env` for
each Mews property. At the public webhook ingress, verify the Mews URL token,
strip any client-supplied `X-PMS-Webhook-Secret`, and forward the configured
secret in that header to `POST /webhooks/mews`. Use a shared forwarding secret
if a single Mews integration serves multiple properties through that ingress.
Keep URL tokens out of access logs. General Webhooks and the Mews WebSocket
can feed the same worker. Set `PMS_MEWS_WEBSOCKET=0` for webhook-only event delivery.

After the HTTPS endpoint is reachable, register [Cloudbeds subscriptions](https://developers.cloudbeds.com/docs/webhooks-1)
from the backend directory:

```powershell
python register_cloudbeds_webhooks.py PROPERTY_ID https://API_HOST/webhooks/cloudbeds
```

The command uses the configured property token and webhook secret. It reports
failures per event, then checks Cloudbeds for the subscriptions at that URL.
To check existing subscriptions without changing them, run:

```powershell
python register_cloudbeds_webhooks.py PROPERTY_ID --check
```

Add the public receiver URL after `PROPERTY_ID` to check only that destination.
The subscription list confirms registration. Verify delivery separately with a
test reservation change and check that the worker refreshes the record.
For an
existing unauthenticated subscription, remove the old subscription through
Cloudbeds before registering its authenticated replacement. Use `--event
OBJECT/ACTION` repeatedly to select a subset when scopes vary by property.

Successful delivery queues a refresh request containing only routing and record
identifiers. The worker fetches the authoritative record. Deliveries with a
provider event version are deduplicated for a short window. Mews events without
a version are coalesced within each webhook packet.

## Production security

Set `APP_ENV=production`, `FRONTEND_ORIGIN` to the exact HTTPS frontend origin,
and `API_ALLOWED_HOSTS` to the API hostnames the deployment accepts. Production
uses secure session cookies and disables the interactive API documentation.
Serve the frontend and its `/api` proxy over HTTPS. Preserve the browser
`Origin` header and forward WebSocket upgrades. Never trust forwarded client
addresses from untrusted proxies. The built frontend includes a Content
Security Policy. Configure `X-Frame-Options: DENY`,
`X-Content-Type-Options: nosniff`, and `Referrer-Policy: no-referrer` on the
static host as well.

Set `ADMIN_EMAILS` to a comma-separated list of approved administrator emails
for manual full PMS syncs. Each administrator still needs access to the selected
property. Ordinary users can continue to request a night's availability for
properties they can access. Rate limits are per API process. For deployments
with multiple replicas, add shared limits at the ingress.

Keep provider keys and database credentials in server environment variables
or a secret manager. Never put credentials in Vite's public `VITE_` variables.
Apply the schema and migrations using a separate schema owner, then run
[database/runtime_role.sql](../database/runtime_role.sql) in each app database
to grant the application role its runtime privileges. Production PostgreSQL
connections use `sslmode=verify-full`. Set `PGSSLROOTCERT` or the connection's
`sslrootcert` when the database CA is outside the system trust store.

Use a separate scratch database connection in `PMS_TEST_DATABASE_URL` for
database integration tests. The fixture creates and drops schemas, which the
application role cannot do.

## Deploy to Azure

The two Bicep templates provision the Container Apps environment, Key Vault,
managed identities, and the API and worker apps. Provision PostgreSQL separately
and connect to its writable primary. Production database connections use
`sslmode=verify-full` with a trusted CA and a hostname matching its certificate.
The worker drains PostgreSQL snapshot requests and the durable provider event
inbox. An existing Service Bus namespace can be configured through
`legacyServiceBusNamespace` to drain deliveries from older deployments.

From the backend directory, deploy the foundation into an existing resource group
using a unique lowercase prefix of at most 16 characters:

```powershell
az deployment group create --resource-group RESOURCE_GROUP --template-file azure/foundation.bicep --parameters prefix=PREFIX
```

Build the backend Dockerfile and push an immutable image tag to an accessible
registry. For a private Azure Container Registry in the same resource group, pass
`registryServer` and `registryName` to the workload deployment and use a registry
configured for the AcrPull role.

Supply a JSON object mapping environment variables to Key Vault secret names as
the `appSecrets` parameter. Include `DATABASE_URL` for the existing PostgreSQL
authentication schema, optional `PMS_DATABASE_URL`, `PMS_PROPERTIES`, the credentials named in
the property registry, and the model credentials used by the API. Deploy after
the managed-identity permissions have propagated:

```powershell
az deployment group create --resource-group RESOURCE_GROUP --template-file azure/workloads.bicep --parameters prefix=PREFIX image=IMAGE frontendOrigin=https://FRONTEND_HOST 'appSecrets=@app-secrets.json'
```

The defaults run one API replica and one worker replica. Set
`apiMaxReplicas` and `workerReplicas` independently. Budget PMS connections using
`apiMaxReplicas × apiPmsPoolSize + workerReplicas × workerPmsPoolSize` per deployed
process configuration. Reserve additional connections for sessions, chat,
knowledge, migration and administration. Set `workerReconcileConcurrency` low
initially and compare provider cooldowns and PostgreSQL checkout delays before
increasing it. The limit applies to periodic dataset reconciliation within one
process. Rate-limit cooldowns are shared within a process.

Verify `/health` and authenticated cache status. Register the provider webhooks
against the deployed HTTPS endpoints. Use test properties to create and cancel a
reservation, verify polling with webhook delivery paused, restart the worker,
and expire a test snapshot to confirm it rebuilds. Monitor reconciliation logs
and event status counts. Check the Service Bus dead-letter queue if legacy
draining is enabled. Keep webhook bodies and secret-bearing URLs out of diagnostics.

## Read and verify

- `POST /pms/{property_id}/sync` queues a full refresh for an authorized property
  and returns `202 Accepted`. Check the status endpoint for the outcome.
- `GET /pms/{property_id}/sync-status` and `GET /pms/{property_id}/cache-status`
  report per-entity coverage, freshness, queued updates and errors.
- `GET /hotels/{hotel_id}/dashboard?snapshot_date=YYYY-MM-DD` returns booked
  occupancy and scheduled reservation counts alongside their data status.
  For the current Cloudbeds property date, the response also includes
  `cloudbedsDashboard`. The worker refreshes that day's `getDashboard` report
  and stores normalized metrics in `pms_cache_entries` for
  `PMS_CACHE_TTL_SECONDS`. The browser displays the saved figures in the
  Cloudbeds daily report table.
  On the current Cloudbeds property date, operational occupancy separately
  reports housekeeping-occupied rooms, checked-in reservation party totals and
  reservations still checked in after their scheduled checkout day.
  New bookings count reservations created on the selected date within cached
  stay coverage. The dashboard and chat use the same PMS query service for
  reservation, inventory, housekeeping, Cloudbeds summary, and financial metrics.

The worker saves daily aggregates in the logged `pms_daily_metrics` PostgreSQL
table. It captures the current property date and rechecks yesterday's
reservation and financial figures for late updates. Single-day dashboard and
chat queries can use saved aggregates when the source snapshots are unavailable.
Cloudbeds summary and live housekeeping reports remain current-date views.
History starts when the worker runs. Configure `PMS_DAILY_HISTORY_DAYS` to change
the default 365-day retention. The table stores property-scoped totals with
capture timestamps. It excludes reservation samples and guest or transaction IDs.
The same property authorization applies to historical reads.
The API and worker initialize the PMS schema at startup. When the runtime role
cannot create tables, set `PMS_MIGRATION_DATABASE_URL` to a schema owner for the
same database and schema. The event retention settings are in `.env.example`.
- `POST /hotels/{hotel_id}/chat` uses property-scoped tools. Date ranges use an
  inclusive start and exclusive end in the property time zone. Exact lookups
  accept a user-supplied `Reservation ID ...` or `Guest ID ...`, mapped to an
  alias before the question reaches the model.
  Direct single-day questions about arrivals, departures, new bookings,
  booked occupancy, room counts, revenue, and payments use local formatting and
  the saved PostgreSQL data. The worker publishes revision-bound daily summaries
  for reuse by chat and dashboard processes. Questions that need interpretation
  or document search use the model workflow.
  Clear policy questions and standalone requests for similar booking profiles
  retrieve property-scoped pgvector excerpts before a single model call.
  Identical redacted queries reuse their embeddings for up to five minutes.
  Retrieval checks corpus expiry on every request. If generation fails after
  retrieval, chat can show the retrieved excerpts.

Each dataset's status distinguishes a published snapshot (`available`) from
one inside the freshness window with no recorded error or pending events
(`fresh`). For a published snapshot, `reconciled_at` is the start of the full
refresh and `polled_through` is the end of the last successful incremental poll,
if any. `writing` indicates a held writer lease. `pending_events` and `error`
show why a published snapshot may report incomplete coverage.

Mews reservations are cached from `history_from` through the next `reservation_future_days` days. The default is 366 days.
Mews payments and consumed order items are reconciled with bounded historical
windows. Cloudbeds accounting uses posted transactions from `history_from`.
Set a property's optional `financial_history_from` to extend revenue and payment
history independently. The worker publishes the new coverage after all pages
have succeeded and can serve the previous snapshot during the backfill.
Amounts retain provider sign and currency. ADR and revenue per configured room
night require identifiable room revenue and measured booked room nights. Unbooked
inventory excludes considerations such as blocks and restrictions, so it is
different from sellable availability. Guest lookups expose existence and
reservation lookups expose status, dates and a guest-link flag. Tool results omit
direct guest identifiers, contact details and raw payloads. Free-text input
masking handles common identifiers and contact fields. Keep sensitive data out
of user-entered prompts and disable request body capture at ingress and APM.
To see an authorized guest's name, email, or phone in Chat, ask
`Show customer details for Guest ID <PMS ID>` while viewing one property.
The app looks up that exact guest in the PMS and displays the available fields
beside the answer. Contact details are excluded from model requests, saved chat
history, and printed PDFs.

Run `python -m unittest discover -s tests` from `backend` after installing
`requirements-dev.txt`. Set `PMS_POSTGRES_TESTS=1` and point
`PMS_TEST_DATABASE_URL` to a disposable PostgreSQL database with pgvector to
run the cache, webhook, dashboard, and vector integration tests. Each test uses
its own schema and synthetic provider responses.

## Hotel knowledge retrieval

Chat searches policies, SOPs, hotel descriptions, and other reference documents through property-scoped pgvector cosine search. PostgreSQL can use the HNSW index for larger corpora. If a filtered index scan returns fewer than five matches, retrieval retries with exact search. Each search supplies up to five excerpts to the model. The existing PMS tools handle occupancy, revenue, arrivals, availability, and exact reservation lookups.

For an existing database, rerun `postgres_knowledge.sql` to add the index to
current embeddings. Building the index can block writes to knowledge chunks.

Apply the pgvector schema from the pgAdmin setup section and use the existing
embedding credentials (`EMBEDDING_API_KEY` or `LLM_API_KEY`). From the backend
directory, publish a complete corpus for an enabled property:

```powershell
python index_knowledge.py <property_id> <document_directory>
```

Use UTF-8 Markdown, plain text, or PDFs with selectable text. Include only operator-approved documents that can be sent to the configured model providers. Use a separate folder for each property. Republish the complete folder when policies change. A successful publish switches chat to that corpus. Publication replaces the old corpus atomically and starts a new expiration period.

To enable similar-booking search, run `python index_knowledge.py <property_id> --bookings` after the PMS cache is fresh. This publishes a separate snapshot of booking profiles with stay dates, duration, normalized status, and optional party size. It omits booking IDs and guest information. Rerun the command after cache updates when you need the search index refreshed.
