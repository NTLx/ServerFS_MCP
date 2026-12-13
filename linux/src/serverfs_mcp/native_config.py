"""Native TOML configuration model (v0.10 Phase A, §7.1).

Native (non-Docker) deployments read an explicit TOML file instead of
``WORKDIR_XX_*`` environment variables. Parsing uses Python 3.12 ``tomllib``
so no new parser dependency is required.

Rules enforced here (fail at startup, never at request time):

- ``path`` is operator configuration, never an MCP argument;
- workdir paths must be absolute native paths;
- aliases keep the current public validation rules (workdirs.ALIAS_RE);
- duplicate aliases fail startup;
- ``read_only`` defaults to true — the safe default, like the env adapter;
- configuration is parsed once; the effective policy is frozen at startup;
- no environment interpolation and no secrets in ``serverfs.toml``.

The TOML model resolves into the same platform-neutral ``Workdir`` /
``EffectiveWorkdirPolicy`` objects the legacy env adapter produces, so the
registry, tools and policy layers see one shape regardless of source.

v0.11 Phase D adds the operator-facing ``[agent]`` model (§7, §7.1). Three rules shape it:

- **Absent or disabled is the v0.10 configuration.** A config with no ``[agent]``
  section, or with ``enabled = false``, must parse to the identical filesystem-only
  result it produced before Phase D. That is the hard upgrade gate, so the
  defaults here are the *absence* of behaviour rather than a parallel default set.
- **No secrets, no endpoint.** The proxy booleans below are routing policy. The
  endpoint itself arrives through the dedicated ``SERVERFS_AGENT_PROXY_URL``
  namespace at runtime and is never written to ``serverfs.toml`` (§7.1, §10).
- **One expression per knob.** The lifecycle timeouts map onto the Bridge's
  existing ``LifecycleLimits`` rather than introducing a second vocabulary with
  the same meaning.
"""

from __future__ import annotations

import json
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from .workdirs import (
    AGENT_MODE_DISABLED,
    AGENT_MODE_WORKSPACE_WRITE,
    AGENT_MODES,
    ALIAS_RE,
    NATIVE_AGENT_RUNTIMES,
    PUBLIC_AGENT_RUNTIMES,
    SLOT_COUNT,
    EffectiveWorkdirPolicy,
    Workdir,
)

# Resource guard, not a numbered deployment slot (§7.3): the native format
# has no 16-slot layout, but an unbounded workdir count would let a config
# file exhaust startup resources. This ceiling is deliberately generous.
MAX_NATIVE_WORKDIRS = 64
MAX_ACP_PROFILES = 16
MAX_ACP_ARGS = 32
MAX_ACP_ARG_LENGTH = 4096
MAX_ACP_PROFILE_BYTES = 65_536
ACP_PROFILE_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,27}$")
REPO_ACTION_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")
MAX_REPO_ACTIONS = 16


class NativeConfigError(Exception):
    """Configuration error in the native TOML file; aborts startup."""


@dataclass(frozen=True)
class NativeServerSettings:
    log_level: str = "INFO"
    agent: NativeAgentSettings | None = None
    repo_ops_enabled: bool = False
    repo_actions: Mapping[str, tuple[NativeRepoAction, ...]] = field(default_factory=dict)

    @property
    def agent_enabled(self) -> bool:
        """Whether this deployment delegates to the Agent Bridge at all.

        ``None`` means the config carried no ``[agent]`` section, which is the
        v0.10 shape and must behave exactly as it did.
        """
        return self.agent is not None and self.agent.enabled

    @property
    def bridge_required(self) -> bool:
        return self.agent_enabled or self.repo_ops_enabled


@dataclass(frozen=True)
class NativeRepoAction:
    """Validated operator-owned named action, in the existing Bridge policy shape."""

    name: str
    argv: tuple[str, ...]
    mutates: bool
    argument: str
    integrity: tuple[tuple[str, str], ...]
    kind: str = "command"
    repository: str | None = None
    github_cli: str = "gh"


@dataclass(frozen=True)
class NativeCodexSettings:
    enabled: bool = False
    #: Routing policy measured in Phase 0F: on WorkPC ``api.openai.com`` and
    #: ``chatgpt.com`` time out direct, so Codex egress requires the proxy.
    use_proxy: bool = True
    codex_bin: str = "codex"

    @property
    def binary(self) -> str:
        return self.codex_bin


@dataclass(frozen=True)
class NativeClaudeSettings:
    enabled: bool = False
    #: Not required on WorkPC, and not measurable without a real turn, so this
    #: stays a per-deployment choice rather than a global "always proxy".
    use_proxy: bool = False
    claude_bin: str = "claude"

    @property
    def binary(self) -> str:
        return self.claude_bin


