# ServerFS public product contracts

The three independent platform implementations share a public contract, not runtime code. This directory contains normative specifications and black-box acceptance data; it is not a runtime dependency. Common tests must exercise public interfaces without importing platform internals.

## Retained configuration lifecycle contract — v0.28.0

- [Configuration lifecycle](v0.28.0/configuration-lifecycle.md): immutable installation identity, mutable administrator policy, explicit owner authority, local restart, native isolation and fail-closed activation.
- [Black-box acceptance vectors](v0.28.0/configuration-lifecycle-vectors.json): required scenarios, not evidence of executed tests.
- [Maintainer invariants](../docs/maintainers/invariants.md): filesystem, protocol, task, authorization and platform requirements.
- [Release notes](../docs/releases/v0.28.0.md) and [release checklist](../docs/v0.28.0-release-checklist.md): supported outcomes and actual acceptance status.

## v0.29.0 additive contracts

- [Capabilities resource schema](v0.29.0/capabilities-resource.schema.json): the redacted, read-only `serverfs://capabilities` resource. Configured availability is explicitly distinct from live Bridge/provider readiness.
- [Configuration preview schema](v0.29.0/configuration-preview.schema.json): the redacted, read-only impact result for `serverfs instance preview`.
- [Support bundle schema](v0.29.0/support-bundle.schema.json): a redacted Core-scoped report; raw logs and public ingress health are intentionally omitted.
- [v0.29.0 release notes](../docs/releases/v0.29.0.md) and [acceptance record](../docs/v0.29.0-release-checklist.md).


## v0.30.0 additive filesystem contracts (candidate)

- [Filesystem tool definitions](v0.30.0/filesystem-tools.json) and [behavior](v0.30.0/filesystem.md).
- Additions extend, rather than rewrite, the v0.26.0 baseline and v0.27.0 deltas. Candidate status is not release evidence.

The public MCP registration is checked against the immutable [v0.26.0 baseline](v0.26.0/mcp-tools.json) plus the reviewed v0.27.0 JSON deltas and v0.30.0 candidate additions. These versioned machine-readable fixtures remain executable compatibility inputs; do not rewrite their registration semantics to make a regression pass. Superseded v0.27.0 prose proposals, release scope and diagnostic evidence are available in the [historical contract tree](https://github.com/NTLx/ServerFS_MCP/tree/704a98722f66f7e1aa32be13d3cf632646534b27/contracts/v0.27.0), not current instructions. Current capability/refusal policy is in the maintainer invariants and current runbooks. Review public schema or security changes centrally before independent implementation.

The v0.30.0 target is fresh installation and forward migration from v0.29.0 within separately verified topology and native boundaries; cross-version downgrade is not supported. Schema conformance alone is not native or public-ingress acceptance.
