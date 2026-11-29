# T03 downstream MCP credential contract

The gateway now fails closed for protected showcase services unless an operator configures both an exact origin and the role-specific key. `SHOWCASE_MCP_API_KEY` is no longer used. The origin is a separate deployment approval from the registry URL. Scheme, host, and port must match exactly; path is not part of the origin. Credentialed HTTP clients disable redirects.

| Receiver service | Gateway read credential | Gateway write credential | Authorized tools |
|---|---|---|---|
| business-intelligence-mcp | `FUSIONAL_BI_READ_KEY` | none | `nl_query` read only; receiver must enforce SELECT-only SQL |
| api-integration-hub | `FUSIONAL_API_READ_KEY` | `FUSIONAL_API_WRITE_KEY` | Stripe lookup read; Slack send and GitHub issue create write |
| content-automation-mcp | `FUSIONAL_CONTENT_READ_KEY` | none | scrape, links, tables, RSS read |
| github-mcp-safe | `FUSIONAL_GITHUB_READ_KEY` | `FUSIONAL_GITHUB_WRITE_KEY` | list, analyze, rate status read; create issue write |
| intelligence-mcp | `FUSIONAL_INTELLIGENCE_READ_KEY` | none | four reviewed research, curated-lead, trending-repo, and daily-pulse tools read hard-coded public sources or static curated records; no service-side mutations |

The API and GitHub receiver role controls must be deployed with their gateway aliases. Their `API_READ_KEYS` are read-only. `API_WRITE_KEYS` may call both read and write methods. Legacy `API_KEY` and `API_KEYS` retain full access during staged migration and must be removed/revoked to complete cutover. A read-only alias cannot be placed in the write or legacy full-access sets; conflicting configuration fails closed. The MCP receiver denies unclassified tools, mixed-role JSON-RPC batches, bodies over 1 MiB, and more than 1,024 request events.

## Staged receiver-first migration

1. Operator records each receiver's actual deployment source, selected gateway registry URL, canonical origin, current credential alias and permissions, and rollback owner. Do not infer an active network path from the source defaults.
2. Deploy receiver support first. Add synthetic `API_READ_KEYS` and `API_WRITE_KEYS` on API Integration Hub and GitHub MCP Safe. Verify read succeeds, read alias cannot call the write MCP tool or REST route, write alias can call the approved write fixture, and legacy alias remains temporarily accepted. Keep provider credentials and tool operations separately scoped.
3. Deploy the gateway with one exact origin and read/write alias per service. Verify its registry origin matches, missing keys disable that service, unknown protected tools do not register, read tools use only read keys, write tools use only write keys, and redirects are not followed.
4. Migrate Christopher and other direct callers one receiver at a time; use read aliases for reads and write aliases for approved mutations. Observe canary allow/deny results and downstream call counts.
5. Revoke legacy keys at receivers, verify legacy denial, remove aliases from gateway and clients, then record final SHAs/config evidence. Keep old keys only for an operator-owned overlap window with expiry.

## Recovery and outstanding operator evidence

Before revocation, rollback only the affected client to the prior key during the approved overlap. After revocation, issue a fresh scoped key or disable that service route; do not restore a revoked key. Reconcile partial writes before retrying. No real key provisioning, receiver restart, deployment, live probe, or revocation is performed by code preparation.

The operator must still choose the effective env source and actual origins; confirm API and GitHub service permissions and API receiver behavior; decide treatment of existing broad legacy keys; identify any other direct callers; approve a canary and overlap expiry; and record revocation evidence. BI's `nl_query` receiver SQL boundary and the intelligence server's tool inventory also require explicit verification before those credentials are used.
