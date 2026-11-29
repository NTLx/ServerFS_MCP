# P1-03 — OpenTelemetry API dependency security gate

Status: candidate remediation, 2026-11-29; Linux and Windows source locks, independent installed artifacts, and patched optional SDK collection passed; Linux fresh Docker/host Bridge topology passed. macOS source convergence and native validation remain pending. No production upgrade has been performed.

## CVE-2026-114603 / GHSA-xcq7-p3pf-p88h

The OpenTelemetry maintainer advisory published 2026-10-12 identifies affected opentelemetry-api versions through 1.45.0 and the fix in 1.45.1. This is a CPU-exhaustion issue in W3C trace-state parsing. All three v0.26.0-derived Core locks inspected before the remediation selected 1.44.0; MCP Python SDK 2.3.0 requires opentelemetry-api >=1.28.0 and includes default protocol tracing and cross-wire trace propagation. The ServerFS metrics flag is not a switch for that SDK trace middleware. Treat the affected dependency as a release blocker independently of an exporter. Actual unauthenticated exploitability through ServerFS ingress has not been established; no attack traffic was sent.

## Narrow candidate correction

Pin opentelemetry-api==1.45.2 explicitly in each Core pyproject.toml and regenerate/verify its platform-local uv.lock. No MCP SDK, Bridge or unrelated package upgrade is required. The Linux and Windows edits are limited to that package and the root package dependency metadata, using official PyPI wheel/sdist URL, size, digest and upload-time metadata; the controller compared parsed locks to the baseline and uv lock --check --offline succeeded. The 1.45.2 universal wheel is 60335 bytes, SHA256 2cbd737377e710ee740d261c94e93fa0f08e6d037c18f17513cc0a2d94479a34. Downloaded on VPS from the official distribution URL; transferred to WorkPC without Windows network access and rechecked before isolated offline installation. Neither existing development venv nor production runtime was changed.

Linux and Windows actual isolated imports confirmed API 1.45.2 with MCP 2.3.0 and normal trace-state parsing. Linux Core metrics test 4 passed/1 skipped, Windows Core metrics and managed Core propagation tests 20 passed/1 skipped. The skipped case needs an actual optional SDK; earlier SDK 1.44.0 collection is historical only. No dependency on an optional exporter or SDK was added. Independent fresh Core/Bridge wheel build/install with actual patched API version and installed dependency checks now passed on Linux (75 Core/87 Bridge passed, two skipped) and Windows (110 Core/81 Bridge passed, eight skipped), including the Windows Rust/PyO3 wheel. The pre-commit offline gate supplied only the exact hash-verified API wheel locally after frozen sync excluded that one package; the permanent gate retains ordinary locked installation and independently verifies installed API 1.45.2, MCP 2.3.0 and dependency compatibility. Fresh Linux Docker build from shipped Dockerfile also contained API 1.45.2 and passed all four file-only/owned/shared/Repo Ops synthetic host-Bridge topology tests without source overlay. Actual matching optional SDK 1.45.2 / semantic conventions 0.66b2 isolated in-memory metrics acceptance now passed on both hosts (five Core and four Bridge tests each, no skips). See p1-04-otel-metrics.md. The independent installed-artifact gate now also compares all 12 registration variants and 28 public tool definitions against the immutable v0.26.0 baseline plus reviewed deltas, and verifies the P2 disabled boundary with the actual installed patched API on Linux and Windows. Windows now includes two real native stdio subprocess regressions (legacy and auto/modern negotiation, file read and read-only write denial), resulting in 112 Core passed/1 skipped and 81 Bridge passed/7 skipped. Linux remains 75 Core/87 Bridge passed, two skipped. The Linux Dockerfile now installs the project once with uv sync --locked --no-dev --no-editable and checks dependency compatibility, removing the second unlocked resolver invocation. A fresh image verified all 29 installed package versions against its lock, no development packages or source tree, and all four isolated Docker topology tests passed. This does not pin base-image digests or system packages. Previous full default suites predate the dependency correction; the final same-integrated-SHA CI, native artifact, and release gates still apply. macOS remains at the old baseline lock in the central worktree until its independent changes are transferred; apply the same verified dependency correction after convergence and perform native lock/build/runtime tests. Do not publish while any applicable Core contains the affected version.

## Core ingress environment isolation

Linux and Windows Bridge startup and provider environment construction now
exclude the Core-only `SERVERFS_HTTP_*` and `SERVERFS_OAUTH_*` namespaces
case-insensitively. Windows native supervisor launch and its direct child
environment builder apply the same exclusion independently. Reuse the same
Bridge predicate for its clean-environment diagnostic, full provider environment
and Qoder deletion overlay. The nonsecret `SERVERFS_OTEL_METRICS_ENABLED`
flag, provider-native configuration and explicit proxy policy are preserved.

Synthetic regression reproduced four failures on each Bridge and four on
Windows Core; fixed related suites: Linux Bridge 63 passed, Windows Bridge 63
passed, Windows Core 64 passed/1 skipped. Actual Windows independent owner
orchestration with real Job, private lease, worker, signed Named Pipe readiness
and EOF shutdown passed three tests, including default/explicit metrics opt-in
and absence of synthetic ingress variables from the actual launch environment.
Installed-input lookup/inventory and publication use isolated fixtures; no
Scheduler registration, real provider call or production secrets were involved.
macOS native implementation and regression remain pending. This is not proof
that production credentials were exposed or that every possible ambient
credential or third-party exporter configuration is isolated.

## References

- https://github.com/open-telemetry/opentelemetry-python/security/advisories/GHSA-xcq7-p3pf-p88h
- https://pypi.org/pypi/opentelemetry-api/1.45.2/json
- https://pypi.org/pypi/mcp/2.3.0/json
- https://github.com/modelcontextprotocol/python-sdk/blob/v2.3.0/docs/run/opentelemetry.md
