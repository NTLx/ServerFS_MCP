---
title: Agent Skills
description: Choose a ServerFS operational Skill and install the portable skills-only Agent Plugin.
---

ServerFS maintains seven operational [Agent Skills](https://github.com/NTLx/ServerFS_MCP/tree/v0.29.0/skills). They guide safe use of existing product interfaces; they do not install a ServerFS service by themselves, add MCP tools or grant permissions.

## Select one Skill

<div class="sf-table-scroll" role="region" aria-label="Objective / Skill" tabindex="0">

| Objective | Skill |
| --- | --- |
| New local or named persistent Core | `serverfs-install` |
| Existing Core/workdir policy | `serverfs-configure` |
| Forward migration from v0.28.0 | `serverfs-upgrade` |
| Read-first fault isolation | `serverfs-diagnose` |
| Selected OpenAI or Cloudflare Connector | `serverfs-tunnel` |
| HTTP caller admission | `serverfs-auth` |
| Host Bridge, grants, runtimes or tasks | `serverfs-agent-bridge` |

</div>

Repo Ops has no separate Skill: configure its policy with `serverfs-configure`, manage attachment with `serverfs-agent-bridge`, and perform authorized repository operations directly with the [Repo Ops MCP tools](../repo-ops/). Do not delegate deterministic operations merely to invoke Git.

## Load only what the task needs

1. Read the matching `SKILL.md`; identify installed version, platform, exact component IDs, objective and allowed changes.
2. Load the applicable packaged platform/mode reference, if provided. Select `linux/`, `macos/` or `windows/` in the v0.29.0 checkout as the platform root. Resolve platform runbooks, configuration examples and Bridge paths relative to it; common `docs/` and `site/` paths remain repository-relative, not relative to the ZIP.
3. Read the relevant runbook section, actual configuration and supported CLI/tool schema. If those cannot be established, stop at non-mutating guidance.
4. Use bounded evidence, preserve unrelated work and record actual verification and missing gates.

The repository Skills index is for navigation and maintenance; the essential stop conditions live within each runtime Skill. Avoid loading unrelated platform procedures, historical reports, broad logs or raw binary data into the Agent context.

## Operational boundary

:::caution[Operational limits]
File-only needs no Bridge. Agent and Repo Ops are independent; a Shared Core cannot operate its owner. Connector credentials are not caller authentication. For managed instances, ordinary workdir policy edits use the local instance restart workflow; installation, forward migration from v0.28.0 and separately authorized Shared Owner operations remain distinct. Cross-version downgrade is unsupported; unknown recovery remains fail-closed. Respect native create-only provisioning boundaries. Never overwrite existing policy with an example, disclose private state, clear recovery guards, or treat registration as proof of live readiness. Skills do not override user authorization or the actual product enforcement.
:::

## Portable Agent Plugin

The root `plugin.json` is the skills-only portable Agent Plugins manifest. The v0.29.0 release artifact is `serverfs-plugin-v0.29.0.zip`. Use a trusted version-matched artifact and the importing Agent client's own supported Plugin installation procedure.

The archive contains `serverfs/plugin.json` and the seven Skill directories with Markdown references. It excludes the Skills index, full checkout, `mcp.json`, endpoint URLs and credentials. Configure the actual ServerFS MCP connection separately. The archive does not auto-copy Skills into provider-private directories.

Maintainers can validate and build from the matching checkout using the repository packaging script:

```bash title="Bash example"
python deployment/plugin/package_plugin.py validate --tag v0.29.0
python deployment/plugin/package_plugin.py build --output-dir /absolute/private/output --tag v0.29.0
```

Use Python 3.12 or later. Local build/validation is not release publication or proof of remote service acceptance.


The v0.30.0 candidate Skills and Plugin track candidate source. Use `--tag v0.30.0` for matching candidate validation/build; the ZIP is not published. The candidate targets forward upgrade from v0.29.0 only; historical migration evidence is not sufficient. Use edit preview and image reads only when registered and authorized by the actual service.
