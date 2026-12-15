# Maintainer Workflow

Use the smallest workflow that fully validates the boundary you changed. Executed evidence matters; an unrun check is `Not verified`.

## 1. Before editing

1. State the concrete problem or requested outcome.
2. Inspect the current implementation, tests, configuration and relevant docs before changing them.
3. Separate current-state claims from historical records. Do not mechanically replace old version numbers inside release histories, plans or acceptance evidence.
4. Identify the narrowest affected boundary: filesystem/MCP, Agent Bridge, deployment/platform, website/docs, release metadata or Git-only work.
5. Keep unrelated cleanup out of the change.

For delegated Agent work, specify one atomic objective, allowed mutation scope, stop conditions and required evidence. A verification-only task does not gain permission to edit when it finds a failure.

Never disguise, fragment or relocate instructions to evade a provider safety check. Narrow legitimate work at a real capability boundary instead.

## 2. During the change

- Make every changed line trace to the requested outcome.
- Match existing architecture and naming before introducing a new abstraction.
- Preserve public schemas and behavior unless the requested change explicitly alters them.
- Runtime/filesystem/security behavior fixes should add a regression test at the public surface where the defect was observable when practical.
- Do not claim support for a platform/provider/version from source inspection alone when the project requires measured acceptance evidence.

## 3. Validation gates

### Platform runtime / filesystem / security / base deployment

Run development commands from the owning `linux/`, `macos/` or `windows/` directory. Platform-local validation is not deployment or release authorization.

In each platform's own Core directory:

```bash
uv sync --frozen
uv run ruff check .
uv run ruff format --check .
uv run pytest
uv build --wheel
```

For Linux ingress/deployment changes, additionally run inside `linux/`:

```bash
docker compose config --quiet
docker compose -f compose.yml -f compose.http.yml config --quiet
SERVERFS_IMAGE=serverfs-mcp:dev docker compose build
```

Use `--quiet` for validity-only Compose rendering so expanded secrets are never
printed. The scratch image tag is mandatory: building a published production
tag can shadow that release locally. For Windows, build and test the native
locked Rust kernel in `windows/native/windows/`, including a clean-wheel
import/installation test; for macOS, build the native companion inside
`macos/` and verify its packaged source assets. Follow the platform-specific
acceptance sections below. Platform-local builds and tests may not consume
other platform implementations or a repository-root runtime. Common release
checks run separately from repository root.

For platform isolation and compatibility acceptance, use the following external
repository-level verification tools on the owning native host:

- `<platform Core Python> -I -B deployment/native/platform_isolation.py <platform>`
  (offline by default; `--online` only on a disposable CI runner).