@dataclass(frozen=True)
class NativeQoderSettings:
    enabled: bool = False
    #: Measured directly reachable on WorkPC; the SDK honours a proxy but falls
    #: back to direct when it fails, so proxying is policy, not connectivity.
    use_proxy: bool = False
    qoder_bin: str = "qodercli"

    @property
    def binary(self) -> str:
        return self.qoder_bin


@dataclass(frozen=True)
class NativeAcpProfile:
    id: str
    command: str
    args: tuple[str, ...] = ()
    use_proxy: bool = False
    probe_timeout_seconds: float = 5.0
    shutdown_timeout_seconds: float = 5.0

    @property
    def runtime_id(self) -> str:
        return f"acp-{self.id}"


@dataclass(frozen=True)
class NativeProxySettings:
    """The dedicated Agent egress proxy policy (§7.1).

    v0.11 supports exactly one source. ``file``, ``registry``, ``winhttp``,
    ``system`` and ``keyring`` are deliberately absent: no such consumer exists,
    and an unused switch is a promise the release cannot keep. The endpoint value
    is never stored here — only the decision to consume it from the environment.
    """

    enabled: bool = False
    source: str = "env"


#: The only proxy source v0.11 supports (§7.1).
PROXY_SOURCES = frozenset({"env"})

#: Mandatory local bypass. Phase 0F measured that an empty or absent ``NO_PROXY``
#: re-enables proxying of loopback, which would route the Bridge's own authenticated
#: Codex control channel through the egress proxy. The operator value merges with
#: this set and can never remove an entry from it.
MANDATORY_NO_PROXY = ("127.0.0.1", "localhost", "::1")


@dataclass(frozen=True)
class NativeAgentSettings:
    """The whole operator-facing Agent model, or ``None`` when the section is absent.

    The lifecycle defaults are the Bridge's own ``LifecycleLimits`` defaults
    (7200 / 1800 / 4 / 168h). Restating them as a second definition would be
    exactly the duplicate semantics §7 forbids, so they are written once in this
    module and the renderer passes them through unchanged.
    """

    enabled: bool = False
    task_timeout_seconds: int = 7200
    interaction_timeout_seconds: int = 1800
    max_active_tasks: int = 4
    retention_seconds: int = 168 * 60 * 60
    codex: NativeCodexSettings = field(default_factory=NativeCodexSettings)
    claude: NativeClaudeSettings = field(default_factory=NativeClaudeSettings)
    qoder: NativeQoderSettings = field(default_factory=NativeQoderSettings)
    acp_profiles: tuple[NativeAcpProfile, ...] = ()
    proxy: NativeProxySettings = field(default_factory=NativeProxySettings)

    def runtime_enabled(self, name: str) -> bool:
        if name.startswith("acp-"):
            return any(profile.runtime_id == name for profile in self.acp_profiles)
        return self.runtime(name).enabled

    def runtime_use_proxy(self, name: str) -> bool:
        if name.startswith("acp-"):
            return self.acp_profile(name).use_proxy
        return self.runtime(name).use_proxy

    def runtime_binary(self, name: str) -> str:
        if name.startswith("acp-"):
            return self.acp_profile(name).command
        return self.runtime(name).binary

    def acp_profile(self, runtime_id: str) -> NativeAcpProfile:
        return next(profile for profile in self.acp_profiles if profile.runtime_id == runtime_id)

    def runtime(self, name: str):
        """The settings for one public runtime name."""
        return {"codex": self.codex, "claude": self.claude, "qoder": self.qoder}[name]

    @property
    def enabled_runtimes(self) -> frozenset[str]:
        native = {name for name in NATIVE_AGENT_RUNTIMES if self.runtime(name).enabled}
        return frozenset(native | {profile.runtime_id for profile in self.acp_profiles})


@dataclass(frozen=True)
class NativeDefaults:
    """Global defaults applied to every native workdir unless overridden."""

    max_read_bytes: int = 524_288
    max_read_lines: int = 500
    max_write_bytes: int = 1_048_576
    allow_hidden: bool = False
    binary_transfer_enabled: bool = False
    max_binary_transfer_bytes: int = 8_388_608
    disable_default_deny: bool = False
    extra_deny_globs: tuple[str, ...] = ()


def _deny_globs(where: str, value: object) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or any(
        not isinstance(item, str) or not item.strip() or "\x00" in item for item in value
    ):
        raise NativeConfigError(f"{where}.extra_deny_globs must be an array of nonempty strings")
    return tuple(dict.fromkeys(item.strip() for item in value))


_MANAGED_WORKDIR_OVERRIDES = {
    "allow_hidden",
    "disable_default_deny",
    "extra_deny_globs",
    "max_read_bytes",
    "max_read_lines",
    "max_write_bytes",
    "binary_transfer_enabled",
    "max_binary_transfer_bytes",
}


