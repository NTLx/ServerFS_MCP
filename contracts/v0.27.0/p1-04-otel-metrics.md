# Optional OpenTelemetry metrics (v0.27.0 candidate)

Status: engineering implementation, not a production deployment or a collector setup.

The pinned MCP Python SDK 2.3.0 already has protocol-level tracing and depends on
`opentelemetry-api`. ServerFS does not install a second tracing middleware,
configure a global provider, start a listener, or choose any exporter/destination.

Set `SERVERFS_OTEL_METRICS_ENABLED=true` in the **specific Core or Bridge process**
to enable the ServerFS metric instruments. Unset/false/invalid values keep them
disabled. A process must also have an operator-configured OpenTelemetry
MeterProvider to collect anything. The standard Core environment includes the
API but not the SDK; the default Bridge environment has neither. The optional
SDK/API belongs to the operator's deployment environment, not a dependency on the
other platform or component. Without the optional API the Bridge warns and
retains all existing local observations; with the API but no provider, no-op
instruments are expected. Existing local logs, diagnostic queries, metrics
snapshots and public MCP schemas are unchanged.

Linux Compose forwards the flag to the Core container (default false). This flag
alone does not install a provider in the image. Set it separately in the host
Bridge environment if desired. Current rebuilt Docker image acceptance verified
both enabled and disabled instrument-call behavior with a test meter, actual
PID 1 flag in direct-published and internal-only Compose Core containers,
authenticated file read/write and internal port isolation. The same candidate
image passed three host-Bridge owned/shared/multi-workdir/Repo Ops fixtures.
Reports: `scratchpad/v0270-current-docker-metrics-v2.json` and
`scratchpad/v0270-current-docker-owned-shared.json`.
The current multi-instance Docker fixture additionally asserts distinct actual
PID 1 flag values for peer Cores before/after independent Core restart,
Core restart while the Bridge is absent, and Bridge recovery, with retained
signed task access and unchanged peer identity. Report:
`scratchpad/v0270-docker-multi-instance-metrics.json`.