- `<platform Core Python> -I -B deployment/native/check_mcp_contract.py .`
  (immutable v0.26.0 public tool definitions plus reviewed additive deltas, currently v0.30.0; verify the candidate's exact registration matrix).
- `linux/agent_bridge/.venv/bin/python -I -B deployment/native/check_linux_upgrade.py`,
  `macos/.venv/bin/python -I -B deployment/native/check_macos_upgrade.py`, or
  `windows/.venv/Scripts/python.exe -I -B deployment/native/check_windows_upgrade.py`
  for installed Bridge process acceptance. Linux checks forward upgrade from
  the immediately preceding stable release and current-version restart; the
  macOS/Windows historical rollback drivers are legacy diagnostics, not required
  release gates. These external tests use private state, synthetic providers
  and offline dependencies. They are not persistent native-service,
  authenticated ingress or real-provider acceptance; do not substitute them for
  those gates.

Integrate reviewed platform changes at one candidate SHA. Preserve common distribution tooling, immutable contracts and historical records. No Git mutation or publication without explicit maintainer authorization.

### Agent Skills / portable Plugin

Repository operational skills live under `skills/` and the portable skills-only Agent Plugin manifest is root `plugin.json`. These files are a workflow/distribution layer over existing product interfaces, not a second configuration schema.

For any `skills/**`, `plugin.json`, Plugin packaging, or Plugin release-workflow change, run:

```bash
uv run --no-project --python 3.12 python deployment/plugin/package_plugin.py validate
linux/.venv/bin/python -I -B deployment/native/check_distribution.py
```

For changes to packaged content or packaging, also build the archive into a disposable directory and inspect its file list:

```bash
uv run --no-project --python 3.12 python deployment/plugin/package_plugin.py build --output-dir /tmp/serverfs-plugin-check
```

The archive must contain exactly one top-level `serverfs/` Plugin, its `plugin.json`, and the seven runtime Skill directories with Markdown references. Verify tag-matched archive contents; no packaged link escapes its Skill directory. It must not contain `skills/README.md`, local configuration, source/VCS state, `mcp.json`, credentials, or a parallel `.codex-plugin/plugin.json`.

The target release's `plugin.json` version must equal all six platform-local Core and Bridge project versions. On a release tag, the packaging command also receives `--tag vX.Y.Z` and fails closed unless tag, project and Plugin versions agree. Agent Skill instructions must keep platform/source-of-truth links current; do not copy the whole `.env`/TOML schema into skill prose merely to satisfy a test.

### Release metadata and Registry

From repository root run `uv run --no-project --python 3.12 python deployment/native/release_metadata.py --root . --tag vX.Y.Z` (substitute the intended tag), `linux/.venv/bin/python deployment/registry/validate.py`, and focused release metadata/version-gate tests using the Linux development interpreter. Check all six Python locks with `uv lock --check --offline` from their respective platform-local roots; verify the native locked Cargo build on Windows. Version-match the Core, Bridge, native wheel, OCI tag and Plugin; site package version is independent. Registry is a loopback-only read-only Docker entry without built-in caller authentication, not the full deployment. Do not add secrets or broaden its binding to satisfy validation.

### Agent Bridge

A platform's Core pytest configuration does not collect its Bridge suite. For any platform Bridge change, also run from that platform's `agent_bridge/` directory:

```bash
uv sync --frozen
uv run ruff check .
uv run ruff format --check .
uv run pytest
```

For platform-local process E2E, install/sync the matching Core and Bridge environments and use the owning platform's harness and Bridge README.

When Linux host-Bridge shell scripts change, additionally run from `linux/`:

```bash
bash -n deployment/agent-bridge/*.sh
```

Platform-native Windows/macOS changes must also run their platform-specific tests/acceptance path; a green Linux root suite is not a substitute.

For Windows lifecycle changes, run native source/wheel tests plus isolated current-user acceptance for the selected named Core, Connector and Bridge owner. Verify least-privilege task registration, signed IPC, Job containment, explicit stop/start, crash recovery and independence of unrelated components. Hosted CI must not mutate persistent operator tasks.

For Windows pre-upgrade acceptance, do not assume the installed Bridge supports checkout-new private RPCs. Only the exact legacy `METHOD_NOT_FOUND` for a newly introduced probe permits narrowly scoped read-only proof from installed durable state; different or ambiguous failure fails closed. PowerShell 5.1 may promote native stderr to terminating `NativeCommandError` under `$ErrorActionPreference = 'Stop'` even when exit succeeds: temporarily use non-terminating handling, capture streams, restore preference, use `$LASTEXITCODE` and explicit output validation. Do not pass multiline/quote-sensitive source via native argv (`python -c $PythonCode`); use stdin or controlled temporary file with ordinary data as separate args.

For macOS lifecycle changes, additionally build and validate the ServiceManagement companion on the supported Mac from `macos/` and verify the wheel carries its build sources:

```bash
bash native/macos/service_manager/build.sh /tmp/serverfs-service-manager-check
uv build --wheel --out-dir /tmp/serverfs-wheel-check
```

Real `SMAppService` registration, Login Items approval and reboot/login recovery are local operator acceptance steps; hosted CI must not mutate a runner's Login Items.

Prior release-specific waivers are historical, not automatic acceptance for named components. Record isolated native registration, identity, restart/recovery and public ingress evidence separately. Do not reboot a production host solely to obtain evidence.

### Deterministic Repo Ops

Repo Ops crosses the owning platform's MCP surface, host Bridge service, Linux deployment rendering, Git/process execution, writer-lease coordination and release-facing documentation. Run every affected platform Core + `agent_bridge/` gate, plus Linux Compose/render checks and `bash -n deployment/agent-bridge/*.sh` when deployment scripts/config rendering change.

Before release, prove the applicable Repo Ops gates on supported deployments; Linux public acceptance requires all of the following:

1. at least one workdir can enable Repo Ops while Agent mode remains disabled;
2. the public MCP surface exposes exactly `inspect_repo`, `run_repo_action`, `commit_repo_changes`, and `push_repo` in addition to the applicable existing tools;
3. named actions execute only administrator-fixed argv with mandatory reviewed SHA-256 integrity pins and fail closed on pin/path violations;
4. `inspect_repo` status/diff output respects ServerFS hidden/credential deny policy;
5. commit refuses pre-existing staged state and stages only explicit requested paths;
6. push derives the current upstream and supplies one exact refspec, with no caller-selected remote/ref/force path;
7. timeout/output-overflow/cancellation process-tree cleanup completes before the writer lease is released;
8. public ChatGPT MCP E2E completes `actions -> status -> named validation -> explicit diff/commit -> current-upstream push` as applicable, and evidence shows that no `submit_agent_task` / provider task was created.

Internal Bridge RPC/in-container checks are required implementation evidence but do **not** replace the public MCP E2E release gate. Do not use Agent delegation as a fallback when deterministic Repo Ops is unavailable or fail-closed; report the capability gap instead.

### Website / docs-only changes

`site/` is an Astro + Starlight static GitHub Pages site. GitHub Actions is the authoritative build and static acceptance environment because it builds the deployed Pages artifact. Require a successful Pages build and static audit on the exact integrated release SHA. On development hosts, run `git diff --check` and applicable content/link checks; optionally reproduce the CI build with locked dependencies:

```bash
cd site
npm ci
npm run build
cd ..
python3 tests/e2e/v026_site_static_acceptance.py site/dist
```

A host-specific build failure (including the VPS native compiler SIGILL) does not block publication if the exact-SHA GitHub Pages build and static audit pass. Record the local failure and CI evidence separately. Do not change dependencies, toolchains or product source solely to make an incidental development host build the site. Missing hosted CI evidence remains a release blocker.

A static build proves generated routes/syntax, not rendered geometry. Use Node >=22.23.4 per `site/package.json` and locked dependencies; check bilingual route/link parity and base-path assets for site content changes. CSS/layout/interaction changes require appropriate browser evidence (both themes, narrow widths, keyboard and reduced motion as affected). For copy-only changes with unchanged layout, styles and dependencies, static build and local reference checks are sufficient pre-release; a brief browser smoke is useful but not an additional hard gate. If none was executed report visual rendering as `Not verified`.

### Cross-boundary changes

Run every applicable gate. Do not run unrelated heavyweight gates merely because they exist, but do not let one green layer substitute for another affected layer. Carry forward scoped real-runtime evidence when the relevant product, native helpers, dependency locks, deployment semantics and test assumptions remain equivalent. Rerun affected boundaries when any of those inputs change or new evidence indicates a regression. A documentation/test-only successor need not repeat every live provider/connector combination. Mandatory final-SHA automated release gates and actual publication checks remain unchanged.

## 4. Website / GitHub Pages rules

- Keep `site/` a pure static Pages artifact: no SSR, database, serverless runtime or required third-party runtime CDN.
- Project base remains `/ServerFS_MCP/`.
- Custom Astro page URLs use `import.meta.env.BASE_URL`; Starlight-owned base-relative assets remain in the form expected by Starlight. Do not double-prefix the project base.
- English is the root locale; Simplified Chinese lives under `/zh-cn/`.
- The landing page remains one shared `HomePage.astro` with locale-specific copy rather than duplicated layouts.
- Translated docs mirror English slugs under `src/content/docs/zh-cn/`; keep i18n loader/schema enabled.
- Simplified-Chinese font delivery remains deterministic and self-hosted where already configured.
- Let Starlight own semantic light/dark palette foundations. Scope brand overrides by theme rather than globally replacing base gray/black/white variables.
- Prefer content-driven Grid/Flex for semantic diagrams over fixed coordinates that break under localization/responsive widths.

When current platform/release copy changes, read complete affected English and Chinese pages, reconcile them together, then scan the built/source site for stale current-state wording as a supplementary check. Current product pages use only the target version; keep historical evidence in versioned repository records.

## 5. Documentation status hygiene

During release preparation, write release-facing docs in the intended stable-release voice for the exact target version, so the tagged source and published site need no immediate wording-only follow-up. Read affected documents in full and reconcile their meaning with implementation and measured capabilities. Keep unreleased operational status, actual CI/publication state, evidence and remaining gates in the internal release checklist or evidence ledger; do not invent successful checks. Publication remains independently authorized. Track current-file review, historical classification and check evidence separately.

After a release-state cleanup, scan managed docs/site for stale concepts such as:

- `release candidate` / `not yet tagged`;
- an older version described as `current stable`;
- a platform described as planned after it has shipped;
- a runtime list that omits a now-supported provider;
- a historical platform limitation presented as a current product limitation.

Exclude generated/cache/vendor trees and historical development memory such as `.git`, `.workbuddy`, `node_modules` and site build output. Classify every hit: current-state defect vs legitimate historical evidence.

Do not make a search result disappear by falsifying history.

Keep the current working tree small: current product guides, durable ADRs/invariants, one active version plan, release checklist and necessary evidence, and executable contract/validation inputs. After a release or resolved incident, extract still-binding decisions and unresolved risks, pin original evidence to the release tag or immutable Git commit, verify tracked originals and dependency references, then remove superseded plans, diagnostics and inventories from the active tree. Do not create a second archive directory, duplicate status narratives, or rewrite Git history. Keep historical paths discoverable using Git log/show. Repair current links to archived records using immutable references; never silently delete executable dependencies or uncommitted evidence. Repository entry points, platform runbooks, packaged Skills, website sources and configuration examples remain canonical at their required locations.

## 6. Release workflow

Use Semantic Versioning and the repository's established version surfaces. Before publication, reconcile current version/status claims across the release-facing README/docs/site, package metadata/version gates, deployment examples and release notes/checklists that are intended to describe the upcoming/current release. For a release that introduces a new public MCP capability such as Repo Ops, public client E2E acceptance remains a release gate; internal/private RPC evidence alone is insufficient.

### Stable publication contract

Stable publication is **dispatch-first, not tag-first**. Do not manually push a stable tag and then wait to see whether CI passes.

1. Push the intended release commit to `main` and wait for its ordinary CI to complete.
2. Start `.github/workflows/wheel-release.yml` (`Release`) with `workflow_dispatch` on `main`, supplying the exact `vMAJOR.MINOR.PATCH` release tag.
3. The workflow validates that the requested tag matches all release version surfaces and that the dispatched SHA is still the current remote `main`.
4. The exact SHA must then pass the reusable Linux/Container, Windows Native, Windows Agent, macOS Native, and Pages build gates.
5. The reusable release asset gate assembles the seven verified Wheels from the exact workflow run and SHA, builds the version-matched Agent Plugin, and validates the exact eight-asset set and checksums. After all gates complete, the workflow fetches `origin/main` again. If `main` advanced, it fails closed and creates no tag.
6. Only the fully gated SHA may receive the lightweight stable tag. Existing conflicting tags are never moved or force-updated.
7. Publication of the verified eight-asset bundle, GitHub Release, and stable GHCR tags is downstream of that tag creation. The workflow checks the retained bundle again and publishes its exact bytes, not rebuilt wheels. A failed publication step may be retried against the same immutable tag; existing conflicting asset bytes fail closed rather than being overwritten. A failed validation gate cannot create the tag.

8. Pages builds on main pushes and in candidate/Release validation, but does not deploy on those triggers. After the stable Release workflow succeeds, explicitly dispatch `Pages` from current `main` with `deploy_pages=true`. The workflow verifies the version-matched immutable tag is an ancestor, the public release has eight uploaded digest-bearing assets, and the exact tag SHA has a successful stable Release run. This also permits separately authorized documentation-only corrections after a release; no untagged version is deployed.

Publication channels:

- `main` publishes only `:edge` through the ordinary Container workflow;
- a successful stable Release workflow publishes `X.Y.Z`, `X.Y` and `latest` to GHCR;
- the same release run builds three platform-specific Core wheels, three platform-specific Agent Bridge wheels, the Windows native abi3 wheel, and `serverfs-plugin-vX.Y.Z.zip`, gates the assembled bundle before tagging, and attaches the eight verified assets to the GitHub Release. The current wheel targets are Linux x86_64, macOS 27 arm64, and Windows amd64; Linux arm64 is available via the dual-architecture container channel or a platform-local source build;
- production deployments pin exact versions; `edge`/`latest` are not production pins.

A published stable tag is immutable. Post-release documentation/site/metadata corrections land on `main`; never move/recreate the stable tag to absorb them. The repository `skills/` tree remains canonical; do not maintain seven independent skill ZIPs, publish a private ChatGPT Plugin, submit to the Plugin Directory, or create a second stable-release publisher.

Use supported GitHub CLI/API operations (`gh`) for GitHub actions when requested. If a required operation has no supported CLI/API path, report that exception rather than inventing an endpoint.

Do **not** commit, push, create/move tags or publish a release unless the user explicitly asks for that Git operation. Documentation cleanup alone does not imply Git publication authority.

## 7. Deployment discipline

- Build is not deploy; verify the running artifact separately when deployment is requested.
- For managed instances, ordinary policy changes use the local configuration/validation/restart interface. For explicit non-managed Linux Compose, recreation must retain the exact project, env, exposure/auth/file-ingress/Bridge and Connector overlays/profiles. Operate only selected services; no generic project restart/down.
- After Core recreation establish fresh authenticated MCP; operate affected ingress separately only when required. No old SSE replay guarantee. Stop ingress before Core where native guards require it; shared Core never stops its owner.
- Linux host Bridge uses user-scoped named systemd and explicit release stage/select for forward upgrades. Cross-version downgrade is unsupported; failure recovery must preserve private state and remain fail-closed. Native named staging/helpers are create-only: preserve attempt markers and private state; unsupported updates require explicit migration planning.
- Windows development/deployment work belongs on the Windows-native workflow; macOS work belongs on the macOS-native workflow. Do not use one host to infer another host's live state.
- Windows uses the named component CLI documented in `windows/deployment/windows/native-operations.md`; never replace current-user Task Scheduler with SCM/LocalSystem.
- macOS uses named SMAppService lifecycle documented in `macos/deployment/macos/README.md`; respect Login Items approval, do not mutate raw launchd state.
- Never use a persistent or `KeepAlive` `launchctl submit` job as a one-shot delayed maintenance handoff. Temporary macOS maintenance actions must be bounded, and completion evidence must include verification that the temporary launchd job/artifact no longer exists. When ServerFS reports a restart hand-over was scheduled, reconnect and verify the native `service status` hand-over result rather than treating scheduling as completion.

## 8. Reporting completion

Report only evidence actually obtained. If deterministic Repo Ops actions or a direct executor are unavailable, record unexecuted gates rather than silently substituting Agent execution or reporting historical evidence as new:

- files changed and why;
- tests/build/checks actually run, with pass/fail status and relevant counts where available;
- whether the change was source-only, built, deployed and/or live-E2E verified;
- residual limitations, skipped checks and unrelated/pre-existing dirty state.

Do not say `should pass` for an unexecuted check. Use `Not verified`.

End-to-end verification through ChatGPT belongs to the maintainer/orchestrator layer; a delegated local Agent cannot claim it merely because its local MCP surface passed.

## 9. Language

Repository code, comments, docstrings, tests, commits, pull requests and maintainer instruction files are English unless the artifact is explicitly a localized surface. Communicate with the repository maintainer in Chinese.