def _require_strict_bool(section: str, key: str, value: object, default: bool) -> bool:
    """Strict boolean parsing: an invalid value must abort, never guess."""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    raise NativeConfigError(f"{section}.{key} must be true or false, got {value!r}")


def _require_positive_int(section: str, key: str, value: object, default: int) -> int:
    if value is None:
        return default
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise NativeConfigError(f"{section}.{key} must be a positive integer, got {value!r}")
    return value


def _parse_log_level(server: dict) -> str:
    raw = server.get("log_level", "INFO")
    if not isinstance(raw, str):
        raise NativeConfigError(f"server.log_level must be a string, got {raw!r}")
    level = raw.strip().upper()
    if level not in {"DEBUG", "INFO", "WARNING", "ERROR"}:
        raise NativeConfigError(f"server.log_level value {raw!r} is not a valid level")
    return level


def _require_section(data: dict, name: str) -> dict | None:
    """One TOML table, or None when absent. Absence is never an error."""
    section = data.get(name)
    if section is None:
        return None
    if not isinstance(section, dict):
        raise NativeConfigError(f"[{name}] must be a table")
    return section


def _reject_unknown(section: dict, known: set[str], label: str) -> None:
    unknown = set(section) - known
    if unknown:
        raise NativeConfigError(f"unknown {label} keys: " + ", ".join(sorted(unknown)))


def _parse_proxy(section: dict | None) -> NativeProxySettings:
    defaults = NativeProxySettings()
    if section is None:
        return defaults
    _reject_unknown(section, {"enabled", "source"}, "[agent.proxy]")
    enabled = _require_strict_bool(
        "agent.proxy", "enabled", section.get("enabled"), defaults.enabled
    )
    source = section.get("source", defaults.source)
    if not isinstance(source, str):
        raise NativeConfigError("agent.proxy.source must be a string")
    if source not in PROXY_SOURCES:
        # v0.11 supports exactly one source. Naming the others would imply a
        # consumer that does not exist.
        raise NativeConfigError(
            f"agent.proxy.source must be one of {sorted(PROXY_SOURCES)}, got {source!r}"
        )
    return NativeProxySettings(enabled=enabled, source=source)


