# Linux upgrade

Use the version-matched `deployment/linux/README.md` and primary Skill gates.

**Core or Connector:** retain exact Compose project, env and all overlays/profiles, old image identity and config. Verify/select the intended image; recreate only the target with `up -d --no-deps --no-build <service>` after satisfying dependency/stop constraints. Retain auth, ingress and signed attachment selection. No generic project restart or down. Use only the documented v0.28.0-to-v0.29.0 migration (only when verified for that topology; do not reuse a historical migration recipe) for the exact topology. Keep previous artifacts as evidence; do not run older images against newer state.

**Host Bridge:** the named `linux_v0250_install` module stages a fresh immutable release label while the old one remains selected. Stage first; quiesce dependent Core operations and prove the selected owner stopped (including manual processes). Select the new label, start only its user systemd unit and verify signed IPC. Selection refuses running/failed/ambiguous units. Retained labels are not a cross-version downgrade guarantee. On failed forward upgrade preserve the private state and stop fence; use only a verified same-version recovery procedure. Do not overwrite release directories or reset grants/leases.

After migration, manage ordinary policy through the private TOML and `serverfs instance restart`. Verify actual component/version and fresh authorized behavior; validate actual public ingress during the authorized cutover.
