# PMS architecture audit

| Flow | Current dependencies | Finding |
| --- | --- | --- |
| HTTP webhook | FastAPI → property config and shared secret → provider-specific routing in routes/pms.py → event bus | Provider contracts are coupled to HTTP routing. The optional broker acknowledges before PostgreSQL persistence. |
| Mews WebSocket | Worker → Mews adapter → socket → event queue | Separate parsing and deduplication rules share the same expiring queue. |
| Event processing | Worker → PostgreSQL cache queue → provider point fetch → snapshot or point cache | Critical. The queue uses UNLOGGED tables and expires. Fixed retry intervals provide no attempt history or terminal state. |
| Synchronization | Scheduled worker and admin sync → full staged snapshot or incremental pagination → snapshot metadata | Full refresh has atomic promotion. Incremental checkpoints advance after all pages succeed, but live rows can reflect successful earlier pages. Checkpoints expire with the snapshot. |
| Dashboard, reports and chatbot | Property authorization → PMSQueries and query tools → scoped snapshots, summaries, availability and daily history | Existing contracts depend on snapshot revision and pending-event metadata. Preserve those contracts when moving the queue. |
| Authentication and RAG | PostgreSQL sessions and approved users, property email allowlists, scoped pgvector knowledge | Independent from event transport. |
| Redis | Dependency, configuration and source search | No references found in active application source and configuration. PostgreSQL already serves the cache. |

Provider adapters handle authenticated HTTP, pagination, response normalization, and point reads. Cloudbeds topics and record aliases currently live in the route, and subscription defaults live in the registration CLI. Mews HTTP discriminators and WebSocket types have distinct shapes. Keep those explicit contracts in provider-owned code.

Current synchronization triggers include periodic reconciliation, admin sync, Mews read-triggered refreshes, webhook and socket point refreshes, and separate dashboard, availability, daily history and cache-cleanup tasks. The shared provider transport retries transient failures, Mews has a Retry-After cooldown, and reconciliation retries failed resources. Existing point writes compare provider timestamps under the same entity writer lease used for synchronization.

Add a logged event inbox with scoped unique identities, leased claims, bounded retries and terminal rows. Keep snapshots expiring and reuse the existing writer lease. Persist HTTP batches before acknowledgement, allow legacy broker messages to drain, and expose pending counts through the current metadata API. Apply the additive migration and runtime grants before deploying. Drain the old queue before switching workers. On rollback, retain the inbox and reconcile records after switching back.

## Implemented architecture

```mermaid
flowchart LR
    CB[Cloudbeds HTTP] --> API[FastAPI webhook receiver]
    MH[Mews HTTP] --> API
    API --> P[Provider webhook contract and property authentication]
    P --> I[(Logged PostgreSQL event inbox)]
    WS[Mews WebSocket listener] --> I
    I --> W[Worker claims with SKIP LOCKED]
    W --> A[Provider point fetch]
    A --> T[Cache write and event completion in one transaction]
    R[Periodic reconciliation] --> A2[Provider paging and incremental APIs]
    A2 --> S[(Scoped cache and sync checkpoints)]
    T --> S
    S --> Q[Dashboard, reports and chatbot]
```

### Processing and data retention

- The HTTP routes keep their existing URLs and shared-secret header. Provider adapters own source ID extraction, event mappings, and the independent Mews socket contract. Cloudbeds subscription defaults are shared with the registration command.
- `pms_events` stores scoped delivery and record identifiers, a deletion hint, lifecycle status, leases, retry scheduling and attempt history. Raw bodies and credentials are discarded. The scope incorporates the internal property, provider, external property, and resource. Successful and dead-letter rows are retained for the configured deduplication horizon.
- A batch is durable before HTTP acknowledgement. The worker leases up to ten jobs per resource, groups due deliveries for the same record, and fetches the current provider record. Expired leases can be reclaimed. A stale claim cannot commit cache changes. Transient failures back off with jitter. Missing records retry unless the provider event explicitly indicates deletion, or full reconciliation confirms absence through its snapshot.
- Snapshot reads and writes keep the existing PostgreSQL cache interfaces. Known older timestamps cannot overwrite newer rows during point refresh, incremental refresh or full snapshot promotion. Records without comparable versions depend on provider read consistency. Full sync stages pages before publishing; incremental sync advances the checkpoint after the last successful page and uses the existing two-minute overlap. If the expiring cache is lost, a full refresh rebuilds it before incremental reads resume.
- The status endpoints add scoped queue counts, the oldest received time by state, synchronization checkpoints, and integration pause information. Failed attempts emit structured logs. The service keeps retry and reconciliation metadata separate from cache entries, sessions and document knowledge.

