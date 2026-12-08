"""Hard-exit regression at native Shared journal publication boundaries."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

from serverfs_mcp import managed_activation as activation
from serverfs_mcp.http_auth import ManagedAdmissionMiddleware, StaticAPIKeyMiddleware
from serverfs_mcp.native_endpoint import current_user_sid
from serverfs_mcp.windows_private_artifacts import protect_new_file

OWNER_GENERATION = "1" * 32
OWNER_REVISION = activation.owner_generation_revision(OWNER_GENERATION)
CORE_REVISIONS = {"alpha": "2" * 64, "beta": "3" * 64}
PUBLICATION_ORDER = ("alpha", "beta", "owner")


def _options():
    return {"sid": current_user_sid()}


def _crash_transaction(root: Path, crash_after: str):
    options = _options()
    owner = root / "owner"
    cores = {name: root / name for name in CORE_REVISIONS}
    real_hold = activation.hold_activation

    @contextmanager
    def hold(directory, **kwargs):
        with real_hold(directory, **kwargs) as write:

            def publish(record):
                write(record)
                if record.phase == "applied" and directory.name == crash_after:
                    os._exit(91)

            yield publish

    activation.hold_activation = hold
    activation.apply_shared_activation(
        cores,
        owner,
        capture=lambda: "stable fixture",
        revisions_of=lambda _: (CORE_REVISIONS, OWNER_REVISION),
        stop_core=lambda _: None,
        stop_owner=lambda: None,
        publish=lambda *_: None,
        start_owner=lambda: None,
        verify_owner=lambda _: True,
        start_core=lambda _: None,
        verify_core=lambda *_: True,
        **options,
    )


async def _http_status(root: Path, core_id: str, api_key: str) -> int:
    options = _options()
    owner = root / "owner"
    messages = []

    def check(_scope):
        activation.require_shared_commit_admission(
            owner,
            owner,
            root / core_id,
            core_id,
            OWNER_REVISION,
            CORE_REVISIONS[core_id],
            **options,
        )

    async def target(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        messages.append(message)

    app = StaticAPIKeyMiddleware(ManagedAdmissionMiddleware(target, check), "fixture-key")
    await app(
        {
            "type": "http",
            "method": "GET",
            "path": "/",
            "headers": [(b"authorization", ("Bearer " + api_key).encode())],
        },
        receive,
        send,
    )
    return messages[0]["status"]


def _observe(root: Path):
    from serverfs_agent_bridge.managed_owner_gate import owner_admission

    owner = root / "owner"
    try:
        verifier = owner_admission(owner, OWNER_GENERATION, shared_commit_directory=owner)
        bridge = bool(verifier and verifier())
    except ValueError:
        bridge = False
    print(
        json.dumps(
            {
                "bridge": bridge,
                "http": {
                    name: asyncio.run(_http_status(root, name, "fixture-key"))
                    for name in CORE_REVISIONS
                },
                "wrong_key": asyncio.run(_http_status(root, "alpha", "wrong")),
            }
        )
    )


def _run_fresh(root: Path, operation: str, *args: str):
    platform_root = Path(__file__).resolve().parents[1]
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(
        (str(platform_root / "src"), str(platform_root / "agent_bridge/src"))
    )
    return subprocess.run(
        [sys.executable, "-B", str(Path(__file__).resolve()), operation, str(root), *args],
        cwd=platform_root,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        close_fds=True,
        check=False,
    )


@pytest.mark.parametrize("crash_after", [*PUBLICATION_ORDER, "none"])
def test_fresh_process_shared_commit_fence(tmp_path: Path, crash_after: str):
    root = tmp_path.resolve() / "topology"
    root.mkdir(mode=0o700)
    options = _options()
    for name in PUBLICATION_ORDER:
        directory = root / name
        directory.mkdir(mode=0o700)
        protect_new_file(directory, options["sid"])
    crashed = _run_fresh(root, "transaction", crash_after)
    committed = crash_after == "none"
    assert crashed.returncode == (0 if committed else 91), crashed.stderr

    owner = root / "owner"
    marker = activation.read_shared_commit(owner, **options)
    assert marker.phase == ("committed" if committed else "pending")
    assert marker.owner_revision == OWNER_REVISION
    assert marker.core_ids == ("alpha", "beta")
    for index, name in enumerate(PUBLICATION_ORDER):
        directory = root / name
        revision = OWNER_REVISION if name == "owner" else CORE_REVISIONS[name]
        applied = committed or index <= PUBLICATION_ORDER.index(crash_after)
        assert activation.read_record(directory, **options) == activation.ActivationRecord(
            "applied" if applied else "authorized", revision, marker.transaction
        )
        assert not activation.lock_active(directory, **options)
        assert not activation.lock_active(directory, admission=True, **options)

    def check_admission(allowed: bool):
        observed = _run_fresh(root, "observe")
        assert observed.returncode == 0, observed.stderr
        assert json.loads(observed.stdout) == {
            "bridge": allowed,
            "http": {name: 200 if allowed else 503 for name in CORE_REVISIONS},
            "wrong_key": 401,
        }

    check_admission(committed)
    if not committed:
        # Fixture-only transition to the failed marker. Do not repair a journal
        # or claim that a real provider was stopped by this process-only test.
        activation.write_shared_commit(
            owner,
            activation.SharedCommitRecord(
                "failed", OWNER_REVISION, ("alpha", "beta"), marker.transaction
            ),
            **options,
        )
        check_admission(False)


if __name__ == "__main__":
    operation, raw_root, *args = sys.argv[1:]
    if operation == "transaction":
        _crash_transaction(Path(raw_root), *args)
    elif operation == "observe":
        _observe(Path(raw_root))
    else:
        raise SystemExit("unknown fixture operation")
