"""CLI entry point for the standalone Agent Bridge."""

from __future__ import annotations

import argparse
import asyncio
import signal
import sys
import threading
from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from pathlib import Path

from . import adapters as runtime_adapters
from .bootstrap import (
    BootstrapError,
    BootstrapFrame,
    RuntimeProxy,
    parse_bootstrap_frame,
)
from .config import BridgeConfig
from .core_grants_private import load_private_core_grants
from .leases import LeaseManager
from .managed_owner_gate import owner_admission
from .preflight import JevTaskPreflight
from .protocol import BridgeProtocolServer
from .runtime_proxy import scrub_process_proxy_environment
from .service import BridgeLimits, BridgeService
from .store import TaskStore


def _require_shared_owner_attachments(config: BridgeConfig) -> None:
    """Refuse Shared Owner startup while its trusted attachment edit is pending."""
    if config.protocol_mode != "v2":
        return
    from .managed_owner_state import INSTALLATION, _read
    from .managed_shared_owner_state import require_applied_shared_attachments

    root = config.state_dir.parent.parent
    if config.managed_generation is None:
        # Legacy signed-v2 installations have no managed owner ledger.
        # A retained ledger of any kind must never be treated as legacy.
        try:
            (root / INSTALLATION).lstat()
        except FileNotFoundError:
            return
        raise ValueError("managed Owner generation is required")
    installation = _read(root, INSTALLATION, 0o400)
    if installation.get("bridge_mode") != "shared":
        return
    state = require_applied_shared_attachments(root, bridge_id=config.bridge_id)
    if state.prepared_generation != config.managed_generation:
        raise ValueError("Shared owner generation differs from installed attachments")


@contextmanager
def _startup_owner_admission(config: BridgeConfig):
    """Keep exclusive managed execution ownership until the Bridge has closed."""
    commit_directory = config.socket_path.parent if config.protocol_mode == "v2" else None
    if config.managed_generation is None:
        yield owner_admission(config.state_dir, None, shared_commit_directory=commit_directory)
        return
    from .linux_managed_start_fence import advance_start_generation, hold_start_fence

    with ExitStack() as stack:
        try:
            parent = stack.enter_context(hold_start_fence(config.state_dir, initialize=True))
            advance_start_generation(parent)
            current = owner_admission(
                config.state_dir,
                config.managed_generation,
                shared_commit_directory=commit_directory,
            )
        except (OSError, ValueError):
            # No raw private paths or process details in startup errors.
            raise ValueError("owner activation start fence or admission refused") from None
        yield current


async def _serve(
    config: BridgeConfig,
    *,
    shutdown_event: asyncio.Event | None = None,
    bootstrap: BootstrapFrame | None = None,
    supervised: bool = False,
) -> None:
    if not sys.platform.startswith("linux"):
        raise ValueError("Linux Bridge requires Linux")
    # Linux may inherit ambient proxy variables from its user-service environment; Claude's SDK
    # cannot delete inherited names from the child. Remove the whole proxy trust domain before any
    # provider SDK/client is constructed. Explicit v0.12 proxy endpoints are held in
    # config/bootstrap objects and mapped downward afterwards, never written back here.
    scrub_process_proxy_environment()
    if config.protocol_mode == "v2":
        if config.lease_key != "alias" or any(
            policy.slot is not None for policy in config.policies._by_alias.values()
        ):
            raise ValueError("Linux protocol_mode v2 requires alias-based workdir leases")
    with _startup_owner_admission(config) as owner_current:
        await _serve_admitted(
            config,
            owner_current=owner_current,
            shutdown_event=shutdown_event,
            bootstrap=bootstrap,
            supervised=supervised,
        )


