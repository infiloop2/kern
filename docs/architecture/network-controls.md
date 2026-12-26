# Network Controls

How the host enforces network policy: the firewall, the policy proxy, and the
integration guards. The policy fields an operator or API client sets are in
the [network policy reference](../api/NetworkControls.md).

## Enforcement layers

Defense in depth, fail closed at each layer:

1. **nftables**: inbound is dropped except loopback, established traffic, and
   SSH port 22 when SSH operator access is configured. Outbound is dropped for
   everyone except root, `kern-proxy`, `kern-tools`, `kern-host-inference` (DNS and
   HTTPS only, for bundled tools and host-owned AI providers — see
   [tools host integration](tools/host-integration.md); `kern-admin` has
   no egress at all), `kern-browser` (DNS and public TCP 443/7000 for connected browsers),
   optional `cloudflared`, `systemd-resolved`, and
   `systemd-timesyncd`, with narrow
   loopback exceptions: the agent may reach the proxy port and the agent
   preview port range (`8000-8015`, its own HTTP servers — see
   [agent-preview-ports.md](agent-preview-ports.md)). Admin-to-Workspace browser
   traffic and agent `workspace_api` calls use separate peer-authenticated Unix
   sockets rather than TCP; see
   [workspace-agent-api.md](workspaces/workspace-agent-api.md). The agent has no
   direct network path off the host:
   its only loopback egress is the proxy port and its own preview range, where
   it serves and tests its own HTTP servers. That range is default-deny — only
   the agent (originate + serve) and the operator's SSH forward (view) are
   allowed, and both a destination- and a source-port drop deny every other
   principal in both directions — so no service account can dial a
   preview server or answer a connection the agent opened.
   Non-root DNS is blocked even toward the local `systemd-resolved` stub (DNS
   lookups are an exfiltration channel); only `systemd-resolved`, the proxy,
   tools service, host-inference service, browser service, and optional `cloudflared` may query upstream DNS. If the
   proxy is down, the agent simply has no connectivity.
2. **Proxy environment**: agent processes run with `HTTP_PROXY`/`HTTPS_PROXY`/
   `ALL_PROXY` pointing at the local proxy and trust its CA via the system
   store and `NODE_EXTRA_CA_CERTS`. Tool-package traffic is separate: it runs
   as `kern-tools` and uses that service's direct DNS/HTTPS allowance,
   never the agent policy proxy.
3. **Policy proxy**: every request is checked against `network_controls` before
   any upstream DNS resolution or connection happens, so a denied host name is
   never even resolved (host names are otherwise an exfiltration channel).

## Where the policy lives

Deployment config does not include runtime network controls. The active
policy lives in the normalized network policy tables; a missing policy (fresh
deploy) is the fail-closed empty default, and a preserved database keeps its
policy across redeploys. Operators then enable managed network integrations or
website/domain rules through the admin UI/API. See
[`../api/NetworkControls.md`](../api/NetworkControls.md) for the runtime policy
schema, the managed integration model, and the GitHub repo-scope decision
tables.

## Per-request proxy checks

The proxy enforces, per request:

- Domain match — exact rule wins over wildcards, longest wildcard wins; the rule
  must have a non-empty `allow_http_methods`.
- Method against `allow_http_methods`; HTTPS/WSS on port 443 only. Plain HTTP
  is not supported: every request gets a logged 403 before any body read, DNS
  resolution, or upstream connection.