Windows managed Core accepts the optional existing metrics flag in its private
instance HTTP environment input (the manifest's `auth_file`). Explicit stored
values normalize to canonical true/false and take precedence over the ambient
switch; omitted preserves the existing ambient behavior. Arbitrary exporter
settings remain refused. The flag is not propagated to Connector minimal
environments. No Scheduler schema or new configuration file is introduced.
Before rolling back to a version that rejects the additional field, remove it
from the private input while the owned Core is stopped. No automatic rewrite.
Three actual Scheduler generations of a fresh private installed Core passed
with inputs on/false/true and 2/0/2 fixed instrument records, respectively,
from successful authenticated read_text_file calls. A test-only meter was
installed in the disposable fixture venv, not the product wheels. Real
Scheduler readiness, stop, immutable config/task identity, production baseline
and cleanup passed. Report:
`scratchpad/v0270-windows-scheduler-metrics-report.json`.
This is file-only Core acceptance, not all registered Windows topologies.
Windows independent Bridge owner now has real isolated Job/lease/worker tests
confirming the default/explicit opt-in launch environment and removal of Core
HTTP/OAuth namespaces. This validates owner orchestration, not a registered
Scheduler restart with a metrics flag or collector setup. Current independently
installed owner/native/worker wheels separately passed three actual independent
Bridge Scheduler generations, retaining two completed synthetic tasks and denying
peer ownership. Private state and production task baseline were preserved.
Report: `scratchpad/v0270-current-scheduler-bridge.json`.
This is installed Bridge lifecycle evidence, not persistent metrics opt-in.

macOS now accepts the existing metrics switch in the private Core environment
input used by default, named file-only, owned and shared staging. The staged
snapshot preserves only an explicitly supplied normalized "true"/"false";
omitting it retains the historical snapshot shape. The shared Python and
compiled Swift validators accept the optional canonical strings and continue
to reject arbitrary exporter settings. An opt-in snapshot is not compatible
with an older shared launcher that rejects the additional key: re-stage
compatible configuration before a historical Core/launcher rollback. No
automatic downgrade or modification of existing snapshots. Source staging,
native Swift gate and independently installed Core tests passed. The named
file-only Core now also has real SMAppService registration and restart evidence:
private input `on` normalized to `true`, observed in the actual isolated Core
process environment before and after restart. Five authenticated local MCP
roundtrips, three independent synthetic Connectors, stop guard, protected
production jobs and fixture cleanup passed. Report: native
`scratchpad/v0270-live-managed-core-metrics-report.json`. No collector or public
Tunnel was used. Two installed named Shared Cores also passed the real SMAppService fixture:
one explicitly disabled, one enabled, with actual environment observations
on the initial PIDs and the enabled Core's recovered PID after a verified
fixture-only crash. Peer Core and Bridge isolation, owner restart,
revocation/rotation/re-authorization and task ownership tests passed;
production launchd baseline and fixture cleanup verified. The stock offline
installer lacked the registry-cached API wheel. The fixture supplied the
exact existing SHA256-verified 1.45.2 wheel via a direct local source in a
temporary exported requirements file, retaining all lock hashes and using
`--require-hashes`. No product installer or lock changes. Report:
`scratchpad/v0270-live-shared-metrics-local-wheel-report.json`.
Subsequent native acceptance primed only the exact official locked API
artifact in the ordinary uv registry cache via PyPI, in a disposable venv
using `--require-hashes` and `--no-deps`. The unmodified stock offline
installer then passed the full two-Shared-Core native fixture, including
disabled/enabled process environments and enabled Core crash recovery.
Report: `scratchpad/v0270-live-shared-metrics-stock-warm-cache-report.json`.
No product installer or lock changes; offline provisioning still requires
a complete cache. The earlier local-wheel path remains diagnostic evidence,
not a special product installation procedure.

A separate native named owned-v2 fixture passed registration and independent
Core stop/start with the same owned Bridge supervisor and child PIDs. The
Core's normalized opt-in was present before and after restart; its switch,
HTTP key and OAuth namespace were absent from the fixture Bridge supervisor
and child. Bridge stop was refused while its Core was registered; signed
task discovery and missing/foreign task/alias checks passed via authenticated
MCP. Report: `scratchpad/v0270-live-owned-core-metrics-report.json`.
The macOS supervisor's pre-launch environment scrub also now excludes the
Core HTTP/OAuth namespaces case-insensitively, matching the Bridge-side
defense. Real direct named-owned supervisor/child launches with synthetic
parent markers verified their absence in the actual child and preservation of
explicit false/true Bridge metrics flags, with signed IPC and cleanup.
Report: `scratchpad/v0270-live-owned-bridge-boundary-report.json`.
This does not verify a separately persisted Bridge flag through SMAppService
registration. An independently installed Core and Bridge pair also passed the real named
owned-v2 SMAppService lifecycle with Core metrics before/after restart,
unchanged Bridge PIDs, Apps resource and ordinary list fallback, stop guard
and cleanup. Reports: `scratchpad/v0270-macos-installed-owned-native-gate.json`
and `scratchpad/v0270-live-installed-owned-core-report.json`.
Default managed restart and separate managed Bridge persistent opt-in remain
unverified. No new persistence mechanism is introduced for this optional metric
switch; the existing native Launcher requires no Bridge environment file.
Use an operator-managed provider configuration with an approved export
destination; no automatic network egress is introduced by ServerFS. Do not
enable broad automatic instrumentation or the SDK's protocol span export
without reviewing private attributes and externally supplied trace context.
The bounded-label guarantee below applies to the **new ServerFS metric
attributes**, not all third-party traces, resource metadata or exemplars.

## Instruments

| Scope | Instrument | Unit | Attributes |
| --- | --- | --- | --- |
| serverfs.core | serverfs.core.tool.calls | 1 | fixed tool name, success/failure |
| serverfs.core | serverfs.core.tool.duration | s | fixed tool name, success/failure |
| serverfs.agent_bridge | serverfs_agent_tasks_total | 1 | existing outcome, runtime_family, mode |
| serverfs.agent_bridge | serverfs_agent_task_duration_seconds | s | same |
| serverfs.agent_bridge | serverfs_agent_queue_wait_seconds | s | existing runtime_family, outcome |
| serverfs.agent_bridge | serverfs_agent_lease_acquisitions_total | 1 | existing outcome, lease_class |
| serverfs.agent_bridge | serverfs_agent_lease_wait_seconds | s | same |
| serverfs.agent_bridge | serverfs_agent_recovery_total | 1 | existing action, outcome, reason_code |

Core metrics are emitted only at existing tool audit boundaries, not for every
possible rejected protocol message, and measure the existing audit duration
rather than new end-to-end distributed tracing. Bridge mirrors only the existing
validated counters/histograms after the local update. Queue depth remains in the
local snapshot; no observable gauge callback reads the private SQLite database
from an exporter thread. No extra task IDs, paths, prompts, response contents,
correlation IDs, model names or arbitrary error messages are added. Failed meter
initialization/recording is non-fatal; an external provider's blocking behavior
is not controlled by this integration.

Checkpoint persistence, retry conflicts, approval reuse and any exporter-specific
dashboards remain future metric decisions; do not advertise unimplemented
instruments. No managed exporter, remote collection, collector integration or
Host deployment has been verified. Historical native in-memory collection on Linux and macOS used SDK 1.44.0
matching the then-current API. Following the
[P1-03 dependency security correction](p1-03-dependency-security.md), actual
isolated API/SDK 1.45.2 and semantic conventions 0.66b2 collection passed on
Linux, macOS and Windows: five Core and four Bridge tests on each platform,
including the real InMemoryMetricReader case with no skip. The exact official
wheels were hash-verified; Windows used offline transfer, and macOS fetched
the same audited SDK and semantic-conventions wheel bytes by bounded HTTPS
before isolated offline installation. Native reports use the basename
`scratchpad/v0270-patched-otel-sdk-report.json` on each host.
Do not install the affected 1.44.0 API for new acceptance.
No existing virtual environment was modified, no SDK or exporter was added to
the default product dependencies, and no remote export was exercised.

References: https://py.sdk.modelcontextprotocol.io/run/opentelemetry/ and
https://opentelemetry.io/docs/languages/python/instrumentation/.
