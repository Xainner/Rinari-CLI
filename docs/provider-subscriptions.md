# Provider subscriptions, capabilities and account usage

Local implementation, 2026-09-22. Experimental subscription compatibility is
not a public-vendor API guarantee. Real subscription acceptance and desktop
release pinning remain outstanding.

Engine owns the provider catalog, discovery metadata, credentials, OAuth
operations, transports, quota snapshots and continuation storage. Desktop
consumes `provider.catalog.get`, `provider.auth.start/get/cancel/logout`,
`provider.usage.get`, `provider.diagnostics.get` and `model.capabilities`.
Feature negotiation uses `provider_catalog_v1`, `provider_usage_v1` and
`provider_subscription_auth_v1`. Auth and usage update events contain no tokens.

A browser login for an Engine on another computer (a server, D31,
`provider_auth_relay_v1`) cannot come back to that computer's `localhost`.
The app starts it with `provider.auth.start {ref, method: browser, relay: true}`:
no listener opens here and the answer adds `redirect_uri`. The app listens on
that port on its own computer, opens the system browser and passes what comes
back with `provider.auth.callback {ref, operation_id, query}` →
`{provider_id, status, text}` (the page for the browser). State and PKCE
verifier are checked here exactly as for the local listener; another state is
a 400 and the login keeps waiting. Polling and cancelling are unchanged.

`providers/metadata.py` is shared with context window resolution. Endpoint
metadata wins over the bundled models.dev snapshot; explicit saved overrides
win over both. Refresh the bundled snapshot for a release using
`uv run python scripts/update-provider-metadata.py`, then review the diff.
Unknown or unimplemented transports fail before invocation. Advertising a model
capability alone does not enable an adapter feature.

Signed continuation blocks are stored with the original provider/endpoint/model
identity and survive restart and session fork. They are excluded from public
message snapshots and exports. Migration 0033 adds their storage; migration 0034
indexes provider-identified usage events in the existing session database.

Account quota adapters cover OpenCode Go, OpenRouter, DeepSeek and ChatGPT.
Unknown numbers stay null; account credits and key limits are separate. Cached
queries honor Retry-After and exponential backoff, and expose fetched/retry
timestamps. Inference quota rejection invalidates the successful-cache interval
without making inference wait for another remote usage request. Consumers poll
at most once per minute while visible. Unsupported products link to their panel.
Local usage only counts recorded model events with provider identity; legacy
history and unrecorded auxiliary calls are intentionally not attributed.

Inference failures say which limit was hit. The provider's structured error
fields (`code`, `type`, `status`) decide before the HTTP status, and the
message text is never searched for limit words. A plan quota, missing credits
or a spend cap (`insufficient_quota`, HTTP 402…) is `QUOTA_EXHAUSTED` and is
not retried. An explicit rate code is `RATE_LIMIT` with `limit_kind: rate`; a
429 without a code is `RATE_LIMIT` with `limit_kind: unknown`, so clients say
the provider did not tell which. Errors sent inside a stream (chat, Anthropic,
Responses) use the same classification and lead with the provider's message.
Every error carries `http_status`, `provider_response_code`,
`provider_error_type` and `retry_after_s` when known. The router adds the
`provider_id` and `provider_alias` of the configuration that failed, so a
notice read later points at that provider and not at the current selection.
Quota and rate failures both invalidate the usage cache.

ChatGPT login uses external-browser PKCE or device flow. Refresh tokens live in
the Engine credential store; per-provider file locks serialize renewal across
processes. An authentication rejection may be retried once before output starts.
Copilot uses device flow and its catalog's supported endpoints, with specific
headers for Chat/Responses/Messages. Logout only removes this Rinari connection.
No fallback billing product, account rotation, purchase or reset redemption.

Validation is deterministic with mocked HTTP, including callback state,
occupied port, expiration, concurrent renewal, cancellation, quota isolation,
decimal balances, tool signatures and transport selection. A real Go usage
query succeeded without inference. ChatGPT/Copilot login and paid inference
were not exercised with real accounts. See the desktop repository's
`docs/providers-subscriptions-review-plan.md` for the acceptance matrix.

## Claude Subscription (external CLI transport, 2026-09-30)

A third class of subscription integration: the provider has no endpoint and no
credential, and reaches the vendor through a request-scoped child process of
the official Claude Code CLI. `auth_method` is `external-cli`, `runtime` is
`claude-cli` and the endpoint is the identity `process://claude`, which exists
for routing and diagnostics and is never handed to an HTTP client.

`product_for` grants the product only when endpoint, auth method and transport
all agree, so a custom provider cannot claim credential-free, process-spawning
behaviour by setting `product_id` alone. `ProviderService` writes no
`ProviderCredentialRef` for it and `resolve_secret` returns `None` instead of a
fabricated empty secret. Creation validates the binary and the authentication
source and refuses to save a provider that cannot be shown to run on a
subscription; the same check runs before every request, because an external
login can change the billing source between two turns.
Capabilities: `provider_external_cli_v1`, `claude_subscription_v1`.

Full contract, security boundary and limits: `docs/providers/claude-subscription.md`.

