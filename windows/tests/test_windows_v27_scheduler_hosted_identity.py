"""Verify hosted TokenOwner/TokenUser ACL boundaries, not Scheduler upgrade."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from serverfs_mcp.native_endpoint import current_user_sid
from serverfs_mcp.windows_cloudflare_security import (
    _read_windows_file_sddl,
    _sddl_sections,
    current_token_owner_sid,
)
from serverfs_mcp.windows_private_artifacts import protect_new_file
from serverfs_mcp.windows_v25 import storage

pytestmark = pytest.mark.skipif(
    sys.platform != "win32" or os.environ.get("SERVERFS_WINDOWS_SCHEDULER_ROLLBACK") != "1",
    reason="explicit hosted Windows account compatibility check required",
)


def test_hosted_builtin_admin_token_owner_acl_boundary(tmp_path: Path) -> None:
    assert os.environ.get("GITHUB_ACTIONS") == "true"
    assert os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
    sid = current_user_sid()
    assert sid.endswith("-500"), "unexpected account; ordinary-user Scheduler acceptance required"
    path = tmp_path / "private"
    path.mkdir()
    protect_new_file(path, sid)
    sections = _sddl_sections(_read_windows_file_sddl(path).strip())
    # The native token default owner can be Administrators while TokenUser
    # remains RID 500. Both identities must be observed, not guessed.
    owner = current_token_owner_sid()
    assert owner in {sid, "S-1-5-32-544"}
    assert sections.get("O") in {sid, owner}
    storage.check_private(path, directory=True, sid=sid)

    # A matching TokenOwner alone grants no authority: a second disposable
    # directory has a protected DACL for a synthetic foreign SID, not TokenUser.
    foreign = "S-1-5-21-111-222-333-1001"
    assert foreign != sid and foreign != owner
    rejected = tmp_path / "foreign"
    rejected.mkdir()
    protect_new_file(rejected, foreign)
    assert _sddl_sections(_read_windows_file_sddl(rejected).strip())["O"] in {sid, owner}
    with pytest.raises(storage.StorageError, match="owner/DACL is unverified"):
        storage.check_private(rejected, directory=True, sid=sid)
    print("HOSTED_BUILTIN_ADMIN_TOKEN_OWNER_ACL_BOUNDARY_PASS; REAL_ROLLBACK_NOT_EXECUTED")