- `path_guards` regexes against path plus query.
- OpenAI guards: the OpenAI integration owns the required OpenAI domains,
  denies requests that would make OpenAI reach an external URL with request
  data (any web/browse tool other than `web_search` with
  `external_web_access: false` and `indexed_web_access` false-or-absent —
  including `indexed` mode, a bare `web`/`web_fetch`/`browser`/`computer_use`
  tool, and any renamed tool carrying a truthy `*_web_access` flag — plus
  Chat Completions search, standalone search requests that do not opt into
  cached retrieval, and remote MCP tools) while allowing cache-backed search,
  and requires
  data-plane traffic to match the account id inferred from Codex login status
  (failing closed while that id is unavailable). The agent's Codex runtime is
  also pinned to cached web search via a managed
  `/etc/codex/requirements.toml` (`allowed_web_search_modes = ["cached"]`, which
  excludes both `live` and `indexed`), which also disables Codex
  app/plugin/browse feature surfaces (`apps`, `plugins`, `tool_search`,
  `tool_suggest`, `computer_use`, `remote_plugin`, `plugin_sharing`) so the
  agent does not attempt a tool the proxy would deny. The proxy remains the
  ultimate enforcement layer.
- Anthropic guards: the Claude integration owns the
  Claude Code OAuth path on `platform.claude.com` and the Anthropic API domain.
  The API domain fails closed until Claude Code OAuth has established an
  operator-approved account uuid. Each presented bearer is hashed and looked
  up in a bounded in-memory cache for that uuid; on a miss, the trusted proxy
  calls Anthropic's fixed profile endpoint with the bearer and allows the
  original request only when its provider-signed account uuid matches. Raw
  bearers are never cached or logged. The API domain
  also applies a structural body guard that denies Anthropic server-side tools
  which run off-box and reach external URLs with request data: `web_fetch`,
  `code_execution`, and remote `mcp_servers` are always denied, and `web_search`
  is denied unless the operator set `network_integrations.claude.web_search`
  (default off). Claude Code's client-side WebFetch and Bash egress stay gated by
  the domain allow-list instead.
