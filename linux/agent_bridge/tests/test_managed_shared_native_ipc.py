"""Disposable real signed Shared Bridge IPC; not a service-manager acceptance."""

import asyncio
import json
import os
import secrets
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

from serverfs_agent_bridge.config import BridgeConfig
from serverfs_agent_bridge.core_grants import CoreGrant, sign_core_request
from serverfs_agent_bridge.core_grants_private import provision_private_core_grants
from serverfs_agent_bridge.linux_managed_shared_update import discover_shared_attachments
from serverfs_agent_bridge.main import _serve
from serverfs_agent_bridge.managed_owner_gate import generation_revision
from serverfs_agent_bridge.managed_owner_state import INSTALLATION
from serverfs_agent_bridge.managed_shared_owner_state import (
    publish_shared_owner_ledger,
    stage_shared_owner_state,
)
from serverfs_agent_bridge.managed_shared_reconciliation import (
    SharedAttachment,
    capture_shared_scope,
    plan_shared_owner_transition,
)
from serverfs_agent_bridge.store import TaskStore
from test_linux_v0250_two_core_isolation import _raw_rpc

CORE = Path(__file__).resolve().parents[2]
PYTHON = CORE / ".venv/bin/python"
pytestmark = pytest.mark.skipif(
    sys.platform != "linux" or not PYTHON.is_file(),
    reason="native managed owner writer and IPC required",
)

CHILD = """
import os, sys
from pathlib import Path
from serverfs_mcp.managed_activation import ActivationRecord, hold_activation

directory, revision, transaction = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
with hold_activation(directory) as write:
    write(ActivationRecord("blocked", revision, transaction))
    print("BLOCKED", flush=True)
    assert sys.stdin.readline().strip() == "authorize"
    write(ActivationRecord("authorized", revision, transaction))
    print("AUTHORIZED", flush=True)
    command = sys.stdin.readline().strip()
    if command == "crash":
        os._exit(17)
    assert command == "apply"
    write(ActivationRecord("applied", revision, transaction))
"""


def _marker(child, expected):
    import select

    assert select.select([child.stdout], [], [], 10)[0]
    assert child.stdout.readline().strip() == expected


def _send(child, value):
    child.stdin.write(value + "\n")
    child.stdin.flush()