### Configuration and operations

| Setting | Default | Behavior |
| --- | --- | --- |
| `PMS_EVENT_MAX_ATTEMPTS` | 8 | Maximum counted refresh attempts before marking a job failed |
| `PMS_EVENT_RETENTION_DAYS` | 30 | Retention for completed jobs and ignored-event observations |
| `PMS_EVENT_FAILED_RETENTION_DAYS` | 90 | Retention for failed jobs and legacy dead-letter rows |
| `PMS_EVENT_CLEANUP_BATCH` | 250 | Maximum rows deleted from each event table per cleanup pass |
| `PMS_EVENT_DEBOUNCE_SECONDS` | 0 | Optional delay of 0 to 30 seconds to collect same-record deliveries |
| `PMS_EVENT_WORKER_CONCURRENCY` | 4 | Concurrent property event drains per process |
| Property `reconcile_seconds` | Provider worker default | Optional interval of at least 30 seconds |

The API and worker initialize the PMS schema at startup using the database and schema selected by the runtime connection. For production runtime roles, set `PMS_MIGRATION_DATABASE_URL` through the deployment secret manager to a schema owner on the same target. Startup applies the PMS schema under a transaction-scoped advisory lock and grants the runtime role access to the PMS tables. The runtime connection stays restricted. Existing environments can remove the migration credential from the deployment after the upgrade and restore it for future schema changes.

Cleanup runs in the PMS worker. Pending, processing, and retry rows remain eligible for recovery regardless of age. Retained terminal rows suppress repeat deliveries that have stable provider IDs. Once a terminal row expires, an old replay can enqueue another refresh. Provider messages without a stable event ID can repeat across deliveries.

Before rollout, drain the old cache-backed queue and coordinate the old receiver and worker shutdown so old routes stop writing legacy pending keys. Route new traffic only to upgraded API instances and verify a test-property delivery reaches completed status. Run a reconciliation after the cutover to recover missed changes. Rollback consists of reverting the API and worker together while retaining the additive tables and reconciling affected properties. New inbox rows remain available for replay by the upgraded worker, so retain them during rollback.

Review failed and legacy dead-letter rows using PostgreSQL administrative tooling. After correcting the cause, requeue a selected row by resetting status, available time, attempts, claim and terminal fields under the exact scope and delivery ID. Retain the attempt history for the investigation. Trigger a full property sync if underlying data coverage is uncertain.

### Boundaries

Cloudbeds uses provider event identity when present. Mews packets coalesce repeated records within a packet. Independent Mews deliveries without a stable occurrence ID get independent delivery keys and can coalesce when due together. The existing verified shared secret is the available mechanism implemented here. Successful production-side signature verification, subscription registration, and delivery behavior need validation against each integration's documented capabilities and settings.

Provider cooldowns are enforced for the event path and regular synchronization. Dashboard, availability and other direct-read workloads retain their existing implementations. There is no distributed quota covering every outbound provider call, live provider contract validation, bulk point-fetch pipeline, or external alert/metrics service. Queue summaries are retention-window counts, not cumulative counters. Invalid authenticated events return safe errors and are not stored as raw payloads. Existing provider-specific snapshot rules remain in place.

### Implementation files