def _parse_acp_profiles(value: object) -> tuple[NativeAcpProfile, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise NativeConfigError("[agent.acp_profiles] must be an array of tables")
    if len(value) > MAX_ACP_PROFILES:
        raise NativeConfigError(f"agent.acp_profiles must not exceed {MAX_ACP_PROFILES} entries")
    profiles: list[NativeAcpProfile] = []
    seen: set[str] = set()
    total_size = 0
    for index, entry in enumerate(value):
        where = f"agent.acp_profiles[{index}]"
        if not isinstance(entry, dict):
            raise NativeConfigError(f"{where} must be a table")
        _reject_unknown(
            entry,
            {
                "id",
                "command",
                "args",
                "use_proxy",
                "probe_timeout_seconds",
                "shutdown_timeout_seconds",
            },
            where,
        )
        profile_id = entry.get("id")
        if not isinstance(profile_id, str) or not ACP_PROFILE_ID_RE.fullmatch(profile_id):
            raise NativeConfigError(f"{where}.id has an invalid format")
        if profile_id in NATIVE_AGENT_RUNTIMES or profile_id in seen:
            raise NativeConfigError(f"{where}.id is reserved or duplicated")
        seen.add(profile_id)
        command = entry.get("command")
        if (
            not isinstance(command, str)
            or not command
            or "\x00" in command
            or any(char in command for char in ("\n", "\r"))
            or not _is_absolute_native_path(command)
        ):
            raise NativeConfigError(f"{where}.command must be an absolute native path")
        args = entry.get("args", [])
        if (
            not isinstance(args, list)
            or len(args) > MAX_ACP_ARGS
            or any(
                not isinstance(arg, str) or "\x00" in arg or len(arg) > MAX_ACP_ARG_LENGTH
                for arg in args
            )
        ):
            raise NativeConfigError(f"{where}.args must contain at most 32 bounded strings")
        use_proxy = _require_strict_bool(where, "use_proxy", entry.get("use_proxy"), False)
        timeouts: list[float] = []
        for key in ("probe_timeout_seconds", "shutdown_timeout_seconds"):
            raw_timeout = entry.get(key, 5)
            if not isinstance(raw_timeout, (int, float)) or isinstance(raw_timeout, bool):
                raise NativeConfigError(f"{where}.{key} must be a positive number")
            timeout = float(raw_timeout)
            if not 0 < timeout <= 60:
                raise NativeConfigError(f"{where}.{key} must be between 0 and 60 seconds")
            timeouts.append(timeout)
        total_size += len(
            json.dumps(entry, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
        )
        profiles.append(NativeAcpProfile(profile_id, command, tuple(args), use_proxy, *timeouts))
    if total_size > MAX_ACP_PROFILE_BYTES:
        raise NativeConfigError("encoded agent.acp_profiles must not exceed 65536 bytes")
    return tuple(profiles)


def _parse_runtime(
    section: dict | None,
    *,
    label: str,
    bin_key: str,
    default_bin: str,
    default_use_proxy: bool,
) -> tuple[bool, bool, str]:
    """``(enabled, use_proxy, binary)`` for one runtime table."""
    if section is None:
        return (False, default_use_proxy, default_bin)
    _reject_unknown(section, {"enabled", "use_proxy", bin_key}, f"[agent.{label}]")
    enabled = _require_strict_bool(f"agent.{label}", "enabled", section.get("enabled"), False)
    use_proxy = _require_strict_bool(
        f"agent.{label}", "use_proxy", section.get("use_proxy"), default_use_proxy
    )
    binary = section.get(bin_key, default_bin)
    if not isinstance(binary, str) or not binary.strip():
        raise NativeConfigError(f"agent.{label}.{bin_key} must be a non-empty string")
    binary = binary.strip()
    if any(char in binary for char in ("\x00", "\n", "\r")):
        raise NativeConfigError(f"agent.{label}.{bin_key} contains an invalid character")
    return (enabled, use_proxy, binary)


def _parse_agent(data: dict) -> NativeAgentSettings | None:
    """The ``[agent]`` model, or ``None`` for the v0.10 shape with no such section."""
    section = _require_section(data, "agent")
    if section is None:
        return None

    _reject_unknown(
        section,
        {
            "enabled",
            "task_timeout_seconds",
            "interaction_timeout_seconds",
            "max_active_tasks",
            "retention_seconds",
            "codex",
            "claude",
            "qoder",
            "proxy",
            "acp_profiles",
        },
        "[agent]",
    )
    defaults = NativeAgentSettings()
    codex_enabled, codex_proxy, codex_bin = _parse_runtime(
        _require_section(section, "codex"),
        label="codex",
        bin_key="codex_bin",
        default_bin=defaults.codex.codex_bin,
        default_use_proxy=defaults.codex.use_proxy,
    )
    claude_enabled, claude_proxy, claude_bin = _parse_runtime(
        _require_section(section, "claude"),
        label="claude",
        bin_key="claude_bin",
        default_bin=defaults.claude.claude_bin,
        default_use_proxy=defaults.claude.use_proxy,
    )
    qoder_enabled, qoder_proxy, qoder_bin = _parse_runtime(
        _require_section(section, "qoder"),
        label="qoder",
        bin_key="qoder_bin",
        default_bin=defaults.qoder.qoder_bin,
        default_use_proxy=defaults.qoder.use_proxy,
    )
    acp_profiles = _parse_acp_profiles(section.get("acp_profiles"))
    return NativeAgentSettings(
        enabled=_require_strict_bool("agent", "enabled", section.get("enabled"), False),
        task_timeout_seconds=_require_positive_int(
            "agent",
            "task_timeout_seconds",
            section.get("task_timeout_seconds"),
            defaults.task_timeout_seconds,
        ),
        interaction_timeout_seconds=_require_positive_int(
            "agent",
            "interaction_timeout_seconds",
            section.get("interaction_timeout_seconds"),
            defaults.interaction_timeout_seconds,
        ),
        max_active_tasks=_require_positive_int(
            "agent", "max_active_tasks", section.get("max_active_tasks"), defaults.max_active_tasks
        ),
        retention_seconds=_require_positive_int(
            "agent",
            "retention_seconds",
            section.get("retention_seconds"),
            defaults.retention_seconds,
        ),
        codex=NativeCodexSettings(
            enabled=codex_enabled, use_proxy=codex_proxy, codex_bin=codex_bin
        ),
        claude=NativeClaudeSettings(
            enabled=claude_enabled, use_proxy=claude_proxy, claude_bin=claude_bin
        ),
        qoder=NativeQoderSettings(
            enabled=qoder_enabled, use_proxy=qoder_proxy, qoder_bin=qoder_bin
        ),
        acp_profiles=acp_profiles,
        proxy=_parse_proxy(_require_section(section, "proxy")),
    )


def _parse_defaults(data: dict, *, managed: bool = False) -> NativeDefaults:
    section = data.get("defaults")
    if section is None:
        return NativeDefaults()
    if not isinstance(section, dict):
        raise NativeConfigError("[defaults] must be a table")
    known = {
        "max_read_bytes",
        "max_read_lines",
        "max_write_bytes",
        "allow_hidden",
        "binary_transfer_enabled",
        "max_binary_transfer_bytes",
    }
    if managed:
        known |= _MANAGED_WORKDIR_OVERRIDES
    unknown = set(section) - known
    if unknown:
        raise NativeConfigError("unknown [defaults] keys: " + ", ".join(sorted(unknown)))
    return NativeDefaults(
        max_read_bytes=_require_positive_int(
            "defaults", "max_read_bytes", section.get("max_read_bytes"), 524_288
        ),
        max_read_lines=_require_positive_int(
            "defaults", "max_read_lines", section.get("max_read_lines"), 500
        ),
        max_write_bytes=_require_positive_int(
            "defaults", "max_write_bytes", section.get("max_write_bytes"), 1_048_576
        ),
        allow_hidden=_require_strict_bool(
            "defaults", "allow_hidden", section.get("allow_hidden"), False
        ),
        binary_transfer_enabled=_require_strict_bool(
            "defaults", "binary_transfer_enabled", section.get("binary_transfer_enabled"), False
        ),
        max_binary_transfer_bytes=_require_positive_int(
            "defaults",
            "max_binary_transfer_bytes",
            section.get("max_binary_transfer_bytes"),
            8_388_608,
        ),
        disable_default_deny=_require_strict_bool(
            "defaults", "disable_default_deny", section.get("disable_default_deny"), False
        ),
        extra_deny_globs=_deny_globs("defaults", section.get("extra_deny_globs")),
    )


def _is_absolute_native_path(raw_path: str) -> bool:
    """Lexical absoluteness for either platform's native root syntax.

    Accepts ``/posix/roots``, ``D:\\Windows\\roots`` and UNC
    (``\\\\server\\share`` or the ``\\\\?\\`` prefix form). Rejects
    drive-relative (``D:file``) and bare-relative shapes — those resolve
    against the process CWD, which would make the trusted anchor depend on
    where the service happens to start.
    """
    if raw_path.startswith("/"):
        return True
    # drive-absolute D:\ or D:/ — but NOT D:relative
    if len(raw_path) >= 3 and raw_path[1] == ":" and raw_path[2] in "\\/":
        return True
    # UNC: \\server\share... or \\?\D:\... (both start with two separators)
    return raw_path.startswith("\\\\") and len(raw_path) > 2


def _has_parent_component(raw_path: str) -> bool:
    """True when either separator flavor splits a ``..`` out of the path."""
    return ".." in raw_path.replace("\\", "/").split("/")


def _parse_agent_mode(where: str, value: object) -> str:
    """The frozen Agent mode vocabulary (§15 Phase D).

    Same three values the env adapter and the Bridge already share; no native-only mode is
    introduced, because the mode set is the authorization contract rather than a config detail.
    """
    if value is None:
        return AGENT_MODE_DISABLED
    if not isinstance(value, str) or value not in AGENT_MODES:
        raise NativeConfigError(
            f"{where}.agent_mode must be one of {sorted(AGENT_MODES)}, got {value!r}"
        )
    return value


def _parse_agent_runtimes(where: str, value: object) -> frozenset[str]:
    """The public runtime allowlist for one workdir.

    An unknown or duplicated runtime fails startup rather than being dropped: a silently
    ignored allowlist entry would leave the operator believing a runtime is permitted when the
    Bridge will refuse it.
    """
    if value is None:
        return frozenset()
    if not isinstance(value, list):
        raise NativeConfigError(f"{where}.agent_runtimes must be an array of strings")
    runtimes: set[str] = set()
    for item in value:
        if not isinstance(item, str):
            raise NativeConfigError(f"{where}.agent_runtimes entries must be strings")
        if item not in PUBLIC_AGENT_RUNTIMES:
            raise NativeConfigError(
                f"{where}.agent_runtimes has unknown runtime {item!r}; "
                f"known runtimes are {sorted(PUBLIC_AGENT_RUNTIMES)}"
            )
        if item in runtimes:
            raise NativeConfigError(f"{where}.agent_runtimes has duplicate runtime {item!r}")
        runtimes.add(item)
    return frozenset(runtimes)


def _parse_repo_actions(where: str, value: object, *, enabled: bool, read_only: bool):
    if value is None:
        value = {}
    if not isinstance(value, dict):
        raise NativeConfigError(f"{where}.repo_actions must be a table of named actions")
    if len(value) > MAX_REPO_ACTIONS:
        raise NativeConfigError(
            f"{where}.repo_actions must contain at most {MAX_REPO_ACTIONS} actions"
        )
    if value and not enabled:
        raise NativeConfigError(f"{where}.repo_actions requires repo_ops_enabled = true")
    actions: list[NativeRepoAction] = []
    for name, entry in sorted(value.items()):
        label = f"{where}.repo_actions.{name}"
        if not isinstance(name, str) or not REPO_ACTION_ID_RE.fullmatch(name):
            raise NativeConfigError(f"{where}.repo_actions contains an invalid action name")
        if not isinstance(entry, dict):
            raise NativeConfigError(f"{label} must be a table")
        _reject_unknown(
            entry,
            {"argv", "mutates", "argument", "integrity", "kind", "repository", "github_cli"},
            label,
        )
        kind = entry.get("kind", "command")
        if not isinstance(kind, str) or kind not in {"command", "release_tag", "publish_npm"}:
            raise NativeConfigError(f"{label}.kind is invalid")
        argv = entry.get("argv", [] if kind != "command" else None)
        if not isinstance(argv, list) or (kind == "command" and not argv) or len(argv) > 32:
            raise NativeConfigError(f"{label}.argv must be 1-32 bounded strings")
        if any(
            not isinstance(arg, str)
            or not arg
            or len(arg.encode("utf-8")) > 4096
            or any(c in arg for c in ("\x00", "\n", "\r"))
            for arg in argv
        ):
            raise NativeConfigError(f"{label}.argv must be 1-32 bounded strings")
        mutates = _require_strict_bool(label, "mutates", entry.get("mutates"), False)
        argument = entry.get("argument", "none")
        if not isinstance(argument, str) or argument not in {
            "none",
            "path",
            "basename",
            "release_tag",
        }:
            raise NativeConfigError(f"{label}.argument is invalid")
        if read_only:
            raise NativeConfigError(f"{label} cannot be configured on a read-only workdir")
        repository = entry.get("repository")
        if kind == "command":
            if repository is not None or argument == "release_tag":
                raise NativeConfigError(
                    f"{label}: command cannot accept release tags or repository"
                )
        elif (
            argv
            or argument != "release_tag"
            or not mutates
            or not isinstance(repository, str)
            or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}", repository)
            is None
        ):
            raise NativeConfigError(f"{label}: invalid fixed release policy")
        github_cli = entry.get("github_cli", "gh")
        if (
            not isinstance(github_cli, str)
            or not github_cli
            or any(c in github_cli for c in ("\x00", "\n", "\r"))
            or (github_cli != "gh" and not Path(github_cli).is_absolute())
            or (kind != "publish_npm" and github_cli != "gh")
        ):
            raise NativeConfigError(f"{label}: invalid fixed github_cli path")
        integrity = entry.get("integrity")
        if not isinstance(integrity, dict) or not integrity or len(integrity) > 32:
            raise NativeConfigError(
                f"{label}.integrity must be a non-empty table of at most 32 files"
            )
        pins: list[tuple[str, str]] = []
        for path, digest in sorted(integrity.items()):
            if (
                not isinstance(path, str)
                or not path
                or path.startswith(("/", "-"))
                or "\\" in path
                or "\x00" in path
                or any(part in {"", ".", ".."} for part in path.split("/"))
            ):
                raise NativeConfigError(f"{label}.integrity contains an invalid relative path")
            if (
                not isinstance(digest, str)
                or len(digest) != 64
                or any(c not in "0123456789abcdef" for c in digest)
            ):
                raise NativeConfigError(f"{label}.integrity digest must be lowercase sha256")
            pins.append((path, digest))
        if kind != "command" and not {"package.json", ".github/workflows/publish.yml"}.issubset(
            {path for path, _ in pins}
        ):
            raise NativeConfigError(
                f"{label}: release actions must pin package.json and publish.yml"
            )
        actions.append(
            NativeRepoAction(
                name, tuple(argv), mutates, argument, tuple(pins), kind, repository, github_cli
            )
        )
    return tuple(actions)


def _parse_workdir(
    entry: object,
    index: int,
    defaults: NativeDefaults,
    *,
    agent: NativeAgentSettings | None,
    managed: bool = False,
) -> tuple[Workdir, tuple[NativeRepoAction, ...]]:
    """Validate one [[workdirs]] entry and build a platform-neutral Workdir."""
    where = f"workdirs[{index}]"
    if not isinstance(entry, dict):
        raise NativeConfigError(f"{where} must be a table")
    known = {
        "alias",
        "path",
        "description",
        "read_only",
        "agent_mode",
        "agent_runtimes",
        "repo_ops_enabled",
        "repo_actions",
    }
    if managed:
        known |= _MANAGED_WORKDIR_OVERRIDES
    unknown = set(entry) - known
    if unknown:
        raise NativeConfigError(f"{where} has unknown keys: " + ", ".join(sorted(unknown)))

    alias = entry.get("alias")
    if not isinstance(alias, str) or not ALIAS_RE.fullmatch(alias):
        raise NativeConfigError(
            f"{where}.alias {alias!r} is invalid. Aliases must match "
            "^[A-Za-z][A-Za-z0-9_-]{0,31}$ (letter first, up to 32 chars, "
            "no slashes or spaces)."
        )

    raw_path = entry.get("path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise NativeConfigError(f"{where}.path is required and must be a non-empty string")
    # Platform-neutral absoluteness: POSIX roots start '/', Windows roots
    # start with a drive letter (D:\...), a drive-relative form is refused,
    # and both UNC forms are accepted. ``Path.is_absolute`` on POSIX rejects
    # Windows shapes (and vice versa), so the lexical check is spelled out
    # rather than delegated to the running platform's Path flavor.
    if not _is_absolute_native_path(raw_path):
        raise NativeConfigError(f"{where}.path {raw_path!r} must be an absolute native path")
    if _has_parent_component(raw_path):
        # The root is a trusted anchor (§10.2); a `..` component would make
        # the effective anchor depend on resolution order. Fail closed.
        # Both separators are split: a POSIX flavor Path must still see the
        # `..` inside a Windows-shaped root, so the check cannot rely on the
        # running platform's separator rules.
        raise NativeConfigError(f"{where}.path {raw_path!r} must not contain '..'")

    description = entry.get("description")
    if description is not None and not isinstance(description, str):
        raise NativeConfigError(f"{where}.description must be a string")
    description = (description or "").strip() or None

    read_only = _require_strict_bool(where, "read_only", entry.get("read_only"), True)

    agent_mode = _parse_agent_mode(where, entry.get("agent_mode"))
    agent_runtimes = _parse_agent_runtimes(where, entry.get("agent_runtimes"))
    repo_ops_enabled = _require_strict_bool(
        where, "repo_ops_enabled", entry.get("repo_ops_enabled"), False
    )
    repo_actions = _parse_repo_actions(
        where, entry.get("repo_actions"), enabled=repo_ops_enabled, read_only=read_only
    )

    # A workspace-write workdir is only meaningful against a writable root. This is checked here
    # rather than left to the Bridge so the operator sees it as a configuration error at startup.
    if agent_mode == AGENT_MODE_WORKSPACE_WRITE and read_only:
        raise NativeConfigError(
            f"{where}.agent_mode = 'workspace-write' requires read_only = false"
        )
    if agent_mode == AGENT_MODE_DISABLED and agent_runtimes:
        raise NativeConfigError(
            f"{where}.agent_runtimes requires an agent_mode other than 'disabled'"
        )

    local_globs = _deny_globs(where, entry.get("extra_deny_globs"))

    # Native workdirs carry no legacy slot (§6): the slot is an input-adapter
    # concept belonging to the Compose/env adapter alone.
    # The root is stored as a plain Path; on POSIX a Windows-shaped root is
    # inert data until the backend that can open it exists.
    workdir = Workdir(
        alias=alias,
        root=Path(raw_path),
        description=description,
        read_only=read_only,
        policy=EffectiveWorkdirPolicy(
            allow_hidden=_require_strict_bool(
                where, "allow_hidden", entry.get("allow_hidden"), defaults.allow_hidden
            ),
            disable_default_deny=_require_strict_bool(
                where,
                "disable_default_deny",
                entry.get("disable_default_deny"),
                defaults.disable_default_deny,
            ),
            extra_deny_globs=tuple(dict.fromkeys((*defaults.extra_deny_globs, *local_globs))),
            max_read_bytes=_require_positive_int(
                where, "max_read_bytes", entry.get("max_read_bytes"), defaults.max_read_bytes
            ),
            max_read_lines=_require_positive_int(
                where, "max_read_lines", entry.get("max_read_lines"), defaults.max_read_lines
            ),
            max_write_bytes=_require_positive_int(
                where, "max_write_bytes", entry.get("max_write_bytes"), defaults.max_write_bytes
            ),
            binary_transfer_enabled=_require_strict_bool(
                where,
                "binary_transfer_enabled",
                entry.get("binary_transfer_enabled"),
                defaults.binary_transfer_enabled,
            ),
            max_binary_transfer_bytes=_require_positive_int(
                where,
                "max_binary_transfer_bytes",
                entry.get("max_binary_transfer_bytes"),
                defaults.max_binary_transfer_bytes,
            ),
            repo_ops_enabled=repo_ops_enabled,
            agent_mode=agent_mode,
            agent_runtimes=agent_runtimes,
        ),
    )
    return workdir, repo_actions


def _cross_validate_agent(
    agent: NativeAgentSettings | None,
    workdirs: list[Workdir],
) -> None:
    """Startup-time consistency between ``[agent]`` and the per-workdir policy (§9).

    Only contradictions are rejected. An enabled runtime that no workdir allowlists is
    *not* an error: the operator may be staging a runtime before assigning it, and demanding
    usage would add a restriction no frozen contract requires.
    """
    if agent is None or not agent.enabled:
        # A disabled [agent] section must not leave Agent policy behind on a workdir, or the
        # operator would have configured authorization that nothing will ever honour.
        for wd in workdirs:
            if wd.agent_mode != AGENT_MODE_DISABLED or wd.agent_runtimes:
                raise NativeConfigError(
                    f"workdir {wd.alias!r} configures agent_mode/agent_runtimes but "
                    "[agent] is not enabled"
                )
        return

    for wd in workdirs:
        for runtime in sorted(wd.agent_runtimes):
            if not agent.runtime_enabled(runtime):
                raise NativeConfigError(
                    f"workdir {wd.alias!r} allowlists runtime {runtime!r} but "
                    f"agent.{runtime}.enabled is false"
                )
        # Both native and ACP runtimes require workspace-write.
        if wd.agent_runtimes and wd.agent_mode != AGENT_MODE_WORKSPACE_WRITE:
            raise NativeConfigError(
                f"workdir {wd.alias!r} allowlists native runtimes {sorted(wd.agent_runtimes)} "
                f"and therefore requires agent_mode = 'workspace-write', not {wd.agent_mode!r}"
            )


def load_native_config(path: Path) -> tuple[list[Workdir], NativeServerSettings]:
    """Parse serverfs.toml into (platform-neutral Workdirs, server settings).

    Raises NativeConfigError on any rule violation; the caller aborts
    startup. Root existence/typing checks (directory, not a reparse point on
    Windows) belong to the backend's root acquisition, not to parsing —
    parsing must stay platform-neutral.
    """
    try:
        with open(path, "rb") as fh:
            data = tomllib.load(fh)
    except FileNotFoundError as exc:
        raise NativeConfigError(f"configuration file not found: {path}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise NativeConfigError(f"invalid TOML in {path}: {exc}") from exc
    except OSError as exc:
        raise NativeConfigError(f"cannot read configuration file {path}: {exc}") from exc
    return _parse_config_data(data, managed=False)


def parse_managed_config(raw: bytes) -> tuple[list[Workdir], NativeServerSettings]:
    """Parse an already captured administrator policy snapshot.

    This is only syntax and policy validation. The instance manager must
    independently establish trusted file ownership, native root identity,
    authorization and generation consistency before activation.
    """
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeError, tomllib.TOMLDecodeError) as exc:
        raise NativeConfigError("invalid managed TOML") from exc
    _reject_unknown(data, {"server", "defaults", "workdirs", "agent"}, "configuration")
    server = data.get("server", {})
    if not isinstance(server, dict):
        raise NativeConfigError("[server] must be a table")
    _reject_unknown(server, {"log_level"}, "[server]")
    return _parse_config_data(data, managed=True)


def _parse_config_data(data: dict, *, managed: bool) -> tuple[list[Workdir], NativeServerSettings]:
    if not isinstance(data.get("server", {}), dict):
        raise NativeConfigError("[server] must be a table")
    agent = _parse_agent(data)
    server_settings = NativeServerSettings(
        log_level=_parse_log_level(data.get("server", {})), agent=agent
    )
    defaults = _parse_defaults(data, managed=managed)

    entries = data.get("workdirs", [])
    if not isinstance(entries, list):
        raise NativeConfigError("[[workdirs]] must be an array of tables")
    if not entries:
        raise NativeConfigError("at least one [[workdirs]] entry is required")
    # Named Compose deployments retain their existing physical slot ceiling.
    limit = SLOT_COUNT if managed else MAX_NATIVE_WORKDIRS
    if len(entries) > limit:
        raise NativeConfigError(f"too many workdirs: {len(entries)} exceeds the {limit} limit")

    parsed_workdirs = [
        _parse_workdir(entry, i, defaults, agent=agent, managed=managed)
        for i, entry in enumerate(entries)
    ]
    workdirs = [workdir for workdir, _actions in parsed_workdirs]
    seen: dict[str, int] = {}
    for index, wd in enumerate(workdirs):
        if wd.alias in seen:
            raise NativeConfigError(
                f"workdirs[{index}].alias '{wd.alias}' is a duplicate "
                f"(also configured at workdirs[{seen[wd.alias]}])"
            )
        seen[wd.alias] = index
    _cross_validate_agent(agent, workdirs)
    server_settings = NativeServerSettings(
        log_level=server_settings.log_level,
        agent=agent,
        repo_ops_enabled=any(w.policy.repo_ops_enabled for w in workdirs),
        repo_actions={workdir.alias: actions for workdir, actions in parsed_workdirs if actions},
    )
    return workdirs, server_settings


__all__ = [
    "MANDATORY_NO_PROXY",
    "MAX_NATIVE_WORKDIRS",
    "PROXY_SOURCES",
    "NativeAgentSettings",
    "NativeClaudeSettings",
    "NativeCodexSettings",
    "NativeConfigError",
    "NativeDefaults",
    "NativeProxySettings",
    "NativeQoderSettings",
    "NativeRepoAction",
    "NativeServerSettings",
    "load_native_config",
    "parse_managed_config",
]