@contextmanager
def manager(state_dir, generation):
    child = subprocess.Popen(
        [
            str(PYTHON),
            "-B",
            "-c",
            CHILD,
            str(state_dir),
            generation_revision(generation),
            generation,
        ],
        env={**os.environ, "PYTHONPATH": str(CORE / "src")},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        _marker(child, "BLOCKED")
        yield child
    finally:
        if child.poll() is None:
            child.kill()
        child.communicate(timeout=10)


def _document(config, grants):
    return {
        "schema_version": 3,
        "bridge_id": config.bridge_id,
        "generation": config.managed_generation,
        "grants": [
            {
                "core_id": g.core_id,
                "key_id": g.key_id,
                "secret_hex": g.secret.hex(),
                "methods": sorted(g.methods),
                "workdirs": [
                    {
                        "alias": alias,
                        "policy_sha256": revision,
                        "root_sha256": dict(g.root_pins)[alias],
                    }
                    for alias, revision in g.workdirs
                ],
            }
            for g in grants
        ],
    }


def _request(grant, alias, generation, *, secret=None, revision=None):
    envelope = {
        "protocol_version": 2,
        "bridge_id": "owner",
        "core_id": grant.core_id,
        "key_id": grant.key_id,
        "request_id": secrets.token_hex(16),
        "method": "bridge.ping",
        "params": {"workdir": alias},
        "nonce": generation + secrets.token_hex(16),
        "issued_at": int(time.time()),
        "policy_revision": revision or grant.revision_for(alias),
    }
    return {**envelope, "signature": sign_core_request(envelope, secret or grant.secret)}


async def rpc(config, request):
    return await _raw_rpc(config.socket_path, request)


@contextmanager
def native_endpoint():
    import tempfile

    with tempfile.TemporaryDirectory(prefix="sf-shared-", dir="/tmp") as tmp:
        yield str(Path(tmp) / "b.sock")


def test_native_shared_owner_generation_and_independent_clients(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    base = tmp_path.resolve() / ".config/serverfs-agent-bridge/instances"
    root = base / "owner"
    state_dir = root / "bridge/state"
    lock_dir = root / "bridge/locks"
    for directory in (
        tmp_path / ".config",
        tmp_path / ".config/serverfs-agent-bridge",
        base,
        root,
        root / "bridge",
        state_dir,
        lock_dir,
    ):
        directory.mkdir(mode=0o700)
    binding_root = root / "core-bindings"
    binding_root.mkdir(mode=0o700)
    for core_id in ("alpha", "beta"):
        (binding_root / core_id).mkdir(mode=0o700)
    rows = []
    for alias in ("one", "two"):
        workdir = tmp_path.resolve() / alias
        workdir.mkdir()
        rows.append(
            {
                "alias": alias,
                "host_path": str(workdir),
                "read_only": True,
                "agent_mode": "review",
                "agent_runtimes": ["fake"],
            }
        )

    def configuration(endpoint, generation, policies):
        return BridgeConfig.from_document(
            {
                "socket_path": endpoint,
                "state_dir": str(state_dir),
                "lock_dir": str(lock_dir),
                "protocol_mode": "v2",
                "bridge_id": "owner",
                "lease_key": "alias",
                "managed_generation": generation,
                "enable_fake_runtime": True,
                "workdirs": policies,
            }
        )

    async def exercise(endpoint):
        first = configuration(endpoint, "1" * 32, rows)
        scope = capture_shared_scope(tuple(first.policies._by_alias.values()))

        def credential(identifier, selected):
            return CoreGrant(
                identifier,
                "key-" + identifier,
                secrets.token_bytes(32),
                tuple((e.alias, e.policy_revision) for e in selected),
                frozenset({"bridge.ping"}),
                tuple((e.alias, e.root_digest) for e in selected),
            )

        grants = (credential("alpha", scope[:1]), credential("beta", scope))
        doc = _document(first, grants)
        state = stage_shared_owner_state(
            root,
            bridge_id="owner",
            grants=grants,
            scope=scope,
            generation=first.managed_generation,
        )
        provision_private_core_grants(
            store=TaskStore(state_dir),
            bridge_id="owner",
            policies=first.policies,
            document=doc,
        )
        installed = (root / INSTALLATION).read_bytes()
        initial_attachments = state.prepared_attachments
        alpha, beta = state.expected_grants()

        async def ping(config, grant, alias, *, generation=None, **kwargs):
            return await rpc(
                config,
                _request(
                    grant,
                    alias,
                    generation or config.managed_generation,
                    **kwargs,
                ),
            )

        async def allowed(config, grant, alias):
            reply = await ping(config, grant, alias)
            assert reply["ok"] and reply["result"] == {"status": "ok"}

        async def denied(config, grant, alias, **kwargs):
            reply = await ping(config, grant, alias, **kwargs)
            assert reply["error"]["code"] == "CORE_NOT_AUTHORIZED"

        @contextmanager
        def prepare(config, attachments, *, settings_changed=False):
            nonlocal state
            generation = config.managed_generation
            (root / "attachments.json").write_text(
                json.dumps(
                    {
                        "attachments": [
                            {
                                "core_id": item.core_id,
                                "aliases": list(item.aliases),
                                "methods": sorted(item.methods),
                            }
                            for item in attachments
                        ]
                    }
                ),
                encoding="utf-8",
            )
            discovered = discover_shared_attachments(root, bridge_id="owner")
            assert discovered == attachments
            plan = plan_shared_owner_transition(
                bridge_id="owner",
                installed_credentials=state.credentials,
                retained_scope=state.retained_scope,
                applied_scope=state.prepared_scope,
                applied_attachments=state.prepared_attachments,
                applied_grants=state.expected_grants(),
                candidate_policies=tuple(config.policies._by_alias.values()),
                candidate_attachments=discovered,
                owner_settings_changed=settings_changed,
            )
            assert plan.owner_restart
            affected = {item.core_id for item in state.prepared_attachments if item.aliases} | {
                item.core_id for item in discovered if item.aliases
            }
            assert plan.affected_core_ids == tuple(sorted(affected))
            with manager(state_dir, generation) as child:
                state = publish_shared_owner_ledger(
                    root,
                    previous=state,
                    plan=plan,
                    generation=generation,
                    transaction=generation,
                )
                provision_private_core_grants(
                    store=TaskStore(state_dir),
                    bridge_id="owner",
                    policies=config.policies,
                    document=_document(config, state.expected_grants()),
                )
                yield child

        async def start(config, grant, alias):
            stop = asyncio.Event()
            task = asyncio.create_task(_serve(config, shutdown_event=stop))
            try:
                for _ in range(300):
                    if task.done():
                        await task
                    if config.socket_path.exists():
                        break
                    await asyncio.sleep(0.01)
                await allowed(config, grant, alias)
            except BaseException:
                stop.set()
                await asyncio.wait_for(task, 10)
                raise
            return stop, task

        async def stop_bridge(stop, task):
            stop.set()
            await asyncio.wait_for(task, 10)

        def authorize(child):
            _send(child, "authorize")
            _marker(child, "AUTHORIZED")

        def finish(child, command="apply"):
            _send(child, command)
            assert child.wait(timeout=10) == (17 if command == "crash" else 0)

        with pytest.raises(ValueError, match="owner activation"):
            await _serve(first)
        with manager(state_dir, first.managed_generation) as child:
            authorize(child)
            attachment_path = root / "attachments.json"
            original_request = attachment_path.read_bytes()
            attachment_path.write_text(json.dumps({"attachments": []}), encoding="utf-8")
            with pytest.raises(ValueError, match="attachment"):
                await _serve(first)
            attachment_path.write_bytes(original_request)
            stop, task = await start(first, alpha, "one")
            try:
                finish(child)
                await allowed(first, beta, "two")
                await denied(first, alpha, "two", revision=beta.revision_for("two"))
                await denied(first, beta, "one", secret=alpha.secret)
            finally:
                await stop_bridge(stop, task)

        updated_rows = [rows[0], {**rows[1], "read_only": False}]
        second = configuration(endpoint, "2" * 32, updated_rows)
        with prepare(second, initial_attachments) as child:
            new_alpha, new_beta = state.expected_grants()
            assert new_alpha == alpha
            assert new_beta.revision_for("two") != beta.revision_for("two")
            assert new_beta.key_id == beta.key_id and new_beta.secret == beta.secret
            authorize(child)
            stop, task = await start(second, new_beta, "two")
            try:
                finish(child)
                await allowed(second, new_alpha, "one")
                await denied(second, alpha, "one", generation=first.managed_generation)
                await denied(second, beta, "two", generation=first.managed_generation)
            finally:
                await stop_bridge(stop, task)

        revoked = (SharedAttachment("alpha", (), frozenset()), initial_attachments[1])
        third = configuration(endpoint, "3" * 32, updated_rows)
        with prepare(third, revoked) as child:
            assert state.expected_grants() == (new_beta,)
            authorize(child)
            stop, task = await start(third, new_beta, "two")
            try:
                finish(child)
                await denied(third, alpha, "one")
                await allowed(third, new_beta, "one")
            finally:
                await stop_bridge(stop, task)

        # Interrupted authorization fences all clients; never revive stale authority.
        # A revoked attachment cannot be revived by a later request.
        attachment_path = root / "attachments.json"
        attachment_path.write_text(
            json.dumps(
                {
                    "attachments": [
                        {
                            "core_id": item.core_id,
                            "aliases": list(item.aliases),
                            "methods": sorted(item.methods),
                        }
                        for item in initial_attachments
                    ]
                }
            ),
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="installed authority"):
            discover_shared_attachments(root, bridge_id="owner")
        attachment_path.write_text(
            json.dumps(
                {
                    "attachments": [
                        {
                            "core_id": item.core_id,
                            "aliases": list(item.aliases),
                            "methods": sorted(item.methods),
                        }
                        for item in revoked
                    ]
                }
            ),
            encoding="utf-8",
        )
        assert discover_shared_attachments(root, bridge_id="owner") == revoked

        fourth = configuration(endpoint, "4" * 32, updated_rows)
        with prepare(fourth, revoked, settings_changed=True) as child:
            authorize(child)
            stop, task = await start(fourth, new_beta, "two")
            try:
                finish(child, "crash")
                await denied(fourth, alpha, "one")
                await denied(fourth, new_beta, "two")
            finally:
                await stop_bridge(stop, task)
        with pytest.raises(ValueError, match="owner activation"):
            await _serve(fourth)

        fifth = configuration(endpoint, "5" * 32, updated_rows)
        with prepare(fifth, revoked, settings_changed=True) as child:
            assert state.expected_grants() == (new_beta,)
            authorize(child)
            stop, task = await start(fifth, new_beta, "two")
            try:
                finish(child)
                await allowed(fifth, new_beta, "two")
                await denied(fifth, alpha, "one")
                await denied(fifth, new_beta, "two", generation=fourth.managed_generation)
            finally:
                await stop_bridge(stop, task)
        assert (root / INSTALLATION).read_bytes() == installed

    with native_endpoint() as endpoint:
        asyncio.run(exercise(endpoint))