| Files | Change |
| --- | --- |
| routes/pms.py, pms_webhook.py | Shared request handling, authenticated property resolution, normalized refresh request, and compatible status additions |
| pms_adapter_base.py, pms_adapter_cloudbeds.py, pms_adapter_mews.py, register_cloudbeds_webhooks.py | Provider webhook contracts, subscription defaults, incremental capabilities, and API cooldown handling |
| pms_event_inbox.py, pms_event_bus.py, pms_cache_events.py, pms_worker.py | Durable acknowledgement, legacy bus ingestion, claims, retry scheduling, terminal outcomes, processing logs, and worker limits |
| pms_cache_common.py, pms_cache_reads.py, pms_cache_sync.py, pms_config.py | Capability lookup, consistent queue visibility for readers, checkpoint persistence, full-sync version comparison, and property schedules |
| postgres_store.py, postgres_cache.sql, migrations/007–009, database/schema.sql, database/runtime_role.sql | Database initialization, durable tables, indexes, and runtime grants |
| tests/test_pms_event_inbox.py, tests/test_pms_live.py, tests/test_chat_fast_path.py | Durable inbox and provider tests, shared cooldown testing, and structured cold-cache assertion |
| .env.example, database/README.md, PMS_ARCHITECTURE.md | Configuration, schema rollout, and operational procedures |

## Provider independence audit and rollout plan

| Shared area | Dependency found | Planned replacement |
| --- | --- | --- |
| Property config and webhook routes | Provider token defaults and two explicit routes | Trusted adapter registration, provider metadata, and one compatible route pattern |
| Worker and cache | Provider-specific jobs, pagination behavior, coverage, coalescing, refresh, snapshot retention | Declared capabilities and resource policies |
| Reports and chat | Raw provider statuses, report inclusion rules, endpoint attribution, and manually enumerated provider names | Adapter-owned translation, registered discovery vocabulary, and shared aggregation |
| Dashboard | Provider names select existing panels and actions | Authorized backend capabilities and component data |
| PostgreSQL and deployment | Durable event inbox already exists. The old Azure transport only drains earlier deliveries | Preserve PostgreSQL keys and migrations. Make deployment settings explicit and preserve legacy draining during cutover |
| Auth and knowledge | Independently scoped through account and property authorization | Preserve sessions, role grants, embedding dimensions, and retrieval scope |

The source scan covered backend, frontend, Azure templates, database files, and deployment configuration. It found no Redis runtime references. Preserve existing scope keys, URLs, record fields, and response fields during the rollout. Introduce capabilities additively so an older frontend can continue to consume the API. No database reset, production deployment, or live provider registration is needed for the refactor.

## Capability-driven integration contract

```mermaid
flowchart LR
    U[Authorized property selection] --> G[Trusted provider registry]
    H[HTTP webhook] --> G
    G --> A[Provider adapter and declared capabilities]
    A --> Q[(PostgreSQL event inbox and observations)]
    Q --> W[Generic worker and leased claims]
    W --> A
    A --> C[(Property-scoped snapshots and checkpoints)]
    C --> R[Shared calculations and normalized facts]
    R --> D[Dashboard, chatbot and knowledge retrieval]
    G --> D
```

