# ServerFS public product contracts

The [Platform Independence ADR](../docs/architecture/v0.27.0-platform-independence.md) and [development plan](../docs/plans/dev_plan_v0.27.0.md) govern this directory.

This is a product-contract and acceptance boundary, not a runtime package. Platform implementations must build and run without importing or copying code from here. Cross-platform conformance tests may consume these data and interact with a platform only through its public interfaces; do not import platform internals in a common test runner.

- [v0.26.0 baseline](v0.26.0/README.md): frozen behavior, capability surface and provenance for the split-first migration.
- [v0.27.0 acceptance and API deltas](v0.27.0/acceptance-and-api-deltas.md): Gate A matrix and frozen Phase 2 target contract; implementation acceptance remains separate.
- [v0.27.0 remaining release-scope review](v0.27.0/release-scope-review.md): controller proposal, upstream/environment blockers and measured supported scope; maintainer decision pending.
- [P0-02 signed-v2 retry delta vectors](v0.27.0/p0-02-signed-v2-retry.json): conditional runtime capability, scoped retry and mixed-peer compatibility; platform acceptance remains separate.
- [P0-03 result snapshot delta vectors](v0.27.0/p0-03-result-snapshot.json): machine-readable additive schema and behavior vectors; the v0.26.0 registration snapshot remains immutable.
- [P0-04 bounded read-only consent delta vectors](v0.27.0/p0-04-readonly-consent.json): additive wire decisions and fail-closed admission, positive grant reuse pending native enforcement proof.
- [P0-04 structured inventory fallback](v0.27.0/p0-04-structured-inventory-fallback.md): measured deterministic Core reads and real Agent analysis; native reusable-grant acceptance remains open.
- [P1-01 optional Agent task Apps delta](v0.27.0/p1-01-agent-apps.json): default tool contract unchanged; opt-in resource/metadata and safe interaction prototype, actual Host acceptance pending.
- [P1-02 opt-in Elicitation/MRTR vectors](v0.27.0/p1-02-elicitation-mrtr.json): existing ordinary approval tool; unchanged schemas, SDK-protected interaction, actual Host acceptance pending.
- [P1-03 dependency security gate](v0.27.0/p1-03-dependency-security.md): patched OpenTelemetry API requirement, native validation and release blocker.
- [P1-04 optional OpenTelemetry metrics](v0.27.0/p1-04-otel-metrics.md): bounded-label mirror of existing observations; operator-owned metrics pipeline.
- [P2 conditional extension disposition](v0.27.0/p2-extension-disposition.md): Events, Tasks and Subscriptions compatibility, explicit disabled boundary and fallback; real Host acceptance not claimed.
- [v0.28.0 configuration lifecycle contract](v0.28.0/configuration-lifecycle.md): approved design target; immutable installation identity, mutable policy and owner-side authorization, local restart semantics and failure recovery; implementation pending.
- [v0.28.0 acceptance vectors](v0.28.0/configuration-lifecycle-vectors.json): unexecuted cross-platform black-box scenarios and policy fixtures.
- [Maintainer invariants](../docs/maintainers/invariants.md): durable security and behavior rules, including existing deployment limits.
- [Phase 0 inventory](../docs/diagnostics/v0270-phase0-baseline.md): current source/dependency/migration evidence and remaining gates.

Add v0.28.0 contract changes separately from immutable released-version contracts and evidence. Review public schema, security and behavior changes centrally before independent implementation; never equate a schema match with native acceptance.
