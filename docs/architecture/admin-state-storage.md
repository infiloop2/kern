# Admin State Storage and Migrations

Admin, network, Workspace, and tool state live in a local PostgreSQL database,
`kern_admin`, served by `kern-postgres.service`. Kern
services use the in-repo standard-library wire-protocol client
(`host/runtime/core/pgclient.py`), which implements only Unix sockets, peer auth,
and text-format values. PostgreSQL has no TCP listener
(`listen_addresses = ''`); the socket is
`/var/run/postgresql/.s.PGSQL.5432`.

The admin role owns every table in the `public` schema. The proxy, tools,
host-inference, network-introspection, and Workspace services connect under separate
peer-authenticated roles with grants limited to the exact tables and sequences
their processes need; the Workspace role has DML but not DDL. There is no proxy fallback cache: a
database outage denies agent network requests until the database returns.
File-oriented state includes proxy TLS files and Git quarantine, staged tool
media and the WhatsApp linked-device session, the bootstrap download cache,
deploy-plane `version.json`, and the admin service home. See the
[filesystem inventory](filesystem.md) for ownership and persistence.

## What lives in the database

The schema lives in `host/migrations/` as ordered, numbered SQL migrations
applied by the migration runner; the current shape is the result of applying
them all, so this document describes the resulting tables, never the
migration history. Columns are
typed and constrained wherever the shape is ours; the JSON values are provider
account metadata (the provider CLI's own evolving shape, cached verbatim) and
tool-owned metadata and approval payloads (JSON by the tool contract).

| Table | Contents |
| --- | --- |
| `config` | Agent name and admin password hash, a single format-checked row replaced during each provisioning bootstrap; upgrade/recover carry the stored password forward. |
| `operator_connections` | Operator access endpoints, one row per mode (duplicates impossible by key); per-mode field requirements are row constraints, and the Cloudflare tunnel token is encrypted. |
| `admin_passkey_config`, `admin_passkeys` | The single administrator's stable WebAuthn user handle plus enrolled credential ids, RP domains, ES256 public keys, counters, transport/backup metadata, and timestamps. No private passkey material is stored. Upgrade/recover preserve these rows; only explicit root `reconfigure --reset-admin-passkeys` removes them. |
| `agent_events` | Agent runtime and turn events with a direct `thread_id` column (`NULL` for runtime events, indexed with `seq` for per-thread paging) and typed payload columns (message/source, error, runtime, provider-neutral activity JSON); pruned to the newest 100,000,000-event sequence window. Large details expire only outside the newest 1,000,000-event window AND after three calendar months (see [retention policy](database-retention.md)). The event log is the single durable record of a thread's turn history; turns themselves are orchestrator memory. A synchronous steer is appended only after provider acknowledgement; there is no steer mailbox or delivery-marker table. |
| `conversation_message_embeddings` | Rebuildable local pgvector encodings for the newest 250,000 user/agent message rows; activity and lifecycle events do not consume this quota. Source-event deletion cascades to vectors, and pruning is amortized across embedding batches. Relevance cursors freeze their initial semantic candidate ids so later pages do not rerun HNSW against a changing graph. |
| `thread_sessions` | One canonical row per user `thread_id`: current runtime, provider session/thread id, model, effort, recency, and durable idle/running state. An idle configuration change atomically replaces runtime/model/effort and clears the provider session before admitting the next run; the retained `agent_events` remain the thread's handoff source. Rows referenced by retained events stay; unreferenced rows beyond the 100,000 most recently used per runtime are pruned. |
| `chat_threads` | Immutable `thread-N` ids for user Chats and spawned agents, editable display names, archive state, and the spawning thread id when applicable. Standing agents are indexed separately by `schedules`; messages and provider state for both products remain in the host thread tables above. |
| `web_apps` | Web Apps' immutable `app-N` ids, editable names, archive state, generated UI bundle, durable JSON data, and one optimistic revision counter. |
| `web_app_revisions` | Bounded recovery checkpoints referencing immutable UI/document components and versioned collections; every retained checkpoint restores the whole App as a new forward revision. |
| `web_app_ui_versions`, `web_app_document_versions`, `web_app_collection_versions` | Shared recovery components and revision intervals for collection rows. See [App recovery](workspaces/personal-web-app-builder.md). |
| `web_app_collection_state`, `web_app_collection_rows` | Live collection quotas and queryable rows belonging to each App. |
| `workspace_seen`, `workspace_navigation_order`, `workspace_onboarding_dismissal` | Operator read markers, shared sidebar ordering, and onboarding dismissal. |
| `memory_pages`, `memory_page_revisions`, `memory_page_links` | Host-global bounded memory pages plus their latest 100 immutable revisions and a replace-on-write index of current swarm-page links. Pages soft-delete for 90 days; individual pages are excluded from the link graph. |
| `memory_page_embeddings` | One rebuildable local pgvector encoding per current memory page and model. The stored revision must match the current page revision before semantic search can use it; updates temporarily fall back to lexical search until asynchronous replacement. Soft deletion removes the vector. |
| `turn_usage` | Provider-reported token accounting per orchestrator execution; see the token-accounting section below. |
| `private_notes` | Per-agent private notes keyed by owner thread and note id; current text only, without revisions. |
| `agent_reminders` | One-time thread reminders and their delivery state. |
| `auto_approval_policies`, `auto_approval_settings`, `auto_approval_reviews` | Operator-configured automatic review policies, settings and review results. |
| `browser_settings`, `browser_accounts` | Browser transport settings and connected-account state; secrets are encrypted. |
| `tool_action_runs` | One daily run counter per limited tool action (`tool_id`, `action_id`, UTC `day`, `runs`), written by the tools role; the count restarts on the first run of a new UTC day. |
| `schedules`, `schedule_revisions` | Host-global schedule definitions, their stable `schedule-N` thread identities, and latest 100 revisions. Each UTC calendar trigger independently submits its saved prompt through the ordinary host thread path; messages, errors, and activity remain in `agent_events`, with no separate run table. |
| `oauth_logins` | In-flight OAuth logins, fully typed per flow (device code + login handle for Codex, browser code for Claude). Hermes has no row here: its Bedrock credential connect is a single API call with nothing in flight. |
| `provider_accounts` | Admin-side provider account records: `account_id` typed, remaining provider-owned metadata as a cached document. An anchored row (`account_id` plus its provider's approval marker in metadata) is trigger-guarded: `provider_accounts_anchor_guard` refuses writes that change or delete the approved identity. The singleton `bedrock` provider row carries only cached AWS display metadata, not an anchor. |
| `bedrock_credentials` | Hermes's singleton Bedrock connection: the synchronously validated IAM `access_key_id`, secret access key as `secretbox` ciphertext, and selected region. The admin service writes all three atomically; the trusted proxy reads this same row only for enabled Bedrock requests and re-signs requests carrying Hermes's fixed dummy access-key id. |
| `bedrock_usage` | Live Bedrock usage counters, one row per (model, UTC day), retained for 400 days. Each allowed invocation atomically increments its row with `INSERT ... ON CONFLICT (model_id, day) DO UPDATE`; concurrent writes sum without an application-level read-modify-write. Responses without parsed usage increment `requests` but not `metered_requests`, making metering gaps visible. The proxy stores the priced response cost in `cost_usd`; later rate edits do not reprice history. Unknown model ids collapse into one `other` bucket. |
| `network_policy` + `managed_integrations`, `github_repositories`, `github_settings`, `claude_settings`, `allowed_domains`, `domain_methods`, `domain_path_guards` | The active network policy as typed, ordered rows (shape defined by `host/config.py`). Bedrock policy contains only its soft enabled/disabled state; its region belongs to the connection row above. The policy is replaced atomically, and a missing `network_policy` row is the fail-closed empty default. |
| `github_credential` | Default and repository-specific GitHub credentials (PAT, or GitHub App identity/key). Admin-owned only, with no proxy grant; secret columns hold `secretbox` ciphertext. The working token lives only in `proxy_github_token`. |
| `proxy_provider_pins` | The proxy-readable switches for which OAuth accounts are currently allowed to make requests. Each row contains only `provider` and `account_id`; the three Codex runtimes and the two Grok runtimes each use separate provider keys, and the OpenAI and xAI guards accept any of their active pins. The admin service can clear a row automatically when its runtime is inactive without changing the durable, user-controlled anchor in `provider_accounts`; only an explicit user reset clears that anchor. OpenAI requests expose and are checked directly against an allowed identity. Claude bearer tokens expose no account field, so the proxy provider-attests each distinct token against it and caches successful token hashes only in memory. Hermes has no row because the proxy reads its validated Bedrock credential directly. |
| `proxy_github_token` | The proxy's working tokens by credential scope, injected into policy-approved GitHub requests. `secretbox` ciphertext like every other stored secret; the proxy role holds SELECT on these rows and on `secret_keys`, and because grants are per-table that pair decrypts exactly this working set — the credential and audit tables keep no proxy grant. A proxy compromise therefore exposes the published working tokens: short-lived in app mode, the PAT itself in pat mode (one reason to prefer app mode). |
| `github_repo_audit` | Per-repository audit facts (visibility, the token's effective permissions, default-branch protection, workflows and triggers) fetched by the `audit-github-repo` helper. Admin-owned, no proxy grant; the warning judgments live in code, so message changes never touch stored facts. |
| `pending_pushes` | Pushes held by the `.github` approval gate. The proxy has INSERT plus SELECT so it can refuse new packs when ten rows are pending; the admin service lists and resolves them manually or after a saved fixed-policy AI review. The held objects live under `refs/pending/<id>` in the proxy's quarantine mirror on disk, not in this table. |
| `network_events` | Network allow/deny decisions, written by the proxy's role, fully typed (pruned to the newest 1,000,000; URL fields are size-capped so the row cap is a real disk bound). |
| `enabled_tools` | Bundled tools the operator has enabled; presence-based and keyed by `tool_id`. |
| `tool_config` | Secret configuration values keyed by `(tool_id, key)`. Repeated key names are independent between tools; every value is `secretbox` ciphertext. |
| `tool_credentials` | One OAuth credential per `(tool_id, connection_id)`, split into typed connected-account columns, encrypted provider token material, and tool-owned non-secret metadata. |
| `tool_approvals` | Host-owned approval records. `number` is the identity behind the public `approval_<number>.<token>` id (the token is an unguessable poll capability); conditional transitions make each approval single-use, and terminal result text is returned to both operator and agent (decided history is pruned to the newest 10,000). |
| `tool_events` | Tool call, approval, connection, enablement, and config audit events. Accepted calls store their exact bounded arguments; lifecycle events store no arguments. Pruned to the newest 1,000,000. |
| `host_inference_providers` | Operator enablement, feature flags, and encrypted API keys for the OpenAI and TypeSafe Jev host providers. Model selection lives in reviewed feature code rather than operator state. The dedicated host-inference role has read-only access. |
| `tool_secrets` | One encrypted private JSON object per tool, capped at 16 KiB. |
| `tool_approval_risk_assessments` | Optional one-shot risk annotations that cascade with approvals; never an approval decision. |
| `tool_costs`, `tool_cost_daily` | Immutable reported charges and daily aggregates, independent of tool event retention. |
| `host_inference_usage` | Daily provider/model usage and cost counters; retained for 400 days. |
| `swarm_agent_ai`, `swarm_interaction_days` | On-demand task summaries and daily directed interaction counts, without message text. |
| `conversation_search_state`, `conversation_embedding_queue` | Search generation state and pending derived-vector work tied to retained message rows. |
| `xai_video_storage` | Optional encrypted Grok output-storage credential and bucket configuration, readable by the proxy. |
| `host_diagnostics` | Service-level errors, contained warnings, and bounded maintenance information copied from structured journald records. Brief repeats coalesce by service and fingerprint; one shared cap retains the newest 10,000 rows. List reads omit traceback/context until detail expansion. |
| `counters` | Four lifetime token totals start at zero on deployment, accumulate turn-measurement deltas including corrections, and survive usage retention. Also stores monotonic Home Stats totals for threads, user messages, and agent activity. Agent activity combines agent-authored messages with activity events. Migrations seed each total from retained state, then the thread/event write transaction increments it so later session or audit pruning never lowers the displayed totals. |
| `secret_keys` | The at-rest encryption key for stored secrets (see below). The proxy, tools, and host-inference roles can read it, but their table grants expose only their own ciphertext-bearing rows. |
| `schema_migrations` | Applied migration versions (owned by the migration runner). |

Stored secrets include the Cloudflare tunnel token, GitHub PAT or App private
key and working token, every tool config value, and OAuth provider token
material. `host/runtime/core/secretbox.py` encrypts them with AES-256-CBC through
OpenSSL using the key in `secret_keys`, which the schema creates from
Postgres's CSPRNG. Upgrade and recovery carry ciphertext and key together on
the admin volume. This is an accidental-exposure control, not a root or
offline-database defense: a stray query or pasted row does not expose the
secret, while a complete database dump necessarily includes the key.

Ephemeral values — cached agent runtime statuses
(`orchestrator._RUNTIME_STATUSES`) — live in service memory and reset with the
process.

The data directory is `/mnt/kern-admin/postgres/<major>/main` on the
durable admin volume, so state survives root-volume replacement on
upgrade. The path is versioned by PostgreSQL major
(currently 14, pinned in bootstrap); a future base-image bump that changes the
major requires an explicit `pg_upgrade` step rather than silently opening old
data files with new binaries.

## How runtime code uses it

`host/runtime/core/state/` exposes per-operation accessors that run real queries
against normalized tables; no request materializes the complete state. Hot
paths are indexed for thread/runtime lookup, per-thread event history,
event paging, and pruning. Reads use MVCC transactions and fetch only the rows
they need. Admin-process check-then-act writes use `state.mutation()`, pairing
one database transaction with a process-local mutation lock. The proxy and
tools processes write only through their granted operations, and cross-process
races such as approval decisions use conditional SQL transitions. Events
written inside a mutation share its transaction; serial event ids are unique
and increasing with harmless gaps after aborts.

`host/runtime/core/db.py` owns a small pool in each service process, capped at 14
active sessions per process. PostgreSQL allows 300 connections: the eight
long-running database client processes can use at most 112, leaving 188 for
operator, superuser, deployment, and future fixed-service access. Chat and Web
Apps share the Workspace process's 14-session semaphore; a new operation fails when
those slots or the database are unavailable. Nested
transactions on one thread take separate connections so a read inside a
mutation sees the last committed state.

Growth stays bounded by deliberately high caps (100M agent-event rows, 1M rows
each for network and tool events, 10k host-diagnostic rows, 100k session
mappings per runtime, and 10k decided tool approvals). Ordinary audit logs use
O(1)-planning primary-key range deletes below `MAX(seq) - N`; host diagnostics find
the oldest boundary among the newest N rows because a coalesced row rotates
its sequence without adding a row. Logs prune on their own append cadence, the
rest on the hourly maintenance pass. Count and field-size limits bound growth,
while health reports actual admin-volume usage so capacity can be expanded
before retained data fills it.

## Access control

Access starts with the operating system's user model and then narrows
non-owner roles with table or schema grants:

- Connections are Unix-socket only with `peer` authentication: the client's
  OS user must match its database role, and no passwords exist anywhere.
- `kern-admin` owns the database, `public` schema, and every table; the admin service (and
  the bootstrap's migration/config steps) connect as it.
- `kern-proxy` reads network policy, provider pins, GitHub settings and
  the encrypted working token plus the key needed to decrypt it; it
  inserts/prunes network events and enqueues
  held pushes. It cannot read the stored GitHub credential or other admin
  state.
- `kern-tools` reads enablement/config and the shared secret key, and
  has explicit tool credential, private JSON, approval, event, risk, and cost
  grants. It can read only `provider` and `enabled` from Host AI configuration,
  not provider credentials. It cannot enable a tool or rewrite config.
- `kern-host-inference` reads its provider configuration and the secret-box key,
  and writes/prunes `host_inference_usage`. It cannot change provider settings.
- `kern-browser` has DML access to `browser_settings` and `browser_accounts`
  and read access to `secret_keys`, without general admin-state access.
- `kern-agent-network` reads only network policy and `network_events` for
  the agent-facing introspection tools. It cannot mutate those tables, read
  credentials, or reach tool state.
- `kern-workspace` has explicit grants on Chat, App, memory, schedule,
  navigation, onboarding, read-marker, and swarm tables and their sequences.
  App grants include collection and shared recovery components. Grants differ
  by operation (for example, onboarding is SELECT/INSERT only); the immutable
  migrations define the exact list. It has no DDL or general access to host
  credentials, network policy, or tool tables.
- The `postgres` superuser is reachable only by the `postgres` OS user, i.e.
  by operators through sudo: `sudo -u postgres psql kern_admin`.
- Everyone else, most importantly `kern-agent`, has no role, and
  `pg_hba.conf` ends with an explicit reject rule, so even a process that can
  reach the socket cannot authenticate.

`pg_hba.conf` and `postgresql.conf` are managed config, rewritten by bootstrap
on every deploy (they live inside the preserved data directory, but their
content comes from the root-owned bootstrap, so a previous compromise cannot
persist config edits across an upgrade).

## Schema migrations

Migrations are plain SQL files in `host/migrations/`, named
`NNNN_description.sql`, with one forward-only up section:

```sql
-- migrate:up
ALTER TABLE thread_sessions ADD COLUMN priority BIGINT;
```

`host/runtime/deploy/migrate.py` is the runner
(`python3 -m host.runtime.deploy.migrate {up|status} [--to VERSION]`). Applied
versions are recorded in `schema_migrations`; `up` applies only pending files,
all in one transaction (PostgreSQL DDL is transactional), under an advisory
lock so concurrent runners serialize. It is an in-repo runner rather than
goose/alembic/dbmate so the host needs no extra toolchain and migrations ship
inside the runtime code archive.

Migrations are deploy-plane work, applied in exactly one place: bootstrap
runs `migrate up` (as `kern-admin`) after the database is up and before
services start. This is the upgrade path — redeploy replaces the root volume
and code, preserves the admin volume, and `migrate up` brings the preserved
database to the new code's schema. The admin service itself never migrates:
code and schema change together in one bootstrap or not at all, so a stray
service start can never move the schema under a live instance, and a
schema/code mismatch (unsupported) fails loudly instead of being papered
over.

Chat and Web Apps use this same stream. During the one-time upgrade from the
pre-1.6 generic-app layout, bootstrap first runs through the ledger-conversion
migration, maps every already-applied per-product ledger row to its renumbered
`schema_migrations` entry, and then resumes the normal runner. Thus partially
applied old product histories are not replayed; after consolidation the old
ledger is dropped and all future schema changes are ordinary host migrations.

Migrations are forward-only. A failed migration transaction rolls back
automatically; correcting an already committed change requires a new migration
in a forward release. Data recovery requires restoring a suitable backup with
matching code; installing older code against a newer schema is unsupported.

Rules for changing persisted state shape from now on:

- Never edit an applied migration; add a new `NNNN+1_*.sql` file.
- Include only the `-- migrate:up` section; down sections are rejected.
- Test fresh installation, upgrades from populated historical schemas,
  repeat execution, and transaction rollback on failure.

## Token accounting

`turn_usage` stores one row per orchestrator execution, keyed by thread and
run number. It is admin-owned and contains four token counters, the selected
runtime/model, and start/measurement timestamps. See
[token analytics](token-analytics.md) for normalization and reporting semantics.