- Register a concrete, explicitly imported `PMSAdapter` with `register_adapter` in the composition root. Configure `PMS_PROPERTIES` with the provider key, scoped external ID, credential references, and access list. Registration validates the resource names and checks implementations for declared webhook, streaming, availability, and report features. The receiver at `/webhooks/{provider}` and connection check at `/integrations/{provider}/connection` preserve the existing Cloudbeds and Mews URLs.
- `IntegrationCapabilities` controls group schedules, incremental eligibility, snapshot behavior, streaming and dashboard jobs. The cache preserves the previous property and provider scope key. The adapter owns provider pagination, interval filters, response validation, and API endpoint definitions. PostgreSQL claims and snapshot publication can run across processes with the existing claim-token and writer-lease checks.
- Authenticated deliveries are parsed before a PostgreSQL transaction writes all queue rows and ignored-event observations. Migration 010 adds integration identity, a normalized operation label, and a parsed provider timestamp when the provider sends a timezone-aware value. Observations keep a classification and an event-name fingerprint. Raw payloads are discarded. Mews packets without stable delivery IDs still coalesce per record in a claim batch. No timestamp derived from arrival is used to determine record order.
- Reports classify reservation state and financial rows via adapter hooks, including when loading rows cached before the rollout. The shared formulas apply property dates and aggregate each currency independently. Occupancy divides booked nights by usable nights, ADR divides eligible room revenue by booked nights, and RevPAR divides room revenue by usable nights. Bookings use creation dates. Cancellation status does not supply a timestamp for a cancellation-date series. Revenue follows the disclosed provider effective-date basis, and payments are signed cash activity. Refunds and outstanding balances are marked unsupported because their coverage and classification are not established by the existing provider contracts.
- `/hotels` and dashboard responses carry authorized provider display metadata, resources, metric requirements, and feature flags. Existing dashboard payload names and specialized panels are retained for compatibility. The frontend uses integration metadata and available panel data, and chat source attribution and explicit provider selection resolve through the registry.
- The Pydantic operational model validates overrides in `backend/.env.example`. Frontend intervals are configured through `VITE_DASHBOARD_REFRESH_MS` and `VITE_DASHBOARD_LIVE_CHECK_MS`. Their defaults are 30000 and 300000. The embedding column stays at 1536 dimensions. A different model uses a separate property corpus namespace and requires re-indexing. Changing dimensions requires a schema and index migration.
- Azure workload templates accept API and worker CPU and memory settings. The foundation template no longer provisions a broker. For incremental upgrades of existing resources, set `legacyServiceBusNamespace` on the workload until old Azure deliveries have drained. Existing resources should only be retired through a reviewed deployment. No live infrastructure changes are part of this rollout.

### Order of deployment and rollback

Apply migrations 007 through 010 to the PMS database, then run the runtime grants script. Earlier installations continue reading and reconciling before the event migrations are applied. Older event schemas can process supported deliveries while migration 010 is pending. Authenticated unknown or unsupported events need the new observation table before acknowledgement. Roll out the API and worker together, verify property-scoped status, and then deploy the frontend. On rollback, keep the additive tables, restore the prior application version, and reconcile any integration that received events during the rollback window.

### Verification and remaining limitations

| Requirement | Verification and scope |
| --- | --- |
| Add a third provider | Mock adapter registered, dispatched by the generic worker, and accepted through the generic endpoint. A real third-party integration still needs contract certification |
| New webhook or API contract | Provider-specific parsing, endpoints, verification hooks, and cached source attribution live in adapters |
| Streaming and availability | Worker checks declared capabilities and configuration |
| Reporting and dashboard | Shared calculations consume adapter-classified records. Existing specialized modules retain their schemas. A new module design would need a frontend component |
| Durable event queue and cache | PostgreSQL. Existing optional Azure drain is migration-only. Source scan found no Redis runtime dependencies or deployment resource |
| Property isolation | Existing authorization and composed cache scopes preserved. The current configuration supports one PMS integration per internal property |
| External validation | Provider signature methods, real third-provider behavior, and managed Azure rollout still require deployment validation. Existing shared-secret verification remains the default for both installed integrations |

New files include `pms_capabilities.py`, `pms_resources.py`, `pms_metrics.py`, `operational_settings.py`, migration 010, and `tests/test_provider_registry.py`. Changes span the registry and adapters, worker, synchronization and read caches, event inbox and routes, reporting and chat, settings consumers, database bootstrap and grants, Azure templates, and the two frontend dashboard components. No application files were deleted.

### Test commands

Run backend discovery against a dedicated PostgreSQL test database using
`PMS_POSTGRES_TESTS=1` and `PMS_TEST_DATABASE_URL`. The mock third-provider test
covers registration, resource dispatch, capability disclosure, webhook admission
and property-specific processing. The dashboard browser test uses only synthetic
responses. Build the UI with `npm run build -- --configLoader native`, serve
`dist` through Vite preview on `127.0.0.1:5179`, and launch a dedicated Chrome
headless profile with local remote debugging on port 9347. Run
`node virgo-ui/tests/provider-dashboard.mjs` from the repository root.
