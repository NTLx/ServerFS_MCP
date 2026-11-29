# v0.27.0 — Conditional protocol extensions (P2)

Status: **controller compatibility decision, 2026-11-29; production extensions remain disabled**. This records the P2 disposition required by the [approved plan](../../docs/plans/dev_plan_v0.27.0.md), not a claim of Host interoperability, release acceptance, or an authorization to expand outbound access.

## P2-01 — Events

The official [SEP-3415](https://github.com/modelcontextprotocol/modelcontextprotocol/blob/main/seps/3415-events-extension.md) is Final; the separately versioned [Events specification](https://github.com/modelcontextprotocol/ext-events/blob/main/specification/beta/events/events.mdx) is Beta. The official extension targets MCP 2026-07-28 and later, advertised through `capabilities.extensions["io.modelcontextprotocol/events"]`; poll, push and webhook are alternative delivery modes.

The [OpenAI MCP Events integration guide](https://developers.openai.com/plugins/build/mcp-events), checked 2026-11-29, describes webhook delivery in Work (web and desktop Cloud) and dots. Its documented draft capability is `capabilities.events` and it includes legacy initialization support. That is not the same negotiation contract as the published Beta extension. It explicitly does not support poll or push delivery for this integration. Availability in this account, actual ServerFS subscription interoperability, and the draft-to-Beta transition have not been tested.

The pinned Python Core SDK 2.3.0 distribution was inspected on Linux; no Events extension module was found in the targeted module inventory. The official Inspector's [Events test-server documentation](https://github.com/modelcontextprotocol/inspector/blob/main/docs/test-servers.md) describes serving the extension directly rather than through an SDK implementation.

**Disposition:** no Events capability advertisement, no webhook receiver/delivery, no new outbound permissions or persistent subscription subsystem in this candidate. Existing task-event and result-read tools remain the fallback. A future experiment must pin the normative revision and Host negotiation, use the existing durable task-event source, and prove authenticated per-Core/workdir ownership, callback HTTPS/SSRF policy, signed verification, bounded retries/replay/deduplication, refresh/revocation and restart isolation before opt-in. Event payloads should contain minimal opaque task references/status, not output or approval contents. Host delivery does not imply automatic resumption of an ordinary chat. Do not add draft-only capability aliases as a shortcut.

## P2-02 — Tasks

[SEP-2663 / Tasks](https://tasks.extensions.modelcontextprotocol.io/specification/2026-07-28/tasks) defines a distinct extension. The [v2.3.0 Python SDK roadmap](https://github.com/modelcontextprotocol/python-sdk/blob/v2.3.0/ROADMAP.md) records Tasks as not implemented; it is not wire-compatible with the former experimental core Tasks.

**Disposition:** retain ServerFS task submission, discovery, event/result pagination, interaction, message and cancellation tools. Do not advertise standard Tasks, reintroduce removed v1 experimental handlers, invent task-method schemas, or fork the SDK. Reconsider a thin mapping when supported by the pinned SDK and target Host, using existing task ownership, expiry, cancellation and result snapshots, including exact-once admission and approval semantics. No second task state machine.

## P2-03 — Subscriptions

[MCP 2026-07-28](https://blog.modelcontextprotocol.io/posts/2026-07-28/) consolidates change notifications into `subscriptions/listen`. The [Python SDK v2.3.0 release notes](https://github.com/modelcontextprotocol/python-sdk/releases/tag/v2.3.0) document `MCPServer(subscriptions=False)` as the supported opt-out. All three candidate platform sources explicitly opt out; the public contract check has passed on each native host. ServerFS's static per-instance tool registration and on-demand reads do not currently justify a general watch stream. Do not introduce a filesystem watcher, polling agent, cross-instance bus or NFS support for this feature.

**Disposition:** retain explicit opt-out, no change-notification capability flags or streaming subscriptions, and ordinary authorized tool fallback. If a concrete future need emerges, validate scoped notifications and resource authorization independently of Events and Tasks.

## Candidate evidence and acceptance

Linux actual isolated authenticated loopback Core with SDK 2.3.0: both 2025-11-25 and 2026-07-28 negotiated without Events/Tasks/subscribe/list-change capability; ordinary list_workdirs succeeded. Five unsolicited Events methods and three Tasks methods returned JSON-RPC -32601 / HTTP 404, no result; a valid SDK subscriptions/listen request returned -32601; an unauthenticated Events request returned HTTP 401. A malformed empty listen request separately returned -32602, which is not proof of a valid request's refusal. No provider, outbound callback or production endpoint was used.

The external candidate contract checker additionally verifies the disabled capability boundary and a valid listen refusal through public SDK calls. The revised checker has passed independently on Linux, macOS and Windows, including installed candidate Core artifacts. The final integrated SHA remains pending. All three platforms must pass that gate at the integrated SHA. No positive extension implementation or actual Host acceptance is claimed. Keep optional P1 Apps/MRTR and existing task tools independent of these decisions.
