# macOS upgrade

Use the matching `deployment/macos/README.md` and primary Skill gates.

Named staging is create-only. Do not overwrite an installed runtime, pinned snapshot, private manifest or App to simulate an upgrade. Stage trusted matching native arm64 artifacts privately; verify signatures and Login Items requirements. Use the documented v0.29.0-to-v0.30.0 migration (only when verified for that topology; do not reuse a historical migration recipe) for the selected topology; retain the original signed App/registration where the procedure requires it. Stop at a plan if that exact path is unsupported. Preserve current runtime, state and recovery evidence.

Use mode-specific lifecycle: file-only, owned pair or shared Core. Stop ingress before stopping Core/owned pair; native stop guard refuses active Connectors. Shared Core never stops its owner and has no named Connector staging. Unstage only eligible inactive state after separate authorization; evidence can cause refusal. Do not force unstage.

Use only the selected named component's lifecycle. Verify a fresh session and unchanged unrelated components; no cross-version downgrade or automatic permissive fallback. Preserve failed state and use only verified same-version recovery.
