"""Native protected-DACL acceptance in an isolated temporary directory.

Only a synthetic test file gets a new DACL. No production credentials,
ServerFS service directory, Task Scheduler entry, or Agent state is touched.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from serverfs_mcp.native_endpoint import current_user_sid
from serverfs_mcp.windows_cloudflare_security import (
    _read_windows_file_sddl,
    _validate_private_sddl,
    current_token_owner_sid,
)
from serverfs_mcp.windows_private_artifacts import protect_new_file

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows kernel only")


def test_new_private_artifact_has_real_protected_user_dacl(tmp_path: Path) -> None:
    artifact = tmp_path / "new-core-state.tmp"
    artifact.write_bytes(b"synthetic test only")
    sid = current_user_sid()
    protect_new_file(artifact, sid)
    _validate_private_sddl(
        _read_windows_file_sddl(artifact), sid, owner_sid=current_token_owner_sid()
    )
    assert artifact.read_bytes() == b"synthetic test only"


def test_dacl_staging_does_not_touch_sibling_file(tmp_path: Path) -> None:
    artifact = tmp_path / "private-manifest.tmp"
    sibling = tmp_path / "unrelated-sibling.txt"
    artifact.write_bytes(b"manifest fixture")
    sibling.write_bytes(b"unchanged")
    sid = current_user_sid()
    protect_new_file(artifact, sid)
    _validate_private_sddl(
        _read_windows_file_sddl(artifact), sid, owner_sid=current_token_owner_sid()
    )
    assert sibling.read_bytes() == b"unchanged"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows kernel only")
def test_private_sddl_accepts_elevated_token_owner_without_widening_trustees():
    from serverfs_mcp.windows_cloudflare_security import (
        WindowsPrivateFileError,
        _validate_private_sddl,
        current_token_owner_sid,
    )

    user_sid = current_user_sid()
    owner_sid = current_token_owner_sid()
    trustee = "LA" if user_sid.endswith("-500") else user_sid
    sddl = f"O:{owner_sid}D:PAI(A;;FA;;;{trustee})(A;;FA;;;SY)(A;;FA;;;BA)"
    _validate_private_sddl(sddl, user_sid, owner_sid=owner_sid)
    with pytest.raises(WindowsPrivateFileError):
        _validate_private_sddl(
            f"O:{owner_sid}D:PAI(A;;FA;;;BA)(A;;FA;;;SY)",
            user_sid,
            owner_sid=owner_sid,
        )