- GitHub guards: the GitHub integration owns the GitHub
  domain set with an all-reads, scoped-writes guard. When enabled, every read
  is allowed (the agent may read any repository the injected token reaches);
  the guard only gates writes, which must target a repository in
  `write_repositories`. Writes that reach past repository content — repository
  administration, forks/generate/transfer, publishing, and automation
  administration — are denied even for a write repository, under one reason
  (`github_repo_admin_write_denied`). Dispatching an existing workflow is
  treated as a repository-scoped write. GraphQL is denied entirely until a real
  GraphQL parser lands, because a `POST /graphql` can mutate and repository
  references in request bodies cannot be verified with path rules. Denials
  carry write-scope reasons in network events. The decision tables live in
  [`../api/NetworkControls.md`](../api/NetworkControls.md#access-enforcement).
- Package guards: `python_packages` and `npm_packages` own fixed read routes
  for PyPI, pythonhosted, the npm registry and Node.js downloads. npm also
  permits POST only to its exact bulk security-advisory endpoint, without
  queries and with bounded, inspected package/version JSON (including npm
  gzip). Publishing and other POST routes remain denied. The complete contract
  is in [NetworkControls](../api/NetworkControls.md#npm-packages-integration).

## Upstream connections, TLS inspection and capacity

The proxy refuses to connect upstream to any address that is not publicly routable
(loopback, link-local, or private ranges), so an allowed domain pointed at an
internal address — by misconfiguration or DNS rebinding — cannot reach host-local
or VPC-internal services through the proxy.

HTTPS and WSS are inspected by terminating client TLS with a per-host certificate
signed by the local proxy CA, then opening a separate verified TLS connection
upstream. Each upstream connection carries exactly one policy-checked request
(`Connection: close`), except WebSockets, which tunnel frames after their
handshake passes policy. A client's `Upgrade` header alone does not make a
WebSocket: the connection becomes a tunnel only once the upstream answers `101
Switching Protocols`. Any other final status becomes the proxy's fixed `502
websocket_upgrade_declined` response and the connection closes; the upstream
response is not exposed as a second general-purpose HTTP path. Anything the
client pipelined behind the handshake is dropped rather than forwarded as
requests no guard inspected. Request bodies are buffered for
inspection — chunked bodies are decoded and re-sent with an explicit
`Content-Length` — and bodies over the host-sized inspection cap (at most
1 GiB) are rejected so the policy always sees the complete body.
The proxy accepts up to 1024 connections, with an explicit 4096-descriptor
and 2048-task service limit. The wire and decoded-output cap is the smaller of
1 GiB and one sixteenth of physical RAM. Only one request or WebSocket message
over 256 KiB may buffer at once; smaller provider prompts can use the remaining
connections. Chunked and compressed requests reserve the large-body slot even
when their wire size is small. When the slot is acquired, the proxy adds available RAM
and free swap, keeps 64 MiB of headroom, and allows up to one body byte per
eight remaining bytes for decoding, parsing and temporary copies. Both wire
and decoded bytes must fit this budget and the physical-RAM cap.
This is an estimate, not a memory reservation or a guarantee against other
processes consuming memory. A host with 2 GiB usable RAM has a 128 MiB cap;
1 GiB inspection requires at least 16 GiB usable RAM. Excess large requests
receive 429 immediately, and excess large WebSocket messages close with a
retryable capacity reason; neither waits while holding a proxy connection slot. A large WebSocket frame reserves a slot only
after more than 256 KiB has actually arrived, and must finish within 30 seconds
once reserved. The tunnel uses an OS selector that supports the proxy's full
file descriptor range.

Bedrock response metering has a separate 64-stream budget. Each meter retains
at most 4 MiB of response data, so its aggregate retained bytes stay below
256 MiB. Excess metered requests receive 429 before an upstream connection is
opened; responses over 4 MiB still relay normally but are recorded without
token counts.

A request that repeats a single-valued header
(`Content-Type`, `Content-Encoding`, `Content-Length`, `Transfer-Encoding`, or
`Authorization`) is denied: the guards read one value while every instance is
forwarded, so two instances would let the upstream act on a meaning the guards
never saw.

## Host firewall and loopback rules

The host firewall accepts outbound traffic from root, the dedicated
`kern-proxy`, `kern-tools`, `kern-browser`, and `kern-host-inference` uids, and optional `cloudflared`
uid. Root egress covers bootstrap/package installation, security updates, and
ordinary root-owned system traffic. The host does not install or configure the
AWS SSM agent, and
snapd is explicitly stopped and masked during bootstrap. Proxy egress is limited
to DNS and TCP 80/443, and only after a request has passed policy. Tools-service
egress is limited to DNS and TCP 443 for the bundled packages' third-party
calls. Host-inference egress is limited to DNS and TCP 443 for its fixed
provider adapters. Browser egress permits DNS and public TCP 443/7000;
private-address destinations are blocked. Cloudflare Tunnel egress is limited to DNS, TCP 443, and TCP/UDP 7844,
and the EC2 security group keeps TCP/UDP 7844 open only when a
`cloudflare_tunnel` operator endpoint
is configured. That 7844 allowance is outbound-only and paired with nftables uid
checks: it is usable by the `cloudflared` connector, not by the agent, admin
API, or proxy users. It does not expose an inbound EC2 port.

Loopback is also uid-scoped. The agent can open new loopback TCP connections
only to the network proxy port and to its own preview range (`8000-8015`), where
it runs and tests its own HTTP servers. That range is default-deny: only the
agent and the operator's SSH forward are allowed, and destination- and
source-port drops deny every other principal both directions, so no service
account reaches a preview server or answers a connection the agent opened, and
the agent still cannot originate from a preview source port. See
[agent-preview-ports.md](agent-preview-ports.md). Workspace has no browser TCP
listener: `kern-admin` reaches its browser Unix socket through filesystem and
peer-uid checks. `kern-workspace` may not initiate TCP connections to the proxy,
browser-facing admin API, or other local listeners. The agent — a non-root user
with no sudo — only inherits root's blanket path by first escalating to root.

## Decision log and policy replacement

Decisions are logged to the `network_events` database table, which the proxy
writes under its own narrow database role. A denied `CONNECT` (no inner
request was readable) is logged with method `CONNECT`.

Policy replacement (`PUT /v1/network/policy`) validates the body and replaces
the normalized policy tables in one transaction; the proxy role can only read
those enforcement inputs. The
proxy reads and validates the policy per request, with deliberately no
fallback cache: a database outage denies every request until the database
returns, and an invalid stored policy equally denies all requests. Fail
closed in every state.

## Integration Packages

Each network integration is a package under
`host/network_integrations/<id>/` with two modules:

- `manifest.py` (pure, importable from config/CLI context): the integration's
  identity and description, the fixed domain apexes it owns, its typed config
  parser, and the denial reasons its guard can emit with agent-facing guidance.
- `guard.py` (proxy runtime): the integration's exact host, method, path, and
  provider-specific request decisions. Integrations can also provide a
  post-allow gate response (the GitHub `.github` push gate), header rewriting
  (GitHub credential injection), and per-message WebSocket inspection (the
  OpenAI external-URL guard). Claude additionally resolves opaque token cache
  misses through a fixed-endpoint account-identity attestation before forwarding.

The registry is hand-written, not discovered: `registry.py` maps integration
ids to manifests and `runtime.py` maps them to guards. This is deliberately
different from bundled tools, which auto-discover — integration
code runs inside the proxy with the proxy's privileges and sees every
request including bearer credentials, so adding one is a reviewed edit to a
registry a security reviewer can read top to bottom, never a drop-in. Unit
tests discover every package containing `manifest.py` and fail if it lacks an
explicit registry or guard entry. The same tests enforce unique ids, unique
denial codes, and disjoint managed apex claims.

The public policy remains operator-oriented: managed provider config is under
`network_integrations.<id>`, with operator-defined domains as the `custom`
integration's `domains` map. Parsing maps each entry one-to-one into typed
integration config. Managed hosts resolve to their fixed integration; every
other host resolves to the `custom` integration, which owns the typed custom
domain rules. A custom rule cannot overlap a managed apex. There is no generic
expanded rule blob or cross-integration guard field.

The proxy owns the pipeline order. Per request it resolves exactly one
integration and calls its hooks: allow decision, then gate response, then
header rewrite before forwarding. The selected integration reads its typed
config directly, including options such as Claude web search and GitHub write
repositories. Fixed routes live beside the provider guard rather than being
generated into a second policy shape.
Cross-cutting security machinery stays in the proxy core — path
canonicalization, bounded body buffering and decompression, the fail-closed
policy load, the public-address connect check — so guards receive normalized,
fully buffered inputs and make one direct decision over typed config plus any
proxy-readable state.

An integration may need tables within the proxy's existing database identity.
Its package owns the runtime logic; the admin-owned migration directory owns
schema creation and narrow grants. The GitHub push gate uses this pattern for
`pending_pushes` and quarantined payloads. Integrations do not run migrations
or gain an independent database identity.

### The xAI integration and Grok runtime

The `xai` integration is the enforcement layer for the Grok Build runtime:
registered, guarded, and tested, with no data-plane request allowed until a
Grok login publishes an account pin. The proxy binds each Bearer token's
account claim directly to that pin. Its route table is itself a security
boundary, keeping chat completions on `api.x.ai` and the session-sync
`code.grok.com` closed beneath owned apexes. Imagine stills and video use
narrow `api.x.ai` routes under the same pin. Video requests require operator
S3 configuration. The proxy supplies signed upload URLs and rewrites verified
completed results to signed GET URLs. The operator separately allows the exact
`<bucket>.s3.<region>.amazonaws.com` hostname through Custom Domain Access,
using GET and the `/grok-videos/.*` path guard. S3 downloads use the ordinary
custom rule and authenticate to AWS with their signature, without a Grok
bearer. No S3 hostname is dynamically owned by the xAI integration.

Full detail, including the server-side tool decisions and why web search is not
offered: [The xAI integration](xai-integration.md).

### One provider for Hermes infrastructure

Managed apex claims are disjoint because the proxy resolves each host to one
integration. Hermes uses one Bedrock account, credential-row region, billing
data, and `bedrock-runtime.<region>.amazonaws.com` endpoints, so the policy
models those concerns as one operator-facing `bedrock` integration.

The agent process never holds the operator's AWS key. The Hermes launcher
injects a fixed dummy access-key id and secret. The guard requires the dummy
access-key id, configured region, SigV4 service `bedrock`, an allowed POST
model path, and header-based long-term-key authentication. It then discards
the dummy signature and re-signs the exact method, path, headers, and body with
the validated operator key from the shared `bedrock_credentials` row. The dummy
values are public routing markers with no AWS capability.

This keeps the boundary direct: one provider row owns the apexes, credential,
and status. Providers with distinct
infrastructure (OpenAI, Claude, GitHub) likewise own their apexes directly.

## Denial Reasons and Agent Introspection

Every proxy denial is one stable snake_case code — the 403 response body, the
WebSocket close reason, and the `network_events.reason_code` column are all
that code, with no parallel prose message. The code is the contract: each
integration manifest catalogs its codes with agent-facing guidance naming the
operator action that would change the outcome, and proxy-core codes
(`network_policy_denied`, `host_not_allowed`, `plain_http_denied`, ...) carry
the same catalog treatment. The admin UI events page renders the code; the
guidance is the human explanation wherever one is needed.

The agent reads this through two always-listed tools on the dedicated
`/run/kern-agent-network/agent-network.sock` socket. The MCP shim combines
them with bundled tools and `workspace_api` into one stable server (see
[tools host integration](tools/host-integration.md)):

- `list_network_integrations` — each registered integration with its
  manifest description, whether it is enabled, and its policy options
  (for GitHub: the write repositories and the `.github` approval toggle),
  plus the custom-domain integration.
- `recent_network_denials` — the newest denied decisions from
  `network_events`, each joined against the denial catalog for guidance. The
  answer is what enforcement actually decided, not a reconstruction: most
  HTTP clients (git, pip, npm) swallow the proxy's 403 reason body, so this
  is how the agent learns why a request failed and what to ask the operator
  for. Probing by real request is safe by construction — a denied request is
  refused before DNS resolution or any upstream connection, and logged.

The `kern-agent-network` service has no internet egress. Its Postgres role
has SELECT-only access to the normalized policy and `network_events`; the
egress-capable `kern-tools` role has no access to those tables. Policy and
decision logs carry no secret material.

### Path canonicalization

Every guarded path — `path_guards` regexes and the GitHub repository match
alike — is canonicalized before matching (`normalized_path`): one
percent-decode pass, then dot-segment collapse (`posixpath.normpath`), with
the leading slash restored and a trailing slash preserved. The principle is
that the guard must evaluate the path in the form the upstream server will
resolve, because any difference between what the guard matches and what the
server serves is a bypass:

- **Percent-decoding** defeats encoding differentials. GitHub decodes
  `%XX` escapes before routing, so `/repos/infiloop2/%6bern` reaches
  the same resource as `/repos/infiloop2/kern`; a raw-string
  comparison would let an encoded spelling dodge (or dress up) the repo
  match.
- **Dot-segment collapse** defeats traversal. A naive prefix check on
  `/repos/listed/repo/../../other/secret/contents` sees a listed repo, while
  the server resolves the `..` segments and serves `other/secret`.
  Decoding runs first, so `%2e%2e` becomes `..` and is then collapsed —
  the two steps compose against encoded traversal.
- The GitHub guard additionally strips one optional **`.git` suffix** from
  the repository path segment. This is compatibility, not security: git's
  smart-HTTP endpoints use `owner/repo.git/...` while the web UI and REST
  API use `owner/repo`, and the policy stores repositories normalized
  without the suffix, so both spellings must land on the same policy row.


Guard inputs that are secrets or account pins live where the proxy can read
no more than it needs: `proxy_provider_pins` tells the proxy which approved
OpenAI/Claude account is currently allowed (SELECT-only for the proxy role).
The admin service may clear that temporary permission when a runtime becomes
inactive, while the user-controlled anchor remains in `provider_accounts`.

Codex's exact bodyless, queryless workspace-discovery GET is an authentication
read: its bearer claim must match its account header, but it needs no pin or
pending operator login. Other requests, including WebSocket upgrades, still
require the data-plane pin. Discovery alone never approves an account or
enables inference; the proxy needs no access to OAuth rows or account metadata.

Each GitHub credential (default or exact repository override) lives in the admin-owned `github_credential` table with
no proxy grant at all, because the network guard only decides repository
reachability and never needs the secret; its secret columns are additionally
encrypted at rest (key in the `secret_keys` table, so a stray read of the
credential table alone reveals nothing). The admin API exposes at most
credential metadata (`configured`, mode, app/installation ids, expiry,
validation status), never token or key material.

An empty scope selects the default. An exact repository row takes precedence
in one database snapshot. Replacing an override atomically withdraws the old
token and masks the default until publication succeeds. A missing write policy
entry suppresses the scoped token immediately. Clearing an override deletes its
mask and restores the default. No login probing or credential retries occur.

Each active working token lives in a proxy-readable `proxy_github_token`
row (the `proxy_provider_pins` pattern): the admin service publishes it on
mint/set/replace and clears it on disable or delete, while the credential row
itself — App PEM key, PAT storage — keeps no proxy grant. The row holds
`secretbox` ciphertext like every other stored secret, and the proxy also
holds SELECT on `secret_keys` to decrypt it; grants are per-table, so key
plus row decrypt exactly the proxy's working set and nothing else — in app
mode a short-lived installation token, refreshed hourly; in pat mode the PAT
itself, one reason to prefer app mode. Bedrock is simpler: there is one
proxy-readable `bedrock_credentials` row, stored only after synchronous
identity validation. The proxy checks
enablement before decrypting and re-signing; disabling is a soft product state
and does not copy or delete credential data. Later AWS failures pass back as
ordinary turn errors and do not mutate credential state.

On the Bedrock hosts the proxy also meters usage out of the responses it
relays. Hermes signs with a fixed routing key id, so an allowed invocation
selects a passive response meter. The meter buffers a copy
of the raw upstream response while the relay forwards it unchanged, then
parses the token usage AWS reports — the `usage` object of a Converse JSON
body, or the `metadata` event inside a ConverseStream event stream — and
increments one `bedrock_usage` counter row per (model, UTC day)
under the proxy's own database role. Metering never affects the relay: a
non-200 response, an unparsed shape, or an oversized body records the request
with no tokens, and the gap between `requests` and `metered_requests` keeps
the undercount visible. The admin API prices these counters at the catalog
rates in the Bedrock manifest to show each runtime's live month-to-date
estimate; no billing API is ever called.

Narrow root-owned helpers carry
the credentialed provider egress the admin service does not have:
`read-aws-account` makes one STS request;
`mint-github-app-token` creates short-lived, installation-wide App tokens;
`audit-github-repo` reads repository facts behind operator warnings; and
`approve-github-push` executes an approved quarantined push. Minted tokens are
deliberately not scoped to the policy's repository list — the GitHub
integration guard above is the per-repository boundary on every request,
and the App installation bounds what the token could reach if the proxy were
bypassed.

The proxy injects the credential per request: on the GitHub auth domains
(`github.com`, `api.github.com`, `uploads.github.com`,
`codeload.github.com`, `raw.githubusercontent.com`) it strips whatever
`Authorization` the agent sent and adds the working token after the repo
guard has passed — as `Bearer` on the REST hosts and as the Basic password
(username `x-access-token`, GitHub's convention for tokens over git smart
HTTP) on the git/web hosts, and only ever inside TLS (the plain-HTTP proxy
path strips agent auth but never injects); on the signed-URL domains it only strips (an Authorization
header breaks a presigned download, and the signed URL is the access control
there). The proxy already terminates TLS on every GitHub request and could
read a bearer token in transit, so injection gives a compromised proxy
nothing it could not already see — what it removes is the **agent's** copy,
and with it the exfiltration channel, the smuggled-credential identity swap,
and the whole agent-file lifecycle (install/remove, staging windows,
credential helpers). git and gh both come from the Ubuntu archive at
bootstrap; git simply sends unauthenticated requests that arrive at GitHub
authenticated, and `/usr/local/bin/gh` is a shim that supplies a fixed
placeholder `GH_TOKEN` (gh refuses to run authenticated calls without one)
that never reaches GitHub. Because the token is applied in transit, a
rotation or a revocation reaches every process — however warm — on its very
next request, and disabling the integration is one row delete with nothing
to uninstall on the agent side.

Each configured repository is additionally audited through
`audit-github-repo` using the working token — visibility, the token's own
effective permissions, default-branch protection, workflows and their
triggers — into the admin-owned `github_repo_audit` table. Facts live in the
database, judgments in code (`github_repo_audit._warnings`), so message
changes never need a re-fetch. Refreshes are forced after credential and
repository-list changes and by the UI re-check action, and TTL-gated (daily)
from the poller; audits warn, never gate.

The admin service converges the working-token row with one
`reconcile()` path — after every credential or policy change and from the
orchestrator poller each cycle. Enablement and credential health are separate
concerns: the policy decides reachability, the credential row decides the
token, and they meet only in reconcile's convergence rule — the working
token is published exactly while GitHub is enabled with a credential stored,
absent otherwise. A credential change or any publish that changes the GitHub
integration, in either direction, mints a fresh App token — installation
tokens carry the repositories *and App permissions* granted at mint time, so
the token must postdate whatever was just granted; only the poller and
unrelated policy edits reuse the cached token until it nears its one-hour
expiry. Failure handling is one rule, fail closed: any failure
records itself in the credential's validation status, withdraws the working
token and the cached mint — a token that may not match the stored credential
or the published repository list must never stay injectable — and is retried
on the next poller cycle. Until it converges, git and gh simply run
unauthenticated — fail closed; the poller's fixed cadence (well inside the
App token's refresh margin) is the one retry path.


## Browser connections

Browser has its own [connection boundary](../development/browser-sessions.md#browser-connection-settings),
independent of the agent policy proxy. Chromium is configured to use an HTTPS
relay on loopback port 7447 inside the same Browser process. Direct uses normal
system hostname connections; Decodo Residential receives hostnames and resolves
them remotely. There is no relay DNS precheck or IP pinning. The Browser UID
firewall blocks access to the host's private and metadata destinations; remote
resolution and destination policy are entrusted to Decodo. Agents cannot reach
the listener. Proxy credentials are sent only after verified TLS to the
fixed Residential gateway. A failed configured route never falls back to the
host's direct connection. The Browser UID allows public TCP 443/7000 and DNS;
proxy use is enforced by configuration and code, not by UID isolation between
Chromium and the relay.

The AWS security group also allows outbound TCP 7000 for Decodo. Security groups
apply to the instance, so the existing host UID rules restrict new connections
on that port to Browser and trusted root; the agent and other services gain no
new egress. No inbound rule is added. Deployment verification probes TCP 7000
from the agent, tools, policy proxy, host-inference and Cloudflare users and
requires them to remain blocked.

The lifecycle CLI, not the host payload, owns security-group rules: it writes
this rule whenever it creates or reapplies the group, including on upgrade.
Selecting a newer host payload with an older CLI checkout therefore does not
add it.