async def _serve_admitted(
    config: BridgeConfig,
    *,
    owner_current: Callable[..., bool] | None,
    shutdown_event: asyncio.Event | None,
    bootstrap: BootstrapFrame | None,
    supervised: bool,
) -> None:
    store = TaskStore(config.state_dir)
    core_grant_verifier = None
    if config.core_grants_enabled:
        raise ValueError("Windows Bridge v2 requires an independent bridge_id")
    if config.protocol_mode == "v2":
        if not config.bridge_id:
            raise ValueError("v2 Bridge startup requires POSIX and an explicit bridge_id")
        _require_shared_owner_attachments(config)
        core_grant_verifier = load_private_core_grants(
            store=store,
            bridge_id=config.bridge_id,
            policies=config.policies,
            managed_generation=config.managed_generation,
            match_generation=True,
            owner_current=owner_current,
        )
    adapters = {}
    # The runtime-only egress material from the private bootstrap channel. It is handed to the
    # adapters here and applied downward to each runtime's network-owning child; it is never placed
    # in this process's environment, never persisted, and never logged (§15 D2/D4).
    if bootstrap is not None:
        # Windows/native supervision remains authoritative: runtime-only proxy material arrives over
        # the private bootstrap channel and is never persisted in its generated Bridge config.
        runtime_proxy = bootstrap.agent_proxy
    elif config.proxy is not None and (
        config.codex.use_proxy
        or config.claude.use_proxy
        or config.qoder.use_proxy
        or any(profile.use_proxy for profile in config.acp_profiles)
    ):
        # Linux v0.12 is an unsupervised user service. Its private 0600 config may carry the
        # normalized shared endpoint; provider credentials are forbidden for Agent use at config
        # validation, so only a credentialless URL reaches runtime children.
        runtime_proxy = RuntimeProxy(
            url=config.proxy.url,
            no_proxy="127.0.0.1,localhost,::1",
        )
    else:
        runtime_proxy = None
    if config.enable_fake_runtime:
        # The fake runtime is given the same runtime-only material a real adapter would receive, so
        # the D2 tests exercise the real wiring rather than a parallel path.
        fake = runtime_adapters.FakeAdapter(runtime_proxy=runtime_proxy)
        adapters[fake.name] = fake
    if config.codex.enabled:
        # state_dir is the Bridge's private state root. On Windows the Bridge owns the Codex
        # app-server child, so its capability token lives under that root rather than in a
        # workdir; on Linux the adapter ignores it and keeps using the managed daemon's socket.
        codex = runtime_adapters.CodexAdapter(
            config.codex,
            runtime_proxy=runtime_proxy,
            state_dir=config.state_dir,
        )
        adapters[codex.name] = codex
    if config.claude.enabled:
        # The Claude SDK inherits this process's environment wholesale and layers options.env on
        # top, with no way to delete an inherited name. The endpoint therefore reaches the child
        # as an addition-only overlay built by the adapter (§7.2); the supervisor scrub of this
        # process's environment remains the boundary that keeps the inheritance clean.
        claude = runtime_adapters.ClaudeAdapter(config.claude, runtime_proxy=runtime_proxy)
        adapters[claude.name] = claude
    if config.qoder.enabled:
        # The Qoder SDK inherits the Bridge environment wholesale and applies an overlay on top, so
        # the endpoint cannot be handed to it the way Codex is: it arrives through `set_proxy()`
        # after connect, and the environment gets a deletion-only scrub instead.
        qoder = runtime_adapters.QoderAdapter(config.qoder, runtime_proxy=runtime_proxy)
        adapters[qoder.name] = qoder
    for profile in config.acp_profiles:
        acp_adapter = runtime_adapters.AcpAdapter(
            profile,
            runtime_proxy=runtime_proxy,
            load_capabilities=store.load_runtime_capabilities,
            save_capabilities=store.save_runtime_capabilities,
        )
        adapters[acp_adapter.name] = acp_adapter

    preflight = (
        JevTaskPreflight.from_api_key(
            config.jev.api_key,
            proxy_url=(
                config.proxy.url if config.jev.use_proxy and config.proxy is not None else None
            ),
        )
        if config.jev.enabled and config.jev.api_key is not None
        else None
    )

    service = BridgeService(
        store=store,
        policies=config.policies,
        adapters=adapters,
        lease_manager=LeaseManager(
            config.lock_dir,
            shared_gid=config.allowed_peer_gid,
            lease_ids=config.policies.lease_ids(),
        ),
        limits=BridgeLimits(
            task_timeout_seconds=config.limits.task_timeout_seconds,
            interaction_timeout_seconds=config.limits.interaction_timeout_seconds,
            max_active_tasks=config.limits.max_active_tasks,
            retention_seconds=config.limits.retention_seconds,
            max_final_response_bytes=config.limits.result_spool_threshold_bytes,
            result_preview_bytes=min(65_536, config.limits.result_spool_threshold_bytes),
        ),
        preflight=preflight,
        # The supervisor's containment proof, over the private bootstrap channel only. Defaults to
        # False for an unsupervised launch, so recovery stays fail-closed unless containment was
        # actually demonstrated.
        prior_bridge_execution_stopped=(
            bootstrap.prior_bridge_execution_stopped if bootstrap is not None else False
        ),
    )
    server = BridgeProtocolServer(
        service=service,
        socket_path=config.socket_path,
        allowed_peer_uid=config.allowed_peer_uid,
        allowed_peer_gid=config.allowed_peer_gid,
        v2_only=config.protocol_mode == "v2",
        core_grant_verifier=core_grant_verifier,
    )
    try:
        await service.start()
        await server.start()
    except BaseException:
        await server.close()
        await service.close()
        raise

    own_shutdown_event = shutdown_event is None
    stop = shutdown_event or asyncio.Event()
    loop = asyncio.get_running_loop()
    installed_signals: list[signal.Signals] = []
    # The supervised lifecycle uses EOF; ordinary local services use signals.
    if own_shutdown_event and not supervised:
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, stop.set)
            except (NotImplementedError, RuntimeError):
                continue
            installed_signals.append(sig)

    serve_task = asyncio.create_task(server.serve_forever())
    stop_task = asyncio.create_task(stop.wait())
    try:
        done, _ = await asyncio.wait(
            {serve_task, stop_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if serve_task in done:
            await serve_task
    finally:
        for task in (stop_task, serve_task):
            if not task.done():
                task.cancel()
        await asyncio.gather(stop_task, serve_task, return_exceptions=True)
        for sig in installed_signals:
            loop.remove_signal_handler(sig)
        await server.close()
        await service.close()


def unsupervised_refusal(*, supervised: bool, platform: str) -> str | None:
    """Why an unsupervised launch is refused on Windows, or ``None`` when it is allowed.

    The supervision is not merely a launch style on Windows: the supervisor is what holds the
    per-user lifecycle ownership and creates the named Job Object, and those two facts are what
    let a later start know that the previous generation's execution has stopped. An unsupervised
    Bridge has
    neither -- it holds no lease and sits outside any job -- yet it can run providers and create
    recovery guards just the same. If it died leaving an orphan, the next supervisor would acquire
    the lease, conclude containment, and clear a guard for a provider that is still running.

    So on Windows the only supported shape is the supervised one, and an unsupervised launch is a
    refusal rather than a degraded mode. Linux is untouched: the containment argument is Windows's,
    and its deployment shape is unchanged.

    Pure in its inputs so the decision can be pinned off-Windows; ``main`` passes the parsed flag
    and ``sys.platform``.
    """
    if platform != "win32" or supervised:
        return None
    return (
        "an unsupervised Bridge is not supported on Windows: without a supervisor there is no "
        "named Job Object and no per-user lifecycle ownership, so it cannot be shown that a "
        "provider tree it leaves behind has stopped running, and a later start would clear "
        "recovery state it cannot vouch for"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="ServerFS Agent Bridge")
    parser.add_argument(
        "--config",
        type=Path,
        required=True,
        help="Path to the Agent Bridge JSON configuration file",
    )
    parser.add_argument(
        "--supervised",
        action="store_true",
        help=(
            "run under a native supervisor: read one bounded runtime-only bootstrap frame from "
            "stdin, then treat stdin EOF as the graceful shutdown request (section 15 D4)"
        ),
    )
    args = parser.parse_args()

    # Refused before the configuration is read: the condition does not depend on it, and the answer
    # is the same whether the document is valid or not.
    refusal = unsupervised_refusal(supervised=args.supervised, platform=sys.platform)
    if refusal is not None:
        print(f"bridge refused: {refusal}", file=sys.stderr)
        raise SystemExit(2)

    try:
        config = BridgeConfig.load(args.config)
    except (OSError, ValueError) as exc:
        # Configuration refusals are redacted by construction and name no secret.
        print(f"bridge configuration refused: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc

    if not args.supervised:
        asyncio.run(_serve(config))
        return

    asyncio.run(_serve_supervised(config))


async def _serve_supervised(config: BridgeConfig) -> None:
    """The supervised lifecycle: one bootstrap frame in, pipe-EOF shutdown out.

    The frame is read before anything is started, so a malformed or absent handshake cannot leave a
    half-configured Bridge running. The same pipe then stays open and its EOF is the shutdown cue,
    which reuses ``_serve``'s existing close path rather than adding a second teardown (§15 D4).

    stdin is read on a worker thread rather than through ``loop.connect_read_pipe``. That is a
    measured platform constraint, not a preference: on Windows the default Proactor loop does not
    deliver data from a connected pipe and its transport raises on close, so an asyncio reader
    silently never sees the frame. A blocking read on a thread is the same pipe and the same
    one-frame contract — §15 D4 forbids switching the *transport* to an environment variable or a
    config file, and this does not.
    """
    loop = asyncio.get_running_loop()
    inbox: asyncio.Queue[bytes | None] = asyncio.Queue()

    def _pump() -> None:
        try:
            while True:
                line = sys.stdin.buffer.readline()
                if not line:
                    break
                loop.call_soon_threadsafe(inbox.put_nowait, line)
        except (OSError, ValueError):
            pass
        finally:
            loop.call_soon_threadsafe(inbox.put_nowait, None)

    threading.Thread(target=_pump, name="serverfs-bootstrap-stdin", daemon=True).start()

    async def _first_frame() -> BootstrapFrame:
        line = await inbox.get()
        if line is None:
            raise BootstrapError(
                "the supervisor closed the bootstrap channel before sending a frame"
            )
        return parse_bootstrap_frame(line)

    try:
        frame = await _first_frame()
    except BootstrapError as exc:
        # The message names the failure class only; the frame's contents never reach stderr.
        print(f"bootstrap refused: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc

    # The same queue then carries the shutdown cue: EOF is the supervisor asking for a graceful
    # stop, which is simpler and more reliable than designing a second control protocol.
    shutdown = asyncio.Event()

    async def _watch_eof() -> None:
        while True:
            item = await inbox.get()
            if item is None:
                shutdown.set()
                return
            # Anything after the bootstrap frame is ignored: this channel carries exactly one
            # frame, so a second instruction cannot arrive on it.

    asyncio.ensure_future(_watch_eof())
    await _serve(config, shutdown_event=shutdown, bootstrap=frame, supervised=True)


if __name__ == "__main__":
    main()
