"""Shared Owner Provider lifecycle eligibility.

The gate is intentionally about process ownership, not provider preference:
only modes whose task/runtime execution is owned by the Bridge unit may use
the Shared Owner stop/reapply proof.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from serverfs_agent_bridge.linux_managed_shared_update import (
    _require_shared_provider_containment,
)


def _config(*, codex_enabled: bool = False, codex_use_proxy: bool = False, acp_profiles=()):
    return SimpleNamespace(
        codex=SimpleNamespace(enabled=codex_enabled, use_proxy=codex_use_proxy),
        acp_profiles=acp_profiles,
    )


def _credential(*methods: str):
    return SimpleNamespace(methods=frozenset(methods))


def test_file_only_authority_does_not_require_provider_containment():
    _require_shared_provider_containment(
        _config(codex_enabled=True, codex_use_proxy=False, acp_profiles=("custom",)),
        (_credential("bridge.ping"),),
    )


def test_codex_shared_daemon_is_rejected_when_task_authority_is_granted():
    with pytest.raises(ValueError, match="provider containment is unverified"):
        _require_shared_provider_containment(
            _config(codex_enabled=True, codex_use_proxy=False),
            (_credential("task.get"),),
        )


def test_codex_bridge_owned_app_server_is_eligible():
    _require_shared_provider_containment(
        _config(codex_enabled=True, codex_use_proxy=True),
        (_credential("task.get", "runtime.list"),),
    )


def test_acp_session_child_is_eligible_under_the_owner_cgroup():
    # ACP uses start_new_session=True, but Linux cgroup membership is independent
    # of POSIX session/process-group identity.
    _require_shared_provider_containment(
        _config(acp_profiles=("custom",)),
        (_credential("task.get", "runtime.list"),),
    )


def test_native_sdk_children_are_eligible_under_the_owner_unit():
    # Claude and Qoder SDKs spawn their CLI children from the Bridge process.
    # Their descendants inherit the Owner service cgroup; the canonical
    # systemd acceptance separately verifies that the unit drains descendants.
    _require_shared_provider_containment(
        _config(),
        (_credential("task.get", "runtime.list"),),
    )


def test_no_provider_authority_does_not_block_shared_owner():
    _require_shared_provider_containment(
        _config(codex_enabled=True, codex_use_proxy=False, acp_profiles=("custom",)),
        (),
    )
