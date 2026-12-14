# Windows upgrade

Use the matching `deployment/windows/native-operations.md` and primary Skill gates.

Named runtime install, initial private configuration and Connector helpers are create-only. They are not in-place upgrades; failed attempt markers and partial state must remain for diagnosis. Do not rerun, overwrite, delete or re-ACL to bypass checks. Stage trusted matching native x64 wheel artifacts and offline cache privately; follow the documented v0.28.0-to-v0.29.0 migration (only when verified for that topology; do not reuse a historical migration recipe) for the selected named topology, preserving Scheduler ownership, identity and durable state. A fresh instance is not proof of migration.

Use exact current-user component CLI identity and verified installed runtime. Quiesce ingress, Core and owner in dependency order where affected; never stop a shared owner through its Core. Uninstall removes the selected verified inactive task, not private state. Do not elevate or kill by executable name.

Verify actual version, scheduler state, ACLs and authorized MCP/IPC. No cross-version downgrade, automatic permissive fallback or implicit credential rotation. Keep failed tasks disabled/offline and preserve private state; use only verified same-version recovery.
